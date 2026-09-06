import struct
import unittest
from typing import cast

from PySide6.QtCore import QIODevice
from PySide6.QtMultimedia import QAudioSink
from remote_audio import (
    MicrophoneJitterBuffer,
    MicrophonePacketizer,
    RemoteMicrophonePlayer,
)
from remote_protocol import MIC_PCM_BYTES, MIC_SAMPLES_PER_PACKET


def pcm_packet(marker: int) -> bytes:
    return bytes([marker & 0xFF]) * MIC_PCM_BYTES


class MicrophonePacketizerTests(unittest.TestCase):
    def test_mono_arbitrary_chunks_emit_exact_packets(self):
        packetizer = MicrophonePacketizer(1)
        source = pcm_packet(1) + pcm_packet(2) + b"tail"
        packets = []
        chunk_sizes = (1, 17, 959, 31, 700, len(source))
        start = 0
        for size in chunk_sizes:
            end = min(len(source), start + size)
            packets.extend(packetizer.feed(source[start:end]))
            start = end

        self.assertEqual(packets, [pcm_packet(1), pcm_packet(2)])
        self.assertEqual(packetizer.pending_bytes, 4)
        packetizer.reset()
        self.assertEqual(packetizer.pending_bytes, 0)

    def test_stereo_is_averaged_and_partial_frames_are_retained(self):
        stereo_frames = [
            (-32768, 32767),
            (1000, -500),
            (-1001, 0),
        ]
        stereo_frames.extend([(2000, 1000)] * (MIC_SAMPLES_PER_PACKET - 3))
        interleaved = b"".join(
            struct.pack("<hh", left, right) for left, right in stereo_frames
        )
        packetizer = MicrophonePacketizer(2)

        self.assertEqual(packetizer.feed(interleaved[:3]), [])
        packets = packetizer.feed(interleaved[3:])

        self.assertEqual(len(packets), 1)
        samples = struct.unpack("<480h", packets[0])
        self.assertEqual(samples[:4], (0, 250, -500, 1500))
        self.assertEqual(packetizer.pending_bytes, 0)

    def test_invalid_channel_count_is_rejected(self):
        with self.assertRaises(ValueError):
            MicrophonePacketizer(0)


