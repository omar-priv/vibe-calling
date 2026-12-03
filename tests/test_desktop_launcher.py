import unittest
from unittest.mock import patch

from desktop import launcher


class DesktopLauncherTests(unittest.TestCase):
    def test_reuses_existing_local_vibe_server(self):
        with patch.object(launcher, "_is_vibe_server", return_value=True):
            port, process = launcher._ensure_server()
        self.assertEqual(port, launcher.DEFAULT_PORT)
        self.assertIsNone(process)

    def test_free_port_is_loopback_bindable(self):
        port = launcher._free_loopback_port()
        self.assertGreater(port, 0)
        self.assertLessEqual(port, 65535)

    def test_nonexistent_server_is_not_reported_as_ready(self):
        with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            self.assertFalse(launcher._is_vibe_server(8765))


if __name__ == "__main__":
    unittest.main()
