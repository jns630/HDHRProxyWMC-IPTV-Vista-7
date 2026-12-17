import re
import urllib.request
import urllib.parse
import urllib.error
import logging
import os
from typing import List, Dict, Optional, Tuple

from .http_utils import decode_http_body
from .tuner_types import FrequencyPlan

logger = logging.getLogger(__name__)

US_BCAST_FIRST_PHYSICAL_CHANNEL = 14
US_BCAST_LAST_PHYSICAL_CHANNEL = 59
VIRTUAL_FIRST_MAJOR_CHANNEL = 2
VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL = 16
VIRTUAL_FIRST_PROGRAM_NUMBER = 3
MPEGTS_DYNAMIC_PID_BASE = 0x30
HLS_REDIRECTED_URL_MAX_LENGTH = 1024
ADAPTIVE_PROGRAMS_PER_PHYSICAL_OPTIONS = (1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 16)


class M3UChannel:
    def __init__(self):
        self.name: str = ""
        self.url: str = ""
        self.tvg_id: str = ""
        self.tvg_name: str = ""
        self.tvg_logo: str = ""
        self.tvg_chno: str = ""
        self.group_title: str = ""
        self.ext: Dict[str, str] = {}

    def __repr__(self):
        return f"<M3UChannel {self.name} ({self.tvg_chno or '?'})>"


