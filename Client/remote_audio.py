"""Reusable microphone capture and playback helpers for remote KVM audio.

The network format is deliberately small and fixed: 48 kHz, mono, signed
16-bit little-endian PCM in 10 ms blocks.  Audio devices may use stereo, but
format conversion is limited to channel mixing so that capture and playback do
not depend on an external codec or resampler.
"""

from __future__ import annotations

import sys
import time
from array import array

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtMultimedia import (
    QAudio,
    QAudioFormat,
    QAudioSink,
    QAudioSource,
    QMediaDevices,
)
from remote_protocol import (
    MIC_CHANNELS,
    MIC_PCM_BYTES,
    MIC_SAMPLE_RATE,
    MIC_SAMPLES_PER_PACKET,
)

_UINT32_MASK = 0xFFFFFFFF
_UINT32_HALF = 0x80000000
_SAMPLE_BYTES = 2
_PACKET_INTERVAL_MS = MIC_SAMPLES_PER_PACKET * 1000 // MIC_SAMPLE_RATE
_SILENCE_PACKET = bytes(MIC_PCM_BYTES)
_REBUFFER_AFTER_SECONDS = 0.3


def _sequence_distance(newer: int, older: int) -> int:
    return (int(newer) - int(older)) & _UINT32_MASK


def _audio_format(channels: int) -> QAudioFormat:
    audio_format = QAudioFormat()
    audio_format.setSampleRate(MIC_SAMPLE_RATE)
    audio_format.setChannelCount(channels)
    audio_format.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    return audio_format


def _bounded_buffer_ms(value: int, default: int) -> int:
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        milliseconds = default
    return max(_PACKET_INTERVAL_MS, min(milliseconds, 500))


def _device_named(devices, requested_name: str, default_device):
    name = str(requested_name or "Default").strip()
    if not name or name.casefold() == "default":
        return default_device
    for device in devices:
        if device.description() == name:
            return device
    folded_name = name.casefold()
    for device in devices:
        if device.description().casefold() == folded_name:
            return device
    return None


def _device_description(device) -> str:
    description = device.description()
    return description if description else "Default"


class MicrophonePacketizer:
    """Turn arbitrary interleaved Int16 chunks into mono wire packets."""

    def __init__(self, input_channels: int = MIC_CHANNELS):
        if int(input_channels) < 1:
            raise ValueError("input_channels must be at least one")
        self.input_channels = int(input_channels)
        self._input = bytearray()
        self._mono = bytearray()

    @property
    def pending_bytes(self) -> int:
        """Number of input/mono bytes retained until a complete packet exists."""
        return len(self._input) + len(self._mono)

    def reset(self) -> None:
        self._input.clear()
        self._mono.clear()

    def feed(self, data: bytes | bytearray | memoryview) -> list[bytes]:
        """Consume any chunk size and return zero or more exact wire packets."""
        if not data:
            return []
        self._input.extend(data)
        input_frame_bytes = self.input_channels * _SAMPLE_BYTES
        complete_bytes = len(self._input) - (len(self._input) % input_frame_bytes)
        if complete_bytes:
            complete = bytes(self._input[:complete_bytes])
            del self._input[:complete_bytes]
            if self.input_channels == MIC_CHANNELS:
                self._mono.extend(complete)
            else:
                self._mono.extend(self._downmix(complete))

        packets = []
        while len(self._mono) >= MIC_PCM_BYTES:
            packets.append(bytes(self._mono[:MIC_PCM_BYTES]))
            del self._mono[:MIC_PCM_BYTES]
        return packets

    def _downmix(self, interleaved_pcm: bytes) -> bytes:
        samples = array("h")
        samples.frombytes(interleaved_pcm)
        if samples.itemsize != _SAMPLE_BYTES:
            raise RuntimeError("this platform does not provide 16-bit array samples")
        # ``array`` uses native byte order while the wire/device format is LE.
        if sys.byteorder != "little":
            samples.byteswap()
        channels = self.input_channels
        mono = array("h")
        for offset in range(0, len(samples), channels):
            total = sum(samples[offset : offset + channels])
            # Match the usual integer mixer behavior: truncate toward zero.
            mixed = total // channels if total >= 0 else -((-total) // channels)
            mono.append(mixed)
        if sys.byteorder != "little":
            mono.byteswap()
        return mono.tobytes()


