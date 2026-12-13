import subprocess
import urllib.parse
import urllib.request
import logging
import time
import io
import threading
import re
from typing import Optional, Dict, List

from .hardware import hw_decode_args, hw_encoder_args, select_hw_encoder
from .m3u_parser import M3UParser

logger = logging.getLogger(__name__)

STREAM_READ_CHUNK = 131072  # 128KB
FFMPEG_READ_TIMEOUT = 5.0
FFMPEG_ANALYZE_US = "5000000"
FFMPEG_PROBE_BYTES = "5000000"
VISTA_FRAME_SIZE = "640x360"
VISTA_VIDEO_BITRATE_BPS = 2500000
FFMPEG_COPY_ANALYZE_US = "1500000"
FFMPEG_COPY_PROBE_BYTES = "2000000"
FFMPEG_INPUT_OPTIONS = [
    "-fflags", "+genpts+discardcorrupt",
    "-flags", "low_delay",
    "-analyzeduration", FFMPEG_ANALYZE_US,
    "-probesize", FFMPEG_PROBE_BYTES,
    "-rw_timeout", "15000000",
]


HLS_RESOLUTION_TTL_SECONDS = 300.0
_HLS_RESOLUTION_CACHE: Dict[str, tuple] = {}
_HTTP_PERSISTENT_OPTIONS: Dict[str, List[str]] = {}
_FFMPEG_RECONNECT_OPTIONS: Dict[str, List[str]] = {}
_FFMPEG_HELP_CACHE: Dict[str, str] = {}
_FFMPEG_CAPS_LOCK = threading.Lock()