class M3UParser:
    EXTINF_RE = re.compile(
        r'#EXTINF:(?P<duration>-?\d+)\s*'
        r'(?P<props>.*?)\s*,\s*(?P<name>.*)'
    )
    PROP_RE = re.compile(r'([\w-]+)\s*=\s*"(.*?)"')

    @classmethod
    def parse_url(cls, url: str) -> List[M3UChannel]:
        logger.info(f"Fetching M3U playlist from URL: {url}")
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "VLC/3.0.20 LibVLC/3.0.20",
                "Accept": "*/*",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
                headers = resp.headers
        except urllib.error.HTTPError as exc:
            logger.error("M3U playlist fetch failed (HTTP %s) for URL: %s", exc.code, url)
            raise
        except urllib.error.URLError as exc:
            logger.error("M3U playlist fetch failed (%s) for URL: %s", exc.reason, url)
            raise
        raw = decode_http_body(data, headers=headers, name=url, context="remote M3U playlist").decode(
            "utf-8-sig", errors="replace"
        )
        master_channel = cls._hls_master_as_channel(raw, url)
        if master_channel:
            return [master_channel]
        return cls._resolve_relative_urls(cls.parse_text(raw), url)

    @classmethod
    def parse_file(cls, path: str, hls_base_url: Optional[str] = None) -> List[M3UChannel]:
        logger.info(f"Reading M3U playlist from file: {path}")
        with open(path, "rb") as f:
            data = f.read()
        raw = decode_http_body(data, name=path, context="local M3U playlist").decode(
            "utf-8-sig", errors="replace"
        )
        abs_path = os.path.abspath(path)
        source = hls_base_url or abs_path
        master_channel = cls._hls_master_as_channel(raw, source, local_path=abs_path)
        if master_channel:
            return [master_channel]
        return cls._resolve_relative_urls(cls.parse_text(raw), source)

    @classmethod
    def parse_text(cls, raw: str) -> List[M3UChannel]:
        channels: List[M3UChannel] = []
        lines = raw.strip().splitlines()
        current = None
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTM3U"):
                continue
            if line.startswith("#EXTINF:"):
                m = cls.EXTINF_RE.match(line)
                if m:
                    current = M3UChannel()
                    current.name = m.group("name").strip()
                    props_str = m.group("props")
                    for pm in cls.PROP_RE.finditer(props_str):
                        key, val = pm.group(1).lower(), pm.group(2)
                        if key == "tvg-id":
                            current.tvg_id = val
                        elif key == "tvg-name":
                            current.tvg_name = val
                        elif key == "tvg-logo":
                            current.tvg_logo = val
                        elif key == "tvg-chno":
                            current.tvg_chno = val
                        elif key == "group-title":
                            current.group_title = val
                        else:
                            current.ext[key] = val
                else:
                    current = M3UChannel()
                    if "," in line:
                        current.name = line.split(",", 1)[1].strip()
            elif line.startswith("#EXT-X-STREAM-INF:"):
                current = M3UChannel()
                attrs_str = line[len("#EXT-X-STREAM-INF:"):].strip()
                for pm in cls.PROP_RE.finditer(attrs_str):
                    key, val = pm.group(1).lower(), pm.group(2)
                    current.ext[key] = val
                if "resolution" in current.ext:
                    current.name = current.ext["resolution"]
                elif "bandwidth" in current.ext:
                    bw = int(current.ext["bandwidth"])
                    current.name = f"{bw // 1000}kbps"
                else:
                    current.name = "HLS Stream"
            elif line.startswith("#EXT-X-MEDIA:"):
                current = M3UChannel()
                attrs_str = line[len("#EXT-X-MEDIA:"):].strip()
                for pm in cls.PROP_RE.finditer(attrs_str):
                    key, val = pm.group(1).lower(), pm.group(2)
                    if key == "uri":
                        current.url = val
                    elif key == "name":
                        current.name = val
                    elif key == "language":
                        current.ext["language"] = val
                    elif key == "type":
                        current.ext["type"] = val
                    else:
                        current.ext[key] = val
                if current.url:
                    channels.append(current)
                    current = None
            elif line.startswith("#"):
                continue
            else:
                if current:
                    current.url = line.strip()
                    channels.append(current)
                    current = None
        logger.info(f"Parsed {len(channels)} channels from M3U")
        return channels

    @staticmethod
    def _resolve_relative_urls(channels: List[M3UChannel], base: str) -> List[M3UChannel]:
        if urllib.parse.urlparse(base).scheme in ("http", "https"):
            for channel in channels:
                if channel.url and not urllib.parse.urlparse(channel.url).scheme:
                    channel.url = urllib.parse.urljoin(base, channel.url)
            return channels

        base_dir = os.path.dirname(base)
        for channel in channels:
            if channel.url and not urllib.parse.urlparse(channel.url).scheme and not os.path.isabs(channel.url):
                channel.url = os.path.abspath(os.path.join(base_dir, channel.url))
        return channels

    @classmethod
    def _hls_master_as_channel(cls, raw: str, source: str, local_path: Optional[str] = None) -> Optional[M3UChannel]:
        if "#EXT-X-STREAM-INF" not in raw or "#EXTINF:" in raw:
            return None
        channel = M3UChannel()
        channel.name = "HLS Stream"
        channel.url = source
        channel.ext["hls_master"] = "1"

        variants = cls._hls_variant_uris(raw)
        if variants:
            channel.ext["hls_variants"] = ",".join(uri for uri, _attrs in variants)

        parsed_source = urllib.parse.urlparse(source)
        if parsed_source.scheme in ("http", "https"):
            selected = cls._select_hls_variant(variants)
            if selected:
                playback_url = urllib.parse.urljoin(source, selected)
                # Keep the canonical channel URL stable for remote HLS sources. Some
                # providers (notably Pluto partner mirrors) redirect the initial master
                # to very long signed variant URLs that expire quickly and can fail in
                # ffmpeg/WMC when we bake them into the lineup too early.
                channel.ext["hls_playback_url"] = cls._stable_remote_hls_url(source, playback_url)
                logger.info("Using remote HLS playback hint: %s", channel.ext["hls_playback_url"])
            else:
                channel.ext["hls_playback_url"] = source
            return channel

        base_path = local_path or source
        base_dir = os.path.dirname(os.path.abspath(base_path))
        missing = []
        existing = []
        for uri, _attrs in variants:
            if urllib.parse.urlparse(uri).scheme:
                existing.append(uri)
                continue
            candidate = os.path.abspath(os.path.join(base_dir, uri))
            if os.path.exists(candidate):
                existing.append(candidate)
            else:
                missing.append(uri)

        if existing:
            # Feed ffmpeg a real media playlist when the local master references files beside it.
            channel.url = existing[0]
            channel.ext["hls_playback_url"] = existing[0]
            logger.info("Using local HLS variant for playback: %s", existing[0])
        if missing and not existing:
            channel.ext["hls_missing_variants"] = ",".join(missing)
            logger.warning(
                "Local HLS master %s references missing variant playlists: %s. "
                "Use --m3u-url for the original URL, add --hls-base-url, or place the variant files beside it.",
                base_path,
                ", ".join(missing),
            )
        return channel

    @staticmethod
    def _stable_remote_hls_url(source: str, playback_url: str) -> str:
        if not playback_url:
            return source
        source_parts = urllib.parse.urlparse(source)
        source_host = source_parts.netloc.lower()
        playback_parts = urllib.parse.urlparse(playback_url)
        if "pluto.tv" in source_host and source_parts.path.lower().endswith("/master.m3u8"):
            return playback_url
        if len(playback_url) > HLS_REDIRECTED_URL_MAX_LENGTH:
            return source
        if "jmp2.uk" in source_host and playback_parts.query:
            return source
        return playback_url

    @staticmethod
    def _hls_variant_uris(raw: str) -> List[Tuple[str, Dict[str, str]]]:
        variants: List[Tuple[str, Dict[str, str]]] = []
        expect_variant = False
        attrs: Dict[str, str] = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-STREAM-INF:"):
                expect_variant = True
                attrs = {}
                attrs_str = line[len("#EXT-X-STREAM-INF:"):].strip()
                for key, value in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', attrs_str, flags=re.IGNORECASE):
                    attrs[key.lower()] = value.strip().strip('"')
                continue
            if expect_variant:
                if not line.startswith("#"):
                    variants.append((line, attrs))
                    expect_variant = False
                continue
        return variants

    @staticmethod
    def _select_hls_variant(variants: List[Tuple[str, Dict[str, str]]]) -> Optional[str]:
        if not variants:
            return None

        def score(item: Tuple[str, Dict[str, str]]) -> Tuple[int, int]:
            uri, attrs = item
            width = height = 0
            resolution = attrs.get("resolution", "")
            match = re.match(r"(\d+)x(\d+)", resolution)
            if match:
                width, height = int(match.group(1)), int(match.group(2))
            bandwidth = int(re.sub(r"\D", "", attrs.get("average-bandwidth") or attrs.get("bandwidth") or "0") or "0")
            return (height, width, bandwidth)

        return max(variants, key=score)[0]