class MicrophoneJitterBuffer:
    """Bounded sequence-aware jitter buffer for fixed-size microphone PCM."""

    def __init__(self, target_packets: int = 4, max_packets: int = 30):
        target_packets = int(target_packets)
        max_packets = int(max_packets)
        if target_packets < 1:
            raise ValueError("target_packets must be at least one")
        if max_packets < target_packets:
            raise ValueError("max_packets must be at least target_packets")
        self.target_packets = target_packets
        self.max_packets = max_packets
        self._packets: dict[int, bytes] = {}
        self._stream_id: int | None = None
        self._next_sequence: int | None = None
        self._playing = False

    @property
    def stream_id(self) -> int | None:
        return self._stream_id

    @property
    def buffered_packets(self) -> int:
        return len(self._packets)

    @property
    def prebuffering(self) -> bool:
        return not self._playing

    def clear(self) -> None:
        self._packets.clear()
        self._stream_id = None
        self._next_sequence = None
        self._playing = False

    def rebuffer(self) -> None:
        """Discard stale audio and wait for a fresh target-sized window."""
        stream_id = self._stream_id
        self.clear()
        self._stream_id = stream_id

    def push(self, stream_id: int, sequence: int, pcm: bytes) -> bool:
        """Insert one packet; return False for duplicates or stale packets."""
        if not isinstance(pcm, bytes) or len(pcm) != MIC_PCM_BYTES:
            raise ValueError(
                f"microphone PCM must contain exactly {MIC_PCM_BYTES} bytes"
            )
        stream_id = int(stream_id) & _UINT32_MASK
        sequence = int(sequence) & _UINT32_MASK
        if self._stream_id != stream_id:
            self.clear()
            self._stream_id = stream_id
        if self._next_sequence is None:
            self._next_sequence = sequence
        elif sequence == self._next_sequence and sequence in self._packets:
            return False
        elif self._playing:
            distance = _sequence_distance(sequence, self._next_sequence)
            if distance >= _UINT32_HALF:
                return False
            if distance >= self.max_packets:
                self._next_sequence = (sequence - self.max_packets + 1) & _UINT32_MASK
                self._discard_outside_window()
        else:
            forward = _sequence_distance(sequence, self._next_sequence)
            if forward >= _UINT32_HALF:
                backward = _sequence_distance(self._next_sequence, sequence)
                if backward >= self.max_packets:
                    return False
                self._next_sequence = sequence
            elif forward >= self.max_packets:
                self._next_sequence = (sequence - self.max_packets + 1) & _UINT32_MASK
                self._discard_outside_window()

        if sequence in self._packets:
            return False
        self._packets[sequence] = pcm
        self._discard_outside_window()
        return True

    def pop(self) -> bytes | None:
        """Return the next PCM packet, silence for a gap, or None to prebuffer."""
        if self._next_sequence is None:
            return None
        if not self._playing:
            if self._buffered_span() < self.target_packets:
                return None
            self._playing = True
        sequence = self._next_sequence
        packet = self._packets.pop(sequence, _SILENCE_PACKET)
        self._next_sequence = (sequence + 1) & _UINT32_MASK
        self._discard_outside_window()
        return packet

    def _buffered_span(self) -> int:
        if self._next_sequence is None or not self._packets:
            return 0
        distances = [
            _sequence_distance(sequence, self._next_sequence)
            for sequence in self._packets
        ]
        valid = [distance for distance in distances if distance < _UINT32_HALF]
        return max(valid, default=-1) + 1

    def _discard_outside_window(self) -> None:
        if self._next_sequence is None:
            return
        stale = [
            sequence
            for sequence in self._packets
            if not (
                _sequence_distance(sequence, self._next_sequence) < _UINT32_HALF
                and _sequence_distance(sequence, self._next_sequence) < self.max_packets
            )
        ]
        for sequence in stale:
            del self._packets[sequence]


