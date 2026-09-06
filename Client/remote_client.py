"""Standalone client for remotely controlling a Mini-KVM host."""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from collections import deque
from typing import ClassVar

import pythoncom
import pyWinhook as pyHook
import qdarktheme
import win32api
import win32con
import yaml
from d3d11_presenter import D3D11TexturePresenter
from loguru import logger
from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QIcon, QImage, QPainter
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from remote_audio import MicrophoneCapture, RemoteMicrophonePlayer
from remote_transport import LatestH264Decoder, RemoteClient

PATH = os.path.dirname(os.path.abspath(__file__))
ARGV_PATH = os.path.dirname(os.path.abspath(sys.argv[0]))
CLIENT_CONFIG_PATH = os.path.join(ARGV_PATH, "remote-client.yaml")


def format_network_status(
    network_ms: float | None,
    frame_ms: float | None,
    loss_percent: float | None,
    fps: float | None = None,
    bandwidth_mbps: float | None = None,
) -> str:
    def milliseconds(value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        return f"{max(0.0, value):.0f}"

    loss = (
        "--"
        if loss_percent is None or not math.isfinite(loss_percent)
        else f"{max(0.0, min(loss_percent, 100.0)):.1f}%"
    )
    def rate(value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        return f"{max(0.0, value):.1f}"

    return (
        f"ms: {milliseconds(network_ms)}  "
        f"ms frm: {milliseconds(frame_ms)}  "
        f"FPS: {rate(fps)}  "
        f"带宽: {rate(bandwidth_mbps)} Mbps  "
        f"loss: {loss}"
    )


def load_client_config() -> dict:
    defaults = {
        "host": "",
        "port": 48220,
        "token": "",
        "remember_token": True,
        "relative_mouse": False,
        "relative_mouse_speed": 1.0,
        "system_keyboard_hook": True,
        "remote_audio_enabled": True,
        "remote_audio_output_device": "Default",
        "remote_audio_buffer_ms": 40,
        "microphone_device": "Default",
        "microphone_capture_buffer_ms": 20,
    }
    try:
        with open(CLIENT_CONFIG_PATH, encoding="utf-8") as config_file:
            loaded = yaml.safe_load(config_file)
        if isinstance(loaded, dict):
            defaults.update(loaded)
    except (OSError, UnicodeError, yaml.YAMLError):
        pass
    return defaults


def save_client_config(config: dict) -> None:
    try:
        with open(CLIENT_CONFIG_PATH, "w", encoding="utf-8") as config_file:
            yaml.safe_dump(config, config_file, allow_unicode=True, sort_keys=False)
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        logger.warning(f"Could not save remote client settings: {error}")


class ConnectDialog(QDialog):
    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("连接 Mini-KVM Host")
        self.setMinimumWidth(440)

        self.host_edit = QLineEdit(str(config.get("host", "")))
        self.host_edit.setPlaceholderText("例如 100.123.128.39")
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(config.get("port", 48220)))
        self.token_edit = QLineEdit(str(config.get("token", "")))
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.remember_token = QCheckBox("在本机保存访问令牌")
        self.remember_token.setChecked(bool(config.get("remember_token", True)))
        self.show_token = QCheckBox("显示令牌")
        self.show_token.toggled.connect(
            lambda checked: self.token_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )

        form = QFormLayout()
        form.addRow("远程主机地址：", self.host_edit)
        form.addRow("UDP 端口：", self.port_spin)
        form.addRow("访问令牌：", self.token_edit)

        token_options = QHBoxLayout()
        token_options.addWidget(self.remember_token)
        token_options.addStretch(1)
        token_options.addWidget(self.show_token)

        note = QLabel("请通过 Tailscale/WireGuard 使用；本协议本身不提供公网传输加密。")
        note.setWordWrap(True)
        note.setStyleSheet("color: #d8a657;")

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(token_options)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def _accept_if_valid(self) -> None:
        if not self.host_edit.text().strip():
            QMessageBox.warning(self, "连接设置", "请输入远程主机地址。")
            return
        if not self.token_edit.text():
            QMessageBox.warning(self, "连接设置", "请输入主机显示的访问令牌。")
            return
        self.accept()

    def values(self) -> tuple[str, int, str, bool]:
        return (
            self.host_edit.text().strip(),
            self.port_spin.value(),
            self.token_edit.text(),
            self.remember_token.isChecked(),
        )


def bounded_microphone_buffer_ms(value) -> int:
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        milliseconds = 20
    return max(10, min(milliseconds, 100))


def bounded_remote_audio_buffer_ms(value) -> int:
    try:
        milliseconds = int(value)
    except (TypeError, ValueError):
        milliseconds = 40
    return max(20, min(milliseconds, 200))


class RemoteAudioSettingsDialog(QDialog):
    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("远程声音设置")
        self.setMinimumWidth(440)

        configured_device = str(
            config.get("remote_audio_output_device", "Default")
        ).strip()
        configured_device = configured_device or "Default"
        self.device_combo = QComboBox(self)
        self.device_combo.addItem("系统默认扬声器", "Default")
        known_names = {"default"}
        for device in QMediaDevices.audioOutputs():
            description = str(device.description()).strip()
            folded = description.casefold()
            if not description or folded in known_names:
                continue
            known_names.add(folded)
            self.device_combo.addItem(description, description)
        configured_index = self.device_combo.findData(configured_device)
        if configured_index < 0:
            self.device_combo.addItem(
                f"{configured_device}（当前不可用）",
                configured_device,
            )
            configured_index = self.device_combo.count() - 1
        self.device_combo.setCurrentIndex(configured_index)

        self.buffer_spin = QSpinBox(self)
        self.buffer_spin.setRange(20, 200)
        self.buffer_spin.setSingleStep(10)
        self.buffer_spin.setSuffix(" ms")
        self.buffer_spin.setValue(
            bounded_remote_audio_buffer_ms(config.get("remote_audio_buffer_ms", 40))
        )

        form = QFormLayout()
        form.addRow("播放设备：", self.device_combo)
        form.addRow("播放缓冲：", self.buffer_spin)
        note = QLabel("播放 Host 采集到的被控设备声音。", self)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, int]:
        return str(self.device_combo.currentData()), self.buffer_spin.value()


