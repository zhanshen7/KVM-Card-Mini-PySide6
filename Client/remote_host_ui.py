"""Configuration dialog for the remote Host service."""

from __future__ import annotations

import secrets

from PySide6.QtGui import QGuiApplication
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)


def new_access_token() -> str:
    return secrets.token_urlsafe(24)


def audio_output_descriptions() -> list[str]:
    """Return the currently available audio-output descriptions without duplicates."""
    descriptions = []
    for device in QMediaDevices.audioOutputs():
        description = device.description().strip()
        if description and description not in descriptions:
            descriptions.append(description)
    return descriptions


def audio_input_descriptions() -> list[str]:
    """Return the currently available audio-input descriptions without duplicates."""
    descriptions = []
    for device in QMediaDevices.audioInputs():
        description = device.description().strip()
        if description and description not in descriptions:
            descriptions.append(description)
    return descriptions


class RemoteHostSettingsDialog(QDialog):
    def __init__(self, config: dict, running: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("远程 Host 设置")
        self.setMinimumWidth(520)

        self.enabled = QCheckBox("启动远程 Host，并在以后自动启动")
        self.enabled.setChecked(
            bool(
                config.get("enabled", False)
                or config.get("remote_only", False)
                or running
            )
        )
        self.remote_only = QCheckBox("仅启用远程 Host（不显示本机画面）")
        self.remote_only.setChecked(bool(config.get("remote_only", False)))
        self.remote_only.toggled.connect(
            lambda checked: self.enabled.setChecked(True) if checked else None
        )
        self.enabled.toggled.connect(
            lambda checked: self.remote_only.setChecked(False) if not checked else None
        )
        self.listen_edit = QLineEdit(str(config.get("listen_address", "0.0.0.0")))
        self.listen_edit.setPlaceholderText("0.0.0.0")
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(config.get("port", 48220)))
        self.token_edit = QLineEdit(str(config.get("access_token", "")))
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)

        show_token = QCheckBox("显示")
        show_token.toggled.connect(
            lambda checked: self.token_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
            )
        )
        copy_token = QPushButton("复制")
        copy_token.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.token_edit.text())
        )
        regenerate = QPushButton("重新生成")
        regenerate.clicked.connect(lambda: self.token_edit.setText(new_access_token()))
        token_row = QHBoxLayout()
        token_row.addWidget(self.token_edit, 1)
        token_row.addWidget(show_token)
        token_row.addWidget(copy_token)
        token_row.addWidget(regenerate)

        self.max_fps = QSpinBox()
        self.max_fps.setRange(1, 60)
        self.max_fps.setValue(int(config.get("max_fps", 30)))
        self.adaptive_bitrate = QCheckBox("启用低延迟自适应传输")
        self.adaptive_bitrate.setChecked(bool(config.get("adaptive_bitrate", True)))
        self.max_bitrate_mbps = QSpinBox()
        self.max_bitrate_mbps.setRange(1, 200)
        self.max_bitrate_mbps.setSuffix(" Mbps")
        self.max_bitrate_mbps.setValue(int(config.get("max_bitrate_mbps", 12)))

        self.audio_enabled = QCheckBox("向远程客户端传输采集卡声音")
        self.audio_enabled.setChecked(bool(config.get("audio_enabled", True)))
        self.audio_input_device = QComboBox()
        self.audio_input_device.addItem("自动匹配采集卡（推荐）", "Auto")
        self.audio_input_device.addItem("系统默认", "Default")
        for description in audio_input_descriptions():
            self.audio_input_device.addItem(description, description)
        configured_input = str(config.get("audio_input_device", "Auto") or "Auto")
        input_index = self.audio_input_device.findData(configured_input)
        if input_index < 0:
            self.audio_input_device.addItem(configured_input, configured_input)
            input_index = self.audio_input_device.count() - 1
        self.audio_input_device.setCurrentIndex(input_index)
        self.audio_capture_buffer_ms = QSpinBox()
        self.audio_capture_buffer_ms.setRange(10, 100)
        self.audio_capture_buffer_ms.setSingleStep(10)
        self.audio_capture_buffer_ms.setSuffix(" ms")
        self.audio_capture_buffer_ms.setValue(
            int(config.get("audio_capture_buffer_ms", 20))
        )
        self.audio_enabled.toggled.connect(self.audio_input_device.setEnabled)
        self.audio_enabled.toggled.connect(self.audio_capture_buffer_ms.setEnabled)
        self.audio_input_device.setEnabled(self.audio_enabled.isChecked())
        self.audio_capture_buffer_ms.setEnabled(self.audio_enabled.isChecked())

        self.microphone_enabled = QCheckBox("允许远程客户端麦克风")
        self.microphone_enabled.setChecked(bool(config.get("microphone_enabled", True)))
        self.microphone_output_device = QComboBox()
        self.microphone_output_device.addItem("系统默认", "Default")
        for description in audio_output_descriptions():
            self.microphone_output_device.addItem(description, description)
        configured_output = str(
            config.get("microphone_output_device", "Default") or "Default"
        )
        output_index = self.microphone_output_device.findData(configured_output)
        if output_index < 0:
            self.microphone_output_device.addItem(configured_output, configured_output)
            output_index = self.microphone_output_device.count() - 1
        self.microphone_output_device.setCurrentIndex(output_index)

        self.microphone_buffer_ms = QSpinBox()
        self.microphone_buffer_ms.setRange(20, 200)
        self.microphone_buffer_ms.setSingleStep(10)
        self.microphone_buffer_ms.setSuffix(" ms")
        self.microphone_buffer_ms.setValue(int(config.get("microphone_buffer_ms", 40)))
        self.microphone_enabled.toggled.connect(
            self.microphone_output_device.setEnabled
        )
        self.microphone_enabled.toggled.connect(self.microphone_buffer_ms.setEnabled)
        self.microphone_output_device.setEnabled(self.microphone_enabled.isChecked())
        self.microphone_buffer_ms.setEnabled(self.microphone_enabled.isChecked())
        form = QFormLayout()
        form.addRow("监听地址：", self.listen_edit)
        form.addRow("UDP 端口：", self.port_spin)
        form.addRow("访问令牌：", token_row)
        form.addRow("最高帧率：", self.max_fps)
        form.addRow("远程视频编码：", QLabel("H.264（AMD AMF 硬件编码）"))
        form.addRow(self.adaptive_bitrate)
        form.addRow("最高视频码率：", self.max_bitrate_mbps)
        form.addRow(self.audio_enabled)
        form.addRow("远程声音输入设备：", self.audio_input_device)
        form.addRow("远程声音采集缓冲：", self.audio_capture_buffer_ms)
        form.addRow(self.microphone_enabled)
        form.addRow("麦克风输出设备：", self.microphone_output_device)
        form.addRow("麦克风缓冲：", self.microphone_buffer_ms)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.enabled)
        layout.addWidget(self.remote_only)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _accept_if_valid(self) -> None:
        if not self.listen_edit.text().strip():
            QMessageBox.warning(self, "Host 设置", "监听地址不能为空。")
            return
        if not self.token_edit.text():
            QMessageBox.warning(self, "Host 设置", "访问令牌不能为空。")
            return
        if len(self.token_edit.text().encode("utf-8")) > 128:
            QMessageBox.warning(self, "Host 设置", "访问令牌不能超过 128 字节。")
            return
        self.accept()

    def values(self) -> dict:
        return {
            "enabled": self.enabled.isChecked(),
            "remote_only": self.remote_only.isChecked(),
            "listen_address": self.listen_edit.text().strip(),
            "port": self.port_spin.value(),
            "access_token": self.token_edit.text(),
            "max_fps": self.max_fps.value(),
            "datagram_bytes": 1200,
            "adaptive_bitrate": self.adaptive_bitrate.isChecked(),
            "max_bitrate_mbps": self.max_bitrate_mbps.value(),
            "audio_enabled": self.audio_enabled.isChecked(),
            "audio_input_device": self.audio_input_device.currentData(),
            "audio_capture_buffer_ms": self.audio_capture_buffer_ms.value(),
            "microphone_enabled": self.microphone_enabled.isChecked(),
            "microphone_output_device": self.microphone_output_device.currentData(),
            "microphone_buffer_ms": self.microphone_buffer_ms.value(),
        }
