"""Direct PCM capture and playback, owned by one window."""

from loguru import logger
from PySide6.QtCore import QObject
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QAudioSource


class AudioStream(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.source = None
        self.sink = None
        self.source_device = None
        self.sink_device = None
        self.pending = bytearray()
        self.frame_size = 0
        self.max_pending = 0

    @property
    def has_streams(self):
        return self.source is not None or self.sink is not None

    @staticmethod
    def common_format(input_device, output_device):
        """Return a format accepted natively by both selected audio devices."""
        candidates = [input_device.preferredFormat(), output_device.preferredFormat()]
        for sample_rate in (48000, 44100):
            for channel_count in (2, 1):
                for sample_format in (
                    QAudioFormat.SampleFormat.Int16,
                    QAudioFormat.SampleFormat.Float,
                ):
                    audio_format = QAudioFormat()
                    audio_format.setSampleRate(sample_rate)
                    audio_format.setChannelCount(channel_count)
                    audio_format.setSampleFormat(sample_format)
                    candidates.append(audio_format)
        return next(
            (
                audio_format
                for audio_format in candidates
                if audio_format.isValid()
                and input_device.isFormatSupported(audio_format)
                and output_device.isFormatSupported(audio_format)
            ),
            None,
        )

    def start(self, input_device, output_device, audio_format, buffer_ms=40):
        self.stop()
        if audio_format is None:
            return False
        buffer_ms = max(20, min(int(buffer_ms), 120))
        self.frame_size = audio_format.bytesPerFrame()
        buffer_size = audio_format.sampleRate() * self.frame_size * buffer_ms // 1000
        self.max_pending = buffer_size * 2
        self.source = QAudioSource(input_device, audio_format, self)
        self.sink = QAudioSink(output_device, audio_format, self)
        self.source.setBufferSize(buffer_size)
        self.sink.setBufferSize(buffer_size)
        self.source_device = self.source.start()
        self.sink_device = self.sink.start()
        if self.source_device is None or self.sink_device is None:
            logger.error(
                f"Unable to start direct audio: input={self.source.error().name}, "
                f"output={self.sink.error().name}"
            )
            self.stop()
            return False
        self.source_device.readyRead.connect(self._pump)
        logger.info(
            f"Direct audio started: {input_device.description()} -> "
            f"{output_device.description()} "
            f"({audio_format.sampleRate()} Hz, {audio_format.channelCount()} channel(s), "
            f"{audio_format.sampleFormat().name}, {buffer_ms} ms)"
        )
        return True

    def _pump(self):
        """Move PCM without conversion; retain partial writes and drop old full frames."""
        if self.source_device is None or self.sink_device is None:
            return
        data = self.source_device.readAll().data()
        if data:
            self.pending.extend(data)
        if len(self.pending) > self.max_pending:
            dropped = len(self.pending) - self.max_pending
            dropped -= dropped % self.frame_size
            if dropped:
                del self.pending[:dropped]
                logger.warning(f"Audio buffer overflow: dropped {dropped} bytes")
        while self.pending:
            written = self.sink_device.write(bytes(self.pending))
            if written <= 0:
                break
            del self.pending[:written]

    def stop(self):
        for stream in (self.source, self.sink):
            if stream is not None:
                stream.stop()
                stream.deleteLater()
        self.source = None
        self.sink = None
        self.source_device = None
        self.sink_device = None
        self.pending.clear()
