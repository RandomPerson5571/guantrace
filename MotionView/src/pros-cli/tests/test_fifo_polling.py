import unittest
from unittest.mock import patch

from pros.serial.ports.direct_port import DirectPort
from pros.serial.ports.base_port import PortConnectionException


class FifoPollingTests(unittest.TestCase):
    def test_empty_drains_share_presence_check_and_still_detect_unplug(self):
        with (
            patch("pros.serial.ports.direct_port.create_serial_port") as create,
            patch.object(DirectPort, "_is_port_present", side_effect=[True, False]) as scan,
            patch("pros.serial.ports.direct_port.time.monotonic", return_value=10) as clock,
        ):
            create.return_value.read_all.return_value = b""
            port = DirectPort("fixture")
            for _ in range(1000):
                self.assertEqual(port.read_all(), b"")
            scan.assert_called_once()
            clock.return_value = 10.5
            with self.assertRaises(PortConnectionException):
                port.read_all()
