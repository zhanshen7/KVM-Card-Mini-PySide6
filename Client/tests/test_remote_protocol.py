import random
import unittest

from remote_protocol import (
    CAPABILITY_AUDIO_DOWNLINK,
    CAPABILITY_H264,
    CAPABILITY_MICROPHONE_UPLINK,
    CAPABILITY_VIDEO_FEC,
    CAPABILITY_VIDEO_FEEDBACK,
    CAPABILITY_VIDEO_STAGE_TIMING,
    MAGIC,
    MAX_MIC_STATUS_MESSAGE_BYTES,
    MIC_CHANNELS,
    MIC_CODEC_PCM_S16LE,
    MIC_PCM_BYTES,
    MIC_SAMPLE_RATE,
    MIC_SAMPLES_PER_PACKET,
    PacketType,
    ProtocolError,
    VideoReassembler,
    fragment_h264,
    pack_audio_data,
    pack_capabilities,
    pack_hello,
    pack_keyboard,
    pack_mic_data,
    pack_mic_start,
    pack_mic_status,
    pack_mic_stop,
    pack_mouse_abs,
    pack_mouse_rel,
    pack_release_all,
    pack_time_sync,
    pack_time_sync_reply,
    pack_video_feedback,
    packetize_h264_with_fec,
    sequence_is_newer,
    unpack_audio_data,
    unpack_capabilities,
    unpack_h264_fragment,
    unpack_hello,
    unpack_keyboard,
    unpack_mic_data,
    unpack_mic_start,
    unpack_mic_status,
    unpack_mic_stop,
    unpack_mouse_abs,
    unpack_mouse_rel,
    unpack_packet,
    unpack_sequence,
    unpack_time_sync,
    unpack_time_sync_reply,
    unpack_timed_h264_fragment,
    unpack_timed_video_fec,
    unpack_video_fec,
    unpack_video_feedback,
)


class PacketTests(unittest.TestCase):
    def test_hello_round_trip(self):
        packet = unpack_packet(pack_hello("correct horse battery staple", 1234))
        self.assertEqual(packet.kind, PacketType.HELLO)
        self.assertEqual(packet.session, 1234)
        self.assertEqual(unpack_hello(packet.payload), "correct horse battery staple")

    def test_keyboard_round_trip_and_padding(self):
        packet = unpack_packet(pack_keyboard(42, 7, 0b101, [4, 5, 6]))
        self.assertEqual(packet.session, 42)
        self.assertEqual(unpack_keyboard(packet.payload), (7, 0b101, (4, 5, 6)))

    def test_mouse_round_trips(self):
        absolute = unpack_packet(pack_mouse_abs(9, 10, 3, 0, 0x7FFF, -1))
        self.assertEqual(unpack_mouse_abs(absolute.payload), (10, 3, 0, 0x7FFF, -1))
        relative = unpack_packet(pack_mouse_rel(9, 11, 1, -127, 127, 2))
        self.assertEqual(unpack_mouse_rel(relative.payload), (11, 1, -127, 127, 2))

    def test_release_sequence(self):
        packet = unpack_packet(pack_release_all(5, 0xFFFFFFFF))
        self.assertEqual(packet.kind, PacketType.RELEASE_ALL)
        self.assertEqual(unpack_sequence(packet.payload), 0xFFFFFFFF)

    def test_h264_capability_and_time_sync_round_trip(self):
        capabilities = unpack_packet(pack_capabilities(7, CAPABILITY_H264))
        self.assertEqual(capabilities.kind, PacketType.CAPABILITIES)
        self.assertEqual(
            unpack_capabilities(capabilities.payload),
            CAPABILITY_H264,
        )

        request = unpack_packet(pack_time_sync(7, 1_000))
        self.assertEqual(request.kind, PacketType.TIME_SYNC)
        self.assertEqual(unpack_time_sync(request.payload), 1_000)

        reply = unpack_packet(pack_time_sync_reply(7, 1_000, 2_100, 2_125))
        self.assertEqual(reply.kind, PacketType.TIME_SYNC_REPLY)
        self.assertEqual(
            unpack_time_sync_reply(reply.payload),
            (1_000, 2_100, 2_125),
        )

        feedback = unpack_packet(pack_video_feedback(7, 123.4, 456.7, 8.25))
        self.assertEqual(feedback.kind, PacketType.VIDEO_FEEDBACK)
        self.assertEqual(
            unpack_video_feedback(feedback.payload),
            (123.0, 457.0, 8.2),
        )
        unknown = unpack_packet(pack_video_feedback(7, None, None, None))
        self.assertEqual(
            unpack_video_feedback(unknown.payload),
            (None, None, None),
        )

    def test_rejects_bad_magic_version_and_type(self):
        valid = bytearray(pack_hello("token"))
        bad_magic = bytearray(valid)
        bad_magic[:4] = b"NOPE"
        with self.assertRaises(ProtocolError):
            unpack_packet(bytes(bad_magic))

        bad_version = bytearray(valid)
        bad_version[4] = 99
        with self.assertRaises(ProtocolError):
            unpack_packet(bytes(bad_version))

        bad_type = bytearray(valid)
        bad_type[5] = 255
        with self.assertRaises(ProtocolError):
            unpack_packet(bytes(bad_type))

        self.assertEqual(bytes(valid[:4]), MAGIC)

    def test_rejects_invalid_input_ranges(self):
        with self.assertRaises(ValueError):
            pack_keyboard(1, 1, 0, range(7))
        with self.assertRaises(ValueError):
            pack_mouse_abs(1, 1, 0, 0x8000, 0)
        with self.assertRaises(ValueError):
            pack_mouse_rel(1, 1, 0, 128, 0)


