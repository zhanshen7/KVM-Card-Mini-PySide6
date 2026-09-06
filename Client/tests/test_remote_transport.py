import time
import unittest
from typing import cast
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QCoreApplication
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat
from remote_protocol import (
    CAPABILITY_AUDIO_DOWNLINK,
    CAPABILITY_H264,
    CAPABILITY_MICROPHONE_UPLINK,
    CAPABILITY_VIDEO_FEC,
    CAPABILITY_VIDEO_FEEDBACK,
    CAPABILITY_VIDEO_STAGE_TIMING,
    MIC_PCM_BYTES,
    fragment_h264,
    pack_time_sync_reply,
    pack_video_feedback,
    unpack_packet,
)
from remote_transport import (
    CONNECTION_TIMEOUT_SECONDS,
    MAX_PENDING_H264_FRAMES,
    MAX_PENDING_H264_SEND_FRAMES,
    AdaptiveVideoBitrate,
    LatestH264Decoder,
    LatestH264Encoder,
    Nv12FrameData,
    QueuedVideoDatagram,
    RemoteClient,
    RemoteHost,
    VideoPacketLossTracker,
    nv12_data_from_video_frame,
)


class TransportLoopbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def wait_for(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        self.app.processEvents()
        return bool(predicate())

    def host_port(self, host: RemoteHost) -> int:
        socket = host.socket
        if socket is None:
            self.fail("Remote Host socket was not created")
        return socket.localPort()

    def test_video_input_and_same_endpoint_reconnect(self):
        token = "loopback-test-token"
        host = RemoteHost("127.0.0.1", 0, token)
        client = RemoteClient()
        reports = []
        h264_frames = []
        audio_packets = []
        rtt_samples = []
        loss_samples = []
        host.reportReady.connect(reports.append)
        client.h264FrameReady.connect(
            lambda access_unit, timestamp_ns, _encoded_ns, _received_ns, keyframe: (
                h264_frames.append((access_unit, timestamp_ns, keyframe))
            )
        )
        client.audioPcmReady.connect(
            lambda stream_id, sequence, pcm: audio_packets.append(
                (stream_id, sequence, pcm)
            )
        )
        client.rttChanged.connect(rtt_samples.append)
        client.packetLossChanged.connect(loss_samples.append)

        self.assertTrue(host.start())
        client.connect_to_host("127.0.0.1", self.host_port(host), token)
        self.assertTrue(self.wait_for(lambda: client.is_connected))
        self.assertTrue(
            self.wait_for(
                lambda: bool(host.peer_capabilities & CAPABILITY_H264)
            )
        )
        self.assertTrue(self.wait_for(lambda: rtt_samples))
        self.assertGreater(client.received_bytes, 0)
        self.assertTrue(host.peer_capabilities & CAPABILITY_VIDEO_FEEDBACK)
        self.assertTrue(host.supported_capabilities & CAPABILITY_VIDEO_FEEDBACK)
        self.assertTrue(host.peer_capabilities & CAPABILITY_H264)
        self.assertTrue(host.supported_capabilities & CAPABILITY_H264)
        self.assertTrue(host.peer_capabilities & CAPABILITY_VIDEO_FEC)
        self.assertTrue(host.supported_capabilities & CAPABILITY_VIDEO_FEC)
        self.assertTrue(host.peer_capabilities & CAPABILITY_VIDEO_STAGE_TIMING)
        self.assertTrue(host.supported_capabilities & CAPABILITY_VIDEO_STAGE_TIMING)
        self.assertTrue(host.peer_capabilities & CAPABILITY_AUDIO_DOWNLINK)
        self.assertTrue(host.supported_capabilities & CAPABILITY_AUDIO_DOWNLINK)
        self.assertTrue(client.audio_supported)
        self.assertIsNotNone(client._host_minus_client_ns)
        original_bitrate = host.video_rate.target_bps
        client._send(pack_video_feedback(client.session, 500, 600, 20))
        self.assertTrue(
            self.wait_for(
                lambda: host.video_rate.target_bps < original_bitrate
            )
        )
        first_session = client.session

        access_unit = b"\x00\x00\x00\x01\x65" + b"h264" * 1000
        h264_timestamp_ns = time.monotonic_ns()
        host.send_h264(access_unit, 640, 360, h264_timestamp_ns, True)
        self.assertTrue(self.wait_for(lambda: h264_frames))
        self.assertEqual(
            h264_frames[-1],
            (access_unit, h264_timestamp_ns, True),
        )
        self.assertIsNotNone(client.frame_delay_ms(h264_timestamp_ns))
        client._send_heartbeat()
        self.assertTrue(self.wait_for(lambda: loss_samples and loss_samples[-1] >= 0))
        self.assertEqual(loss_samples[-1], 0.0)

        pcm = bytes(index % 251 for index in range(MIC_PCM_BYTES))
        host.send_audio_pcm(pcm)
        self.assertTrue(self.wait_for(lambda: audio_packets))
        self.assertEqual(audio_packets[-1][1:], (1, pcm))

        reports.clear()
        client.send_keyboard(0b10, [4, 5])
        self.assertTrue(self.wait_for(lambda: reports))
        self.assertEqual(reports[-1], [1, 0, 0b10, 0, 4, 5, 0, 0, 0, 0, 0])

        # Simulate a downstream-only outage. The client keeps its UDP source
        # endpoint but uses a fresh connection ID and sequence space.
        client.last_seen = time.monotonic() - CONNECTION_TIMEOUT_SECONDS - 1.0
        client._check_watchdog()
        self.assertTrue(
            self.wait_for(
                lambda: client.is_connected and client.session != first_session
            )
        )
        reports.clear()
        client.send_keyboard(0, [6])
        self.assertTrue(self.wait_for(lambda: reports))
        self.assertEqual(reports[-1], [1, 0, 0, 0, 6, 0, 0, 0, 0, 0, 0])

        client.close()
        host.stop()
        self.app.processEvents()

    def test_time_sync_offset_and_frame_delay(self):
        client = RemoteClient()
        reply = unpack_packet(
            pack_time_sync_reply(
                1,
                1_000_000_000,
                1_015_000_000,
                1_016_000_000,
            )
        )
        with patch("remote_transport.time.monotonic_ns", return_value=1_021_000_000):
            client._record_time_sync(reply.payload)
        self.assertEqual(client._host_minus_client_ns, 5_000_000)
        self.assertEqual(
            client.frame_delay_ms(1_105_000_000, 1_140_000_000),
            40.0,
        )
        self.assertEqual(
            client.video_stage_delays_ms(
                1_105_000_000,
                1_115_000_000,
                1_120_000_000,
                1_125_000_000,
                1_127_000_000,
            ),
            (10.0, 10.0, 5.0, 2.0),
        )

    def test_temporary_udp_send_failure_keeps_video_datagram_queued(self):
        host = RemoteHost("127.0.0.1", 0, "retry-send")
        host.session = 1
        host.peer_address = MagicMock()
        host.peer_address.isLoopback.return_value = False
        host.peer_port = 48220
        host.socket = MagicMock()
        host.socket.writeDatagram.return_value = -1
        host.socket.errorString.return_value = "send buffer full"
        host._video_tokens = 10_000
        host._video_token_updated = time.monotonic()
        packet = QueuedVideoDatagram(b"retry-me", True)
        host._video_packets.append(packet)

        host._drain_video_packets()

        self.assertEqual(list(host._video_packets), [packet])

    def test_watchdogs_defer_timeout_while_datagrams_are_waiting(self):
        stale = time.monotonic() - CONNECTION_TIMEOUT_SECONDS - 1.0

        client = RemoteClient()
        client.session = 1
        client.last_seen = stale
        client.socket = MagicMock()
        client.socket.hasPendingDatagrams.return_value = True
        with patch.object(client, "_schedule_datagram_read") as client_schedule:
            client._check_watchdog()
        self.assertEqual(client.session, 1)
        client_schedule.assert_called_once_with()

        host = RemoteHost("127.0.0.1", 0, "pending-data")
        host.session = 1
        host.peer_address = MagicMock()
        host.last_seen = stale
        host.socket = MagicMock()
        host.socket.hasPendingDatagrams.return_value = True
        with patch.object(host, "_schedule_datagram_read") as host_schedule:
            host._check_watchdog()
        self.assertTrue(host.has_client)
        host_schedule.assert_called_once_with()

    def test_microphone_negotiation_pcm_and_hid_sequence_are_independent(self):
        host = RemoteHost("127.0.0.1", 0, "microphone-loopback")
        client = RemoteClient()
        statuses = []
        microphone_packets = []
        reports = []
        stopped = []
        host.microphoneStartRequested.connect(
            lambda stream_id: host.set_microphone_status(
                stream_id,
                True,
                "麦克风输出已就绪",
            )
        )
        host.microphonePcmReady.connect(
            lambda stream_id, sequence, pcm: microphone_packets.append(
                (stream_id, sequence, pcm)
            )
        )
        host.microphoneStopped.connect(lambda: stopped.append(True))
        host.reportReady.connect(reports.append)
        client.microphoneStatusChanged.connect(
            lambda active, message: statuses.append((active, message))
        )

        try:
            self.assertTrue(host.start())
            self.assertTrue(
                client.connect_to_host(
                    "127.0.0.1",
                    self.host_port(host),
                    "microphone-loopback",
                )
            )
            self.assertTrue(
                self.wait_for(
                    lambda: client.is_connected and client.microphone_supported
                )
            )
            self.assertTrue(
                host.supported_capabilities & CAPABILITY_MICROPHONE_UPLINK
            )

            self.assertTrue(client.request_microphone_start())
            self.assertTrue(self.wait_for(lambda: client.microphone_active))
            self.assertTrue(statuses[-1][0])

            pcm = bytes(index % 251 for index in range(MIC_PCM_BYTES))
            client.send_microphone_pcm(pcm)
            self.assertTrue(self.wait_for(lambda: microphone_packets))
            stream_id, microphone_sequence, received_pcm = microphone_packets[-1]
            self.assertEqual(stream_id, client.microphone_stream_id)
            self.assertEqual(microphone_sequence, 1)
            self.assertEqual(received_pcm, pcm)

            client.send_keyboard(0, [4])
            self.assertTrue(self.wait_for(lambda: reports))
            self.assertEqual(reports[-1], [1, 0, 0, 0, 4, 0, 0, 0, 0, 0, 0])

            client.stop_microphone()
            self.assertTrue(self.wait_for(lambda: stopped))
            self.assertIsNone(host.microphone_stream_id)
            self.assertFalse(client.microphone_active)
        finally:
            client.close()
            host.stop()
            self.app.processEvents()

    def test_host_can_disable_microphone_capability(self):
        host = RemoteHost(
            "127.0.0.1",
            0,
            "microphone-disabled",
            microphone_allowed=False,
        )
        client = RemoteClient()
        try:
            self.assertTrue(host.start())
            self.assertTrue(
                client.connect_to_host(
                    "127.0.0.1",
                    self.host_port(host),
                    "microphone-disabled",
                )
            )
            self.assertTrue(self.wait_for(lambda: client.is_connected))
            self.assertTrue(
                self.wait_for(
                    lambda: bool(
                        host.peer_capabilities & CAPABILITY_MICROPHONE_UPLINK
                    )
                )
            )
            self.assertFalse(client.microphone_supported)
            self.assertFalse(client.request_microphone_start())
        finally:
            client.close()
            host.stop()
            self.app.processEvents()

    def test_host_can_disable_audio_downlink_capability(self):
        host = RemoteHost(
            "127.0.0.1",
            0,
            "audio-disabled",
            audio_allowed=False,
        )
        client = RemoteClient()
        audio_packets = []
        client.audioPcmReady.connect(lambda *packet: audio_packets.append(packet))
        try:
            self.assertTrue(host.start())
            self.assertTrue(
                client.connect_to_host(
                    "127.0.0.1",
                    self.host_port(host),
                    "audio-disabled",
                )
            )
            self.assertTrue(self.wait_for(lambda: client.is_connected))
            self.assertFalse(client.audio_supported)
            host.send_audio_pcm(bytes(MIC_PCM_BYTES))
            self.app.processEvents()
            self.assertEqual(audio_packets, [])
        finally:
            client.close()
            host.stop()
            self.app.processEvents()

    def test_h264_amf_encode_and_decode_nv12(self):
        encoder = LatestH264Encoder(fps=30, bitrate_mbps=4)
        decoder = LatestH264Decoder()
        encoded = []
        decoded = []
        errors = []

        def receive_encoded(
            data,
            width,
            height,
            timestamp_ns,
            keyframe,
            _encoded_timestamp_ns,
        ):
            encoded.append((data, width, height, timestamp_ns, keyframe))
            decoder.submit(data, 7, timestamp_ns, keyframe)

        encoder.encoded.connect(receive_encoded)
        encoder.encodingError.connect(errors.append)
        decoder.frameAvailable.connect(
            lambda: decoded.append(decoder.take_latest_frame())
        )
        decoder.decodingError.connect(errors.append)
        encoder.start()
        decoder.start()
        try:
            width = 640
            height = 360
            frame = Nv12FrameData(
                width,
                height,
                bytes([80]) * (width * height),
                width,
                bytes([90, 240]) * (width * height // 4),
                width,
            )
            first_timestamp = 123_456_789
            encoder.submit(frame, first_timestamp)
            time.sleep(0.05)
            encoder.force_keyframe()
            encoder.submit(frame, first_timestamp + 1)
            self.assertTrue(
                self.wait_for(lambda: decoded or errors, timeout=5),
                "AMD AMF did not produce a decodable frame",
            )
            self.assertFalse(errors, errors)
            self.assertTrue(encoded)
            self.assertTrue(encoded[0][4])
            self.assertTrue(
                self.wait_for(lambda: len(encoded) >= 2, timeout=2),
                "AMF did not produce the forced IDR frame",
            )
            self.assertTrue(encoded[1][4])
            latest = decoded[0]
            self.assertIsNotNone(latest)
            if latest is None:
                self.fail("decoder did not publish its latest frame")
            image, generation, timestamp_ns, _, width, height, *_ = latest
            self.assertIsNotNone(image)
            if image is None:
                self.fail("test decoder unexpectedly used texture presentation")
            self.assertEqual(image.size().width(), width)
            self.assertEqual(image.size().height(), height)
            self.assertEqual(generation, 7)
            self.assertIn(timestamp_ns, (first_timestamp, first_timestamp + 1))
        finally:
            encoder.stop()
            decoder.stop()

    def test_h264_decoder_requests_keyframe_when_stream_starts_on_p_frame(self):
        decoder = LatestH264Decoder()
        requests = []
        decoder.keyframeRequired.connect(lambda: requests.append(True))

        decoder.submit(b"\x00\x00\x00\x01\x41p-frame", 1, 123, False)

        self.assertEqual(requests, [True])

    def test_decoder_frame_mailbox_only_delivers_the_latest_frame(self):
        decoder = LatestH264Decoder()
        notifications = []
        decoder.frameAvailable.connect(lambda: notifications.append(True))

        decoder._publish_latest(None, 1, 100, 640, 360, "d3d11")
        decoder._publish_latest(None, 1, 200, 1280, 720, "d3d11")

        self.assertEqual(notifications, [True])
        latest = decoder.take_latest_frame()
        self.assertIsNotNone(latest)
        if latest is None:
            self.fail("latest-frame mailbox was unexpectedly empty")
        self.assertEqual(latest[2], 200)
        self.assertEqual(latest[4:6], (1280, 720))

        decoder._publish_latest(None, 1, 300, 1920, 1080, "d3d11")
        self.assertEqual(notifications, [True, True])

    def test_h264_decoder_resets_instead_of_building_latency(self):
        decoder = LatestH264Decoder()
        requests = []
        decoder.keyframeRequired.connect(lambda: requests.append(True))

        decoder.submit(b"key", 1, 1, True)
        for index in range(MAX_PENDING_H264_FRAMES):
            decoder.submit(b"p", 1, index + 2, False)

        self.assertEqual(len(decoder._pending), 0)
        self.assertTrue(decoder._waiting_for_keyframe)
        self.assertEqual(requests, [True])

    def test_h264_sender_resets_instead_of_building_latency(self):
        host = RemoteHost("127.0.0.1", 0, "bounded-h264")
        host.session = 1
        host.peer_address = MagicMock()
        host.peer_capabilities = CAPABILITY_H264
        host.socket = MagicMock()
        host._video_packets.append(QueuedVideoDatagram(b"active", True))
        requests = []
        host.keyframeRequested.connect(lambda: requests.append(True))
        original_bitrate = host.video_rate.target_bps

        for index in range(MAX_PENDING_H264_SEND_FRAMES + 1):
            host.send_h264(b"p", 640, 360, index + 1, False)

        self.assertEqual(len(host._video_packets), 0)
        self.assertEqual(len(host._pending_h264_frames), 0)
        self.assertTrue(host._h264_recovery_pending)
        self.assertEqual(requests, [True])
        self.assertLess(host.video_rate.target_bps, original_bitrate)

        host.send_h264(b"stale-p", 640, 360, 10, False)
        self.assertEqual(len(host._video_packets), 0)

    def test_h264_sender_restarts_a_stale_active_frame(self):
        host = RemoteHost("127.0.0.1", 0, "stale-active-h264", max_fps=30)
        host.session = 1
        host.peer_address = MagicMock()
        host.peer_capabilities = CAPABILITY_H264
        host.socket = MagicMock()
        host._video_packets.append(QueuedVideoDatagram(b"active", True))
        host._active_video_started = time.monotonic() - 0.1
        requests = []
        host.keyframeRequested.connect(lambda: requests.append(True))

        host.send_h264(b"next-p", 640, 360, 2, False)

        self.assertEqual(len(host._video_packets), 0)
        self.assertEqual(len(host._pending_h264_frames), 0)
        self.assertTrue(host._h264_recovery_pending)
        self.assertEqual(requests, [True])

    def test_sender_queue_trim_does_not_report_unsent_packets_as_network_loss(self):
        host = RemoteHost("127.0.0.1", 0, "packet-accounting")
        host.video_packet_id = 105
        host._video_packets.extend(
            QueuedVideoDatagram(b"unsent", True) for _ in range(5)
        )

        host._clear_video_queue()

        self.assertEqual(host.video_packet_id, 100)

    def test_h264_loss_freezes_p_frames_until_next_keyframe(self):
        client = RemoteClient()
        client.session = 7
        client.host_capabilities = CAPABILITY_H264
        interrupted = []
        frames = []
        client.h264StreamInterrupted.connect(lambda: interrupted.append(True))
        client.h264FrameReady.connect(
            lambda data, timestamp_ns, _encoded_ns, _received_ns, keyframe: frames.append(
                (data, timestamp_ns, keyframe)
            )
        )

        incomplete = list(
            fragment_h264(7, 10, 100, 1_000, b"a" * 3000, False, 700)
        )
        following = list(
            fragment_h264(
                7,
                11,
                100 + len(incomplete),
                2_000,
                b"b" * 3000,
                False,
                700,
            )
        )
        recovery = list(
            fragment_h264(
                7,
                12,
                100 + len(incomplete) + len(following),
                3_000,
                b"c" * 3000,
                True,
                700,
            )
        )

        client._handle_packet(unpack_packet(incomplete[0]))
        for raw in following:
            client._handle_packet(unpack_packet(raw))

        self.assertEqual(interrupted, [True])
        self.assertTrue(client._awaiting_h264_keyframe)
        self.assertEqual(frames, [])

        for raw in recovery:
            client._handle_packet(unpack_packet(raw))

        self.assertFalse(client._awaiting_h264_keyframe)
        self.assertEqual(frames, [(b"c" * 3000, 3_000, True)])

    def test_video_packet_loss_tracker_reordering_and_wrap(self):
        tracker = VideoPacketLossTracker(window_seconds=5)
        tracker.add(10, now=1.0)
        tracker.add(12, now=1.1)
        loss_percent = tracker.percentage(now=1.2)
        if loss_percent is None:
            self.fail("Packet loss should be available after receiving packets")
        self.assertAlmostEqual(loss_percent, 100 / 3)
        tracker.add(11, now=1.3)
        tracker.add(11, now=1.4)
        self.assertEqual(tracker.percentage(now=1.5), 0.0)

        tracker.clear()
        tracker.add(0xFFFFFFFE, now=2.0)
        tracker.add(0xFFFFFFFF, now=2.1)
        tracker.add(1, now=2.2)
        self.assertEqual(tracker.percentage(now=2.3), 25.0)
        tracker.add(0, now=2.4)
        self.assertEqual(tracker.percentage(now=2.5), 0.0)
        self.assertIsNone(tracker.percentage(now=8.0))

    def test_nv12_camera_planes_are_copied_for_hardware_encoder(self):
        width = 4
        height = 4
        y_plane = bytes(range(16))
        uv_plane = bytes(range(8))
        frame = MagicMock()
        frame.isValid.return_value = True
        frame.pixelFormat.return_value = QVideoFrameFormat.PixelFormat.Format_NV12
        frame.width.return_value = width
        frame.height.return_value = height
        frame.isReadable.return_value = False
        frame.map.return_value = True
        frame.planeCount.return_value = 2
        frame.bytesPerLine.side_effect = [width, width]
        frame.mappedBytes.side_effect = [len(y_plane), len(uv_plane)]
        frame.bits.side_effect = [memoryview(y_plane), memoryview(uv_plane)]

        copied = nv12_data_from_video_frame(cast(QVideoFrame, frame))

        self.assertIsNotNone(copied)
        if copied is None:
            self.fail("NV12 data should have been copied")
        self.assertEqual(copied.y_plane, y_plane)
        self.assertEqual(copied.uv_plane, uv_plane)
        frame.unmap.assert_called_once()

    def test_adaptive_video_bitrate_backs_off_and_recovers_slowly(self):
        controller = AdaptiveVideoBitrate(12, enabled=True)

        self.assertEqual(controller.update(250, 1000, 0), 12_000_000)
        reduced = controller.update(700, 700, 5)
        self.assertEqual(reduced, 7_800_000)
        recovered = reduced
        for _ in range(4):
            recovered = controller.update(250, 250, 0)
        self.assertGreater(recovered, reduced)
        self.assertLessEqual(recovered, controller.maximum_bps)

        disabled = AdaptiveVideoBitrate(12, enabled=False)
        self.assertEqual(disabled.update(1000, 2000, 50), 12_000_000)

    def test_fec_strength_tracks_smoothed_packet_loss(self):
        controller = AdaptiveVideoBitrate(12, enabled=True)
        self.assertEqual(controller.fec_group_size(), 12)
        for _ in range(3):
            controller.update(100, 100, 8)
        self.assertLessEqual(controller.fec_group_size(), 8)


if __name__ == "__main__":
    unittest.main()
