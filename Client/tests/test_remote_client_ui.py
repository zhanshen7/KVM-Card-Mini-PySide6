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
        self.assertEqual(window.video.cursor().shape().name, "BlankCursor")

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

    def test_fullscreen_hides_chrome_and_captures_pointer_on_entry(self):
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
        self.assertEqual(window.video.cursor().shape().name, "BlankCursor")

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