class MicrophoneJitterBufferTests(unittest.TestCase):
    def test_reorders_packets_and_rejects_duplicates(self):
        jitter = MicrophoneJitterBuffer(target_packets=3, max_packets=6)
        first = pcm_packet(10)
        second = pcm_packet(11)
        third = pcm_packet(12)

        self.assertTrue(jitter.push(7, 11, second))
        self.assertTrue(jitter.push(7, 10, first))
        self.assertFalse(jitter.push(7, 11, second))
        self.assertIsNone(jitter.pop())
        self.assertTrue(jitter.push(7, 12, third))
        self.assertEqual(jitter.pop(), first)
        self.assertEqual(jitter.pop(), second)
        self.assertEqual(jitter.pop(), third)

    def test_missing_packet_becomes_silence(self):
        jitter = MicrophoneJitterBuffer(target_packets=2, max_packets=5)
        first = pcm_packet(1)
        third = pcm_packet(3)
        jitter.push(1, 20, first)
        jitter.push(1, 22, third)

        self.assertEqual(jitter.pop(), first)
        self.assertEqual(jitter.pop(), bytes(MIC_PCM_BYTES))
        self.assertEqual(jitter.pop(), third)

    def test_uint32_wrap_and_late_packet_rejection(self):
        jitter = MicrophoneJitterBuffer(target_packets=3, max_packets=6)
        before_wrap = pcm_packet(1)
        at_wrap = pcm_packet(2)
        after_wrap = pcm_packet(3)
        jitter.push(9, 0xFFFFFFFF, at_wrap)
        jitter.push(9, 0xFFFFFFFE, before_wrap)
        jitter.push(9, 0, after_wrap)

        self.assertEqual(jitter.pop(), before_wrap)
        self.assertEqual(jitter.pop(), at_wrap)
        self.assertEqual(jitter.pop(), after_wrap)
        self.assertFalse(jitter.push(9, 0xFFFFFFFF, at_wrap))

    def test_switching_stream_clears_old_audio_and_rebuffers(self):
        jitter = MicrophoneJitterBuffer(target_packets=2, max_packets=5)
        jitter.push(1, 1, pcm_packet(1))
        jitter.push(1, 2, pcm_packet(2))
        self.assertEqual(jitter.buffered_packets, 2)

        new_first = pcm_packet(3)
        new_second = pcm_packet(4)
        jitter.push(2, 100, new_first)
        self.assertEqual(jitter.stream_id, 2)
        self.assertEqual(jitter.buffered_packets, 1)
        self.assertIsNone(jitter.pop())
        jitter.push(2, 101, new_second)
        self.assertEqual(jitter.pop(), new_first)
        self.assertEqual(jitter.pop(), new_second)

    def test_buffer_is_bounded_and_keeps_recent_audio(self):
        jitter = MicrophoneJitterBuffer(target_packets=2, max_packets=4)
        for sequence in range(10):
            jitter.push(4, sequence, pcm_packet(sequence))
            self.assertLessEqual(jitter.buffered_packets, 4)

        self.assertEqual(jitter.pop(), pcm_packet(6))
        self.assertEqual(jitter.pop(), pcm_packet(7))
        self.assertEqual(jitter.pop(), pcm_packet(8))
        self.assertEqual(jitter.pop(), pcm_packet(9))

        jitter.clear()
        for sequence in (100, 101, 102, 103, 99):
            jitter.push(4, sequence, pcm_packet(sequence))
            self.assertLessEqual(jitter.buffered_packets, 4)
        self.assertEqual(jitter.pop(), pcm_packet(99))
        self.assertEqual(jitter.pop(), pcm_packet(100))

    def test_rebuffer_discards_audio_and_waits_for_target(self):
        jitter = MicrophoneJitterBuffer(target_packets=2, max_packets=5)
        jitter.push(3, 1, pcm_packet(1))
        jitter.push(3, 2, pcm_packet(2))
        self.assertEqual(jitter.pop(), pcm_packet(1))

        jitter.rebuffer()
        self.assertEqual(jitter.stream_id, 3)
        self.assertEqual(jitter.buffered_packets, 0)
        self.assertIsNone(jitter.pop())
        jitter.push(3, 20, pcm_packet(20))
        self.assertIsNone(jitter.pop())
        jitter.push(3, 21, pcm_packet(21))
        self.assertEqual(jitter.pop(), pcm_packet(20))

    def test_invalid_parameters_and_pcm_are_rejected(self):
        with self.assertRaises(ValueError):
            MicrophoneJitterBuffer(0, 1)
        with self.assertRaises(ValueError):
            MicrophoneJitterBuffer(3, 2)
        jitter = MicrophoneJitterBuffer()
        with self.assertRaises(ValueError):
            jitter.push(1, 1, b"short")


class RemoteMicrophonePlayerLogicTests(unittest.TestCase):
    def test_pump_honors_bytes_free_partial_writes_and_upmixes(self):
        class Sink:
            calls = 0

            def bytesFree(self):
                self.calls += 1
                return MIC_PCM_BYTES * 2

        class Output:
            def __init__(self):
                self.data = bytearray()
                self.calls = 0

            def write(self, data):
                self.calls += 1
                written = min(700, len(data))
                self.data.extend(data[:written])
                return written

        player = RemoteMicrophonePlayer()
        sink = Sink()
        output = Output()
        player._sink = cast(QAudioSink, sink)
        player._io_device = cast(QIODevice, output)
        player._output_channels = 2
        player._max_pending_bytes = MIC_PCM_BYTES * 8
        player._jitter = MicrophoneJitterBuffer(1, 4)
        mono = struct.pack("<480h", *range(MIC_SAMPLES_PER_PACKET))

        self.assertTrue(player.push_packet(1, 0, mono))
        player._pump()

        expected = b"".join(
            struct.pack("<hh", sample, sample)
            for sample in range(MIC_SAMPLES_PER_PACKET)
        )
        self.assertEqual(bytes(output.data), expected)
        self.assertEqual(output.calls, 3)
        self.assertEqual(sink.calls, 1)
        self.assertEqual(player._pending, b"")
        # Avoid invoking the real QAudioSink lifecycle on these simple fakes.
        player._sink = None
        player._io_device = None


if __name__ == "__main__":
    unittest.main()