def _decode_help(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _ffmpeg_help_text(ffmpeg_path: str) -> str:
    """Return (and cache) the full option help for one ffmpeg binary.

    Probing ffmpeg costs a process spawn, and several call sites need the same
    answer. Cache it both to avoid duplicate work per tune and to keep option
    detection consistent for the lifetime of the process.
    """
    with _FFMPEG_CAPS_LOCK:
        if ffmpeg_path in _FFMPEG_HELP_CACHE:
            return _FFMPEG_HELP_CACHE[ffmpeg_path]
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-h", "full"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        help_text = _decode_help(result.stdout) + "\n" + _decode_help(result.stderr)
    except Exception:
        help_text = ""
    with _FFMPEG_CAPS_LOCK:
        _FFMPEG_HELP_CACHE[ffmpeg_path] = help_text
    return help_text


def _http_persistent_args(ffmpeg_path: str) -> List[str]:
    # Keep the HTTP/TLS connection to the HLS origin open across playlist, key,
    # and segment fetches. Without this every ~6s segment boundary pays a fresh
    # TLS handshake; on an HTTPS stitcher (Pluto) that latency stalls the encoder
    # below real-time and WMC's buffer starves into choppy playback. The option
    # was renamed across ffmpeg builds, so probe once and cache which name this
    # binary accepts.
    with _FFMPEG_CAPS_LOCK:
        if ffmpeg_path in _HTTP_PERSISTENT_OPTIONS:
            return list(_HTTP_PERSISTENT_OPTIONS[ffmpeg_path])
    help_text = _ffmpeg_help_text(ffmpeg_path)
    # -multiple_requests only ever appears in the help under the HTTP
    # *protocol* AVOptions section, where it is NOT a valid standalone
    # input option -- passing "-multiple_requests 1" before "-i" makes
    # ffmpeg abort with "Option multiple_requests not found." and the
    # stream dies at 0 bytes. The option we want is the hls demuxer's
    # -http_persistent, which defaults to true in modern builds and is
    # uniquely identified in the help by the sibling "-http_multiple"
    # line. Prefer that; fall back to -http_persistent on older builds;
    # never emit -multiple_requests.
    if "http_multiple" in help_text or "http_persistent" in help_text:
        options = ["-http_persistent", "1"]
    else:
        options = []
    with _FFMPEG_CAPS_LOCK:
        _HTTP_PERSISTENT_OPTIONS[ffmpeg_path] = list(options)
    return list(options)


def _ffmpeg_reconnect_args(ffmpeg_path: str) -> List[str]:
    with _FFMPEG_CAPS_LOCK:
        if ffmpeg_path in _FFMPEG_RECONNECT_OPTIONS:
            return list(_FFMPEG_RECONNECT_OPTIONS[ffmpeg_path])
    help_text = _ffmpeg_help_text(ffmpeg_path)
    modern = "reconnect_on_network_error" in help_text or "reconnect_on_http_error" in help_text
    if modern:
        options = [
            "-reconnect_at_eof", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "2",
            "-reconnect_on_network_error", "1",
        ]
    elif "reconnect" in help_text:
        options = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
    else:
        options = ["-reconnect_at_eof", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
    with _FFMPEG_CAPS_LOCK:
        _FFMPEG_RECONNECT_OPTIONS[ffmpeg_path] = list(options)
    return list(options)


def _needs_pluto_headers(source_url: str) -> bool:
    host = urllib.parse.urlparse(source_url or "").netloc.lower()
    return "pluto.tv" in host or "jmp2.uk" in host


def _strip_reconnect_at_eof(args: List[str]) -> List[str]:
    stripped: List[str] = []
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token == "-reconnect_at_eof":
            skip_next = True
            continue
        stripped.append(token)
    return stripped


_JIOTV_MPD_PATH_RE = re.compile(r"(/live)/mpd/([^/]+?)(?:\.mpd)?/?$", re.IGNORECASE)


def normalize_jiotv_url(source_url: str) -> str:
    if not source_url:
        return source_url
    parsed = urllib.parse.urlparse(source_url)
    if parsed.scheme.lower() not in ("http", "https"):
        return source_url
    new_path, count = _JIOTV_MPD_PATH_RE.subn(r"\1/\2.m3u8", parsed.path)
    if not count:
        return source_url
    return urllib.parse.urlunparse(parsed._replace(path=new_path))


def _is_hls_like_source(source_url: str) -> bool:
    parsed = urllib.parse.urlparse(source_url or "")
    scheme = parsed.scheme.lower()
    if scheme and scheme not in ("http", "https", "file") and not re.fullmatch(r"[a-z]", scheme):
        return False
    path = parsed.path if scheme == "file" else (parsed.path or source_url)
    return path.lower().endswith((".m3u8", ".m3u"))


def _hls_profile_bitrate(bitrate: str) -> str:
    text = str(bitrate or "").strip().lower()
    match = re.match(r"^(\d+)([km]?)$", text)
    if not match:
        return bitrate
    amount = int(match.group(1))
    suffix = match.group(2) or ""
    if suffix == "m":
        return f"{amount}m"
    if suffix == "k":
        return f"{amount + 500}k"
    return str(amount + 500)


def _vista_profile_bitrate(bitrate: str) -> str:
    text = str(bitrate or "").strip().lower()
    match = re.match(r"^(\d+)([km]?)$", text)
    if not match:
        return "2500k"
    amount = int(match.group(1))
    suffix = match.group(2) or "k"
    bitrate_bps = amount * (1000000 if suffix == "m" else 1000)
    return bitrate if bitrate_bps <= VISTA_VIDEO_BITRATE_BPS else "2500k"


def _resolve_hls_source_url(source_url: str) -> str:
    source_url = normalize_jiotv_url(source_url)
    parsed = urllib.parse.urlparse(source_url or "")
    if parsed.scheme.lower() not in ("http", "https"):
        return source_url
    if not parsed.path.lower().endswith((".m3u8", ".m3u")):
        return source_url

    now = time.monotonic()
    with _FFMPEG_CAPS_LOCK:
        cached = _HLS_RESOLUTION_CACHE.get(source_url)
        if cached and cached[1] > now:
            return cached[0]

    def remember(resolved_url: str) -> str:
        with _FFMPEG_CAPS_LOCK:
            _HLS_RESOLUTION_CACHE[source_url] = (resolved_url, now + HLS_RESOLUTION_TTL_SECONDS)
        return resolved_url

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/122 Safari/537.36",
        "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*",
    }
    if _needs_pluto_headers(source_url):
        headers["Origin"] = "https://pluto.tv"
        headers["Referer"] = "https://pluto.tv/"

    try:
        req = urllib.request.Request(source_url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            base_url = resp.geturl() or source_url
            raw = resp.read(512 * 1024).decode("utf-8", errors="replace")
    except Exception:
        return remember(source_url)

    variants = M3UParser._hls_variant_uris(raw)
    selected = M3UParser._select_hls_variant(variants)
    if not selected:
        return remember(source_url)
    playback_url = urllib.parse.urljoin(base_url, selected)
    if _should_keep_original_hls_url(source_url, playback_url):
        return remember(source_url)
    return remember(playback_url)


def _should_keep_original_hls_url(source_url: str, playback_url: str) -> bool:
    if not playback_url:
        return True
    source_parts = urllib.parse.urlparse(source_url or "")
    source_host = source_parts.netloc.lower()
    playback_parts = urllib.parse.urlparse(playback_url)
    if "pluto.tv" in source_host and source_parts.path.lower().endswith("/master.m3u8"):
        return False
    if len(playback_url) > 1024:
        return True
    if "jmp2.uk" in source_host and playback_parts.query:
        return True
    return False


def video_encoder_args(
    output_codec: str,
    bitrate: str,
    use_hls_profile: bool = False,
    vista_mode: bool = False,
    hw_encoder: Optional[str] = None,
):
    codec = (output_codec or "mpeg2video").lower()
    frame_size = VISTA_FRAME_SIZE if vista_mode else "1280x720"
    bitrate_text = str(bitrate or "").strip().lower()
    match = re.match(r"^(\d+)([km]?)$", bitrate_text)
    if match:
        amount = int(match.group(1))
        suffix = match.group(2) or "k"
        bitrate_bps = amount * (1000000 if suffix == "m" else 1000)
    else:
        bitrate_bps = 4000000
    video_bufsize = f"{max(bitrate_bps // 500, 1000)}k"
    base_args = [
        "-pix_fmt", "yuv420p",
        "-r", "30000/1001",
        "-s", frame_size,
        "-aspect", "16:9",
    ]
    if codec in ("h264", "libx264", "mpeg4_h264", "mpeg4-avc", "avc"):
        if hw_encoder:
            return hw_encoder_args(hw_encoder, bitrate, frame_size, video_bufsize)
        return [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-tune", "zerolatency",
            "-x264-params", "nal-hrd=cbr:force-cfr=1",
            "-profile:v", "high",
            "-level:v", "4.0",
            "-b:v", bitrate,
            "-maxrate:v", bitrate,
            "-bufsize:v", video_bufsize,
            "-g", "15",
            "-bf", "0",
        ] + base_args
    # Avoid VBV constraints on Vista's old ffmpeg MPEG-2 encoder.
    args = [
        "-c:v", "mpeg2video",
        "-b:v", bitrate,
        "-g", "15",
        "-bf", "0",
    ] + base_args
    if not vista_mode:
        args.extend([
            "-profile:v", "main",
            "-level:v", "main",
            "-maxrate:v", bitrate,
            "-bufsize:v", video_bufsize,
        ])
    if vista_mode:
        args.extend(["-threads", "2"])
    if use_hls_profile:
        args.extend([
            "-qmin", "2",
            "-qmax", "12",
            "-sc_threshold", "0",
        ])
    return args


def ffmpeg_available(ffmpeg_path: str = "ffmpeg") -> bool:
    try:
        subprocess.run(
            [ffmpeg_path, "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def resolve_stream_url(channel_id: str, channel_map: Dict[str, object]) -> Optional[str]:
    ch = channel_map.get(channel_id)
    if ch is None:
        return None
    return ch.url if hasattr(ch, "url") else None


def direct_stream(source_url: str):
    req = urllib.request.Request(
        source_url,
        headers={
            "User-Agent": "VLC/3.0.20 LibVLC/3.0.20",
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        while True:
            chunk = resp.read(STREAM_READ_CHUNK)
            if not chunk:
                break
            yield chunk


def _is_transport_stream_source(source_url: str) -> bool:
    path = urllib.parse.urlparse(source_url or "").path.lower()
    return path.endswith((".ts", ".mts", ".m2ts"))


def _is_network_media_source(source_url: str) -> bool:
    return urllib.parse.urlparse(source_url or "").scheme.lower() in ("http", "https")


def ffmpeg_transcode_stream(
    source_url: str,
    ffmpeg_path: str,
    output_codec: str = "mpeg2video",
    audio_codec: str = "ac3",
    bitrate: str = "4000k",
    output_format: str = "mpegts",
    vista_mode: bool = False,
    hw_accel: str = "auto",
    hw_decode: str = "off",
):
    source_url = _resolve_hls_source_url(normalize_jiotv_url(source_url))

    if _is_transport_stream_source(source_url) and _is_network_media_source(source_url):
        yield from direct_stream(source_url)
        return

    use_hls_profile = _is_hls_like_source(source_url)
    video_copy = True
    hw_encoder = None if video_copy or vista_mode else select_hw_encoder(ffmpeg_path, hw_accel)
    effective_bitrate = _vista_profile_bitrate(bitrate) if vista_mode else (
        _hls_profile_bitrate(bitrate) if use_hls_profile else bitrate
    )
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel", "warning",
        "-nostdin",
        "-fflags", "+genpts+discardcorrupt",
        "-flags", "low_delay",
        "-analyzeduration", FFMPEG_COPY_ANALYZE_US,
        "-probesize", FFMPEG_COPY_PROBE_BYTES,
        "-protocol_whitelist", "file,http,https,tcp,tls,crypto,udp,rtp",
    ]
    reconnect_args = _ffmpeg_reconnect_args(ffmpeg_path)
    if use_hls_profile:
        reconnect_args = _strip_reconnect_at_eof(reconnect_args)
    cmd.extend(reconnect_args)
    cmd.extend([
        "-rw_timeout", "15000000",
        "-thread_queue_size", "1024",
        "-user_agent", "VLC/3.0.20 LibVLC/3.0.20",
    ])
    if _needs_pluto_headers(source_url):
        cmd.extend([
            "-headers", "Accept: application/vnd.apple.mpegurl,application/x-mpegURL,*/*\r\nOrigin: https://pluto.tv\r\nReferer: https://pluto.tv/\r\n",
        ])
    if use_hls_profile:
        # Keep the HTTP/TLS connection to the HLS origin open across playlist,
        # key, and segment fetches so each ~6s segment boundary does not pay a
        # fresh TLS handshake (see _http_persistent_args).
        cmd.extend(_http_persistent_args(ffmpeg_path))
    cmd.extend(hw_decode_args(hw_encoder, hw_decode))
    cmd.extend([
        "-i", source_url,
        "-map", "0:v:0?",
        "-map", "0:a:0?",
        "-fps_mode", "passthrough",
        "-dn",
        "-sn",
    ])
    video_args = ["-c:v", "copy"] if video_copy else video_encoder_args(
        output_codec,
        effective_bitrate,
        use_hls_profile=use_hls_profile,
        vista_mode=vista_mode,
        hw_encoder=hw_encoder,
    )
    cmd += video_args + [
        "-c:a", audio_codec,
        "-b:a", "192k",
        "-ar", "48000",
        "-ac", "2",
        "-af", "aresample=async=1000:first_pts=0:min_hard_comp=0.100",
        "-f", output_format,
        "-mpegts_flags", "+resend_headers+pat_pmt_at_frames",
        "-mpegts_pmt_start_pid", "48",
        "-mpegts_service_id", "3",
        "-mpegts_service_type", "digital_tv",
        "-streamid", "v:0:49",
        "-streamid", "a:0:50",
        "-metadata", "service_provider=VirtualHDHR",
        "-metadata", "service_name=VirtualHDHR",
        "-muxrate", "19392658",
        "-muxpreload", "0.02",
        "-muxdelay", "0.02",
        "-flush_packets", "1",
        "-pat_period", "0.10",
        "pipe:1",
    ]
    logger.debug("ffmpeg command: %s", " ".join(cmd))

    buf_size = STREAM_READ_CHUNK * 4
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=buf_size,
    )

    stderr_thread = threading.Thread(
        target=_log_stderr,
        args=(proc,),
        daemon=True,
        name=f"ffmpeg-stderr-{id(proc)}",
    )
    stderr_thread.start()

    try:
        while True:
            chunk = proc.stdout.read(STREAM_READ_CHUNK)
            if not chunk:
                break
            yield chunk
    except GeneratorExit:
        _terminate_ffmpeg(proc)
    finally:
        _terminate_ffmpeg(proc)


def _terminate_ffmpeg(proc: subprocess.Popen):
    if proc.poll() is not None:
        return
    proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _log_stderr(proc: subprocess.Popen):
    try:
        for line in iter(proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                logger.debug(f"[ffmpeg] {text}")
    except Exception:
        pass


class StreamSession:
    def __init__(
        self,
        channel_id: str,
        channel_map: Dict,
        ffmpeg_enabled: bool = True,
        ffmpeg_path: str = "ffmpeg",
        output_codec: str = "mpeg2video",
        audio_codec: str = "ac3",
        bitrate: str = "4000k",
        hw_accel: str = "auto",
        hw_decode: str = "off",
        vista_mode: bool = False,
    ):
        self.channel_id = channel_id
        self.channel_map = channel_map
        self.ffmpeg_enabled = ffmpeg_enabled
        self.ffmpeg_path = ffmpeg_path
        self.output_codec = output_codec
        self.audio_codec = audio_codec
        self.bitrate = bitrate
        self.hw_accel = hw_accel
        self.hw_decode = hw_decode
        self.vista_mode = vista_mode
        self._generator = None

    def stream(self):
        ch = self.channel_map.get(self.channel_id)
        if ch is None:
            logger.warning("Channel %s not found in map", self.channel_id)
            return

        source_url = normalize_jiotv_url(ch.url)
        logger.info(
            "Starting %s for channel %s: %s",
            "transcode" if self.ffmpeg_enabled else "direct stream",
            self.channel_id,
            source_url,
        )

        if not self.ffmpeg_enabled:
            yield from direct_stream(source_url)
            return

        yield from ffmpeg_transcode_stream(
            source_url,
            self.ffmpeg_path,
            output_codec=self.output_codec,
            audio_codec=self.audio_codec,
            bitrate=self.bitrate,
            hw_accel=self.hw_accel,
            hw_decode=self.hw_decode,
            vista_mode=self.vista_mode,
        )