class MicrophoneSettingsDialog(QDialog):
    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("麦克风设置")
        self.setMinimumWidth(440)

        configured_device = str(config.get("microphone_device", "Default")).strip()
        configured_device = configured_device or "Default"
        self.device_combo = QComboBox(self)
        self.device_combo.addItem("系统默认麦克风", "Default")
        known_names = {"default"}
        for device in QMediaDevices.audioInputs():
            description = str(device.description()).strip()
            folded = description.casefold()
            if not description or folded in known_names:
                continue
            known_names.add(folded)
            self.device_combo.addItem(description, description)

        configured_index = self.device_combo.findData(configured_device)
        if configured_index < 0:
            self.device_combo.addItem(
                f"{configured_device}（当前不可用）",
                configured_device,
            )
            configured_index = self.device_combo.count() - 1
        self.device_combo.setCurrentIndex(configured_index)

        self.buffer_spin = QSpinBox(self)
        self.buffer_spin.setRange(10, 100)
        self.buffer_spin.setSingleStep(10)
        self.buffer_spin.setSuffix(" ms")
        self.buffer_spin.setValue(
            bounded_microphone_buffer_ms(
                config.get("microphone_capture_buffer_ms", 20)
            )
        )

        form = QFormLayout()
        form.addRow("输入设备：", self.device_combo)
        form.addRow("采集缓冲：", self.buffer_spin)

        note = QLabel(
            "麦克风默认关闭。启用后，本机麦克风声音会发送到远程 Host。\n"
            "Host 的输出设备需要连接到被控设备的麦克风输入。",
            self,
        )
        note.setWordWrap(True)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, int]:
        return str(self.device_combo.currentData()), self.buffer_spin.value()


class StatusButton(QPushButton):
    """Status-bar icon button matching the main Mini-KVM window."""

    def __init__(self, icon_name: str, tooltip: str, parent=None):
        super().__init__(parent)
        self.set_icon(icon_name)
        self.setIconSize(QSize(18, 18))
        self.setToolTip(tooltip)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def set_icon(self, icon_name: str) -> None:
        self.setIcon(QIcon(os.path.join(PATH, "icons", "24_dark", f"{icon_name}.png")))


class RemoteVideoWidget(QWidget):
    pointerMoved = Signal(float, float)
    pointerPositionChanged = Signal(int, int)
    pointerEntered = Signal()
    pointerLeft = Signal()
    buttonChanged = Signal(int, bool, float, float)
    wheelMoved = Signal(int, float, float)
    captureRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.image = QImage()
        self.source_size = QSize()
        self.d3d_active = False
        self.message = "未连接"

    @property
    def is_ready(self) -> bool:
        return self.d3d_active or not self.image.isNull()

    def set_frame(self, image: QImage) -> None:
        self.image = QImage(image)
        self.source_size = image.size()
        self.d3d_active = False
        self.message = ""
        self.update()

    def set_d3d_frame_size(self, width: int, height: int) -> None:
        self.image = QImage()
        self.source_size = QSize(width, height)
        self.d3d_active = True
        self.message = ""

    def clear_frame(self, message: str = "未连接") -> None:
        self.image = QImage()
        self.source_size = QSize()
        self.d3d_active = False
        self.message = message
        self.update()

    def content_rect(self) -> QRectF:
        if self.source_size.isEmpty() or self.width() <= 0 or self.height() <= 0:
            return QRectF(self.rect())
        image_ratio = self.source_size.width() / self.source_size.height()
        widget_ratio = self.width() / self.height()
        if widget_ratio > image_ratio:
            height = float(self.height())
            width = height * image_ratio
            return QRectF((self.width() - width) / 2, 0, width, height)
        width = float(self.width())
        height = width / image_ratio
        return QRectF(0, (self.height() - height) / 2, width, height)

    def normalized_position(self, position) -> tuple[float, float]:
        content = self.content_rect()
        if content.width() <= 0 or content.height() <= 0:
            return 0.5, 0.5
        x = (position.x() - content.left()) / content.width()
        y = (position.y() - content.top()) / content.height()
        return max(0.0, min(x, 1.0)), max(0.0, min(y, 1.0))

    @staticmethod
    def button_mask(button) -> int:
        return {
            Qt.MouseButton.LeftButton: 1,
            Qt.MouseButton.RightButton: 2,
            Qt.MouseButton.MiddleButton: 4,
            Qt.MouseButton.XButton1: 8,
            Qt.MouseButton.XButton2: 16,
        }.get(button, 0)

    def paintEvent(self, _event) -> None:
        if self.d3d_active:
            return
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if not self.image.isNull():
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawImage(self.content_rect(), self.image)
        elif self.message:
            painter.setPen(Qt.GlobalColor.lightGray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.message)

    def mouseMoveEvent(self, event) -> None:
        position = event.position()
        self.pointerPositionChanged.emit(round(position.x()), round(position.y()))
        x, y = self.normalized_position(position)
        self.pointerMoved.emit(x, y)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        x, y = self.normalized_position(event.position())
        self.buttonChanged.emit(self.button_mask(event.button()), True, x, y)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        x, y = self.normalized_position(event.position())
        self.buttonChanged.emit(self.button_mask(event.button()), False, x, y)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.captureRequested.emit()
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event) -> None:
        x, y = self.normalized_position(event.position())
        steps = max(-127, min(round(event.angleDelta().y() / 120), 127))
        if steps:
            self.wheelMoved.emit(steps, x, y)
        event.accept()

    def leaveEvent(self, event) -> None:
        self.pointerLeft.emit()
        super().leaveEvent(event)

    def enterEvent(self, event) -> None:
        self.pointerEntered.emit()
        super().enterEvent(event)