class MicrophoneCapture(QObject):
    """Capture a selected input device and emit fixed mono PCM packets."""

    pcmReady = Signal(bytes)
    errorOccurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source: QAudioSource | None = None
        self._io_device = None
        self._packetizer: MicrophonePacketizer | None = None

    @property
    def active(self) -> bool:
        return self._source is not None and self._io_device is not None

    def start(
        self,
        device_name: str = "Default",
        buffer_ms: int = 20,
    ) -> tuple[bool, str]:
        self.stop()
        device = _device_named(
            QMediaDevices.audioInputs(),
            device_name,
            QMediaDevices.defaultAudioInput(),
        )
        if device is None or device.isNull():
            return self._failure(f"Microphone input device not found: {device_name}")
        selected_format = None
        for channels in (2, MIC_CHANNELS):
            candidate = _audio_format(channels)
            if device.isFormatSupported(candidate):
                selected_format = candidate
                break
        if selected_format is None:
            return self._failure(
                "Microphone input does not support 48000 Hz Int16 stereo or mono"
            )

        milliseconds = _bounded_buffer_ms(buffer_ms, 20)
        source = QAudioSource(device, selected_format, self)
        source.setBufferSize(selected_format.bytesForDuration(milliseconds * 1000))
        source.stateChanged.connect(
            lambda state, current=source: self._source_state_changed(current, state)
        )
        self._source = source
        self._packetizer = MicrophonePacketizer(selected_format.channelCount())
        io_device = source.start()
        if io_device is None or source.error() != QAudio.Error.NoError:
            error_name = source.error().name
            self.stop()
            return self._failure(f"Unable to start microphone input: {error_name}")
        self._io_device = io_device
        io_device.readyRead.connect(self._read_ready)
        message = (
            f"Microphone input {_device_description(device)}: "
            f"{MIC_SAMPLE_RATE} Hz, {selected_format.channelCount()} channel(s), "
            f"{milliseconds} ms buffer"
        )
        return True, message

    def stop(self) -> None:
        source = self._source
        io_device = self._io_device
        self._source = None
        self._io_device = None
        if io_device is not None:
            try:
                io_device.readyRead.disconnect(self._read_ready)
            except (RuntimeError, TypeError):
                pass
        if source is not None:
            source.stop()
            source.deleteLater()
        if self._packetizer is not None:
            self._packetizer.reset()
        self._packetizer = None

    def _read_ready(self) -> None:
        io_device = self._io_device
        packetizer = self._packetizer
        if io_device is None or packetizer is None:
            return
        data = bytes(io_device.readAll().data())
        for pcm in packetizer.feed(data):
            self.pcmReady.emit(pcm)

    def _source_state_changed(self, source: QAudioSource, state) -> None:
        if source is not self._source or state != QAudio.State.StoppedState:
            return
        if source.error() == QAudio.Error.NoError:
            return
        message = f"Microphone input stopped: {source.error().name}"
        self.stop()
        self.errorOccurred.emit(message)

    def _failure(self, message: str) -> tuple[bool, str]:
        self.errorOccurred.emit(message)
        return False, message


