"""Win32 clipboard adapter."""

import io
import logging
import struct
import time

from .base import PolledClipboard

log = logging.getLogger(__name__)


def parse_hdrop(raw):
    """Paths in a CF_HDROP block: a DROPFILES header, then NUL-terminated names."""
    offset, _, _, _, wide = struct.unpack_from("<IiiiI", raw)
    names = raw[offset:].decode("utf-16-le", "surrogatepass") if wide else raw[offset:].decode("mbcs")
    return names.split("\x00\x00", 1)[0].strip("\x00").split("\x00") if names.strip("\x00") else []


def build_hdrop(paths):
    names = "\x00".join(paths) + "\x00\x00"
    return struct.pack("<IiiiI", 20, 0, 0, 0, 1) + names.encode("utf-16-le", "surrogatepass")


class WindowsClipboard(PolledClipboard):
    """Win32 clipboard through ctypes. Text travels with \\n line endings.

    Images are read from the registered "PNG" format that browsers, Office and
    the Snipping Tool provide, else from CF_DIB; they are written as both. DIB
    conversion needs Pillow; without it only PNG-format images are handled.
    """

    CF_DIB = 8
    CF_UNICODETEXT = 13
    CF_HDROP = 15  # files copied in Explorer: paths only, no text
    GMEM_MOVEABLE = 0x0002

    def __init__(self):
        super().__init__()
        import ctypes
        from ctypes import wintypes as w

        self.c = ctypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, restype, argtypes in (
            ("OpenClipboard", w.BOOL, [w.HWND]),
            ("CloseClipboard", w.BOOL, []),
            ("EmptyClipboard", w.BOOL, []),
            ("GetClipboardData", w.HANDLE, [w.UINT]),
            ("SetClipboardData", w.HANDLE, [w.UINT, w.HANDLE]),
            ("IsClipboardFormatAvailable", w.BOOL, [w.UINT]),
            ("RegisterClipboardFormatW", w.UINT, [w.LPCWSTR]),
            ("GetClipboardSequenceNumber", w.DWORD, []),
        ):
            function = getattr(self.user32, name)
            function.restype, function.argtypes = restype, argtypes
        for name, restype, argtypes in (
            ("GlobalAlloc", w.HGLOBAL, [w.UINT, ctypes.c_size_t]),
            ("GlobalLock", ctypes.c_void_p, [w.HGLOBAL]),
            ("GlobalUnlock", w.BOOL, [w.HGLOBAL]),
            ("GlobalFree", w.HGLOBAL, [w.HGLOBAL]),
            ("GlobalSize", ctypes.c_size_t, [w.HGLOBAL]),
        ):
            function = getattr(self.kernel32, name)
            function.restype, function.argtypes = restype, argtypes
        self.png_format = self.user32.RegisterClipboardFormatW("PNG")
        # Password managers tag secrets with this format to keep them out of sync tools.
        self.exclude_format = self.user32.RegisterClipboardFormatW(
            "ExcludeClipboardContentFromMonitorProcessing"
        )
        try:
            from PIL import BmpImagePlugin, Image

            self.pil = Image, BmpImagePlugin
        except ImportError:
            self.pil = None
            log.warning("Pillow is not installed; DIB-only images are not shared")

    def _open(self):
        for _ in range(25):  # another application may hold the clipboard briefly
            if self.user32.OpenClipboard(None):
                return
            time.sleep(0.02)
        raise OSError("clipboard is busy")

    def _get(self, fmt):
        """Raw bytes of one format; the clipboard must be open."""
        if not self.user32.IsClipboardFormatAvailable(fmt):
            return None
        handle = self.user32.GetClipboardData(fmt)
        pointer = self.kernel32.GlobalLock(handle) if handle else None
        if not pointer:
            return None
        try:
            return self.c.string_at(pointer, self.kernel32.GlobalSize(handle))
        finally:
            self.kernel32.GlobalUnlock(handle)

    def _change_count(self):
        return self.user32.GetClipboardSequenceNumber()

    def _read(self):
        self._open()
        try:
            secret = bool(self.user32.IsClipboardFormatAvailable(self.exclude_format))
            if secret:
                return None, None, (), True
            raw = self._get(self.CF_UNICODETEXT)
            png = self._get(self.png_format)
            drop = self._get(self.CF_HDROP)
            dib = self._get(self.CF_DIB) if png is None and self.pil else None
        finally:
            self.user32.CloseClipboard()
        text = raw.decode("utf-16-le", "replace").split("\x00", 1)[0].replace("\r\n", "\n") if raw else None
        if png:
            # The memory block may be padded past the PNG; cut at the IEND chunk so
            # the bytes (and the echo fingerprint) match what was written.
            end = png.rfind(b"IEND")
            png = png[: end + 8] if end >= 0 else png
        elif dib:
            try:
                png = self._dib_to_png(dib)
            except Exception as error:  # Pillow's own errors are OSErrors; this is not a busy clipboard
                log.warning("clipboard bitmap not shared: %s", error)
        return text, png, parse_hdrop(drop) if drop else (), secret

    def _dib_to_png(self, dib):
        Image, BmpImagePlugin = self.pil
        image = BmpImagePlugin.DibImageFile(io.BytesIO(dib))
        out = io.BytesIO()
        # 32-bit DIBs usually carry an unused, zero alpha byte: keep them opaque.
        image.convert("RGB").save(out, "PNG")
        return out.getvalue()

    def _png_to_dib(self, png):
        Image, _ = self.pil
        image = Image.open(io.BytesIO(png))
        if image.mode in ("RGBA", "LA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, (255, 255, 255))  # DIB readers ignore alpha
            image.paste(rgba, mask=rgba.getchannel("A"))
        out = io.BytesIO()
        image.convert("RGB").save(out, "BMP")
        return out.getvalue()[14:]  # CF_DIB is a BMP without its file header

    def _clear(self, count):
        self._open()
        try:
            # Checked while open, when no other application can change it.
            if self._change_count() == count and not self.user32.EmptyClipboard():
                raise OSError("EmptyClipboard failed")
        finally:
            self.user32.CloseClipboard()

    def _write(self, text, png, files=()):
        if text is None and not png and not files:
            return
        # A locked desktop refuses OpenClipboard. Do not decode a bitmap
        # or allocate any handles for a retry that cannot succeed.
        self._open()
        try:
            self._write_open(text, png, files)
        finally:
            self.user32.CloseClipboard()

    def _write_open(self, text, png, files):
        items = []
        if files:
            items.append((self.CF_HDROP, build_hdrop(files)))
        if text is not None:
            items.append(
                (
                    self.CF_UNICODETEXT,
                    (text.replace("\r\n", "\n").replace("\n", "\r\n") + "\x00").encode("utf-16-le"),
                )
            )
        if png:
            items.append((self.png_format, png))
            if self.pil:
                try:
                    items.append((self.CF_DIB, self._png_to_dib(png)))
                except Exception as error:
                    raise ValueError("cannot decode image: %s" % error)  # an OSError would be retried
        pending = {}
        try:
            for fmt, data in items:
                handle = self.kernel32.GlobalAlloc(self.GMEM_MOVEABLE, len(data))
                if not handle:
                    raise OSError("GlobalAlloc failed")
                pending[fmt] = handle
                pointer = self.kernel32.GlobalLock(handle)
                if not pointer:
                    raise OSError("GlobalLock failed")
                try:
                    self.c.memmove(pointer, data, len(data))
                finally:
                    self.kernel32.GlobalUnlock(handle)
            if not self.user32.EmptyClipboard():
                raise OSError("EmptyClipboard failed")
            for fmt, handle in list(pending.items()):
                if not self.user32.SetClipboardData(fmt, handle):
                    raise OSError("SetClipboardData failed")
                del pending[fmt]
        finally:
            for handle in pending.values():
                self.kernel32.GlobalFree(handle)