class MicrophonePacketTests(unittest.TestCase):
    def test_capability_and_packet_type_values_are_version_one_compatible(self):
        self.assertEqual(CAPABILITY_MICROPHONE_UPLINK, 1 << 1)
        self.assertEqual(CAPABILITY_VIDEO_FEEDBACK, 1 << 2)
        self.assertEqual(CAPABILITY_H264, 1 << 3)
        self.assertEqual(CAPABILITY_AUDIO_DOWNLINK, 1 << 4)
        self.assertEqual(CAPABILITY_VIDEO_FEC, 1 << 5)
        self.assertEqual(CAPABILITY_VIDEO_STAGE_TIMING, 1 << 6)
        self.assertEqual(PacketType.MIC_START, 22)
        self.assertEqual(PacketType.MIC_DATA, 23)
        self.assertEqual(PacketType.MIC_STOP, 24)
        self.assertEqual(PacketType.MIC_STATUS, 25)
        self.assertEqual(PacketType.VIDEO_FEEDBACK, 26)
        self.assertEqual(PacketType.VIDEO_H264, 27)
        self.assertEqual(PacketType.KEYFRAME_REQUEST, 28)
        self.assertEqual(PacketType.AUDIO_DATA, 29)
        self.assertEqual(PacketType.VIDEO_FEC, 32)
        self.assertEqual(PacketType.VIDEO_H264_TIMED, 33)
        self.assertEqual(PacketType.VIDEO_FEC_TIMED, 34)

    def test_audio_downlink_packet_round_trip(self):
        pcm = bytes(index % 251 for index in range(MIC_PCM_BYTES))
        packet = unpack_packet(pack_audio_data(7, 123, 9, 8_765_432_100, pcm))

        self.assertEqual(packet.kind, PacketType.AUDIO_DATA)
        self.assertEqual(
            unpack_audio_data(packet.payload),
            (123, 9, 8_765_432_100, pcm),
        )

    def test_rejects_invalid_video_feedback(self):
        valid = unpack_packet(pack_video_feedback(7, 10, 20, 3)).payload
        with self.assertRaises(ProtocolError):
            unpack_video_feedback(valid[:-1])
        invalid_loss = bytearray(valid)
        invalid_loss[-2:] = (1001).to_bytes(2, "big")
        with self.assertRaises(ProtocolError):
            unpack_video_feedback(bytes(invalid_loss))

    def test_start_data_stop_and_status_round_trip(self):
        started = unpack_packet(pack_mic_start(7, 123))
        self.assertEqual(started.kind, PacketType.MIC_START)
        self.assertEqual(started.session, 7)
        self.assertEqual(
            unpack_mic_start(started.payload),
            (
                123,
                MIC_SAMPLE_RATE,
                MIC_SAMPLES_PER_PACKET,
                MIC_CHANNELS,
                MIC_CODEC_PCM_S16LE,
            ),
        )

        pcm = bytes(range(256)) * (MIC_PCM_BYTES // 256) + bytes(
            range(MIC_PCM_BYTES % 256)
        )
        data_raw = pack_mic_data(7, 123, 99, 8_765_432_100, pcm)
        self.assertLess(len(data_raw), 1200)
        data = unpack_packet(data_raw)
        self.assertEqual(data.kind, PacketType.MIC_DATA)
        self.assertEqual(
            unpack_mic_data(data.payload),
            (123, 99, 8_765_432_100, pcm),
        )

        stopped = unpack_packet(pack_mic_stop(7, 123))
        self.assertEqual(stopped.kind, PacketType.MIC_STOP)
        self.assertEqual(unpack_mic_stop(stopped.payload), 123)

        status = unpack_packet(pack_mic_status(7, 123, True, "麦克风已连接"))
        self.assertEqual(status.kind, PacketType.MIC_STATUS)
        self.assertEqual(
            unpack_mic_status(status.payload),
            (123, 1, "麦克风已连接"),
        )

    def test_rejects_unsupported_start_formats(self):
        wrong_values = (
            {"sample_rate": 44_100},
            {"samples_per_packet": 240},
            {"channels": 2},
            {"codec": 2},
        )
        for values in wrong_values:
            with self.subTest(values=values), self.assertRaises(ValueError):
                pack_mic_start(7, 123, **values)

        valid_payload = unpack_packet(pack_mic_start(7, 123)).payload
        for offset, replacement in ((4, b"\x00\x00\xac\x44"), (10, b"\x02")):
            invalid = bytearray(valid_payload)
            invalid[offset : offset + len(replacement)] = replacement
            with self.subTest(offset=offset), self.assertRaises(ProtocolError):
                unpack_mic_start(bytes(invalid))

        with self.assertRaises(ProtocolError):
            unpack_mic_start(valid_payload[:-1])

    def test_rejects_invalid_data_and_stop_payloads(self):
        pcm = bytes(MIC_PCM_BYTES)
        with self.assertRaises(ValueError):
            pack_mic_data(7, 123, 1, 2, pcm[:-1])
        with self.assertRaises(ValueError):
            pack_mic_data(7, 123, 1, 2, pcm + b"\x00")
        with self.assertRaises(ValueError):
            pack_mic_data(7, 123, -1, 2, pcm)

        payload = unpack_packet(pack_mic_data(7, 123, 1, 2, pcm)).payload
        with self.assertRaises(ProtocolError):
            unpack_mic_data(payload[:-1])
        with self.assertRaises(ProtocolError):
            unpack_mic_data(payload + b"\x00")
        with self.assertRaises(ProtocolError):
            unpack_mic_stop(b"\x00\x00\x00")

    def test_rejects_invalid_status_flags_messages_and_lengths(self):
        with self.assertRaises(ValueError):
            pack_mic_status(7, 123, 2, "no")
        with self.assertRaises(ValueError):
            pack_mic_status(7, 123, 1, "界" * 86)

        valid = unpack_packet(pack_mic_status(7, 123, 1, "ok")).payload
        bad_flag = bytearray(valid)
        bad_flag[4] = 2
        with self.assertRaises(ProtocolError):
            unpack_mic_status(bytes(bad_flag))
        with self.assertRaises(ProtocolError):
            unpack_mic_status(valid[:4])
        with self.assertRaises(ProtocolError):
            unpack_mic_status(valid[:5] + b"\xff")
        with self.assertRaises(ProtocolError):
            unpack_mic_status(b"\x00" * (5 + MAX_MIC_STATUS_MESSAGE_BYTES + 1))

    def test_microphone_sequence_wrap_is_independent_and_ordered(self):
        pcm = bytes(MIC_PCM_BYTES)
        before_wrap = unpack_mic_data(
            unpack_packet(pack_mic_data(7, 123, 0xFFFFFFFF, 1, pcm)).payload
        )[1]
        after_wrap = unpack_mic_data(
            unpack_packet(pack_mic_data(7, 123, 0, 2, pcm)).payload
        )[1]
        self.assertEqual(before_wrap, 0xFFFFFFFF)
        self.assertEqual(after_wrap, 0)
        self.assertTrue(sequence_is_newer(after_wrap, before_wrap))
        self.assertFalse(sequence_is_newer(before_wrap, after_wrap))


