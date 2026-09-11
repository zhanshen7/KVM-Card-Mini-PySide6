"""A single pending frame and a single GUI wakeup, without pixel conversion."""

from threading import Lock

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtMultimedia import QVideoFrame, QVideoSink


class LatestVideo(QObject):
    _ready = Signal()

    def __init__(self, output_sink, parent=None):
        super().__init__(parent)
        self.sink = QVideoSink(self)
        self.output_sink = output_sink
        self._lock = Lock()
        self._active = True
        self._pending = False
        self._frame = None
        self.received = 0
        self.replaced = 0
        self.presented = 0
        self.sync_rhi()
        self.sink.videoFrameChanged.connect(
            self._receive, Qt.ConnectionType.DirectConnection
        )
        self._ready.connect(self._present, Qt.ConnectionType.QueuedConnection)

    def sync_rhi(self):
        # Share Qt's rendering context when the video widget has initialized it.
        self.sink.setRhi(self.output_sink.rhi())

    @Slot(QVideoFrame)
    def _receive(self, frame):
        # May run on the capture thread: only touch the locked mailbox here.
        with self._lock:
            if not self._active:
                return
            self.received += 1
            if self._frame is not None:
                self.replaced += 1
            self._frame = QVideoFrame(frame)
            if self._pending:
                return
            self._pending = True
        self._ready.emit()

    @Slot()
    def _present(self):
        with self._lock:
            frame = self._frame
            self._frame = None
            self._pending = False
            if not self._active or frame is None:
                return
            self.presented += 1
        self.output_sink.setVideoFrame(frame)

    def stop(self):
        with self._lock:
            self._active = False
            self._frame = None
        self.sink.videoFrameChanged.disconnect(self._receive)
        self.output_sink.setVideoFrame(QVideoFrame())
