import math
import unittest

from remote_client import format_network_status


class NetworkStatusFormatTests(unittest.TestCase):
    def test_placeholders_and_live_values(self):
        self.assertEqual(
            format_network_status(None, None, None),
            "ms: --  ms frm: --  FPS: --  带宽: -- Mbps  loss: --",
        )
        self.assertEqual(
            format_network_status(121.4, 67.6, 0.54, 30.0, 12.24),
            "ms: 121  ms frm: 68  FPS: 30.0  带宽: 12.2 Mbps  loss: 0.5%",
        )

    def test_invalid_values_do_not_leak_into_ui(self):
        self.assertEqual(
            format_network_status(math.nan, math.inf, -2.0, math.nan, math.inf),
            "ms: --  ms frm: --  FPS: --  带宽: -- Mbps  loss: 0.0%",
        )


if __name__ == "__main__":
    unittest.main()
