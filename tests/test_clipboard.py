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

    def test_undecodable_images_are_not_mistaken_for_a_busy_clipboard(self):
        clipboard = WindowsClipboard.__new__(WindowsClipboard)
        clipboard.kernel32, clipboard.user32, clipboard._open = Mock(), Mock(), Mock()
        clipboard.png_format, clipboard.exclude_format, clipboard.pil = 100, 101, True
        clipboard._png_to_dib = clipboard._dib_to_png = Mock(side_effect=OSError("bad image"))
        with self.assertRaises(ValueError):
            clipboard._write(None, b"png")
        clipboard.user32.EmptyClipboard.assert_not_called()
        clipboard.user32.IsClipboardFormatAvailable.return_value = 0
        data = {clipboard.CF_UNICODETEXT: "hi\0".encode("utf-16-le"), clipboard.CF_DIB: b"dib"}
        clipboard._get = data.get
        self.assertEqual(clipboard._read(), ("hi", None, (), False))

    def test_locked_session_skips_image_conversion_and_allocation(self):
        clipboard = WindowsClipboard.__new__(WindowsClipboard)
        clipboard.kernel32 = Mock()
        clipboard._open = Mock(side_effect=OSError("locked"))
        clipboard.png_format = 100
        clipboard.pil = True
        clipboard._png_to_dib = Mock(return_value=b"dib")
        with self.assertRaisesRegex(OSError, "locked"):
            clipboard._write(None, b"image")
        clipboard._png_to_dib.assert_not_called()
        clipboard.kernel32.GlobalAlloc.assert_not_called()
