"""Serialize USB access outside the GUI thread; coalesce only motion reports."""

from collections import deque
from threading import Condition
from time import monotonic, sleep

import hid_def
from PySide6.QtCore import QThread, Signal


class HidWorker(QThread):
    device_event = Signal(str)

    def __init__(self, parent=None, backend=hid_def):
        super().__init__(parent)
        self.backend = backend
        self._condition = Condition()
        self._queue = deque()
        self._stopping = False
        self._connected = False
        # Firmware U2MyCfgDescr: keyboard 1 ms; absolute/relative mouse 10 ms.
        # Its forwarding code overwrites an endpoint buffer without an ACK queue.
        self._endpoint_intervals = {1: 0.001, 2: 0.010, 7: 0.010}
        self._next_write = {}

    def reconnect(self):
        with self._condition:
            if self._stopping:
                return
            self._connected = False
            self._queue.clear()
            self._queue.append(("connect", None))
            self._condition.notify()

    def check_connection(self):
        with self._condition:
            if self._connected and not self._stopping and not self._queue:
                self._queue.append(("check", None))
                self._condition.notify()

    def submit(self, report, motion=False, delta=None, clipboard=False):
        # Snapshot mutable UI buffers before returning to the event handler.
        report = list(report)
        kind = "clipboard" if clipboard else "report"
        if motion and report[0] in (2, 7):
            kind = "absolute" if report[0] == 2 else "relative"
            if kind == "relative":
                report[3:5] = (
                    delta
                    if delta is not None
                    else [v if v < 128 else v - 256 for v in report[3:5]]
                )
        with self._condition:
            if self._stopping or not self._connected:
                return False
            if (
                kind in ("absolute", "relative")
                and self._queue
                and self._queue[-1][0] == kind
            ):
                previous = self._queue[-1][1]
                # Button/wheel transitions are barriers, even for motion callers.
                same_state = previous[:3] == report[:3]
                same_state &= (
                    previous[5:] == report[5:]
                    if kind == "relative"
                    else previous[7:] == report[7:]
                )
                if same_state:
                    if kind == "relative":
                        report[3] += previous[3]
                        report[4] += previous[4]
                    self._queue[-1] = (kind, report)
                    self._condition.notify()
                    return True
            self._queue.append((kind, report))
            self._condition.notify()
            return True

    def shutdown(self):
        with self._condition:
            self._stopping = True
            self._queue.clear()
            self._condition.notify()

    def discard_motion(self):
        with self._condition:
            self._queue = deque(
                item for item in self._queue if item[0] not in ("relative", "absolute")
            )

    def cancel_clipboard(self):
        with self._condition:
            self._queue = deque(item for item in self._queue if item[0] != "clipboard")

    def _release_all(self):
        ok = True
        for report in ([1] + [0] * 10, [2] + [0] * 8, [7] + [0] * 8):
            ok &= self._write_report(report) == 0
        return ok

    def _write_report(self, report):
        report_id = report[0]
        remaining = self._next_write.get(report_id, 0) - monotonic()
        if remaining > 0:
            sleep(remaining)  # Worker only; GUI and capture continue normally.
        result = self.backend.hid_report(report)
        self._next_write[report_id] = monotonic() + self._endpoint_intervals.get(
            report_id, 0
        )
        return result

    def run(self):
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._stopping or self._queue)
                    if self._stopping:
                        break
                    kind, report = self._queue[0]
                    if report is not None:
                        remaining = self._next_write.get(report[0], 0) - monotonic()
                        if remaining > 0:
                            # Leave motion in the queue so newer positions can replace it.
                            self._condition.wait(remaining)
                            continue
                    kind, report = self._queue.popleft()
                    if kind == "relative":
                        packet = report.copy()
                        for axis in (3, 4):
                            delta = max(-127, min(127, report[axis]))
                            packet[axis] = delta & 0xFF
                            report[axis] -= delta
                        if report[3] or report[4]:
                            self._queue.appendleft((kind, report))
                        report = packet
                try:
                    if kind == "connect":
                        self._release_all()
                        result = self.backend.init_usb(
                            self.backend.vendor_id, self.backend.usage_page
                        )
                        if result == 0 and not self._release_all():
                            result = 1
                        with self._condition:
                            self._connected = result == 0
                        self.device_event.emit(
                            "hid_init_ok" if result == 0 else "hid_init_error"
                        )
                    elif kind == "check":
                        if not self.backend.check_connection():
                            self._failed("device_disconnect")
                    elif self._write_report(report) != 0:
                        self._failed("hid_error")
                except (OSError, ValueError) as error:
                    hid_def.logger.error(f"HID operation failed: {error}")
                    self._failed("hid_init_error" if kind == "connect" else "hid_error")
        finally:
            try:
                self._release_all()
            finally:
                self.backend.close_usb()

    def _failed(self, event):
        with self._condition:
            self._connected = False
            # Keep an explicitly requested reconnect, discard stale input.
            self._queue = deque(item for item in self._queue if item[0] == "connect")
        self.device_event.emit(event)
