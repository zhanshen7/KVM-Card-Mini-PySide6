"""Low-latency H.264 UDP transport for Mini-KVM."""

from __future__ import annotations

import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from fractions import Fraction

import av
from av.codec.context import Flags
from av.codec.hwaccel import HWAccel
from loguru import logger
from PySide6.QtCore import (
    QByteArray,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat
from PySide6.QtNetwork import QAbstractSocket, QHostAddress, QHostInfo, QUdpSocket
from remote_protocol import (
    CAPABILITY_AUDIO_DOWNLINK,
    CAPABILITY_H264,
    CAPABILITY_MICROPHONE_UPLINK,
    CAPABILITY_VIDEO_FEEDBACK,
    MAX_FRAME_BYTES,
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
    pack_packet,
    pack_ping,
    pack_release_all,
    pack_time_sync,
    pack_time_sync_reply,
    pack_video_feedback,
    pack_welcome,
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
    unpack_ping,
    unpack_sequence,
    unpack_time_sync,
    unpack_time_sync_reply,
    unpack_video_feedback,
    unpack_welcome,
)

# H.264 frames are interdependent, so ordinary "latest frame wins" dropping
# cannot be used after encoding.  If either side falls this far behind, reset
# the short reference chain and resume from a fresh IDR instead of allowing an
# interactive session to drift hundreds of milliseconds into the past.
MAX_PENDING_H264_FRAMES = 2
# The decoder remains tightly bounded, while the network sender needs enough
# room to finish a temporarily large IDR produced by a high-motion scene.
MAX_PENDING_H264_SEND_FRAMES = 4
MAX_DATAGRAMS_PER_READ = 64
CONNECTION_TIMEOUT_SECONDS = 6.0


def _address_for_bind(address: str) -> QHostAddress:
    address = address.strip()
    if not address or address in ("*", "0.0.0.0"):
        return QHostAddress(QHostAddress.SpecialAddress.AnyIPv4)
    return QHostAddress(address)


def _qbytearray_bytes(value: QByteArray) -> bytes:
    """Return QByteArray contents using the buffer type declared by PySide6."""
    return bytes(value.data())


@dataclass(frozen=True)
class Nv12FrameData:
    width: int
    height: int
    y_plane: bytes
    y_stride: int
    uv_plane: bytes
    uv_stride: int


def nv12_data_from_video_frame(frame: QVideoFrame) -> Nv12FrameData | None:
    """Copy one NV12 camera frame while its backend buffer is valid."""
    if (
        not frame.isValid()
        or frame.pixelFormat() != QVideoFrameFormat.PixelFormat.Format_NV12
        or frame.width() <= 0
        or frame.height() <= 0
    ):
        return None
    mapped_here = False
    if not frame.isReadable():
        if not frame.map(QVideoFrame.MapMode.ReadOnly):
            return None
        mapped_here = True
    try:
        width = frame.width()
        height = frame.height()
        y_stride = frame.bytesPerLine(0)
        if y_stride < width:
            return None
        if frame.planeCount() >= 2:
            uv_stride = frame.bytesPerLine(1)
            if uv_stride < width:
                return None
            y_plane = bytes(frame.bits(0)[: frame.mappedBytes(0)])
            uv_plane = bytes(frame.bits(1)[: frame.mappedBytes(1)])
        else:
            raw = bytes(frame.bits(0)[: frame.mappedBytes(0)])
            y_bytes = y_stride * height
            uv_stride = y_stride
            if len(raw) < y_bytes + uv_stride * ((height + 1) // 2):
                return None
            y_plane = raw[:y_bytes]
            uv_plane = raw[y_bytes:]
        if (
            len(y_plane) < y_stride * height
            or len(uv_plane) < uv_stride * ((height + 1) // 2)
        ):
            return None
        return Nv12FrameData(
            width,
            height,
            y_plane,
            y_stride,
            uv_plane,
            uv_stride,
        )
    finally:
        if mapped_here:
            frame.unmap()


class AdaptiveVideoBitrate:
    """A delay/loss controller that backs off quickly and recovers slowly."""

    def __init__(self, maximum_mbps: float = 12.0, enabled: bool = True):
        maximum = max(1_000_000.0, min(float(maximum_mbps), 200.0) * 1_000_000.0)
        self.maximum_bps = maximum
        self.minimum_bps = min(maximum, 2_000_000.0)
        self.enabled = bool(enabled)
        self.target_bps = maximum
        self.base_rtt_ms: float | None = None
        self.good_samples = 0

    def reset(self) -> None:
        self.target_bps = self.maximum_bps
        self.base_rtt_ms = None
        self.good_samples = 0

    def update(
        self,
        network_ms: float | None,
        frame_ms: float | None,
        loss_percent: float | None,
    ) -> float:
        if not self.enabled:
            self.target_bps = self.maximum_bps
            return self.target_bps

        if network_ms is not None and network_ms >= 0:
            self.base_rtt_ms = (
                network_ms
                if self.base_rtt_ms is None
                else min(self.base_rtt_ms, network_ms)
            )
        queue_ms = (
            max(0.0, network_ms - self.base_rtt_ms)
            if network_ms is not None and self.base_rtt_ms is not None
            else 0.0
        )
        loss = max(0.0, loss_percent or 0.0)
        # Frame delay also contains capture/encode/decode/display time, so use
        # only RTT queue growth and packet loss as network-congestion signals.
        severe = loss >= 12.0 or queue_ms >= 300.0
        congested = loss >= 4.0 or queue_ms >= 120.0
        good = loss < 1.5 and queue_ms < 60.0

        if severe:
            self.target_bps = max(self.minimum_bps, self.target_bps * 0.65)
            self.good_samples = 0
        elif congested:
            self.target_bps = max(self.minimum_bps, self.target_bps * 0.82)
            self.good_samples = 0
        elif good:
            self.good_samples += 1
            if self.good_samples >= 4:
                self.target_bps = min(
                    self.maximum_bps,
                    self.target_bps * 1.08 + 250_000.0,
                )
                self.good_samples = 0
        else:
            self.good_samples = 0
        return self.target_bps


def resolve_address(host: str) -> QHostAddress | None:
    direct = QHostAddress(host.strip())
    if not direct.isNull():
        return direct
    info = QHostInfo.fromName(host.strip())
    if info.error() != QHostInfo.HostInfoError.NoError:
        return None
    addresses = info.addresses()
    for address in addresses:
        if address.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
            return address
    return addresses[0] if addresses else None


class VideoPacketLossTracker:
    """Measure missing video UDP sequences over a short rolling window."""

    def __init__(self, window_seconds: float = 5.0):
        self.window_seconds = max(1.0, float(window_seconds))
        self._samples: deque[tuple[float, int]] = deque()
        self._sequences: set[int] = set()
        self._highest: int | None = None

    def clear(self) -> None:
        self._samples.clear()
        self._sequences.clear()
        self._highest = None

    def add(self, packet_id: int, now: float | None = None) -> None:
        raw_id = int(packet_id) & 0xFFFFFFFF
        if self._highest is None:
            extended_id = raw_id
            self._highest = extended_id
        else:
            highest_raw = self._highest & 0xFFFFFFFF
            distance = (raw_id - highest_raw) & 0xFFFFFFFF
            if distance >= 0x80000000:
                distance -= 0x100000000
            extended_id = self._highest + distance
            self._highest = max(self._highest, extended_id)
        if extended_id in self._sequences:
            return
        received_at = time.monotonic() if now is None else float(now)
        self._samples.append((received_at, extended_id))
        self._sequences.add(extended_id)
        self._prune(received_at)

    def percentage(self, now: float | None = None) -> float | None:
        current = time.monotonic() if now is None else float(now)
        self._prune(current)
        if not self._sequences:
            return None
        expected = max(self._sequences) - min(self._sequences) + 1
        if expected <= 0:
            return None
        missing = max(0, expected - len(self._sequences))
        return min(100.0, missing * 100.0 / expected)

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            _, sequence = self._samples.popleft()
            self._sequences.discard(sequence)


def _copy_nv12_plane(
    destination,
    source: bytes,
    source_stride: int,
    row_bytes: int,
    rows: int,
) -> None:
    if source_stride == row_bytes and destination.line_size == row_bytes:
        destination.update(source[: row_bytes * rows])
        return
    output = bytearray(destination.buffer_size)
    destination_stride = destination.line_size
    for row in range(rows):
        source_start = row * source_stride
        destination_start = row * destination_stride
        output[destination_start : destination_start + row_bytes] = source[
            source_start : source_start + row_bytes
        ]
    destination.update(output)


def _h264_access_unit_is_keyframe(access_unit: bytes) -> bool:
    """Recognize an Annex-B IDR NAL even if a backend omits packet metadata."""
    offset = 0
    while True:
        short_start = access_unit.find(b"\x00\x00\x01", offset)
        long_start = access_unit.find(b"\x00\x00\x00\x01", offset)
        starts = [start for start in (short_start, long_start) if start >= 0]
        if not starts:
            return False
        start = min(starts)
        prefix_size = 4 if access_unit[start : start + 4] == b"\x00\x00\x00\x01" else 3
        nal_offset = start + prefix_size
        if nal_offset < len(access_unit) and access_unit[nal_offset] & 0x1F == 5:
            return True
        offset = nal_offset + 1


class LatestH264Encoder(QThread):
    """Persistent low-latency H.264 encoder, preferring AMD AMF hardware."""

    encoded = Signal(bytes, int, int, object, bool)
    streamReset = Signal()
    backendChanged = Signal(str)
    encodingError = Signal(str)

    def __init__(
        self,
        fps: int = 30,
        bitrate_mbps: float = 8.0,
        parent=None,
    ):
        super().__init__(parent)
        self.fps = max(1, min(int(fps), 60))
        self._condition = threading.Condition()
        self._pending: tuple[Nv12FrameData, int] | None = None
        self._bitrate_bps = max(1_000_000, int(float(bitrate_mbps) * 1_000_000))
        self._reconfigure = True
        self._stopping = False

    def submit(self, frame: Nv12FrameData, capture_timestamp_ns: int) -> None:
        with self._condition:
            self._pending = (frame, int(capture_timestamp_ns))
            self._condition.notify()

    def set_bitrate(self, bitrate_bps: float) -> None:
        requested = max(1_000_000, min(int(bitrate_bps), 200_000_000))
        with self._condition:
            threshold = max(250_000, int(self._bitrate_bps * 0.1))
            if abs(requested - self._bitrate_bps) < threshold:
                return
            self._bitrate_bps = requested
            self._reconfigure = True
            self._condition.notify()

    def force_keyframe(self) -> None:
        with self._condition:
            self._reconfigure = True
            self._condition.notify()

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._pending = None
            self._condition.notify()
        if not self.wait(3000):
            logger.warning("Waiting for the H.264 encoder to finish")
            self.wait()

    def _open_codec(self, width: int, height: int, bitrate_bps: int):
        """Open AMD AMF only; never silently replace hardware with CPU encoding."""
        try:
            codec = av.CodecContext.create("h264_amf", "w")
            codec.width = width
            codec.height = height
            codec.pix_fmt = "nv12"
            codec.time_base = Fraction(1, self.fps)
            codec.framerate = Fraction(self.fps, 1)
            codec.bit_rate = bitrate_bps
            # Refresh twice per second so an unrecoverable UDP loss cannot
            # damage the inter-frame reference chain for a full second.
            gop_size = max(1, self.fps // 2)
            codec.gop_size = gop_size
            codec.max_b_frames = 0
            # FFmpeg's AMF wrapper otherwise deliberately keeps one submitted
            # frame before it polls the hardware output.  At 30 FPS that is a
            # fixed ~33 ms of avoidable latency even with AMF's ULL preset.
            codec.flags |= Flags.low_delay
            codec.options = {
                "usage": "ultralowlatency",
                "quality": "speed",
                "rc": "cbr",
                "latency": "1",
                "preanalysis": "false",
                "refs": "1",
                "frame_skipping": "true",
                "header_spacing": str(gop_size),
                "async_depth": "1",
            }
            codec.open()
        except Exception as error:
            raise RuntimeError(f"h264_amf: {error}") from error
        self.backendChanged.emit("AMD AMF 硬件编码")
        return codec

    def run(self) -> None:
        codec = None
        codec_size = (0, 0)
        active_bitrate = 0
        pts = 0
        timestamps: dict[int, int] = {}
        while True:
            with self._condition:
                while self._pending is None and not self._stopping:
                    self._condition.wait()
                if self._stopping:
                    return
                pending = self._pending
                self._pending = None
                bitrate_bps = self._bitrate_bps
                reconfigure = self._reconfigure
                self._reconfigure = False
            if pending is None:
                continue
            source, capture_timestamp_ns = pending
            if (
                codec is None
                or codec_size != (source.width, source.height)
                or active_bitrate != bitrate_bps
                or reconfigure
            ):
                try:
                    codec = self._open_codec(
                        source.width,
                        source.height,
                        bitrate_bps,
                    )
                except RuntimeError as error:
                    self.encodingError.emit(f"无法启动 H.264 编码器：{error}")
                    codec = None
                    continue
                codec_size = (source.width, source.height)
                active_bitrate = bitrate_bps
                pts = 0
                timestamps.clear()
                self.streamReset.emit()
            try:
                video_frame = av.VideoFrame(source.width, source.height, "nv12")
                _copy_nv12_plane(
                    video_frame.planes[0],
                    source.y_plane,
                    source.y_stride,
                    source.width,
                    source.height,
                )
                _copy_nv12_plane(
                    video_frame.planes[1],
                    source.uv_plane,
                    source.uv_stride,
                    source.width,
                    (source.height + 1) // 2,
                )
                video_frame.pts = pts
                video_frame.time_base = Fraction(1, self.fps)
                timestamps[pts] = capture_timestamp_ns
                pts += 1
                for packet in codec.encode(video_frame):
                    encoded_packet = bytes(packet)
                    packet_pts = packet.pts
                    timestamp_ns = timestamps.pop(
                        int(packet_pts) if packet_pts is not None else -1,
                        capture_timestamp_ns,
                    )
                    self.encoded.emit(
                        encoded_packet,
                        source.width,
                        source.height,
                        timestamp_ns,
                        bool(packet.is_keyframe)
                        or _h264_access_unit_is_keyframe(encoded_packet),
                    )
            except Exception as error:  # noqa: BLE001 -- native codec boundary.
                self.encodingError.emit(f"H.264 编码失败：{error}")
                codec = None


class LatestH264Decoder(QThread):
    """Decode an H.264 stream with bounded backlog and keyframe recovery."""

    decoded = Signal(QImage, int, object)
    decodingError = Signal(str)
    keyframeRequired = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._condition = threading.Condition()
        self._pending: deque[tuple[bytes, int, int, bool, int]] = deque()
        self._waiting_for_keyframe = True
        self._decoder_serial = 0
        self._stopping = False

    def submit(
        self,
        access_unit: bytes,
        generation: int,
        capture_timestamp_ns: int,
        keyframe: bool,
    ) -> None:
        with self._condition:
            if keyframe:
                self._pending.clear()
                self._waiting_for_keyframe = False
            elif self._waiting_for_keyframe:
                self.keyframeRequired.emit()
                return
            elif len(self._pending) >= MAX_PENDING_H264_FRAMES:
                self._pending.clear()
                self._waiting_for_keyframe = True
                self._decoder_serial += 1
                self.keyframeRequired.emit()
                return
            self._pending.append(
                (
                    bytes(access_unit),
                    int(generation),
                    int(capture_timestamp_ns),
                    bool(keyframe),
                    self._decoder_serial,
                )
            )
            self._condition.notify()

    def clear(self) -> None:
        with self._condition:
            self._pending.clear()
            self._waiting_for_keyframe = True
            self._decoder_serial += 1

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._pending.clear()
            self._condition.notify()
        if not self.wait(3000):
            logger.warning("Waiting for the H.264 decoder to finish")
            self.wait()

    @staticmethod
    def _open_decoder():
        hwaccel = None
        if sys.platform == "win32":
            try:
                hwaccel = HWAccel(
                    device_type="d3d11va",
                    allow_software_fallback=True,
                )
            except Exception:  # noqa: BLE001 -- optional hardware backend.
                hwaccel = None
        decoder = av.CodecContext.create("h264", "r", hwaccel=hwaccel)
        decoder.open()
        return decoder

    def run(self) -> None:
        decoder = None
        active_serial = -1
        while True:
            with self._condition:
                while not self._pending and not self._stopping:
                    self._condition.wait()
                if self._stopping:
                    return
                access_unit, generation, capture_timestamp_ns, _keyframe, serial = (
                    self._pending.popleft()
                )
            try:
                if decoder is None or serial != active_serial:
                    decoder = self._open_decoder()
                    active_serial = serial
                decoded_frames = decoder.decode(av.Packet(access_unit))
                for decoded_frame in decoded_frames:
                    with self._condition:
                        if serial != self._decoder_serial:
                            break
                    bgra = decoded_frame.reformat(format="bgra")
                    plane = bgra.planes[0]
                    image = QImage(
                        bytes(plane),
                        bgra.width,
                        bgra.height,
                        plane.line_size,
                        QImage.Format.Format_ARGB32,
                    ).copy()
                    with self._condition:
                        still_current = serial == self._decoder_serial
                    if still_current and not image.isNull():
                        self.decoded.emit(
                            image,
                            generation,
                            capture_timestamp_ns,
                        )
            except Exception as error:  # noqa: BLE001 -- native codec boundary.
                decoder = None
                with self._condition:
                    self._pending.clear()
                    self._waiting_for_keyframe = True
                    self._decoder_serial += 1
                self.decodingError.emit(f"H.264 解码失败：{error}")
                self.keyframeRequired.emit()


class RemoteHost(QObject):
    """One-client authenticated UDP host for video and semantic HID input."""

    reportReady = Signal(list)
    clientChanged = Signal(bool, str)
    # Stream IDs and packet sequences are unsigned 32-bit values. Python
    # objects avoid Qt's signed-int overflow for values above 0x7fffffff.
    microphoneStartRequested = Signal(object)
    microphonePcmReady = Signal(object, object, bytes)
    microphoneStopped = Signal()
    bitrateChanged = Signal(float)
    keyframeRequested = Signal()
    errorOccurred = Signal(str)

    def __init__(
        self,
        listen_address: str,
        port: int,
        token: str,
        max_fps: int = 30,
        datagram_bytes: int = 1200,
        parent=None,
        microphone_allowed: bool = True,
        max_bitrate_mbps: float = 12.0,
        adaptive_bitrate: bool = True,
        audio_allowed: bool = True,
    ):
        super().__init__(parent)
        self.listen_address = listen_address
        self.port = int(port)
        self.token = token
        self.max_fps = max(1, min(int(max_fps), 60))
        self.datagram_bytes = max(512, min(int(datagram_bytes), 1400))
        self.socket: QUdpSocket | None = None
        self.peer_address: QHostAddress | None = None
        self.peer_port = 0
        self.peer_connection_id = 0
        self.session = 0
        self.last_seen = 0.0
        self.last_sequence: int | None = None
        self.frame_id = 0
        self.video_packet_id = 0
        self.peer_capabilities = 0
        self.microphone_allowed = bool(microphone_allowed)
        self.audio_allowed = bool(audio_allowed)
        self._audio_stream_id = secrets.randbits(32) or 1
        self._audio_sequence = 0
        self._microphone_stream_id: int | None = None
        self._microphone_status: tuple[bool, str] | None = None
        self._microphone_rate_started = 0.0
        self._microphone_rate_packets = 0
        self._microphone_rate_bytes = 0
        self.video_width = 0
        self.video_height = 0
        self.video_rate = AdaptiveVideoBitrate(
            max_bitrate_mbps,
            adaptive_bitrate,
        )
        self._video_packets: deque[bytes] = deque()
        self._pending_h264_frames: deque[
            tuple[bytes, int, int, int, bool]
        ] = deque()
        self._h264_recovery_pending = False
        self._last_sender_congestion = 0.0
        self._video_tokens = 0.0
        self._video_token_updated = time.monotonic()
        self._last_reported_bitrate_mbps = self.video_rate.target_bps / 1_000_000.0
        self.video_send_timer = QTimer(self)
        self.video_send_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.video_send_timer.setInterval(2)
        self.video_send_timer.timeout.connect(self._drain_video_packets)
        self.watchdog = QTimer(self)
        self.watchdog.setInterval(500)
        self.watchdog.timeout.connect(self._check_watchdog)
        self._read_scheduled = False

    @property
    def is_running(self) -> bool:
        return self.socket is not None

    @property
    def has_client(self) -> bool:
        return self.session != 0 and self.peer_address is not None

    @property
    def supported_capabilities(self) -> int:
        capabilities = CAPABILITY_VIDEO_FEEDBACK | CAPABILITY_H264
        if self.microphone_allowed:
            capabilities |= CAPABILITY_MICROPHONE_UPLINK
        if self.audio_allowed:
            capabilities |= CAPABILITY_AUDIO_DOWNLINK
        return capabilities

    @property
    def microphone_stream_id(self) -> int | None:
        return self._microphone_stream_id

    def start(self) -> bool:
        if self.socket is not None:
            return True
        if not self.token:
            self.errorOccurred.emit("Remote access token cannot be empty")
            return False
        bind_address = _address_for_bind(self.listen_address)
        if bind_address.isNull():
            self.errorOccurred.emit(f"Invalid listen address: {self.listen_address}")
            return False
        socket = QUdpSocket(self)
        socket.setSocketOption(
            QAbstractSocket.SocketOption.ReceiveBufferSizeSocketOption,
            4 * 1024 * 1024,
        )
        socket.setSocketOption(
            QAbstractSocket.SocketOption.SendBufferSizeSocketOption,
            256 * 1024,
        )
        if not socket.bind(bind_address, self.port):
            self.errorOccurred.emit(
                f"Cannot listen on {self.listen_address}:{self.port}: {socket.errorString()}"
            )
            socket.deleteLater()
            return False
        self.socket = socket
        socket.readyRead.connect(self._read_datagrams)
        self.watchdog.start()
        logger.info(f"Remote host listening on {self.listen_address}:{self.port}/UDP")
        return True

    def stop(self) -> None:
        self.watchdog.stop()
        self._clear_video_queue()
        self._drop_client("Remote host stopped")
        self._stop_microphone_stream()
        socket = self.socket
        self.socket = None
        if socket is not None:
            socket.close()
            socket.deleteLater()

    def set_video_size(self, width: int, height: int) -> None:
        self.video_width = max(0, int(width))
        self.video_height = max(0, int(height))

    def set_audio_available(self, available: bool) -> None:
        available = bool(available)
        if self.audio_allowed == available:
            return
        self.audio_allowed = available
        self._send_capabilities()

    def send_audio_pcm(self, pcm: bytes) -> None:
        if not (
            self.has_client
            and self.audio_allowed
            and self.peer_capabilities & CAPABILITY_AUDIO_DOWNLINK
            and self.peer_address is not None
        ):
            return
        self._audio_sequence = (self._audio_sequence + 1) & 0xFFFFFFFF
        try:
            packet = pack_audio_data(
                self.session,
                self._audio_stream_id,
                self._audio_sequence,
                time.monotonic_ns(),
                bytes(pcm),
            )
        except (TypeError, ValueError) as error:
            logger.warning(f"Remote audio packet dropped: {error}")
            return
        self._send_to(packet, self.peer_address, self.peer_port)

    def send_h264(
        self,
        access_unit: bytes,
        width: int,
        height: int,
        capture_timestamp_ns: int,
        keyframe: bool,
    ) -> None:
        if not self.has_client or not (
            self.peer_capabilities & CAPABILITY_H264
        ):
            return
        if not access_unit or len(access_unit) > MAX_FRAME_BYTES:
            logger.warning("Remote H.264 access unit is invalid or too large")
            return
        if self._h264_recovery_pending:
            if not keyframe:
                return
            self._h264_recovery_pending = False
        frame = (
            bytes(access_unit),
            int(width),
            int(height),
            int(capture_timestamp_ns),
            bool(keyframe),
        )
        if self._video_packets:
            # H.264 reference frames cannot be discarded after encoding.
            if len(self._pending_h264_frames) >= MAX_PENDING_H264_SEND_FRAMES:
                # Abandon the delayed reference chain and ask the encoder for
                # a fresh IDR.  This turns congestion into a short freeze
                # instead of one or two seconds of accumulated input lag.
                self._back_off_for_sender_congestion()
                self._clear_video_queue()
                self._h264_recovery_pending = True
                self.keyframeRequested.emit()
                return
            self._pending_h264_frames.append(frame)
            return
        self._start_video_frame(frame)

    def reset_video_stream(self) -> None:
        self._clear_video_queue()
        self._h264_recovery_pending = True

    def _start_video_frame(
        self,
        frame: tuple[bytes, int, int, int, bool],
    ) -> None:
        payload, width, height, capture_timestamp_ns, keyframe = frame
        self.set_video_size(width, height)
        self.frame_id = (self.frame_id + 1) & 0xFFFFFFFF
        try:
            datagrams = fragment_h264(
                self.session,
                self.frame_id,
                self.video_packet_id,
                capture_timestamp_ns,
                payload,
                keyframe,
                self.datagram_bytes,
            )
            packets = list(datagrams)
            self.video_packet_id = (
                self.video_packet_id + len(packets)
            ) & 0xFFFFFFFF
        except ValueError as error:
            logger.warning(f"Remote video frame dropped: {error}")
            return
        self._video_packets.extend(packets)
        self._video_tokens = max(
            self._video_tokens,
            float(self.datagram_bytes * 4),
        )
        self._video_token_updated = time.monotonic()
        if not self.video_send_timer.isActive():
            self.video_send_timer.start()
        self._drain_video_packets()

    def _drain_video_packets(self) -> None:
        socket = self.socket
        peer_address = self.peer_address
        if not self.has_client or socket is None or peer_address is None:
            self._clear_video_queue()
            return
        now = time.monotonic()
        elapsed = max(0.0, now - self._video_token_updated)
        self._video_token_updated = now
        bytes_per_second = self.video_rate.target_bps / 8.0
        burst_bytes = max(float(self.datagram_bytes * 4), bytes_per_second * 0.01)
        self._video_tokens = min(
            burst_bytes,
            self._video_tokens + elapsed * bytes_per_second,
        )

        sent_packets = 0
        while self._video_packets and sent_packets < 16:
            datagram = self._video_packets[0]
            if self._video_tokens < len(datagram):
                break
            written = socket.writeDatagram(datagram, peer_address, self.peer_port)
            if written < 0:
                logger.debug(f"Remote video packet dropped: {socket.errorString()}")
            self._video_packets.popleft()
            self._video_tokens -= len(datagram)
            sent_packets += 1

        if self._video_packets:
            return
        if self._pending_h264_frames:
            pending = self._pending_h264_frames.popleft()
        else:
            pending = None
        if pending is not None:
            self._start_video_frame(pending)
        else:
            self.video_send_timer.stop()

    def _clear_video_queue(self) -> None:
        self.video_send_timer.stop()
        # Packet IDs are reserved when a frame is fragmented. Reclaim IDs for
        # datagrams that never reached the OS so the Client's loss percentage
        # measures network loss instead of intentional sender queue trimming.
        self.video_packet_id = (
            self.video_packet_id - len(self._video_packets)
        ) & 0xFFFFFFFF
        self._video_packets.clear()
        self._pending_h264_frames.clear()
        self._video_tokens = 0.0
        self._video_token_updated = time.monotonic()

    def _back_off_for_sender_congestion(self) -> None:
        """Reduce both encoder and packet-pacer rates when the local queue grows."""
        now = time.monotonic()
        if now - self._last_sender_congestion < 0.5:
            return
        self._last_sender_congestion = now
        old_bps = self.video_rate.target_bps
        new_bps = self.video_rate.update(None, None, 12.0)
        if new_bps >= old_bps:
            return
        self._last_reported_bitrate_mbps = new_bps / 1_000_000.0
        self._video_tokens = min(
            self._video_tokens,
            max(float(self.datagram_bytes * 4), new_bps / 8.0 * 0.01),
        )
        logger.info(
            f"Remote video sender queue congested; target: "
            f"{self._last_reported_bitrate_mbps:.1f} Mbps"
        )
        self.bitrateChanged.emit(new_bps)

    def _same_peer(self, address: QHostAddress, port: int) -> bool:
        return self.peer_address == address and self.peer_port == port

    def _send_to(self, data: bytes, address: QHostAddress, port: int) -> None:
        if self.socket is not None:
            self.socket.writeDatagram(data, address, port)

    def _send_error(self, message: str, address: QHostAddress, port: int) -> None:
        encoded = message.encode("utf-8")[:256]
        self._send_to(pack_packet(PacketType.ERROR, payload=encoded), address, port)

    def _send_capabilities(self) -> None:
        if self.has_client and self.peer_address is not None:
            self._send_to(
                pack_capabilities(self.session, self.supported_capabilities),
                self.peer_address,
                self.peer_port,
            )

    def set_microphone_status(
        self,
        stream_id: int,
        accepted: bool,
        message: str,
    ) -> None:
        if (
            not self.has_client
            or self.peer_address is None
            or stream_id != self._microphone_stream_id
        ):
            return
        encoded_message = str(message).encode("utf-8")[:256]
        clean_message = encoded_message.decode("utf-8", errors="ignore")
        self._microphone_status = (bool(accepted), clean_message)
        self._send_to(
            pack_mic_status(
                self.session,
                stream_id,
                bool(accepted),
                clean_message,
            ),
            self.peer_address,
            self.peer_port,
        )

    def _stop_microphone_stream(self) -> None:
        had_stream = self._microphone_stream_id is not None
        self._microphone_stream_id = None
        self._microphone_status = None
        self._microphone_rate_started = 0.0
        self._microphone_rate_packets = 0
        self._microphone_rate_bytes = 0
        if had_stream:
            self.microphoneStopped.emit()

    def _microphone_packet_within_limit(self, payload_bytes: int) -> bool:
        now = time.monotonic()
        if now - self._microphone_rate_started >= 1.0:
            self._microphone_rate_started = now
            self._microphone_rate_packets = 0
            self._microphone_rate_bytes = 0
        if (
            self._microphone_rate_packets >= 150
            or self._microphone_rate_bytes + payload_bytes > 160 * 1024
        ):
            return False
        self._microphone_rate_packets += 1
        self._microphone_rate_bytes += payload_bytes
        return True

    def _read_datagrams(self) -> None:
        if self.socket is None:
            return
        received = 0
        while (
            self.socket.hasPendingDatagrams()
            and received < MAX_DATAGRAMS_PER_READ
        ):
            datagram = self.socket.receiveDatagram()
            received += 1
            raw = _qbytearray_bytes(datagram.data())
            address = datagram.senderAddress()
            port = datagram.senderPort()
            try:
                packet = unpack_packet(raw)
                self._handle_packet(packet, address, port)
            except ProtocolError as error:
                logger.debug(f"Discarding malformed remote packet: {error}")
        if self.socket is not None and self.socket.hasPendingDatagrams():
            self._schedule_datagram_read()

    def _schedule_datagram_read(self) -> None:
        if self._read_scheduled:
            return
        self._read_scheduled = True
        QTimer.singleShot(0, self._continue_datagram_read)

    def _continue_datagram_read(self) -> None:
        self._read_scheduled = False
        self._read_datagrams()

    def _handle_packet(self, packet, address: QHostAddress, port: int) -> None:
        if packet.kind == PacketType.HELLO:
            try:
                supplied_token = unpack_hello(packet.payload)
            except ProtocolError:
                return
            if not secrets.compare_digest(supplied_token, self.token):
                self._send_error("Authentication failed", address, port)
                return
            if self.has_client and not self._same_peer(address, port):
                self._send_error("Remote host is already in use", address, port)
                return
            if not self.has_client:
                self.peer_address = QHostAddress(address)
                self.peer_port = port
                self.peer_connection_id = packet.session
                self.session = secrets.randbits(32) or 1
                self.last_sequence = None
                self.peer_capabilities = 0
                self._audio_stream_id = secrets.randbits(32) or 1
                self._audio_sequence = 0
                self.clientChanged.emit(True, f"{address.toString()}:{port}")
            elif packet.session != self.peer_connection_id:
                # The same UDP endpoint can reconnect after a one-way outage.
                # A new connection ID distinguishes that from a repeated HELLO
                # whose WELCOME was merely lost.
                self._emit_release_all()
                self._stop_microphone_stream()
                self.peer_connection_id = packet.session
                self.session = secrets.randbits(32) or 1
                self.last_sequence = None
                self.peer_capabilities = 0
                self._audio_stream_id = secrets.randbits(32) or 1
                self._audio_sequence = 0
            self.last_seen = time.monotonic()
            self._send_to(
                pack_welcome(
                    self.session,
                    self.video_width,
                    self.video_height,
                    self.max_fps,
                ),
                address,
                port,
            )
            self._send_capabilities()
            return

        if not self.has_client or not self._same_peer(address, port):
            return
        if packet.session != self.session:
            return
        self.last_seen = time.monotonic()

        if packet.kind == PacketType.HEARTBEAT:
            return
        if packet.kind == PacketType.CAPABILITIES:
            self.peer_capabilities = unpack_capabilities(packet.payload)
            self._send_capabilities()
            return
        if packet.kind == PacketType.PING:
            timestamp = unpack_ping(packet.payload)
            self._send_to(
                pack_ping(PacketType.PONG, self.session, timestamp),
                address,
                port,
            )
            return
        if packet.kind == PacketType.TIME_SYNC:
            host_received_ns = time.monotonic_ns()
            client_sent_ns = unpack_time_sync(packet.payload)
            host_sent_ns = time.monotonic_ns()
            self._send_to(
                pack_time_sync_reply(
                    self.session,
                    client_sent_ns,
                    host_received_ns,
                    host_sent_ns,
                ),
                address,
                port,
            )
            return
        if packet.kind == PacketType.VIDEO_FEEDBACK:
            network_ms, frame_ms, loss_percent = unpack_video_feedback(
                packet.payload
            )
            old_mbps = self.video_rate.target_bps / 1_000_000.0
            new_mbps = self.video_rate.update(
                network_ms,
                frame_ms,
                loss_percent,
            ) / 1_000_000.0
            if abs(new_mbps - self._last_reported_bitrate_mbps) >= 0.25:
                logger.info(
                    f"Remote video target: {new_mbps:.1f} Mbps "
                    f"(RTT={network_ms}, frame={frame_ms}, loss={loss_percent})"
                )
                self._last_reported_bitrate_mbps = new_mbps
                self.bitrateChanged.emit(self.video_rate.target_bps)
            if new_mbps < old_mbps:
                max_tokens = max(
                    float(self.datagram_bytes * 4),
                    self.video_rate.target_bps / 8.0 * 0.01,
                )
                self._video_tokens = min(self._video_tokens, max_tokens)
            return
        if packet.kind == PacketType.KEYFRAME_REQUEST:
            if packet.payload:
                raise ProtocolError("invalid keyframe request payload")
            self.keyframeRequested.emit()
            return
        if packet.kind == PacketType.MIC_START:
            stream_id, _rate, _samples, _channels, _codec = unpack_mic_start(
                packet.payload
            )
            if not (
                self.microphone_allowed
                and self.peer_capabilities & CAPABILITY_MICROPHONE_UPLINK
            ):
                self._send_to(
                    pack_mic_status(
                        self.session,
                        stream_id,
                        False,
                        "Host 未允许远程麦克风",
                    ),
                    address,
                    port,
                )
                return
            if stream_id == self._microphone_stream_id:
                if self._microphone_status is not None:
                    accepted, message = self._microphone_status
                    self.set_microphone_status(stream_id, accepted, message)
                return
            self._stop_microphone_stream()
            self._microphone_stream_id = stream_id
            self._microphone_status = None
            self.microphoneStartRequested.emit(stream_id)
            if self._microphone_status is None:
                self.set_microphone_status(
                    stream_id,
                    False,
                    "Host 麦克风输出未就绪",
                )
            return
        if packet.kind == PacketType.MIC_DATA:
            stream_id, sequence, _captured_ns, pcm = unpack_mic_data(packet.payload)
            if (
                stream_id != self._microphone_stream_id
                or self._microphone_status is None
                or not self._microphone_status[0]
                or not self._microphone_packet_within_limit(len(pcm))
            ):
                return
            self.microphonePcmReady.emit(stream_id, sequence, pcm)
            return
        if packet.kind == PacketType.MIC_STOP:
            stream_id = unpack_mic_stop(packet.payload)
            if stream_id == self._microphone_stream_id:
                self._stop_microphone_stream()
            return
        if packet.kind == PacketType.BYE:
            self._drop_client("Remote client disconnected")
            return

        if packet.kind == PacketType.KEYBOARD:
            sequence, modifiers, keys = unpack_keyboard(packet.payload)
            if not self._accept_sequence(sequence):
                return
            report = [1, 0, modifiers, 0, *keys]
            report[4:] += [0] * (10 - len(report))
            report.append(0)
            self.reportReady.emit(report)
            return
        if packet.kind == PacketType.MOUSE_ABS:
            sequence, buttons, x, y, wheel = unpack_mouse_abs(packet.payload)
            if not self._accept_sequence(sequence):
                return
            report = [
                2,
                0,
                buttons,
                x & 0xFF,
                x >> 8,
                y & 0xFF,
                y >> 8,
                wheel & 0xFF,
                0,
            ]
            self.reportReady.emit(report)
            return
        if packet.kind == PacketType.MOUSE_REL:
            sequence, buttons, dx, dy, wheel = unpack_mouse_rel(packet.payload)
            if not self._accept_sequence(sequence):
                return
            report = [
                7,
                0,
                buttons,
                dx & 0xFF,
                dy & 0xFF,
                wheel & 0xFF,
                0,
                0,
                0,
            ]
            self.reportReady.emit(report)
            return
        if packet.kind == PacketType.RELEASE_ALL:
            sequence = unpack_sequence(packet.payload)
            if self._accept_sequence(sequence):
                self._emit_release_all()

    def _accept_sequence(self, sequence: int) -> bool:
        if not sequence_is_newer(sequence, self.last_sequence):
            return False
        self.last_sequence = sequence
        return True

    def _emit_release_all(self) -> None:
        self.reportReady.emit([1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        self.reportReady.emit([2, 0, 0, 0, 0, 0, 0, 0, 0])
        self.reportReady.emit([7, 0, 0, 0, 0, 0, 0, 0, 0])

    def _drop_client(self, reason: str) -> None:
        peer_address = self.peer_address
        if not self.has_client or peer_address is None:
            return
        self._emit_release_all()
        self._clear_video_queue()
        self.video_rate.reset()
        self._last_sender_congestion = 0.0
        self._last_reported_bitrate_mbps = (
            self.video_rate.target_bps / 1_000_000.0
        )
        self._stop_microphone_stream()
        peer = f"{peer_address.toString()}:{self.peer_port}"
        self.peer_address = None
        self.peer_port = 0
        self.peer_connection_id = 0
        self.session = 0
        self.last_seen = 0.0
        self.last_sequence = None
        self.peer_capabilities = 0
        self._h264_recovery_pending = False
        self.clientChanged.emit(False, f"{reason}: {peer}")

    def _check_watchdog(self) -> None:
        if (
            self.has_client
            and time.monotonic() - self.last_seen > CONNECTION_TIMEOUT_SECONDS
        ):
            if self.socket is not None and self.socket.hasPendingDatagrams():
                self._schedule_datagram_read()
                return
            self._drop_client("Remote client timed out")


class RemoteClient(QObject):
    """UDP client with automatic authentication retry and latest-frame delivery."""

    connectionChanged = Signal(bool, str)
    h264FrameReady = Signal(bytes, object, bool)
    h264StreamInterrupted = Signal()
    sourceFormatChanged = Signal(int, int, int)
    rttChanged = Signal(float)
    packetLossChanged = Signal(float)
    audioPcmReady = Signal(object, object, bytes)
    audioSupportedChanged = Signal(bool)
    microphoneSupportedChanged = Signal(bool)
    microphoneStatusChanged = Signal(bool, str)
    errorOccurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.socket: QUdpSocket | None = None
        self.host_address: QHostAddress | None = None
        self.host_name = ""
        self.host_port = 0
        self.token = ""
        self.connection_id = 0
        self.session = 0
        self.sequence = 0
        self.host_capabilities = 0
        self.audio_downlink_enabled = True
        self.microphone_stream_id: int | None = None
        self.microphone_sequence = 0
        self.microphone_active = False
        self.microphone_start_pending = False
        self.last_seen = 0.0
        self.h264_reassembler = VideoReassembler()
        self._last_h264_completed_frame_id: int | None = None
        self.video_loss_tracker = VideoPacketLossTracker()
        self._loss_mode = ""
        self._clock_samples: deque[tuple[int, float]] = deque(maxlen=12)
        self._host_minus_client_ns: float | None = None
        self._latest_rtt_ms: float | None = None
        self._latest_frame_delay_ms: float | None = None
        self._last_keyframe_request = 0.0
        self._awaiting_h264_keyframe = False
        self.hello_timer = QTimer(self)
        self.hello_timer.setInterval(700)
        self.hello_timer.timeout.connect(self._send_hello)
        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.setInterval(500)
        self.heartbeat_timer.timeout.connect(self._send_heartbeat)
        self.watchdog = QTimer(self)
        self.watchdog.setInterval(500)
        self.watchdog.timeout.connect(self._check_watchdog)
        self._read_scheduled = False
        self.microphone_start_timer = QTimer(self)
        self.microphone_start_timer.setSingleShot(True)
        self.microphone_start_timer.setInterval(2000)
        self.microphone_start_timer.timeout.connect(self._microphone_start_timeout)

    @property
    def is_connected(self) -> bool:
        return self.session != 0

    @property
    def microphone_supported(self) -> bool:
        return bool(self.host_capabilities & CAPABILITY_MICROPHONE_UPLINK)

    @property
    def audio_supported(self) -> bool:
        return bool(self.host_capabilities & CAPABILITY_AUDIO_DOWNLINK)

    def set_audio_downlink_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self.audio_downlink_enabled == enabled:
            return
        self.audio_downlink_enabled = enabled
        if self.is_connected:
            self._send_heartbeat()

    def connect_to_host(self, host: str, port: int, token: str) -> bool:
        self.close(send_bye=True)
        address = resolve_address(host)
        if address is None:
            self.errorOccurred.emit(f"Cannot resolve remote host: {host}")
            return False
        if not token:
            self.errorOccurred.emit("Remote access token cannot be empty")
            return False
        socket = QUdpSocket(self)
        bind_address = (
            QHostAddress(QHostAddress.SpecialAddress.AnyIPv6)
            if address.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv6Protocol
            else QHostAddress(QHostAddress.SpecialAddress.AnyIPv4)
        )
        if not socket.bind(bind_address, 0):
            self.errorOccurred.emit(
                f"Cannot open the UDP client: {socket.errorString()}"
            )
            socket.deleteLater()
            return False
        socket.setSocketOption(
            QAbstractSocket.SocketOption.ReceiveBufferSizeSocketOption,
            8 * 1024 * 1024,
        )
        self.socket = socket
        self.host_address = address
        self.host_name = host
        self.host_port = int(port)
        self.token = token
        self.connection_id = secrets.randbits(32) or 1
        self._reset_metrics()
        socket.readyRead.connect(self._read_datagrams)
        self.hello_timer.start()
        self.watchdog.start()
        self._send_hello()
        self.connectionChanged.emit(False, f"Connecting to {host}:{port}…")
        return True

    def close(self, send_bye: bool = True) -> None:
        if send_bye and self.is_connected:
            self.stop_microphone("麦克风已关闭")
            self.release_all()
            self._send(pack_packet(PacketType.BYE, self.session))
        was_active = self.socket is not None or self.is_connected
        self.hello_timer.stop()
        self.heartbeat_timer.stop()
        self.watchdog.stop()
        self.microphone_start_timer.stop()
        socket = self.socket
        self.socket = None
        if socket is not None:
            socket.close()
            socket.deleteLater()
        self.host_address = None
        self.connection_id = 0
        self.session = 0
        self.sequence = 0
        self._reset_microphone_state("麦克风已关闭")
        self._set_host_capabilities(0)
        self.last_seen = 0.0
        self.h264_reassembler.clear()
        self._reset_metrics()
        if was_active:
            self.connectionChanged.emit(False, "Disconnected")

    def send_keyboard(self, modifiers: int, keys) -> None:
        if self.is_connected:
            self._send_control(
                pack_keyboard(self.session, self._next_sequence(), modifiers, keys)
            )

    def send_mouse_abs(self, buttons: int, x: int, y: int, wheel: int = 0) -> None:
        if self.is_connected:
            self._send_control(
                pack_mouse_abs(
                    self.session,
                    self._next_sequence(),
                    buttons,
                    x,
                    y,
                    wheel,
                )
            )

    def send_mouse_rel(
        self,
        buttons: int,
        dx: int,
        dy: int,
        wheel: int = 0,
    ) -> None:
        if self.is_connected:
            self._send_control(
                pack_mouse_rel(
                    self.session,
                    self._next_sequence(),
                    buttons,
                    dx,
                    dy,
                    wheel,
                )
            )

    def release_all(self) -> None:
        if self.is_connected:
            self._send_control(pack_release_all(self.session, self._next_sequence()))

    def request_keyframe(self) -> None:
        if not self.is_connected or not (
            self.host_capabilities & CAPABILITY_H264
        ):
            return
        now = time.monotonic()
        retry_seconds = 1.0 if self._awaiting_h264_keyframe else 0.5
        if now - self._last_keyframe_request < retry_seconds:
            return
        self._last_keyframe_request = now
        self._awaiting_h264_keyframe = True
        packet = pack_packet(PacketType.KEYFRAME_REQUEST, self.session)
        for _ in range(3):
            self._send(packet)

    def request_microphone_start(self) -> bool:
        if not self.is_connected:
            self.microphoneStatusChanged.emit(False, "尚未连接 Host")
            return False
        if not self.microphone_supported:
            self.microphoneStatusChanged.emit(False, "Host 不支持或未允许远程麦克风")
            return False
        if self.microphone_active or self.microphone_start_pending:
            return True
        self.microphone_stream_id = secrets.randbits(32) or 1
        self.microphone_sequence = 0
        self.microphone_active = False
        self.microphone_start_pending = True
        packet = pack_mic_start(self.session, self.microphone_stream_id)
        for _ in range(3):
            self._send(packet)
        self.microphone_start_timer.start()
        return True

    def send_microphone_pcm(self, pcm: bytes) -> None:
        if (
            not self.is_connected
            or not self.microphone_active
            or self.microphone_stream_id is None
        ):
            return
        self.microphone_sequence = (self.microphone_sequence + 1) & 0xFFFFFFFF
        try:
            packet = pack_mic_data(
                self.session,
                self.microphone_stream_id,
                self.microphone_sequence,
                time.monotonic_ns(),
                bytes(pcm),
            )
        except (TypeError, ValueError) as error:
            self.errorOccurred.emit(f"麦克风数据无效：{error}")
            self.stop_microphone("麦克风数据无效")
            return
        self._send(packet)

    def stop_microphone(self, message: str = "麦克风已关闭") -> None:
        stream_id = self.microphone_stream_id
        if self.is_connected and stream_id is not None:
            packet = pack_mic_stop(self.session, stream_id)
            for _ in range(3):
                self._send(packet)
        self._reset_microphone_state(message)

    def _next_sequence(self) -> int:
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        return self.sequence

    def _send(self, data: bytes) -> None:
        if self.socket is not None and self.host_address is not None:
            self.socket.writeDatagram(data, self.host_address, self.host_port)

    def _send_control(self, data: bytes) -> None:
        # Input datagrams are tiny. Repeating the same sequence three times
        # preserves UDP latency while making short clicks/keystrokes resilient
        # to isolated packet loss; the Host discards duplicate sequences.
        for _ in range(3):
            self._send(data)

    def _reset_microphone_state(self, message: str) -> None:
        was_active = self.microphone_active or self.microphone_start_pending
        self.microphone_start_timer.stop()
        self.microphone_stream_id = None
        self.microphone_sequence = 0
        self.microphone_active = False
        self.microphone_start_pending = False
        if was_active:
            self.microphoneStatusChanged.emit(False, message)

    def _set_host_capabilities(self, capabilities: int) -> None:
        old_supported = self.microphone_supported
        old_audio_supported = self.audio_supported
        self.host_capabilities = int(capabilities) & 0xFFFFFFFF
        new_supported = self.microphone_supported
        new_audio_supported = self.audio_supported
        if old_supported != new_supported:
            self.microphoneSupportedChanged.emit(new_supported)
        if old_audio_supported != new_audio_supported:
            self.audioSupportedChanged.emit(new_audio_supported)
        if not new_supported and (
            self.microphone_active or self.microphone_start_pending
        ):
            self.stop_microphone("Host 已关闭远程麦克风")

    def _microphone_start_timeout(self) -> None:
        if self.microphone_start_pending:
            self.stop_microphone("Host 未响应麦克风请求")

    def _send_hello(self) -> None:
        if self.socket is not None and not self.is_connected:
            try:
                self._send(pack_hello(self.token, self.connection_id))
            except ValueError as error:
                self.errorOccurred.emit(str(error))
                self.hello_timer.stop()

    def _send_heartbeat(self) -> None:
        if not self.is_connected:
            return
        self._send(pack_packet(PacketType.HEARTBEAT, self.session))
        self._send(pack_ping(PacketType.PING, self.session, time.monotonic_ns()))
        client_capabilities = (
            CAPABILITY_MICROPHONE_UPLINK
            | CAPABILITY_VIDEO_FEEDBACK
            | CAPABILITY_H264
        )
        if self.audio_downlink_enabled:
            client_capabilities |= CAPABILITY_AUDIO_DOWNLINK
        self._send(
            pack_capabilities(
                self.session,
                client_capabilities,
            )
        )
        self._send(pack_time_sync(self.session, time.monotonic_ns()))
        loss_percent = self.video_loss_tracker.percentage()
        self.packetLossChanged.emit(-1.0 if loss_percent is None else loss_percent)
        if self.host_capabilities & CAPABILITY_VIDEO_FEEDBACK:
            self._send(
                pack_video_feedback(
                    self.session,
                    self._latest_rtt_ms,
                    self._latest_frame_delay_ms,
                    loss_percent,
                )
            )
        if self._loss_mode == "h264" and self._awaiting_h264_keyframe:
            self.request_keyframe()

    def _read_datagrams(self) -> None:
        if self.socket is None:
            return
        received = 0
        while (
            self.socket.hasPendingDatagrams()
            and received < MAX_DATAGRAMS_PER_READ
        ):
            datagram = self.socket.receiveDatagram()
            received += 1
            if (
                datagram.senderAddress() != self.host_address
                or datagram.senderPort() != self.host_port
            ):
                continue
            try:
                packet = unpack_packet(_qbytearray_bytes(datagram.data()))
                self._handle_packet(packet)
            except ProtocolError as error:
                logger.debug(f"Discarding malformed host packet: {error}")
        if self.socket is not None and self.socket.hasPendingDatagrams():
            self._schedule_datagram_read()

    def _schedule_datagram_read(self) -> None:
        if self._read_scheduled:
            return
        self._read_scheduled = True
        QTimer.singleShot(0, self._continue_datagram_read)

    def _continue_datagram_read(self) -> None:
        self._read_scheduled = False
        self._read_datagrams()

    def _handle_packet(self, packet) -> None:
        if packet.kind == PacketType.ERROR:
            message = packet.payload.decode("utf-8", errors="replace")
            self.errorOccurred.emit(message)
            return
        if packet.kind == PacketType.WELCOME:
            width, height, max_fps = unpack_welcome(packet.payload)
            first_connection = self.session != packet.session
            self.session = packet.session
            self.last_seen = time.monotonic()
            self.hello_timer.stop()
            self.heartbeat_timer.start()
            if first_connection:
                self.sequence = 0
                self._reset_microphone_state("连接已更新，麦克风已关闭")
                self._set_host_capabilities(0)
                self.h264_reassembler.clear()
                self._reset_metrics()
                self.connectionChanged.emit(
                    True,
                    f"Connected to {self.host_name}:{self.host_port}",
                )
            self.sourceFormatChanged.emit(width, height, max_fps)
            self._send_heartbeat()
            return
        if not self.is_connected or packet.session != self.session:
            return
        self.last_seen = time.monotonic()
        if packet.kind == PacketType.CAPABILITIES:
            self._set_host_capabilities(unpack_capabilities(packet.payload))
            return
        if packet.kind == PacketType.MIC_STATUS:
            stream_id, accepted, message = unpack_mic_status(packet.payload)
            if stream_id != self.microphone_stream_id:
                return
            if accepted:
                was_active = self.microphone_active
                self.microphone_start_timer.stop()
                self.microphone_start_pending = False
                self.microphone_active = True
                if not was_active:
                    self.microphoneStatusChanged.emit(
                        True,
                        message or "麦克风已开启",
                    )
            else:
                self._reset_microphone_state(message or "Host 拒绝了麦克风请求")
            return
        if packet.kind == PacketType.PONG:
            sent_ns = unpack_ping(packet.payload)
            rtt_ms = max(0.0, (time.monotonic_ns() - sent_ns) / 1_000_000)
            self._latest_rtt_ms = rtt_ms
            self.rttChanged.emit(rtt_ms)
            return
        if packet.kind == PacketType.TIME_SYNC_REPLY:
            self._record_time_sync(packet.payload)
            return
        if packet.kind == PacketType.AUDIO_DATA:
            if not self.audio_downlink_enabled:
                return
            stream_id, sequence, _captured_ns, pcm = unpack_audio_data(packet.payload)
            self.audioPcmReady.emit(stream_id, sequence, pcm)
            return
        if packet.kind == PacketType.VIDEO_H264:
            (
                frame_id,
                packet_id,
                index,
                count,
                capture_timestamp_ns,
                keyframe,
                chunk,
            ) = unpack_h264_fragment(packet.payload)
            self._set_loss_mode("h264")
            self.video_loss_tracker.add(packet_id)
            in_progress = self.h264_reassembler.frame_id
            if (
                in_progress is not None
                and frame_id != in_progress
                and sequence_is_newer(frame_id, in_progress)
            ):
                self._interrupt_h264_stream()
            access_unit = self.h264_reassembler.add(
                frame_id,
                index,
                count,
                chunk,
            )
            if access_unit is not None:
                previous_frame_id = self._last_h264_completed_frame_id
                if previous_frame_id is not None:
                    expected_frame_id = (previous_frame_id + 1) & 0xFFFFFFFF
                    if frame_id != expected_frame_id:
                        if sequence_is_newer(frame_id, previous_frame_id):
                            self._interrupt_h264_stream()
                        else:
                            return
                self._last_h264_completed_frame_id = frame_id
                if keyframe:
                    self._awaiting_h264_keyframe = False
                elif self._awaiting_h264_keyframe:
                    return
                self.h264FrameReady.emit(
                    access_unit,
                    capture_timestamp_ns,
                    keyframe,
                )

    def _interrupt_h264_stream(self) -> None:
        if not self._awaiting_h264_keyframe:
            self.h264StreamInterrupted.emit()
        self.request_keyframe()

    def frame_delay_ms(
        self,
        capture_timestamp_ns: int,
        displayed_timestamp_ns: int | None = None,
    ) -> float | None:
        if capture_timestamp_ns <= 0 or self._host_minus_client_ns is None:
            return None
        displayed_ns = (
            time.monotonic_ns()
            if displayed_timestamp_ns is None
            else int(displayed_timestamp_ns)
        )
        delay_ns = displayed_ns - int(capture_timestamp_ns) + self._host_minus_client_ns
        if delay_ns < -100_000_000 or delay_ns > 60_000_000_000:
            return None
        delay_ms = max(0.0, delay_ns / 1_000_000)
        self._latest_frame_delay_ms = delay_ms
        return delay_ms

    def _record_time_sync(self, payload: bytes) -> None:
        client_sent_ns, host_received_ns, host_sent_ns = unpack_time_sync_reply(payload)
        client_received_ns = time.monotonic_ns()
        if client_received_ns < client_sent_ns or host_sent_ns < host_received_ns:
            return
        round_trip_ns = (client_received_ns - client_sent_ns) - (
            host_sent_ns - host_received_ns
        )
        if not 0 <= round_trip_ns <= 10_000_000_000:
            return
        host_minus_client_ns = (
            (host_received_ns - client_sent_ns) + (host_sent_ns - client_received_ns)
        ) / 2.0
        self._clock_samples.append((round_trip_ns, host_minus_client_ns))
        _, self._host_minus_client_ns = min(
            self._clock_samples,
            key=lambda sample: sample[0],
        )

    def _set_loss_mode(self, mode: str) -> None:
        if self._loss_mode == mode:
            return
        self.video_loss_tracker.clear()
        self._loss_mode = mode
        if mode != "h264":
            self.h264_reassembler.clear()
            self._last_h264_completed_frame_id = None

    def _reset_metrics(self) -> None:
        self.video_loss_tracker.clear()
        self._loss_mode = ""
        self._clock_samples.clear()
        self._host_minus_client_ns = None
        self._latest_rtt_ms = None
        self._latest_frame_delay_ms = None
        self._last_keyframe_request = 0.0
        self._awaiting_h264_keyframe = False
        self.h264_reassembler.clear()
        self._last_h264_completed_frame_id = None

    def _check_watchdog(self) -> None:
        if (
            self.is_connected
            and time.monotonic() - self.last_seen > CONNECTION_TIMEOUT_SECONDS
        ):
            if self.socket is not None and self.socket.hasPendingDatagrams():
                self._schedule_datagram_read()
                return
            self._reset_microphone_state("连接中断，麦克风已关闭")
            self._set_host_capabilities(0)
            self.session = 0
            self.sequence = 0
            self.connection_id = secrets.randbits(32) or 1
            self._reset_metrics()
            self.heartbeat_timer.stop()
            self.hello_timer.start()
            self.connectionChanged.emit(False, "Connection timed out; reconnecting…")
            self._send_hello()