def build_lineup(
    channels: List[M3UChannel],
    base_url: str,
    channel_mapping: Optional[Dict[str, str]] = None,
    tuner_count: int = 2,
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    programs_per_physical: Optional[int] = None,
    tuner_type: str = "atsc",
    dvb_first_channel: int = 21,
    dvb_last_channel: int = 69,
    dvb_bandwidth: int = 8,
    dvb_start_frequency: int = 474000000,
) -> Tuple[List[Dict], Dict[str, M3UChannel]]:
    plan = FrequencyPlan(
        tuner_type=tuner_type,
        dvb_first_channel=dvb_first_channel,
        dvb_last_channel=dvb_last_channel,
        dvb_bandwidth=dvb_bandwidth,
        dvb_start_frequency=dvb_start_frequency,
        atsc_max_physical_channel=max_physical_channel,
    )
    first_physical = plan.first_physical_channel
    last_physical = plan.last_physical_channel
    lineup = []
    ch_map: Dict[str, M3UChannel] = {}
    seen_guide_numbers = set()
    mapping = channel_mapping or {}
    fixed_programs_per_physical = _normalize_programs_per_physical(programs_per_physical)
    physical_count = plan.physical_channel_count()
    if fixed_programs_per_physical and len(channels) > physical_count * fixed_programs_per_physical:
        logger.warning(
            "Preferred fixed virtual RF layout of %s programs/RF only fits %s channels; "
            "spreading %s channels across RF %s-%s instead",
            fixed_programs_per_physical,
            physical_count * fixed_programs_per_physical,
            len(channels),
            first_physical,
            last_physical,
        )
        fixed_programs_per_physical = None
    if fixed_programs_per_physical:
        physical_pool = list(range(first_physical, last_physical + 1))
        physicals_used = _physical_channels_used_for_lineup_size(len(channels), fixed_programs_per_physical)
        max_programs_per_physical = fixed_programs_per_physical
        layout_mode = "fixed"
    else:
        physical_pool = (
            list(range(first_physical, last_physical + 1))
            if plan.is_dvbt
            else _atsc_physical_channel_pool(first_physical, last_physical, len(channels))
        )
        effective_count = len(physical_pool)
        physicals_used = min(len(channels), effective_count) if channels else 0
        max_programs_per_physical = (
            ((len(channels) + effective_count - 1) // effective_count) if channels else 1
        )
        layout_mode = "spread"
    logger.info(
        "Adaptive virtual RF layout (%s, %s): %s parsed channels -> up to %s programs/RF across %s physical channels up to RF %s",
        layout_mode,
        plan.tuner_type,
        len(channels),
        max_programs_per_physical,
        physicals_used,
        last_physical,
    )

    for i, ch in enumerate(channels, start=1):
        if fixed_programs_per_physical:
            physical_channel = _physical_channel_for_index(
                i, fixed_programs_per_physical, last_physical, first_physical
            )
            virtual_minor = _virtual_minor_for_index(i, fixed_programs_per_physical)
            virtual_major = _virtual_major_for_physical_channel(physical_channel, first_physical)
        elif len(physical_pool) > physical_count:
            physical_channel, virtual_minor, pool_offset = _virtual_rf_assignment_from_pool(
                i, len(channels), physical_pool
            )
            virtual_major = VIRTUAL_FIRST_MAJOR_CHANNEL + pool_offset
        else:
            physical_channel, virtual_minor = _virtual_rf_assignment_for_index(
                i, len(channels), last_physical, first_physical
            )
            virtual_major = _virtual_major_for_physical_channel(physical_channel, first_physical)
        program_number = VIRTUAL_FIRST_PROGRAM_NUMBER + virtual_minor - 1
        guide_number = ch.tvg_chno or mapping.get(ch.name, "") or f"{virtual_major}.{virtual_minor}"
        frequency = plan.frequency_for_physical_channel(physical_channel)
        low_freq = plan.low_frequency_for_physical_channel(physical_channel)
        high_freq = plan.high_frequency_for_physical_channel(physical_channel)
        pmt_pid, video_pid, audio_pid = _mpegts_pids_for_program(program_number)
        scanned_call_sign = _atsc_scanned_call_sign(physical_channel, virtual_minor)
        program_pids = f"0,16,17,{pmt_pid},{video_pid},{audio_pid}"
        program_table = (
            f"[{program_number}:{pmt_pid}:{scanned_call_sign}:{program_pids}]"
            f"[tsid=0x{physical_channel:04x}]"
        )
        ch_map[guide_number] = ch
        if guide_number in seen_guide_numbers:
            logger.warning(
                "Duplicate guide number %s (channel %s); keeping the later entry",
                guide_number,
                ch.name,
            )
        else:
            seen_guide_numbers.add(guide_number)
        url = f"{base_url}/stream/{guide_number}"
        lineup.append({
            "GuideNumber": guide_number,
            "GuideName": ch.name,
            "CallSign": ch.name,
            "ScannedCallSign": scanned_call_sign,
            "URL": url,
            "Modulation": plan.modulation,
            "PhysicalChannel": physical_channel,
            "VirtualMajor": virtual_major,
            "VirtualMinor": virtual_minor,
            "Frequency": frequency,
            "LowFreq": low_freq,
            "HighFreq": high_freq,
            "ProgramNumber": program_number,
            "PMTPID": pmt_pid,
            "VideoPID": video_pid,
            "AudioPID": audio_pid,
            "ProgramPIDs": program_pids,
            "ProgramTable": program_table,
            "SignalStrength": 95,
            "SignalQuality": 95,
            "SymbolQuality": 100,
            "NetworkRate": 8000000,
        })

    return lineup, ch_map


def _programs_per_physical_for_lineup_size(
    channel_count: int,
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> int:
    physical_count = _physical_channel_count(max_physical_channel, first_physical_channel)
    if channel_count <= 0:
        return 1
    # Pick from a conservative set of RF packing profiles rather than letting the
    # lineup land on arbitrary densities like 9 or 11 subchannels per RF. WMC scan
    # behavior is more predictable when the virtual RF groups stay in friendlier
    # bucket sizes and spread across the broadcast range as much as possible.
    for programs_per_physical in ADAPTIVE_PROGRAMS_PER_PHYSICAL_OPTIONS:
        needed_physicals = (channel_count + programs_per_physical - 1) // programs_per_physical
        if needed_physicals <= physical_count:
            return programs_per_physical
    return VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL


def _physical_channels_used_for_lineup_size(channel_count: int, programs_per_physical: int) -> int:
    if channel_count <= 0:
        return 1
    return (channel_count + max(1, programs_per_physical) - 1) // max(1, programs_per_physical)


def _normalize_programs_per_physical(value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return None
    if normalized <= 0:
        return None
    return min(normalized, 255 - VIRTUAL_FIRST_PROGRAM_NUMBER)


def _max_programs_per_physical_for_lineup_size(
    channel_count: int,
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> int:
    physical_count = _physical_channel_count(max_physical_channel, first_physical_channel)
    if channel_count <= 0:
        return 1
    return (channel_count + physical_count - 1) // physical_count


def _atsc_physical_channel_pool(
    first_physical_channel: int,
    max_physical_channel: int,
    channel_count: int,
) -> List[int]:
    base = list(range(first_physical_channel, max_physical_channel + 1))
    if channel_count <= len(base) * VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL:
        return base
    # Expand past 736 channels using UHF 60-69 and VHF 2-13 so subchannels per
    # physical RF stay <= 16 during ATSC channel scans.
    pool: List[int] = []
    seen = set()
    for physical in base + list(range(max_physical_channel + 1, 70)) + list(range(2, first_physical_channel)):
        if 2 <= physical <= 69 and physical not in seen:
            seen.add(physical)
            pool.append(physical)
    return pool


def _virtual_rf_assignment_from_pool(
    index: int,
    channel_count: int,
    physical_pool: List[int],
) -> Tuple[int, int, int]:
    physical_count = max(1, len(physical_pool))
    zero_based = max(index, 1) - 1
    if channel_count <= physical_count:
        offset = min(zero_based, physical_count - 1)
        return physical_pool[offset], 1, offset

    base_per_physical = channel_count // physical_count
    extra_physicals = channel_count % physical_count
    larger_group_size = base_per_physical + 1
    larger_group_channels = larger_group_size * extra_physicals

    if zero_based < larger_group_channels:
        physical_offset = zero_based // larger_group_size
        slot = zero_based % larger_group_size
    else:
        tail_zero = zero_based - larger_group_channels
        physical_offset = extra_physicals + (tail_zero // base_per_physical)
        slot = tail_zero % base_per_physical
    return physical_pool[physical_offset], slot + 1, physical_offset


def _virtual_rf_assignment_for_index(
    index: int,
    channel_count: int,
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> Tuple[int, int]:
    physical_count = _physical_channel_count(max_physical_channel, first_physical_channel)
    zero_based = max(index, 1) - 1
    if channel_count <= physical_count:
        return first_physical_channel + zero_based, 1

    base_per_physical = channel_count // physical_count
    extra_physicals = channel_count % physical_count
    larger_group_size = base_per_physical + 1
    larger_group_channels = larger_group_size * extra_physicals

    if zero_based < larger_group_channels:
        physical_offset = zero_based // larger_group_size
        slot = zero_based % larger_group_size
    else:
        tail_zero = zero_based - larger_group_channels
        physical_offset = extra_physicals + (tail_zero // base_per_physical)
        slot = tail_zero % base_per_physical
    return first_physical_channel + physical_offset, slot + 1


def _physical_channel_for_index(
    index: int,
    programs_per_physical: int = VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL,
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> int:
    physical_count = _physical_channel_count(max_physical_channel, first_physical_channel)
    slot = (max(index, 1) - 1) // max(1, programs_per_physical)
    return first_physical_channel + (slot % physical_count)


def _physical_channel_count(
    max_physical_channel: int = US_BCAST_LAST_PHYSICAL_CHANNEL,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> int:
    return max(1, int(max_physical_channel) - int(first_physical_channel) + 1)


def _virtual_major_for_physical_channel(
    physical_channel: int,
    first_physical_channel: int = US_BCAST_FIRST_PHYSICAL_CHANNEL,
) -> int:
    return VIRTUAL_FIRST_MAJOR_CHANNEL + int(physical_channel) - int(first_physical_channel)


def _program_number_for_index(index: int, programs_per_physical: int = VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL) -> int:
    slot = (max(index, 1) - 1) % max(1, programs_per_physical)
    return VIRTUAL_FIRST_PROGRAM_NUMBER + slot


def _virtual_minor_for_index(index: int, programs_per_physical: int = VIRTUAL_PROGRAMS_PER_PHYSICAL_CHANNEL) -> int:
    return ((max(index, 1) - 1) % max(1, programs_per_physical)) + 1


def _us_bcast_frequency_for_physical_channel(physical: int) -> int:
    # US ATSC broadcast center frequencies in Hz for channels commonly scanned by HDHomeRun/WMC.
    if 2 <= physical <= 4:
        return (57 + (physical - 2) * 6) * 1000000
    if physical == 5:
        return 79000000
    if physical == 6:
        return 85000000
    if 7 <= physical <= 13:
        return (177 + (physical - 7) * 6) * 1000000
    if 14 <= physical <= 69:
        return (473 + (physical - 14) * 6) * 1000000
    return 57000000


def _mpegts_pids_for_program(program_number: int) -> Tuple[int, int, int]:
    # PID assignment must stay inside MPEG-TS limits regardless of total lineup size.
    # Reuse the same PMT/video/audio slots for each virtual program position on each RF.
    slot = max(0, int(program_number) - VIRTUAL_FIRST_PROGRAM_NUMBER)
    pid_base = MPEGTS_DYNAMIC_PID_BASE + (slot * 3)
    return pid_base, pid_base + 1, pid_base + 2


def _safe_program_name(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.+-]+", "-", name or "VirtualHD")
    return clean.strip("-")[:32] or "VirtualHD"


def _atsc_scanned_call_sign(physical_channel: int, virtual_minor: int) -> str:
    return "H%02d%02d" % (int(physical_channel), int(virtual_minor))