class RemoteClientWindow(QMainWindow):
    fullscreen_hotspot_width = 200
    fullscreen_hotspot_height = 60

    code_remap: ClassVar[dict[str, int]] = {
        "Rcontrol": 0x011D,
        "Rmenu": 0x0138,
        "Lwin": 0x015B,
        "Rwin": 0x015C,
    }
    modifier_usages: ClassVar[dict[int, int]] = {
        0xE0: 1,
        0xE1: 2,
        0xE2: 4,
        0xE3: 8,
        0xE4: 16,
        0xE5: 32,
        0xE6: 64,
        0xE7: 128,
    }

    def __init__(self, initial_connection=None):
        super().__init__()
        self.setWindowTitle("Mini-KVM Remote Client")
        self.resize(1100, 700)
        self.setWindowIcon(QIcon(os.path.join(PATH, "icons", "icon.ico")))
        self.config = load_client_config()
        self.keyboard_map = self._load_keyboard_map()
        self.connection_generation = 0

        self.video = RemoteVideoWidget(self)
        self.setCentralWidget(self.video)
        self.video.pointerPositionChanged.connect(self._fullscreen_pointer_moved)
        self.video.pointerMoved.connect(self._pointer_moved)
        self.video.pointerEntered.connect(self._video_pointer_entered)
        self.video.pointerLeft.connect(self._video_pointer_left)
        self.video.buttonChanged.connect(self._button_changed)
        self.video.wheelMoved.connect(self._wheel_moved)
        self.video.captureRequested.connect(self.capture_input)

        self.client = RemoteClient(self)
        self.client.connectionChanged.connect(self._connection_changed)
        self.client.h264FrameReady.connect(self._h264_received)
        self.client.sourceFormatChanged.connect(self._source_format_changed)
        self.client.rttChanged.connect(self._rtt_changed)
        self.client.packetLossChanged.connect(self._packet_loss_changed)
        self.client.audioPcmReady.connect(self._remote_audio_pcm_received)
        self.client.audioSupportedChanged.connect(self._audio_supported_changed)
        self.client.microphoneSupportedChanged.connect(
            self._microphone_supported_changed
        )
        self.client.microphoneStatusChanged.connect(self._microphone_status_changed)
        self.client.errorOccurred.connect(self._network_error)
        self.client.set_audio_downlink_enabled(
            bool(self.config.get("remote_audio_enabled", True))
        )

        self.remote_audio_player = RemoteMicrophonePlayer(self)
        self.remote_audio_player.errorOccurred.connect(self._remote_audio_error)

        self.microphone_capture = MicrophoneCapture(self)
        self.microphone_capture.pcmReady.connect(self.client.send_microphone_pcm)
        self.microphone_capture.errorOccurred.connect(
            self._microphone_capture_error
        )

        self.h264_decoder = LatestH264Decoder(self)
        self.h264_decoder.frameAvailable.connect(self._frame_available)
        self.h264_decoder.decodingError.connect(
            lambda message: logger.warning(message)
        )
        self.d3d11_presenter: D3D11TexturePresenter | None = None
        self._d3d11_attempted = False
        self.h264_decoder.keyframeRequired.connect(self.client.request_keyframe)
        self.client.h264StreamInterrupted.connect(self.h264_decoder.clear)
        self.h264_decoder.start()

        self.input_captured = False
        self.relative_mouse = bool(self.config.get("relative_mouse", False))
        self.relative_speed = float(self.config.get("relative_mouse_speed", 1.0))
        self.system_keyboard_hook = bool(self.config.get("system_keyboard_hook", True))
        self.keyboard_modifiers = 0
        self.pressed_keys: list[int] = []
        self.mouse_buttons = 0
        self.last_x = 0x3FFF
        self.last_y = 0x3FFF
        self.pending_mouse = False
        self.relative_dx = 0.0
        self.relative_dy = 0.0
        self.rtt_ms: float | None = None
        self.frame_delay_ms: float | None = None
        self.encode_delay_ms: float | None = None
        self.send_delay_ms: float | None = None
        self.decode_delay_ms: float | None = None
        self.display_delay_ms: float | None = None
        self.loss_percent: float | None = None
        self.source_width = 0
        self.source_height = 0
        self.negotiated_fps = 0
        self.frame_times = deque(maxlen=120)
        self._bandwidth_sample_time = time.monotonic()
        self._bandwidth_sample_bytes = self.client.received_bytes
        self.last_frame_received = 0.0
        self.video_recovery_active = False
        self.hook_active = False
        self.hook_pressed_keys: set[int] = set()
        self._local_screenshot_trigger = False
        self.hook_manager = pyHook.HookManager()
        self.hook_manager.KeyDown = self._hook_keyboard_down_event
        self.hook_manager.KeyUp = self._hook_keyboard_up_event
        self.pythoncom_timer = QTimer(self)
        self.pythoncom_timer.setInterval(5)
        self.pythoncom_timer.timeout.connect(pythoncom.PumpWaitingMessages)

        self.mouse_timer = QTimer(self)
        self.mouse_timer.setInterval(8)
        self.mouse_timer.timeout.connect(self._flush_mouse)
        self.mouse_timer.start()
        self.state_timer = QTimer(self)
        self.state_timer.setInterval(100)
        self.state_timer.timeout.connect(self._repeat_input_state)
        self.state_timer.start()
        self.video_watchdog = QTimer(self)
        self.video_watchdog.setInterval(500)
        self.video_watchdog.timeout.connect(self._check_video_freshness)
        self.video_watchdog.start()
        self.fullscreen_hotspot_timer = QTimer(self)
        self.fullscreen_hotspot_timer.setSingleShot(True)
        self.fullscreen_hotspot_timer.setInterval(500)
        self.fullscreen_hotspot_timer.timeout.connect(
            self._show_fullscreen_hotspot
        )
        self.fullscreen_hotspot_target = ""
        self.fullscreen_auto_capture_pending = False

        self._build_menus()
        self._build_status_buttons()
        self.statusBar().showMessage("未连接")

        if initial_connection and initial_connection[0]:
            QTimer.singleShot(0, lambda: self.connect_to(*initial_connection))
        else:
            QTimer.singleShot(0, self.show_connect_dialog)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._d3d11_attempted:
            return
        self._d3d11_attempted = True
        try:
            presenter = D3D11TexturePresenter(int(self.video.winId()))
        except RuntimeError as error:
            logger.info(f"D3D11 零拷贝不可用，使用兼容显示：{error}")
            return
        self.d3d11_presenter = presenter
        self.h264_decoder.set_texture_presenter(presenter)

    def _load_keyboard_map(self) -> dict[int, int]:
        candidates = (
            os.path.join(PATH, "data", "keyboard_scancode2hid.yml"),
            os.path.join(PATH, "Data", "keyboard_scancode2hid.yml"),
        )
        for filename in candidates:
            try:
                with open(filename, encoding="utf-8") as map_file:
                    loaded = yaml.safe_load(map_file)
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, UnicodeError, yaml.YAMLError):
                continue
        raise RuntimeError("keyboard_scancode2hid.yml could not be loaded")

    def _build_menus(self) -> None:
        connection_menu = self.menuBar().addMenu("连接")
        connect_action = QAction("连接到远程主机…", self)
        disconnect_action = QAction("断开", self)
        exit_action = QAction("退出", self)
        connect_action.triggered.connect(self.show_connect_dialog)
        disconnect_action.triggered.connect(self.disconnect_from_host)
        exit_action.triggered.connect(self.close)
        connection_menu.addAction(connect_action)
        connection_menu.addAction(disconnect_action)
        connection_menu.addSeparator()
        connection_menu.addAction(exit_action)

        input_menu = self.menuBar().addMenu("输入")
        capture_action = QAction("捕获键盘鼠标", self)
        release_action = QAction("释放键盘鼠标（右 Alt）", self)
        self.relative_action = QAction("相对鼠标", self)
        self.relative_action.setCheckable(True)
        self.relative_action.setChecked(self.relative_mouse)
        capture_action.triggered.connect(self.capture_input)
        release_action.triggered.connect(self.release_input)
        self.relative_action.toggled.connect(self._set_relative_mouse)
        input_menu.addAction(capture_action)
        input_menu.addAction(release_action)
        input_menu.addSeparator()
        input_menu.addAction(self.relative_action)

        video_menu = self.menuBar().addMenu("画面")
        fullscreen_action = QAction("全屏（F11）", self)
        fullscreen_action.triggered.connect(self.toggle_fullscreen)
        video_menu.addAction(fullscreen_action)

        audio_menu = self.menuBar().addMenu("音频")
        self.remote_audio_action = QAction("播放远程声音", self)
        self.remote_audio_action.setCheckable(True)
        self.remote_audio_action.setChecked(
            bool(self.config.get("remote_audio_enabled", True))
        )
        self.remote_audio_action.toggled.connect(self._toggle_remote_audio)
        remote_audio_settings_action = QAction("远程声音设置…", self)
        remote_audio_settings_action.triggered.connect(
            self.show_remote_audio_settings
        )
        self.microphone_action = QAction("发送本机麦克风", self)
        self.microphone_action.setCheckable(True)
        self.microphone_action.setChecked(False)
        self.microphone_action.setEnabled(False)
        self.microphone_action.setToolTip("连接且 Host 允许后可手动启用")
        microphone_settings_action = QAction("麦克风设置…", self)
        self.microphone_action.toggled.connect(self._toggle_microphone)
        microphone_settings_action.triggered.connect(
            self.show_microphone_settings
        )
        audio_menu.addAction(self.remote_audio_action)
        audio_menu.addAction(remote_audio_settings_action)
        audio_menu.addSeparator()
        audio_menu.addAction(self.microphone_action)
        audio_menu.addAction(microphone_settings_action)

    def _build_status_buttons(self) -> None:
        self.microphone_status_label = QLabel("MIC: 关", self)
        self.microphone_status_label.setMinimumWidth(66)
        self.microphone_status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.microphone_status_label.setToolTip(
            "本机麦克风未发送；可在“音频”菜单中手动开启"
        )
        self.network_status_label = QLabel(
            format_network_status(None, None, None),
            self,
        )
        self.network_status_label.setMinimumWidth(225)
        self.network_status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.network_status_label.setToolTip(
            "ms：网络往返延迟\n"
            "ms frm：从主机采集到客户端显示的帧延迟\n"
            "FPS：最近 1 秒实际呈现的视频帧数\n"
            "带宽：实际接收速率，含视频、音频和丢包保护；"
            "不含 IP/UDP 头及 Tailscale 封装，不代表可用带宽\n"
            "loss：最近 5 秒的视频 UDP 丢包率（旧版主机按视频帧估算）"
        )
        self.status_lock_button = StatusButton("lock", "锁定被控设备", self)
        self.status_screenshot_button = StatusButton("capture", "本机截图", self)
        self.status_hook_button = StatusButton("hook-off", "系统键盘钩子", self)
        self.status_keyboard_button = StatusButton(
            "keyboard-off", "释放全部键盘按键", self
        )
        self.status_mouse_button = StatusButton("mouse-off", "捕获/释放键盘鼠标", self)
        self.status_video_button = StatusButton("video-off", "连接设置", self)
        self.status_fullscreen_button = StatusButton("fullscreen", "全屏", self)

        self.statusBar().setStyleSheet("padding: 0px;")
        self.statusBar().addPermanentWidget(self.microphone_status_label)
        self.statusBar().addPermanentWidget(self.network_status_label)
        for button in (
            self.status_lock_button,
            self.status_screenshot_button,
            self.status_hook_button,
            self.status_keyboard_button,
            self.status_mouse_button,
            self.status_video_button,
            self.status_fullscreen_button,
        ):
            self.statusBar().addPermanentWidget(button)

        self.status_lock_button.clicked.connect(self.lock_remote_screen)
        self.status_screenshot_button.clicked.connect(self.capture_screenshot)
        self.status_hook_button.clicked.connect(self.toggle_keyboard_hook)
        self.status_keyboard_button.clicked.connect(self.reset_remote_keyboard)
        self.status_mouse_button.clicked.connect(self.toggle_input_capture)
        self.status_video_button.clicked.connect(self.show_connect_dialog)
        self.status_fullscreen_button.clicked.connect(self.toggle_fullscreen)
        self._refresh_status_buttons()

    def _refresh_status_buttons(self) -> None:
        connected = self.client.is_connected
        video_ready = connected and self.video.is_ready
        hook_shown_enabled = (
            self.hook_active if self.input_captured else self.system_keyboard_hook
        )
        self.status_hook_button.set_icon("hook" if hook_shown_enabled else "hook-off")
        self.status_keyboard_button.set_icon(
            "keyboard" if connected else "keyboard-off"
        )
        self.status_mouse_button.set_icon(
            "mouse" if self.input_captured else "mouse-off"
        )
        self.status_video_button.set_icon("video" if video_ready else "video-off")
        self.status_lock_button.setEnabled(connected)
        self.status_keyboard_button.setEnabled(connected)
        self.status_mouse_button.setEnabled(video_ready)
        self.microphone_action.setEnabled(
            connected and self.client.microphone_supported
        )

    def _set_microphone_action_checked(self, checked: bool) -> None:
        self.microphone_action.blockSignals(True)
        self.microphone_action.setChecked(bool(checked))
        self.microphone_action.blockSignals(False)

    def show_remote_audio_settings(self) -> None:
        dialog = RemoteAudioSettingsDialog(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        was_active = self.remote_audio_player.active
        self.remote_audio_player.stop()
        device_name, buffer_ms = dialog.values()
        self.config["remote_audio_output_device"] = device_name
        self.config["remote_audio_buffer_ms"] = buffer_ms
        save_client_config(self.config)
        if was_active and self.remote_audio_action.isChecked():
            self._start_remote_audio()

    def _toggle_remote_audio(self, enabled: bool) -> None:
        self.config["remote_audio_enabled"] = bool(enabled)
        save_client_config(self.config)
        self.client.set_audio_downlink_enabled(enabled)
        if enabled and self.client.is_connected and self.client.audio_supported:
            self._start_remote_audio()
        else:
            self.remote_audio_player.stop()

    def _start_remote_audio(self) -> None:
        if self.remote_audio_player.active:
            return
        ok, message = self.remote_audio_player.start(
            str(self.config.get("remote_audio_output_device", "Default")),
            bounded_remote_audio_buffer_ms(
                self.config.get("remote_audio_buffer_ms", 40)
            ),
        )
        if ok:
            self.statusBar().showMessage("远程声音已开启", 3000)
        else:
            self.statusBar().showMessage(f"远程声音无法播放：{message}", 5000)

    def _audio_supported_changed(self, supported: bool) -> None:
        if supported and self.remote_audio_action.isChecked():
            self._start_remote_audio()
        else:
            self.remote_audio_player.stop()

    def _remote_audio_pcm_received(
        self,
        stream_id: int,
        sequence: int,
        pcm: bytes,
    ) -> None:
        self.remote_audio_player.push_packet(stream_id, sequence, pcm)

    def _remote_audio_error(self, message: str) -> None:
        logger.warning(f"Remote audio: {message}")
        self.statusBar().showMessage(f"远程声音错误：{message}", 5000)

    def _set_microphone_label(self, state: str, message: str = "") -> None:
        if state == "on":
            text = "MIC: 开"
            color = "#7bc275"
        elif state == "pending":
            text = "MIC: 请求中"
            color = "#d8a657"
        else:
            text = "MIC: 关"
            color = "#aaaaaa"
        self.microphone_status_label.setText(text)
        self.microphone_status_label.setStyleSheet(f"color: {color};")
        self.microphone_status_label.setToolTip(
            message or "本机麦克风未发送；可在“音频”菜单中手动开启"
        )

    def show_microphone_settings(self) -> None:
        dialog = MicrophoneSettingsDialog(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        was_enabled = self.microphone_action.isChecked()
        if was_enabled:
            self._stop_microphone("正在应用麦克风设置")
        device_name, buffer_ms = dialog.values()
        self.config["microphone_device"] = device_name
        self.config["microphone_capture_buffer_ms"] = buffer_ms
        save_client_config(self.config)
        if was_enabled and self.client.is_connected and self.client.microphone_supported:
            self._set_microphone_action_checked(True)
            self._toggle_microphone(True)

    def _toggle_microphone(self, enabled: bool) -> None:
        if not enabled:
            self._stop_microphone("麦克风已关闭")
            return
        if not self.client.is_connected:
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", "尚未连接 Host")
            self.statusBar().showMessage("尚未连接 Host，无法发送麦克风", 4000)
            return
        if not self.client.microphone_supported:
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", "Host 未允许远程麦克风")
            self.statusBar().showMessage("Host 不支持或未允许远程麦克风", 4000)
            return
        self._set_microphone_label("pending", "正在等待 Host 开启麦克风输出")
        if not self.client.request_microphone_start():
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", "麦克风请求发送失败")

    def _stop_microphone(self, message: str) -> None:
        self.microphone_capture.stop()
        self.client.stop_microphone(message)
        self._set_microphone_action_checked(False)
        self._set_microphone_label("off", message)

    def _microphone_supported_changed(self, supported: bool) -> None:
        self.microphone_action.setEnabled(self.client.is_connected and supported)
        if supported:
            self.microphone_action.setToolTip("将本机麦克风发送到 Host")
            return
        self.microphone_capture.stop()
        self._set_microphone_action_checked(False)
        self._set_microphone_label("off", "Host 不支持或未允许远程麦克风")
        self.microphone_action.setToolTip("Host 不支持或未允许远程麦克风")

    def _microphone_status_changed(self, active: bool, message: str) -> None:
        if not active:
            self.microphone_capture.stop()
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", message)
            if message:
                self.statusBar().showMessage(message, 4000)
            return
        if not self.microphone_action.isChecked():
            self.client.stop_microphone("麦克风已关闭")
            return
        ok, capture_message = self.microphone_capture.start(
            str(self.config.get("microphone_device", "Default")),
            bounded_microphone_buffer_ms(
                self.config.get("microphone_capture_buffer_ms", 20)
            ),
        )
        if not ok:
            # MicrophoneCapture also emits errorOccurred, whose handler closes
            # the accepted network stream.
            return
        self._set_microphone_label("on", capture_message)
        self.statusBar().showMessage("本机麦克风正在发送", 4000)

    def _microphone_capture_error(self, message: str) -> None:
        logger.warning(f"Remote microphone: {message}")
        self.microphone_capture.stop()
        if self.client.microphone_active or self.client.microphone_start_pending:
            self.client.stop_microphone(message)
        else:
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", message)
        self.statusBar().showMessage(message, 5000)

    def show_connect_dialog(self) -> None:
        dialog = ConnectDialog(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        host, port, token, remember_token = dialog.values()
        self.config.update(
            {
                "host": host,
                "port": port,
                "token": token if remember_token else "",
                "remember_token": remember_token,
            }
        )
        save_client_config(self.config)
        self.connect_to(host, port, token)

    def connect_to(self, host: str, port: int, token: str) -> None:
        self.remote_audio_player.stop()
        self._stop_microphone("连接已切换，麦克风已关闭")
        self.release_input()
        self.connection_generation += 1
        self.h264_decoder.clear()
        self.frame_times.clear()
        self.last_frame_received = 0.0
        self.video_recovery_active = False
        self._reset_network_metrics()
        self.video.clear_frame("正在连接…")
        self._refresh_status_buttons()
        if not self.client.connect_to_host(host, int(port), token):
            self.video.clear_frame("连接失败")
            self._refresh_status_buttons()

    def disconnect_from_host(self) -> None:
        self._stop_microphone("麦克风已关闭")
        self.release_input()
        self.client.close()
        self.video.clear_frame()
        self._refresh_status_buttons()

    def _connection_changed(self, connected: bool, message: str) -> None:
        self.statusBar().showMessage(message)
        if connected:
            if not self.video.is_ready:
                self.video.clear_frame("已连接，等待远程画面…")
        else:
            self.remote_audio_player.stop()
            self.connection_generation += 1
            self.microphone_capture.stop()
            self._set_microphone_action_checked(False)
            self._set_microphone_label("off", "连接中断，麦克风已关闭")
            self.release_input()
            self.h264_decoder.clear()
            self.frame_times.clear()
            self.last_frame_received = 0.0
            self.video_recovery_active = False
            self._reset_network_metrics()
            self.video.clear_frame(message)
        self._update_title()
        self._refresh_status_buttons()

    def _network_error(self, message: str) -> None:
        logger.warning(f"Remote client: {message}")
        self.statusBar().showMessage(message, 5000)

    def _source_format_changed(self, width: int, height: int, fps: int) -> None:
        self.source_width = width
        self.source_height = height
        self.negotiated_fps = fps
        self._update_title()

    def _h264_received(
        self,
        access_unit: bytes,
        capture_timestamp_ns: int,
        encoded_timestamp_ns: int,
        received_timestamp_ns: int,
        keyframe: bool,
    ) -> None:
        self.last_frame_received = time.monotonic()
        if self.video_recovery_active:
            self.video_recovery_active = False
            self.statusBar().showMessage("视频流已恢复", 2000)
        self.h264_decoder.submit(
            access_unit,
            self.connection_generation,
            capture_timestamp_ns,
            keyframe,
            encoded_timestamp_ns,
            received_timestamp_ns,
        )

    def _frame_available(self) -> None:
        latest = self.h264_decoder.take_latest_frame()
        if latest is None:
            return
        (
            image,
            generation,
            capture_timestamp_ns,
            displayed_timestamp_ns,
            width,
            height,
            backend,
            encoded_timestamp_ns,
            received_timestamp_ns,
            decoded_timestamp_ns,
        ) = latest
        if generation != self.connection_generation or not self.client.is_connected:
            return
        self.source_width = width
        self.source_height = height
        if backend == "d3d11":
            self.video.set_d3d_frame_size(width, height)
        elif image is not None:
            self.video.set_frame(image)
            displayed_timestamp_ns = time.monotonic_ns()
        measured_delay = self.client.frame_delay_ms(
            capture_timestamp_ns,
            displayed_timestamp_ns,
        )
        if measured_delay is not None:
            self.frame_delay_ms = self._smooth_delay(
                self.frame_delay_ms,
                measured_delay,
            )
        stage_values = self.client.video_stage_delays_ms(
            capture_timestamp_ns,
            encoded_timestamp_ns,
            received_timestamp_ns,
            decoded_timestamp_ns,
            displayed_timestamp_ns,
        )
        for attribute, sample in zip(
            (
                "encode_delay_ms",
                "send_delay_ms",
                "decode_delay_ms",
                "display_delay_ms",
            ),
            stage_values,
            strict=True,
        ):
            if sample is not None:
                setattr(
                    self,
                    attribute,
                    self._smooth_delay(getattr(self, attribute), sample),
                )
        self.frame_times.append(time.monotonic())
        self._update_title()
        self._refresh_status_buttons()

    def _rtt_changed(self, rtt_ms: float) -> None:
        self.rtt_ms = rtt_ms
        self._update_title()

    def _packet_loss_changed(self, loss_percent: float) -> None:
        self.loss_percent = None if loss_percent < 0 else loss_percent

    @staticmethod
    def _smooth_delay(current: float | None, sample: float) -> float:
        return sample if current is None else current * 0.75 + sample * 0.25

    def _check_video_freshness(self) -> None:
        now = time.monotonic()
        if (
            self.client.is_connected
            and self.last_frame_received
            and now - self.last_frame_received > 2.0
            and self.video.is_ready
            and not self.video_recovery_active
        ):
            self.release_input()
            self.h264_decoder.clear()
            self.client.request_keyframe()
            self.video_recovery_active = True
            # Preserve the last good frame while a fresh IDR is requested.
            # Clearing it after only two seconds made brief packet loss look
            # like a complete video-source disconnect and repeatedly reset
            # the decoder during recovery.
            self.statusBar().showMessage("视频流暂时停顿，正在请求关键帧恢复…")
        self._update_network_status()

    def _reset_network_metrics(self) -> None:
        self._bandwidth_sample_time = time.monotonic()
        self._bandwidth_sample_bytes = self.client.received_bytes
        self.rtt_ms = None
        self.frame_delay_ms = None
        self.encode_delay_ms = None
        self.send_delay_ms = None
        self.decode_delay_ms = None
        self.display_delay_ms = None
        self.loss_percent = None
        if hasattr(self, "network_status_label"):
            self._update_network_status()

    def _update_network_status(self) -> None:
        now = time.monotonic()
        elapsed = now - self._bandwidth_sample_time
        received_bytes = self.client.received_bytes
        bandwidth_mbps = (
            max(0, received_bytes - self._bandwidth_sample_bytes) * 8 / elapsed / 1_000_000
            if elapsed > 0 else 0.0
        )
        self._bandwidth_sample_time = now
        self._bandwidth_sample_bytes = received_bytes
        connected = self.client.is_connected
        self.network_status_label.setText(
            format_network_status(
                self.rtt_ms,
                self.frame_delay_ms,
                self.loss_percent,
                self._measured_fps() if connected else None,
                bandwidth_mbps if connected else None,
            )
        )

    def _measured_fps(self) -> float:
        now = time.monotonic()
        return float(sum(now - 1.0 < timestamp <= now for timestamp in self.frame_times))

    def _update_title(self) -> None:
        if not self.client.is_connected:
            self.setWindowTitle("Mini-KVM Remote Client - 未连接")
            return
        resolution = (
            f"{self.source_width}x{self.source_height}"
            if self.source_width and self.source_height
            else "等待视频"
        )
        self.setWindowTitle(f"Mini-KVM Remote Client - {resolution}")

    def lock_remote_screen(self) -> None:
        if not self.client.is_connected:
            self.statusBar().showMessage("尚未连接远程主机", 3000)
            return
        self.release_input()
        self.client.send_keyboard(8, [0x0F])
        self.client.send_keyboard(8, [])
        self.client.send_keyboard(0, [])
        self.statusBar().showMessage("已发送锁屏指令", 3000)

    def capture_screenshot(self) -> None:
        self._local_screenshot_trigger = True
        win32api.keybd_event(win32con.VK_SNAPSHOT, 0, 0, 0)
        win32api.keybd_event(
            win32con.VK_SNAPSHOT,
            0,
            win32con.KEYEVENTF_KEYUP,
            0,
        )
        QTimer.singleShot(100, self._clear_local_screenshot_trigger)
        self.statusBar().showMessage("已触发本机截图", 3000)

    def _clear_local_screenshot_trigger(self) -> None:
        self._local_screenshot_trigger = False

    def toggle_keyboard_hook(self) -> None:
        self.system_keyboard_hook = not self.system_keyboard_hook
        self.config["system_keyboard_hook"] = self.system_keyboard_hook
        save_client_config(self.config)
        if self.input_captured:
            self._set_keyboard_hook(self.system_keyboard_hook)
        self._refresh_status_buttons()
        state = "开" if self.system_keyboard_hook else "关"
        self.statusBar().showMessage(f"系统键盘钩子：{state}", 3000)

    def reset_remote_keyboard(self) -> None:
        self.keyboard_modifiers = 0
        self.pressed_keys.clear()
        self.hook_pressed_keys.clear()
        self.client.send_keyboard(0, [])
        self.statusBar().showMessage("已释放全部键盘按键", 3000)

    def toggle_input_capture(self) -> None:
        if self.input_captured:
            self.release_input()
            self.statusBar().showMessage("键盘鼠标已释放", 3000)
        else:
            self.capture_input()

    def capture_input(self) -> None:
        if not self.client.is_connected or not self.video.is_ready:
            self.statusBar().showMessage("连接并收到画面后才能捕获输入", 3000)
            return
        if self.input_captured:
            return
        self.input_captured = True
        self.video.setFocus(Qt.FocusReason.MouseFocusReason)
        if self.system_keyboard_hook:
            self._set_keyboard_hook(True)
        if self.relative_mouse:
            self.video.setCursor(Qt.CursorShape.BlankCursor)
        else:
            self.video.setCursor(Qt.CursorShape.ArrowCursor)
        if self.relative_mouse:
            self._recenter_cursor()
        self.statusBar().showMessage(
            "键盘鼠标已捕获；移出画面或按右 Alt 可释放"
        )
        self._refresh_status_buttons()

    def release_input(self) -> None:
        was_captured = self.input_captured
        self.input_captured = False
        self.keyboard_modifiers = 0
        self.pressed_keys.clear()
        self.mouse_buttons = 0
        self.relative_dx = 0.0
        self.relative_dy = 0.0
        self.pending_mouse = False
        if was_captured:
            self._set_keyboard_hook(False)
        self.video.unsetCursor()
        self.client.release_all()
        self._refresh_status_buttons()

    def _video_pointer_entered(self) -> None:
        if self.isFullScreen():
            position = self.video.mapFromGlobal(QCursor.pos())
            self.fullscreen_auto_capture_pending = True
            self._fullscreen_pointer_moved(position.x(), position.y())
        elif not self.input_captured:
            self.capture_input()

    def _video_pointer_left(self) -> None:
        if not self.input_captured or self.relative_mouse:
            return
        self.release_input()
        self.statusBar().showMessage("鼠标已离开画面，键盘鼠标已释放", 3000)

    def _fullscreen_hotspot_at(self, x: int, y: int) -> str:
        if not self.isFullScreen() or not self.video.rect().contains(x, y):
            return ""
        if (
            x < self.fullscreen_hotspot_width
            and y < self.fullscreen_hotspot_height
        ):
            return "menu"
        if (
            x >= self.video.width() - self.fullscreen_hotspot_width
            and y >= self.video.height() - self.fullscreen_hotspot_height
        ):
            return "status"
        return ""

    def _fullscreen_pointer_moved(self, x: int, y: int) -> None:
        if not self.isFullScreen():
            return
        target = self._fullscreen_hotspot_at(x, y)
        if target:
            if self.input_captured:
                self.fullscreen_auto_capture_pending = True
                self.release_input()
            self.video.setCursor(Qt.CursorShape.ArrowCursor)
            target_widget = self.menuBar() if target == "menu" else self.statusBar()
            if target_widget.isHidden():
                if (
                    self.fullscreen_hotspot_target != target
                    or not self.fullscreen_hotspot_timer.isActive()
                ):
                    self.fullscreen_hotspot_target = target
                    self.fullscreen_hotspot_timer.start()
            else:
                self.fullscreen_hotspot_timer.stop()
                self.fullscreen_hotspot_target = ""
            return

        auto_capture = self.fullscreen_auto_capture_pending
        self.fullscreen_auto_capture_pending = False
        self._cancel_fullscreen_hotspot()
        self.menuBar().hide()
        self.statusBar().hide()
        if auto_capture and not self.input_captured:
            self.capture_input()
        elif self.input_captured and self.relative_mouse:
            self.video.setCursor(Qt.CursorShape.BlankCursor)
        else:
            self.video.setCursor(Qt.CursorShape.ArrowCursor)

    def _show_fullscreen_hotspot(self) -> None:
        self.fullscreen_hotspot_timer.stop()
        target = self.fullscreen_hotspot_target
        self.fullscreen_hotspot_target = ""
        if not self.isFullScreen() or not target:
            return
        position = self.video.mapFromGlobal(QCursor.pos())
        if self._fullscreen_hotspot_at(position.x(), position.y()) != target:
            return
        if target == "menu":
            self.menuBar().show()
        elif target == "status":
            self.statusBar().show()
        self.video.setCursor(Qt.CursorShape.ArrowCursor)

    def _cancel_fullscreen_hotspot(self) -> None:
        self.fullscreen_hotspot_timer.stop()
        self.fullscreen_hotspot_target = ""

    def _set_relative_mouse(self, enabled: bool) -> None:
        self.relative_mouse = enabled
        self.config["relative_mouse"] = enabled
        save_client_config(self.config)
        if self.input_captured:
            self.video.setCursor(
                Qt.CursorShape.BlankCursor
                if enabled
                else Qt.CursorShape.ArrowCursor
            )
            if enabled:
                self._recenter_cursor()

    def _pointer_moved(self, normalized_x: float, normalized_y: float) -> None:
        if not self.input_captured:
            return
        if self.relative_mouse:
            center = self.video.mapToGlobal(self.video.rect().center())
            cursor = QCursor.pos()
            if cursor == center:
                return
            self.relative_dx += (cursor.x() - center.x()) * self.relative_speed
            self.relative_dy += (cursor.y() - center.y()) * self.relative_speed
            self.pending_mouse = True
            self._recenter_cursor()
            return
        self.last_x = round(normalized_x * 0x7FFF)
        self.last_y = round(normalized_y * 0x7FFF)
        self.pending_mouse = True

    def _button_changed(
        self,
        button: int,
        pressed: bool,
        normalized_x: float,
        normalized_y: float,
    ) -> None:
        if not self.input_captured or not button:
            return
        if pressed:
            self.mouse_buttons |= button
        else:
            self.mouse_buttons &= ~button
        self.last_x = round(normalized_x * 0x7FFF)
        self.last_y = round(normalized_y * 0x7FFF)
        if self.relative_mouse:
            self.client.send_mouse_rel(self.mouse_buttons, 0, 0)
        else:
            self.client.send_mouse_abs(
                self.mouse_buttons,
                self.last_x,
                self.last_y,
            )

    def _wheel_moved(
        self,
        steps: int,
        normalized_x: float,
        normalized_y: float,
    ) -> None:
        if not self.input_captured:
            return
        self.last_x = round(normalized_x * 0x7FFF)
        self.last_y = round(normalized_y * 0x7FFF)
        if self.relative_mouse:
            self.client.send_mouse_rel(self.mouse_buttons, 0, 0, steps)
        else:
            self.client.send_mouse_abs(
                self.mouse_buttons,
                self.last_x,
                self.last_y,
                steps,
            )

    def _recenter_cursor(self) -> None:
        center = self.video.mapToGlobal(self.video.rect().center())
        QCursor.setPos(center)

    def _flush_mouse(self) -> None:
        if not self.input_captured or not self.pending_mouse:
            return
        if self.relative_mouse:
            dx = max(-127, min(round(self.relative_dx), 127))
            dy = max(-127, min(round(self.relative_dy), 127))
            self.relative_dx -= dx
            self.relative_dy -= dy
            if dx or dy:
                self.client.send_mouse_rel(self.mouse_buttons, dx, dy)
            self.pending_mouse = bool(self.relative_dx or self.relative_dy)
        else:
            self.client.send_mouse_abs(
                self.mouse_buttons,
                self.last_x,
                self.last_y,
            )
            self.pending_mouse = False

    def _repeat_input_state(self) -> None:
        if not self.input_captured or not self.client.is_connected:
            return
        self.client.send_keyboard(self.keyboard_modifiers, self.pressed_keys)
        if self.relative_mouse:
            self.client.send_mouse_rel(self.mouse_buttons, 0, 0)
        else:
            self.client.send_mouse_abs(
                self.mouse_buttons,
                self.last_x,
                self.last_y,
            )

    def _set_keyboard_hook(self, enabled: bool) -> None:
        if enabled == self.hook_active:
            return
        if enabled:
            try:
                self.hook_manager.HookKeyboard()
                self.pythoncom_timer.start()
                self.hook_active = True
            except Exception as error:  # noqa: BLE001 -- the optional OS hook varies.
                logger.warning(f"Unable to enable the system keyboard hook: {error}")
                self.statusBar().showMessage(
                    "系统键盘钩子不可用；系统组合键可能无法转发",
                    5000,
                )
        else:
            try:
                self.hook_manager.UnhookKeyboard()
            except Exception as error:  # noqa: BLE001 -- best-effort hook cleanup.
                logger.debug(f"Unable to remove the system keyboard hook: {error}")
            self.pythoncom_timer.stop()
            self.hook_active = False
            self.hook_pressed_keys.clear()
        self._refresh_status_buttons()

    def _hook_scan_code(self, event) -> int:
        return self.code_remap.get(event.Key, int(event.ScanCode))

    def _hook_keyboard_down_event(self, event) -> bool:
        if (
            self._local_screenshot_trigger
            and getattr(event, "KeyID", None) == win32con.VK_SNAPSHOT
        ):
            return True
        if not self.input_captured:
            return True
        scan_code = self._hook_scan_code(event)
        if scan_code not in self.hook_pressed_keys:
            self.hook_pressed_keys.add(scan_code)
            self._key_down(scan_code)
        return False

    def _hook_keyboard_up_event(self, event) -> bool:
        if (
            self._local_screenshot_trigger
            and getattr(event, "KeyID", None) == win32con.VK_SNAPSHOT
        ):
            return True
        if not self.input_captured:
            return True
        scan_code = self._hook_scan_code(event)
        self.hook_pressed_keys.discard(scan_code)
        self._key_up(scan_code)
        return False

    def _key_down(self, scan_code: int) -> None:
        if scan_code == 0x0057:
            self.toggle_fullscreen()
            return
        if scan_code == 0x0138:
            self.release_input()
            self.statusBar().showMessage("键盘鼠标已释放")
            return
        usage = self.keyboard_map.get(scan_code, 0)
        if usage in self.modifier_usages:
            self.keyboard_modifiers |= self.modifier_usages[usage]
        elif usage and usage not in self.pressed_keys and len(self.pressed_keys) < 6:
            self.pressed_keys.append(usage)
        self.client.send_keyboard(self.keyboard_modifiers, self.pressed_keys)

    def _key_up(self, scan_code: int) -> None:
        if scan_code in (0x0057, 0x0138):
            return
        usage = self.keyboard_map.get(scan_code, 0)
        if usage in self.modifier_usages:
            self.keyboard_modifiers &= ~self.modifier_usages[usage]
        elif usage in self.pressed_keys:
            self.pressed_keys.remove(usage)
        self.client.send_keyboard(self.keyboard_modifiers, self.pressed_keys)

    def keyPressEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        if not self.input_captured:
            if event.key() == Qt.Key.Key_F11:
                self.toggle_fullscreen()
                return
            super().keyPressEvent(event)
            return
        self._key_down(int(event.nativeScanCode()))

    def keyReleaseEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        if not self.input_captured:
            super().keyReleaseEvent(event)
            return
        self._key_up(int(event.nativeScanCode()))

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._cancel_fullscreen_hotspot()
            self.fullscreen_auto_capture_pending = False
            self.release_input()
            self.showNormal()
            self.menuBar().show()
            self.statusBar().show()
            self.video.unsetCursor()
        else:
            self._cancel_fullscreen_hotspot()
            self.fullscreen_auto_capture_pending = False
            self.showFullScreen()
            self.menuBar().hide()
            self.statusBar().hide()
            self.video.setCursor(
                Qt.CursorShape.BlankCursor
                if self.input_captured and self.relative_mouse
                else Qt.CursorShape.ArrowCursor
            )
            QTimer.singleShot(0, self._capture_fullscreen_pointer)

    def _capture_fullscreen_pointer(self) -> None:
        if not self.isFullScreen() or self.input_captured:
            return
        local_position = self.video.mapFromGlobal(QCursor.pos())
        if self.video.rect().contains(local_position):
            self.fullscreen_auto_capture_pending = True
            self._fullscreen_pointer_moved(
                local_position.x(),
                local_position.y(),
            )

    def focusOutEvent(self, event) -> None:
        self.release_input()
        super().focusOutEvent(event)

    def closeEvent(self, event) -> None:
        self._stop_microphone("程序退出，麦克风已关闭")
        self.remote_audio_player.stop()
        self._cancel_fullscreen_hotspot()
        self.release_input()
        self.state_timer.stop()
        self.mouse_timer.stop()
        self.video_watchdog.stop()
        self.client.close()
        self.h264_decoder.stop()
        if self.d3d11_presenter is not None:
            self.d3d11_presenter.close()
        super().closeEvent(event)


def parse_args(argv) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(description="Mini-KVM remote client")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=48220)
    parser.add_argument("--token", default="")
    return parser.parse_known_args(argv)


def main() -> int:
    args, qt_args = parse_args(sys.argv[1:])
    app = QApplication(
        [
            sys.argv[0],
            *qt_args,
            "-platform",
            "windows:darkmode=2",
            "--style",
            "Windows",
        ]
    )
    qdarktheme.setup_theme(
        theme="dark",
        custom_colors={"[dark]": {"background>base": "#1f2021"}},
    )
    initial = (args.host, args.port, args.token) if args.host and args.token else None
    window = RemoteClientWindow(initial)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
