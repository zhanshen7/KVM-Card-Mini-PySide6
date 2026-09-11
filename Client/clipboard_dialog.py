"""Send text through the KVM's standard USB keyboard interface."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)


def text_to_keystrokes(text):
    """Validate the whole text before sending, using the US keyboard layout."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    punctuation = {
        char: (0, code)
        for char, code in zip(
            "-=[]\\;'`,./", (45, 46, 47, 48, 49, 51, 52, 53, 54, 55, 56)
        )
    }
    punctuation.update(
        {
            char: (2, code)
            for char, code in zip(
                '_+{}|:"~<>?', (45, 46, 47, 48, 49, 51, 52, 53, 54, 55, 56)
            )
        }
    )
    strokes = []
    for char in text:
        if "a" <= char <= "z":
            stroke = (0, ord(char) - ord("a") + 4)
        elif "A" <= char <= "Z":
            stroke = (2, ord(char) - ord("A") + 4)
        elif char in "1234567890":
            stroke = (0, "1234567890".index(char) + 30)
        elif char in "!@#$%^&*()":
            stroke = (2, "!@#$%^&*()".index(char) + 30)
        elif char in "\n\t ":
            stroke = (0, {"\n": 40, "\t": 43, " ": 44}[char])
        elif char in punctuation:
            stroke = punctuation[char]
        else:
            raise ValueError(f"{char!r} (U+{ord(char):04X})")
        strokes.append(stroke)
    return strokes


def keyboard_report(modifier=0, key=0):
    return [1, 0, modifier, 0, key, 0, 0, 0, 0, 0, 0]


class ClipboardDialog(QDialog):
    def __init__(self, send_report, is_connected, parent=None, cancel_pending=None):
        super().__init__(parent)
        self.send_report = send_report
        self.is_connected = is_connected
        self.cancel_pending = cancel_pending
        self.setWindowTitle(self.tr("Clipboard"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(420, 280)
        layout = QVBoxLayout(self)
        hint = QLabel(
            self.tr(
                "Select the destination text field on the remote computer first. "
                "Use an English (US) keyboard layout with Caps Lock off.\n"
                "Supports English letters, numbers, symbols, tabs and newlines."
            )
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText(self.tr("Type or paste text to send"))
        layout.addWidget(self.editor)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status_label)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.send_button = QPushButton(self.tr("Send"))
        self.stop_button = QPushButton(self.tr("Stop"))
        self.close_button = QPushButton(self.tr("Close"))
        for button in (self.send_button, self.stop_button, self.close_button):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(20)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self._send_next)
        self.send_button.clicked.connect(self.start_sending)
        self.stop_button.clicked.connect(self.stop_sending)
        self.close_button.clicked.connect(self.reject)
        self.editor.textChanged.connect(self._update_buttons)
        self.strokes = []
        self.index = 0
        self.key_is_down = False
        self._update_buttons()

    @property
    def sending(self):
        return self.timer.isActive()

    def _update_buttons(self):
        self.send_button.setEnabled(
            bool(self.editor.toPlainText()) and not self.sending
        )
        self.stop_button.setEnabled(self.sending)
        self.editor.setReadOnly(self.sending)

    def start_sending(self):
        if self.sending or not self.editor.toPlainText():
            return
        if not self.is_connected():
            self.status_label.setText(self.tr("Keyboard device is not connected."))
            return
        try:
            self.strokes = text_to_keystrokes(self.editor.toPlainText())
        except ValueError as error:
            self.status_label.setText(
                self.tr("Unsupported character: %1. No text was sent.").replace(
                    "%1", str(error)
                )
            )
            return
        self.index = 0
        self.key_is_down = False
        if not self.send_report(keyboard_report()):
            self.status_label.setText(self.tr("Connection lost. Sending stopped."))
            return
        self.status_label.setText(self.tr("Sending..."))
        self.timer.start()
        self._update_buttons()

    def _send_next(self):
        if not self.is_connected():
            self._finish(self.tr("Connection lost. Sending stopped."))
            return
        report = (
            keyboard_report()
            if self.key_is_down
            else keyboard_report(*self.strokes[self.index])
        )
        if not self.send_report(report):
            self._finish(self.tr("Connection lost. Sending stopped."))
            return
        if self.key_is_down:
            self.key_is_down = False
            self.index += 1
            if self.index == len(self.strokes):
                self._finish(self.tr("Text sent."))
        else:
            self.key_is_down = True

    def _finish(self, message):
        self.timer.stop()
        if self.is_connected() and not self.send_report(keyboard_report()):
            message = self.tr("Connection lost. Sending stopped.")
        self.key_is_down = False
        self.strokes = []
        self.status_label.setText(message)
        self._update_buttons()

    def stop_sending(self):
        if self.sending:
            if self.cancel_pending is not None:
                self.cancel_pending()
            self._finish(self.tr("Sending stopped."))

    def done(self, result):
        self.stop_sending()
        super().done(result)
