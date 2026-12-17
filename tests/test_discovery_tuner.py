import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hdhr_proxy.discovery import DiscoveryServer
from hdhr_proxy.m3u_parser import M3UChannel, build_lineup


class TunerProgramSelectionTests(unittest.TestCase):
    def test_program_zero_starts_current_rf_stream(self):
        channels = []
        for index in range(1, 4):
            channel = M3UChannel()
            channel.name = f"Channel {index}"
            channel.tvg_id = f"ch{index}"
            channel.tvg_chno = str(index)
            channel.url = f"http://127.0.0.1:1/source/{index}.m3u8"
            channels.append(channel)
        lineup, channel_map = build_lineup(channels, base_url="http://127.0.0.1:5004")
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
            lineup=lineup,
            channel_map=channel_map,
            ffmpeg_path="missing-ffmpeg",
        )
        state = server._tuner_state[0]
        state["channel"] = "auto6t:485000000"
        state["program"] = "0"
        rf = server._rf_channels[0]
        state["rf"] = rf
        state["filter"] = "0x0000"

        server._set_tuner_target_locked(0, "rtp://169.254.210.93:58236")

        self.assertEqual(state.get("channel_id"), rf["channel_id"])
        self.assertEqual(state.get("target"), "rtp://169.254.210.93:58236")


class DiscoveryListenerWaitTests(unittest.TestCase):
    def test_wait_requires_udp_and_tcp_listeners(self):
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
        )

        self.assertFalse(server.wait_for_critical_listeners(timeout=0))

        server._udp_discovery_bound.set()
        self.assertFalse(server.wait_for_critical_listeners(timeout=0))

        def set_control():
            server._tcp_control_bound.set()

        threading.Timer(0.01, set_control).start()
        self.assertTrue(server.wait_for_critical_listeners(timeout=0.5))


class FfmpegReconnectCompatibilityTests(unittest.TestCase):
    def test_resolves_bundled_ffmpeg_from_project_root(self):
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
        )

        with tempfile.TemporaryDirectory() as project_root, tempfile.TemporaryDirectory() as cwd:
            ffmpeg_path = os.path.join(project_root, "ffmpeg", "build", "bin", "ffmpeg.exe")
            os.makedirs(os.path.dirname(ffmpeg_path))
            with open(ffmpeg_path, "wb"):
                pass

            previous_cwd = os.getcwd()
            os.chdir(cwd)
            with mock.patch("hdhr_proxy.discovery.__file__", os.path.join(project_root, "hdhr_proxy", "discovery.py")), \
                    mock.patch("hdhr_proxy.discovery.sys.executable", os.path.join(cwd, "python.exe")), \
                    mock.patch("hdhr_proxy.discovery.shutil.which", return_value=None):
                try:
                    self.assertEqual(server._resolve_ffmpeg_path("ffmpeg"), ffmpeg_path)
                finally:
                    os.chdir(previous_cwd)

    def test_legacy_ffmpeg_uses_legacy_reconnect_flags(self):
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
        )

        with mock.patch("hdhr_proxy.discovery.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "FFmpeg version 4.1.0\n-has option reconnect\n"
            mock_run.return_value.stderr = ""
            mock_run.return_value.returncode = 0

            self.assertEqual(
                server._ffmpeg_reconnect_args("ffmpeg"),
                ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"],
            )

    def test_modern_ffmpeg_uses_network_error_reconnect_flags(self):
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
        )

        with mock.patch("hdhr_proxy.discovery.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "FFmpeg version N-1234\n-- reconnect_on_network_error\nreconnect_at_eof\n"
            mock_run.return_value.stderr = ""
            mock_run.return_value.returncode = 0

            self.assertEqual(
                server._ffmpeg_reconnect_args("ffmpeg"),
                [
                    "-reconnect_at_eof", "1",
                    "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "2",
                    "-reconnect_on_network_error", "1",
                ],
            )


class DiscoveryPsipAndTlvTests(unittest.TestCase):
    def test_discover_reply_urls_have_no_null_terminator(self):
        from hdhr_proxy.discovery import (
            HDHR_TAG_BASE_URL,
            HDHR_TAG_DEVICE_AUTH_STR,
            HDHR_TAG_LINEUP_URL,
            HDHR_TYPE_DISCOVER_REQ,
            HDHR_TYPE_DISCOVER_RPY,
            _encode_tlv,
            _encode_u32_tlv,
            _parse_frame,
            _seal_frame,
        )

        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=2,
        )
        req_payload = _encode_u32_tlv(0x01, 0xFFFFFFFF) + _encode_tlv(0x02, b"\xff\xff\xff\xff")
        req_packet = _seal_frame(HDHR_TYPE_DISCOVER_REQ, req_payload)
        fake_sock = mock.Mock()

        server._handle_hdhr_legacy_request(fake_sock, req_packet, ("127.0.0.1", 65001))

        fake_sock.sendto.assert_called_once()
        reply_bytes, _ = fake_sock.sendto.call_args[0]
        frame_type, tags = _parse_frame(reply_bytes)
        self.assertEqual(frame_type, HDHR_TYPE_DISCOVER_RPY)
        self.assertEqual(tags[HDHR_TAG_DEVICE_AUTH_STR][0], b"virtual")
        self.assertEqual(tags[HDHR_TAG_BASE_URL][0], b"http://127.0.0.1:5004")
        self.assertEqual(tags[HDHR_TAG_LINEUP_URL][0], b"http://127.0.0.1:5004/lineup.json")

    def test_make_tvct_sections_fit_single_ts_packet_and_sender_pads_to_1316_bytes(self):
        channels = []
        for idx in range(1, 17):
            ch = M3UChannel()
            ch.name = f"Chan {idx}"
            ch.url = f"http://127.0.0.1:1/{idx}.ts"
            channels.append(ch)
        lineup, channel_map = build_lineup(
            channels, base_url="http://127.0.0.1:5004", programs_per_physical=16
        )
        server = DiscoveryServer(
            device_id="104ABCDE",
            base_url="http://127.0.0.1:5004",
            tuner_count=1,
            lineup=lineup,
            channel_map=channel_map,
            ffmpeg_path="missing-ffmpeg",
        )
        rf_group = server._rf_group_for_physical(server._rf_channels[0])
        self.assertEqual(len(rf_group), 16)
        sections = server._make_tvct_sections(rf_group)
        self.assertGreater(len(sections), 1)
        for sec in sections:
            self.assertLessEqual(len(sec), 183)

        # Confirm _psip_sender pads every trailing datagram to 7 * 188 = 1316 bytes.
        sent_packets = []
        stop_event = threading.Event()

        class RecordingSock:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def sendto(self, data, addr):
                sent_packets.append(data)
                stop_event.set()

        with mock.patch("hdhr_proxy.discovery.socket.socket", return_value=RecordingSock()):
            server._psip_sender("udp://127.0.0.1:50000", server._rf_channels[0], stop_event)

        self.assertGreater(len(sent_packets), 0)
        for pkt in sent_packets:
            self.assertEqual(len(pkt), 1316)


if __name__ == "__main__":
    unittest.main()