class RemoteMicrophonePlayer(QObject):
    """Play sequenced remote mono PCM through a selected output device."""

    errorOccurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sink: QAudioSink | None = None
        self._io_device = None
        self._output_channels = MIC_CHANNELS
        self._pending = bytearray()
        self._max_pending_bytes = 0
        self._last_packet_at: float | None = None
        self._timed_out = False
        self._jitter = MicrophoneJitterBuffer()
        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(_PACKET_INTERVAL_MS)
        self._pump_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._pump_timer.timeout.connect(self._pump)

    @property
    def active(self) -> bool:
        return self._sink is not None and self._io_device is not None

    @property
    def jitter_buffer(self) -> MicrophoneJitterBuffer:
        return self._jitter

    def start(
        self,
        device_name: str = "Default",
        buffer_ms: int = 40,
    ) -> tuple[bool, str]:
        self.stop()
        device = _device_named(
            QMediaDevices.audioOutputs(),
            device_name,
            QMediaDevices.defaultAudioOutput(),
        )
        if device is None or device.isNull():
            return self._failure(f"Audio output device not found: {device_name}")
        selected_format = None
        for channels in (2, MIC_CHANNELS):
            candidate = _audio_format(channels)
            if device.isFormatSupported(candidate):
                selected_format = candidate
                break
        if selected_format is None:
            return self._failure(
                "Audio output does not support 48000 Hz Int16 stereo or mono"
            )

        milliseconds = _bounded_buffer_ms(buffer_ms, 40)
        target_packets = max(
            1,
            (milliseconds + _PACKET_INTERVAL_MS - 1) // _PACKET_INTERVAL_MS,
        )
        max_packets = max(30, target_packets * 3)
        self._jitter = MicrophoneJitterBuffer(target_packets, max_packets)
        self._output_channels = selected_format.channelCount()
        output_packet_bytes = MIC_PCM_BYTES * self._output_channels
        self._max_pending_bytes = output_packet_bytes * max_packets

        sink = QAudioSink(device, selected_format, self)
        sink.setBufferSize(selected_format.bytesForDuration(milliseconds * 1000))
        sink.stateChanged.connect(
            lambda state, current=sink: self._sink_state_changed(current, state)
        )
        self._sink = sink
        io_device = sink.start()
        if io_device is None or sink.error() != QAudio.Error.NoError:
            error_name = sink.error().name
            self.stop()
            return self._failure(f"Unable to start microphone output: {error_name}")
        self._io_device = io_device
        self._pump_timer.start()
        message = (
            f"Microphone output {_device_description(device)}: "
            f"{MIC_SAMPLE_RATE} Hz, {self._output_channels} channel(s), "
            f"{milliseconds} ms buffer"
        )
        return True, message

    def stop(self) -> None:
        self._pump_timer.stop()
        sink = self._sink
        self._sink = None
        self._io_device = None
        if sink is not None:
            sink.stop()
            sink.deleteLater()
        self._pending.clear()
        self._last_packet_at = None
        self._timed_out = False
        self._max_pending_bytes = 0
        self._jitter.clear()

    def push_packet(self, stream_id: int, sequence: int, pcm: bytes) -> bool:
        if not self.active:
            return False
        previous_stream = self._jitter.stream_id
        accepted = self._jitter.push(stream_id, sequence, pcm)
        if accepted:
            if (
                previous_stream is not None
                and previous_stream != self._jitter.stream_id
            ):
                self._pending.clear()
            self._last_packet_at = time.monotonic()
            self._timed_out = False
        return accepted

    def _pump(self) -> None:
        sink = self._sink
        io_device = self._io_device
        if sink is None or io_device is None:
            return
        now = time.monotonic()
        if (
            self._last_packet_at is not None
            and not self._timed_out
            and now - self._last_packet_at >= _REBUFFER_AFTER_SECONDS
        ):
            self._jitter.rebuffer()
            self._pending.clear()
            self._timed_out = True

        available = max(0, sink.bytesFree())
        while available > 0:
            if not self._pending:
                pcm = self._jitter.pop()
                if pcm is None:
                    break
                self._pending.extend(self._upmix(pcm))
                self._bound_pending()
            writable = min(len(self._pending), available)
            output_frame_bytes = _SAMPLE_BYTES * self._output_channels
            writable -= writable % output_frame_bytes
            if writable <= 0:
                break
            written = io_device.write(bytes(self._pending[:writable]))
            if written < 0:
                self._runtime_failure("Microphone output write failed")
                return
            if written == 0:
                break
            if written % output_frame_bytes:
                self._runtime_failure("Microphone output wrote a partial sample frame")
                return
            del self._pending[:written]
            available -= written

    def _upmix(self, mono_pcm: bytes) -> bytes:
        if self._output_channels == MIC_CHANNELS:
            return mono_pcm
        output = bytearray(len(mono_pcm) * self._output_channels)
        output_frame_bytes = _SAMPLE_BYTES * self._output_channels
        for source_offset in range(0, len(mono_pcm), _SAMPLE_BYTES):
            sample = mono_pcm[source_offset : source_offset + _SAMPLE_BYTES]
            output_offset = source_offset // _SAMPLE_BYTES * output_frame_bytes
            output[output_offset : output_offset + output_frame_bytes] = (
                sample * self._output_channels
            )
        return bytes(output)

    def _bound_pending(self) -> None:
        overflow = len(self._pending) - self._max_pending_bytes
        if overflow <= 0:
            return
        output_frame_bytes = _SAMPLE_BYTES * self._output_channels
        overflow += (-overflow) % output_frame_bytes
        del self._pending[:overflow]

    def _sink_state_changed(self, sink: QAudioSink, state) -> None:
        if sink is not self._sink or state != QAudio.State.StoppedState:
            return
        if sink.error() == QAudio.Error.NoError:
            return
        self._runtime_failure(f"Microphone output stopped: {sink.error().name}")

    def _runtime_failure(self, message: str) -> None:
        self.stop()
        self.errorOccurred.emit(message)

    def _failure(self, message: str) -> tuple[bool, str]:
        self.errorOccurred.emit(message)
        return False, message
