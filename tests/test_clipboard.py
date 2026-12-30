import unittest
from unittest.mock import Mock

from kvmfollow.clipboard.windows import WindowsClipboard


class WindowsClipboardTests(unittest.TestCase):
    def test_failed_write_releases_only_untransferred_handles(self):
        clipboard = WindowsClipboard.__new__(WindowsClipboard)
        clipboard.kernel32 = Mock()
        clipboard.user32 = Mock()
        clipboard.c = Mock()
        clipboard.png_format = 100
        clipboard.pil = None
        clipboard.kernel32.GlobalAlloc.side_effect = [11, 12]
        clipboard.user32.SetClipboardData.side_effect = [11, 0]
        with self.assertRaisesRegex(OSError, "SetClipboardData"):
            clipboard._write("text", b"image")
        clipboard.kernel32.GlobalFree.assert_called_once_with(12)
        clipboard.user32.CloseClipboard.assert_called_once()
