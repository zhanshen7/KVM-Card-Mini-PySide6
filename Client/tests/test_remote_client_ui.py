import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QWidget
from remote_client import RemoteClientWindow
from remote_transport import LatestH264Decoder


class RemoteClientInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self):
        start_patch = patch.object(LatestH264Decoder, "start")
        stop_patch = patch.object(LatestH264Decoder, "stop")
        dialog_patch = patch.object(RemoteClientWindow, "show_connect_dialog")
        start_patch.start()
        stop_patch.start()
        dialog_patch.start()
        self.addCleanup(start_patch.stop)
        self.addCleanup(stop_patch.stop)
        self.addCleanup(dialog_patch.stop)
        window = RemoteClientWindow()
        window.config["confirm_before_close"] = False
        self.addCleanup(window.close)
        return window

    def test_live_rates_decay_to_zero_and_disconnect_clears_them(self):
        window = self.make_window()
        window.client.session = 1
        window.frame_times.extend([8.0, 9.2, 9.6, 9.9])
        window._bandwidth_sample_time = 9.5
        window._bandwidth_sample_bytes = 100
        window.client.received_bytes = 625100
        with patch("remote_client.time.monotonic", return_value=10.0):
            window._update_network_status()
        self.assertIn("FPS: 3.0", window.network_status_label.text())
        self.assertIn("带宽: 10.0 Mbps", window.network_status_label.text())
        with patch("remote_client.time.monotonic", return_value=11.1):
            window._update_network_status()
        self.assertIn("FPS: 0.0", window.network_status_label.text())
        self.assertIn("带宽: 0.0 Mbps", window.network_status_label.text())
        window.client.session = 0
        window._reset_network_metrics()
        self.assertIn("FPS: --", window.network_status_label.text())
        self.assertIn("带宽: -- Mbps", window.network_status_label.text())

    def test_title_omits_frame_rate_and_latency(self):
        window = self.make_window()
        window.client.session = 1
        window.source_width = 1920
        window.source_height = 1080
        window.rtt_ms = 121.0

        window._update_title()

        self.assertEqual(
            window.windowTitle(),
            "Mini-KVM Remote Client - 1920x1080",
        )
        self.assertNotIn("FPS", window.windowTitle())
        self.assertNotIn("RTT", window.windowTitle())

    def test_short_video_stall_keeps_last_frame_while_requesting_recovery(self):
        window = self.make_window()
        window.client.session = 1
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(0)
        window.video.set_frame(image)
        window.last_frame_received = time.monotonic() - 3.0

        with (
            patch.object(window.h264_decoder, "clear") as clear,
            patch.object(window.client, "request_keyframe") as request_keyframe,
        ):
            window._check_video_freshness()

        self.assertTrue(window.video_recovery_active)
        self.assertTrue(window.video.is_ready)
        clear.assert_called_once_with()
        request_keyframe.assert_called_once_with()
        self.assertIn("正在请求关键帧恢复", window.statusBar().currentMessage())

    def test_absolute_capture_releases_when_pointer_leaves_video(self):
        window = self.make_window()
        window.client.session = 1
        window.system_keyboard_hook = False
        window.relative_mouse = False
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(0)
        window.video.set_frame(image)

        window.capture_input()

        self.assertTrue(window.input_captured)
        self.assertIsNone(QWidget.mouseGrabber())
        self.assertIsNone(QWidget.keyboardGrabber())
        QApplication.sendEvent(window.video, QEvent(QEvent.Type.Leave))
        self.assertFalse(window.input_captured)
        self.assertEqual(window.video.cursor().shape().name, "ArrowCursor")

        window.video.pointerEntered.emit()

        self.assertTrue(window.input_captured)

    def test_fullscreen_hotspots_reveal_chrome_and_recapture_outside(self):
        window = self.make_window()
        window.client.session = 1
        window.system_keyboard_hook = False
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(0)
        window.video.set_frame(image)
        window.show()
        self.app.processEvents()
        window.toggle_fullscreen()
        self.app.processEvents()

        window.video.pointerPositionChanged.emit(1, 1)
        self.assertFalse(window.input_captured)
        self.assertTrue(window.fullscreen_hotspot_timer.isActive())
        self.assertEqual(window.fullscreen_hotspot_target, "menu")
        self.assertEqual(window.video.cursor().shape().name, "ArrowCursor")
        with patch.object(
            window.video,
            "mapFromGlobal",
            return_value=window.video.rect().topLeft(),
        ):
            window._show_fullscreen_hotspot()
        self.assertFalse(window.menuBar().isHidden())
        self.assertTrue(window.statusBar().isHidden())

        window.video.pointerPositionChanged.emit(
            window.video.width() // 2,
            window.video.height() // 2,
        )
        self.assertTrue(window.menuBar().isHidden())
        self.assertTrue(window.input_captured)
        self.assertEqual(window.video.cursor().shape().name, "ArrowCursor")

        bottom_right = window.video.rect().bottomRight()
        window.video.pointerPositionChanged.emit(
            bottom_right.x(), bottom_right.y()
        )
        self.assertFalse(window.input_captured)
        self.assertEqual(window.fullscreen_hotspot_target, "status")
        with patch.object(
            window.video,
            "mapFromGlobal",
            return_value=bottom_right,
        ):
            window._show_fullscreen_hotspot()
        self.assertTrue(window.menuBar().isHidden())
        self.assertFalse(window.statusBar().isHidden())

    def test_fullscreen_keeps_cursor_visible_and_captures_pointer_on_entry(self):
        window = self.make_window()
        window.client.session = 1
        window.system_keyboard_hook = False
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(0)
        window.video.set_frame(image)
        window.show()
        self.app.processEvents()

        window.toggle_fullscreen()
        self.app.processEvents()
        with patch.object(
            window.video,
            "mapFromGlobal",
            return_value=window.video.rect().center(),
        ):
            window.video.pointerEntered.emit()

        self.assertTrue(window.isFullScreen())
        self.assertTrue(window.menuBar().isHidden())
        self.assertTrue(window.statusBar().isHidden())
        self.assertTrue(window.input_captured)
        self.assertEqual(window.video.cursor().shape().name, "ArrowCursor")

        window.release_input()
        window.video.pointerPositionChanged.emit(
            window.video.width() // 2,
            window.video.height() // 2,
        )
        self.assertFalse(window.input_captured)

        window.toggle_fullscreen()
        self.app.processEvents()
        self.assertFalse(window.isFullScreen())
        self.assertFalse(window.menuBar().isHidden())
        self.assertFalse(window.statusBar().isHidden())
        self.assertFalse(window.input_captured)
        self.assertEqual(window.video.cursor().shape().name, "ArrowCursor")


if __name__ == "__main__":
    unittest.main()
