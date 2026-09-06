import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from remote_host_ui import RemoteHostSettingsDialog


class RemoteHostSettingsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self, **overrides):
        config = {
            "enabled": False,
            "remote_only": False,
            "listen_address": "0.0.0.0",
            "port": 48220,
            "access_token": "test-token",
            "max_fps": 30,
            "adaptive_bitrate": True,
            "max_bitrate_mbps": 12,
            "audio_enabled": True,
            "audio_input_device": "Default",
            "audio_capture_buffer_ms": 20,
            "microphone_enabled": True,
            "microphone_output_device": "Default",
            "microphone_buffer_ms": 40,
        }
        config.update(overrides)
        return RemoteHostSettingsDialog(config, running=False)

    def test_remote_only_enables_host_and_is_returned(self):
        dialog = self.make_dialog()

        dialog.remote_only.setChecked(True)

        self.assertTrue(dialog.enabled.isChecked())
        self.assertTrue(dialog.values()["remote_only"])
        dialog.close()

    def test_disabling_host_clears_remote_only(self):
        dialog = self.make_dialog(enabled=True, remote_only=True)

        dialog.enabled.setChecked(False)

        self.assertFalse(dialog.remote_only.isChecked())
        self.assertFalse(dialog.values()["enabled"])
        dialog.close()

    def test_remote_only_config_is_always_host_enabled(self):
        dialog = self.make_dialog(enabled=False, remote_only=True)

        self.assertTrue(dialog.enabled.isChecked())
        self.assertTrue(dialog.remote_only.isChecked())
        dialog.close()

    def test_microphone_controls_and_values(self):
        dialog = self.make_dialog(
            microphone_enabled=True,
            microphone_output_device="USB Audio Output",
            microphone_buffer_ms=80,
        )

        values = dialog.values()
        self.assertEqual(values["microphone_output_device"], "USB Audio Output")
        self.assertEqual(values["microphone_buffer_ms"], 80)
        self.assertTrue(values["microphone_enabled"])

        dialog.microphone_enabled.setChecked(False)
        self.assertFalse(dialog.microphone_output_device.isEnabled())
        self.assertFalse(dialog.microphone_buffer_ms.isEnabled())
        self.assertFalse(dialog.values()["microphone_enabled"])
        dialog.close()

    def test_low_latency_video_settings(self):
        dialog = self.make_dialog(
            adaptive_bitrate=False,
            max_bitrate_mbps=24,
        )

        values = dialog.values()
        self.assertFalse(values["adaptive_bitrate"])
        self.assertEqual(values["max_bitrate_mbps"], 24)
        self.assertNotIn("video_codec", values)
        self.assertNotIn("direct_jpeg", values)
        self.assertNotIn("jpeg_quality", values)
        self.assertNotIn("max_width", values)
        self.assertEqual(dialog.max_bitrate_mbps.minimum(), 1)
        self.assertEqual(dialog.max_bitrate_mbps.maximum(), 200)
        dialog.close()

    def test_audio_outputs_include_system_devices_and_missing_config(self):
        with patch(
            "remote_host_ui.audio_output_descriptions",
            return_value=["Speakers", "HDMI"],
        ):
            dialog = self.make_dialog(microphone_output_device="Disconnected USB Audio")

        items = [
            (
                dialog.microphone_output_device.itemText(index),
                dialog.microphone_output_device.itemData(index),
            )
            for index in range(dialog.microphone_output_device.count())
        ]
        self.assertIn(("系统默认", "Default"), items)
        self.assertIn(("Speakers", "Speakers"), items)
        self.assertIn(("HDMI", "HDMI"), items)
        self.assertIn(("Disconnected USB Audio", "Disconnected USB Audio"), items)
        self.assertEqual(
            dialog.microphone_output_device.currentData(),
            "Disconnected USB Audio",
        )
        dialog.close()

    def test_remote_audio_input_and_buffer_values(self):
        with patch(
            "remote_host_ui.audio_input_descriptions",
            return_value=["Capture Card Audio"],
        ):
            dialog = self.make_dialog(
                audio_enabled=True,
                audio_input_device="Capture Card Audio",
                audio_capture_buffer_ms=30,
            )

        values = dialog.values()
        self.assertTrue(values["audio_enabled"])
        self.assertEqual(values["audio_input_device"], "Capture Card Audio")
        self.assertEqual(values["audio_capture_buffer_ms"], 30)
        dialog.audio_enabled.setChecked(False)
        self.assertFalse(dialog.audio_input_device.isEnabled())
        self.assertFalse(dialog.audio_capture_buffer_ms.isEnabled())
        dialog.close()

    def test_microphone_buffer_limits_and_step(self):
        dialog = self.make_dialog()

        self.assertEqual(dialog.microphone_buffer_ms.minimum(), 20)
        self.assertEqual(dialog.microphone_buffer_ms.maximum(), 200)
        self.assertEqual(dialog.microphone_buffer_ms.singleStep(), 10)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
