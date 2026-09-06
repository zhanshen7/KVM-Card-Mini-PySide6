import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from remote_client import (
    MicrophoneSettingsDialog,
    RemoteClientWindow,
    bounded_microphone_buffer_ms,
)
from remote_protocol import CAPABILITY_MICROPHONE_UPLINK
from remote_transport import LatestH264Decoder


class MicrophoneSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_buffer_bounds(self):
        self.assertEqual(bounded_microphone_buffer_ms("bad"), 20)
        self.assertEqual(bounded_microphone_buffer_ms(1), 10)
        self.assertEqual(bounded_microphone_buffer_ms(500), 100)

    def test_dialog_preserves_unavailable_device(self):
        config = {
            "microphone_device": "Disconnected microphone",
            "microphone_capture_buffer_ms": 70,
        }
        with patch("remote_client.QMediaDevices.audioInputs", return_value=[]):
            dialog = MicrophoneSettingsDialog(config)
        try:
            self.assertEqual(dialog.values(), ("Disconnected microphone", 70))
            self.assertEqual(dialog.buffer_spin.minimum(), 10)
            self.assertEqual(dialog.buffer_spin.maximum(), 100)
            self.assertEqual(dialog.buffer_spin.singleStep(), 10)
        finally:
            dialog.close()

    def test_window_keeps_microphone_private_by_default(self):
        with (
            patch.object(LatestH264Decoder, "start"),
            patch.object(LatestH264Decoder, "stop"),
            patch.object(RemoteClientWindow, "show_connect_dialog"),
        ):
            window = RemoteClientWindow()
            try:
                self.assertFalse(window.microphone_action.isChecked())
                self.assertFalse(window.microphone_action.isEnabled())
                self.assertEqual(window.microphone_status_label.text(), "MIC: 关")

                window.client.session = 1
                window.client.host_capabilities = CAPABILITY_MICROPHONE_UPLINK
                window._refresh_status_buttons()
                self.assertTrue(window.microphone_action.isEnabled())
                with patch.object(
                    window.client,
                    "request_microphone_start",
                    return_value=True,
                ) as request_start:
                    window.microphone_action.setChecked(True)
                request_start.assert_called_once_with()
                self.assertEqual(window.microphone_status_label.text(), "MIC: 请求中")
            finally:
                window.config["confirm_before_close"] = False
                window.close()


if __name__ == "__main__":
    unittest.main()
