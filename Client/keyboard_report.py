"""Keyboard report construction and per-window key state."""

from loguru import logger


def keyboard_report(modifier=0, key=0):
    return [1, 0, modifier, 0, key, 0, 0, 0, 0, 0, 0]


_SCAN_MODIFIERS = {
    0x001D: 1,  # Left Control
    0x002A: 2,  # Left Shift
    0x0038: 4,  # Left Alt
    0x015B: 8,  # Left GUI
    0x011D: 16,  # Right Control
    0x0036: 32,  # Right Shift
    0x0138: 64,  # Right Alt
    0x015C: 128,  # Right GUI
}
_HID_MODIFIERS = {0xE0 + index: 1 << index for index in range(8)}


class KeyboardState:
    def __init__(self, scancode_to_hid):
        self.scancode_to_hid = scancode_to_hid
        self.report = keyboard_report()

    def reset(self):
        self.report[:] = keyboard_report()

    def update_scancode(self, scancode, pressed):
        modifier = _SCAN_MODIFIERS.get(scancode, 0)
        hid = self.scancode_to_hid.get(scancode, 0)
        if not modifier and hid == 0:
            if scancode != 256:
                logger.warning(f"scancode2hid not found: {scancode}")
            return False
        return self._update(hid, pressed, modifier)

    def update_hid(self, hid, pressed):
        return self._update(hid, pressed, _HID_MODIFIERS.get(hid, 0))

    def _update(self, hid, pressed, modifier):
        """Update the buffer and indicate whether the caller should send a report."""
        if modifier:
            if pressed:
                self.report[2] |= modifier
            else:
                self.report[2] &= ~modifier
        elif pressed:
            for i in range(4, 10):
                if self.report[i] == hid:
                    return False
                if self.report[i] == 0:
                    self.report[i] = hid
                    break
            else:
                logger.warning("Buffer overflow")
        else:
            for i in range(4, 10):
                if self.report[i] == hid:
                    self.report[i] = 0
                    break
            else:
                logger.warning("Key not found in buffer")
        return True
