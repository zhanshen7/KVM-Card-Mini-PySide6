import math
import unittest

from remote_client import format_network_status


class NetworkStatusFormatTests(unittest.TestCase):
    def test_placeholders_and_live_values(self):
        self.assertEqual(
            format_network_status(None, None, None),
            "ms: --  ms frm: --  loss: --",
        )
        self.assertEqual(
            format_network_status(121.4, 67.6, 0.54),
            "ms: 121  ms frm: 68  loss: 0.5%",
        )

    def test_invalid_values_do_not_leak_into_ui(self):
        self.assertEqual(
            format_network_status(math.nan, math.inf, -2.0),
            "ms: --  ms frm: --  loss: 0.0%",
        )


if __name__ == "__main__":
    unittest.main()