class VideoTests(unittest.TestCase):
    def test_timed_h264_fec_carries_encode_timestamp(self):
        capture_ns = 1_000_000
        encoded_ns = 1_012_000
        access_unit = bytes(range(251)) * 30
        packets = packetize_h264_with_fec(
            7,
            20,
            400,
            capture_ns,
            access_unit,
            True,
            datagram_bytes=700,
            fec_group_size=4,
            encoded_timestamp_ns=encoded_ns,
        )

        saw_data = False
        saw_fec = False
        for raw, reserves_packet_id in packets:
            packet = unpack_packet(raw)
            if packet.kind == PacketType.VIDEO_H264_TIMED:
                values = unpack_timed_h264_fragment(packet.payload)
                self.assertEqual(values[4:6], (capture_ns, encoded_ns))
                self.assertTrue(reserves_packet_id)
                saw_data = True
            else:
                self.assertEqual(packet.kind, PacketType.VIDEO_FEC_TIMED)
                values = unpack_timed_video_fec(packet.payload)
                self.assertEqual(values[6:8], (capture_ns, encoded_ns))
                self.assertFalse(reserves_packet_id)
                saw_fec = True
        self.assertTrue(saw_data)
        self.assertTrue(saw_fec)

    def test_h264_fec_recovers_one_missing_packet_per_group(self):
        access_unit = bytes(range(251)) * 30
        packets = packetize_h264_with_fec(
            7,
            21,
            500,
            123_000,
            access_unit,
            False,
            datagram_bytes=700,
            fec_group_size=4,
        )
        self.assertTrue(all(len(raw) <= 700 for raw, _ in packets))
        reassembler = VideoReassembler()
        completed = None
        dropped_groups: set[int] = set()
        for raw, reserves_packet_id in packets:
            packet = unpack_packet(raw)
            if packet.kind == PacketType.VIDEO_H264:
                frame_id, _, index, count, _, _, chunk = unpack_h264_fragment(
                    packet.payload
                )
                group = index // 4
                if group not in dropped_groups:
                    dropped_groups.add(group)
                    continue
                completed = completed or reassembler.add(
                    frame_id,
                    index,
                    count,
                    chunk,
                )
                self.assertTrue(reserves_packet_id)
            else:
                self.assertEqual(packet.kind, PacketType.VIDEO_FEC)
                self.assertFalse(reserves_packet_id)
                (
                    frame_id,
                    _,
                    frame_bytes,
                    group_start,
                    group_count,
                    chunk_size,
                    _,
                    _,
                    parity,
                ) = unpack_video_fec(packet.payload)
                completed = completed or reassembler.add_fec(
                    frame_id,
                    frame_bytes,
                    group_start,
                    group_count,
                    chunk_size,
                    parity,
                )
        self.assertEqual(completed, access_unit)

    def test_h264_fec_does_not_hide_two_losses_in_one_group(self):
        access_unit = b"z" * 4000
        packets = packetize_h264_with_fec(
            7,
            22,
            900,
            456_000,
            access_unit,
            True,
            datagram_bytes=700,
            fec_group_size=4,
        )
        reassembler = VideoReassembler()
        completed = None
        for raw, _ in packets:
            packet = unpack_packet(raw)
            if packet.kind == PacketType.VIDEO_H264:
                frame_id, _, index, count, _, _, chunk = unpack_h264_fragment(
                    packet.payload
                )
                if index in (0, 1):
                    continue
                completed = completed or reassembler.add(
                    frame_id,
                    index,
                    count,
                    chunk,
                )
            else:
                values = unpack_video_fec(packet.payload)
                completed = completed or reassembler.add_fec(
                    values[0],
                    values[2],
                    values[3],
                    values[4],
                    values[5],
                    values[8],
                )
        self.assertIsNone(completed)

    def test_h264_fragment_metadata_and_reassembly(self):
        access_unit = b"\x00\x00\x00\x01\x65" + bytes(range(251)) * 20
        capture_timestamp_ns = 8_765_432_100
        packets = list(
            fragment_h264(
                123,
                456,
                900,
                capture_timestamp_ns,
                access_unit,
                True,
                datagram_bytes=700,
            )
        )
        random.Random(11).shuffle(packets)
        reassembler = VideoReassembler()
        completed = None
        packet_ids = set()
        for raw in packets:
            packet = unpack_packet(raw)
            self.assertEqual(packet.kind, PacketType.VIDEO_H264)
            frame_id, packet_id, index, count, timestamp_ns, keyframe, chunk = (
                unpack_h264_fragment(packet.payload)
            )
            self.assertEqual(frame_id, 456)
            self.assertEqual(timestamp_ns, capture_timestamp_ns)
            self.assertTrue(keyframe)
            packet_ids.add(packet_id)
            completed = completed or reassembler.add(frame_id, index, count, chunk)
        self.assertEqual(packet_ids, set(range(900, 900 + len(packets))))
        self.assertEqual(completed, access_unit)

    def test_new_frame_discards_incomplete_old_frame(self):
        old_packets = list(
            fragment_h264(1, 10, 100, 1_000, b"a" * 3000, False, 700)
        )
        new_packets = list(
            fragment_h264(
                1,
                11,
                100 + len(old_packets),
                2_000,
                b"b" * 3000,
                False,
                700,
            )
        )
        reassembler = VideoReassembler()
        old = unpack_packet(old_packets[0])
        old_data = unpack_h264_fragment(old.payload)
        self.assertIsNone(reassembler.add(old_data[0], old_data[2], old_data[3], old_data[6]))
        completed = None
        for raw in new_packets:
            packet = unpack_packet(raw)
            frame_id, _, index, count, _, _, chunk = unpack_h264_fragment(
                packet.payload
            )
            completed = completed or reassembler.add(
                frame_id,
                index,
                count,
                chunk,
            )
        self.assertEqual(completed, b"b" * 3000)

    def test_sequence_wrap(self):
        self.assertTrue(sequence_is_newer(0, 0xFFFFFFFF))
        self.assertFalse(sequence_is_newer(0xFFFFFFFF, 0))
        self.assertFalse(sequence_is_newer(10, 10))


if __name__ == "__main__":
    unittest.main()
