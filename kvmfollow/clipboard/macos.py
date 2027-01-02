"""Native NSPasteboard adapter."""

import logging
import shlex

from .base import MAX_IMAGE_BYTES, PolledClipboard

log = logging.getLogger(__name__)


class MacClipboard(PolledClipboard):
    """NSPasteboard through the Objective-C runtime (ctypes; no PyObjC needed)."""

    TEXT = b"public.utf8-plain-text"
    PNG = b"public.png"
    TIFF = b"public.tiff"  # what most macOS apps put on the pasteboard for images
    FILE_URL = b"public.file-url"  # one per pasteboard item
    CONCEALED = b"org.nspasteboard.ConcealedType"  # set by password managers
    PNG_FILE_TYPE = 4  # NSBitmapImageFileTypePNG

    def __init__(self):
        super().__init__()
        import ctypes
        import ctypes.util

        self.c = ctypes
        self.objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        ctypes.cdll.LoadLibrary(ctypes.util.find_library("AppKit"))
        self.objc.objc_getClass.restype = self.objc.sel_registerName.restype = ctypes.c_void_p
        self.objc.objc_getClass.argtypes = self.objc.sel_registerName.argtypes = [ctypes.c_char_p]
        self.msg_send = ctypes.cast(self.objc.objc_msgSend, ctypes.c_void_p).value

    def _send(self, restype, receiver, selector, *args):
        """objc_msgSend with a prototype per call; `args` are (ctype, value) pairs."""
        prototype = self.c.CFUNCTYPE(restype, self.c.c_void_p, self.c.c_void_p, *[t for t, _ in args])
        return prototype(self.msg_send)(receiver, self.objc.sel_registerName(selector), *[v for _, v in args])

    def _class(self, name):
        return self.objc.objc_getClass(name)

    def _nsstring(self, data):
        return self._send(
            self.c.c_void_p, self._class(b"NSString"), b"stringWithUTF8String:", (self.c.c_char_p, data)
        )

    def _nsdata(self, data):
        return self._send(
            self.c.c_void_p,
            self._class(b"NSData"),
            b"dataWithBytes:length:",
            (self.c.c_char_p, data),
            (self.c.c_ulong, len(data)),
        )

    def _bytes(self, nsdata):
        length = self._send(self.c.c_ulong, nsdata, b"length")
        if length > MAX_IMAGE_BYTES:
            log.info("skipping oversized clipboard image")
            return None
        return self.c.string_at(self._send(self.c.c_void_p, nsdata, b"bytes"), length)

    def _image_rep(self, nsdata):
        return self._send(
            self.c.c_void_p, self._class(b"NSBitmapImageRep"), b"imageRepWithData:", (self.c.c_void_p, nsdata)
        )

    def _board(self):
        return self._send(self.c.c_void_p, self._class(b"NSPasteboard"), b"generalPasteboard")

    def _pooled(self, work):
        # A background thread has no autorelease pool; without one every call leaks.
        pool_class = self._class(b"NSAutoreleasePool")
        pool = self._send(self.c.c_void_p, self._send(self.c.c_void_p, pool_class, b"alloc"), b"init")
        try:
            return work(self._board())
        finally:
            self._send(None, pool, b"drain")

    def _change_count(self):
        return self._pooled(lambda board: self._send(self.c.c_long, board, b"changeCount"))

    def _data_for(self, board, kind):
        return self._send(self.c.c_void_p, board, b"dataForType:", (self.c.c_void_p, self._nsstring(kind)))

    def _files(self, board):
        paths = []
        kind = self._nsstring(self.FILE_URL)
        items = self._send(self.c.c_void_p, board, b"pasteboardItems")
        for index in range(self._send(self.c.c_ulong, items, b"count") if items else 0):
            item = self._send(self.c.c_void_p, items, b"objectAtIndex:", (self.c.c_ulong, index))
            string = self._send(self.c.c_void_p, item, b"stringForType:", (self.c.c_void_p, kind))
            if not string:
                continue
            url = self._send(
                self.c.c_void_p, self._class(b"NSURL"), b"URLWithString:", (self.c.c_void_p, string)
            )
            # Finder may offer a file-reference URL; filePathURL resolves it.
            url = self._send(self.c.c_void_p, url, b"filePathURL") if url else None
            path = self._send(self.c.c_void_p, url, b"path") if url else None
            if path:
                paths.append(self._send(self.c.c_char_p, path, b"UTF8String").decode("utf-8"))
        return paths

    def _read(self):
        def read(board):
            types = self._send(self.c.c_void_p, board, b"types")
            secret = bool(types) and self._send(
                self.c.c_bool, types, b"containsObject:", (self.c.c_void_p, self._nsstring(self.CONCEALED))
            )
            if secret:
                return None, None, (), True
            text = png = None
            files = self._files(board)
            string = self._send(
                self.c.c_void_p, board, b"stringForType:", (self.c.c_void_p, self._nsstring(self.TEXT))
            )
            raw = self._send(self.c.c_char_p, string, b"UTF8String") if string else None
            if raw is not None:
                text = raw.decode("utf-8", "replace")
            data = self._data_for(board, self.PNG)
            if data:
                png = self._bytes(data)
            elif not files:  # a TIFF next to files is their icon
                tiff = self._data_for(board, self.TIFF)
                rep = self._image_rep(tiff) if tiff else None
                if rep:
                    properties = self._send(self.c.c_void_p, self._class(b"NSDictionary"), b"dictionary")
                    converted = self._send(
                        self.c.c_void_p,
                        rep,
                        b"representationUsingType:properties:",
                        (self.c.c_ulong, self.PNG_FILE_TYPE),
                        (self.c.c_void_p, properties),
                    )
                    if converted:
                        png = self._bytes(converted)
            return text, png, files, secret

        return self._pooled(read)

    def _clear(self, count):
        if self._change_count() == count:
            self._pooled(lambda board: self._send(self.c.c_long, board, b"clearContents"))

    def _write(self, text, png, files=()):
        if files and text is None:
            # For terminals and text fields, which ignore files. Quoted because another
            # machine chose the names and a shell would expand them.
            text = " ".join(shlex.quote(path) for path in files)

        def put(board, nsdata, kind):
            self._send(
                self.c.c_bool,
                board,
                b"setData:forType:",
                (self.c.c_void_p, nsdata),
                (self.c.c_void_p, self._nsstring(kind)),
            )

        def write(board):
            self._send(self.c.c_long, board, b"clearContents")
            if files:
                urls = self._send(self.c.c_void_p, self._class(b"NSMutableArray"), b"array")
                for path in files:
                    url = self._send(
                        self.c.c_void_p,
                        self._class(b"NSURL"),
                        b"fileURLWithPath:",
                        (self.c.c_void_p, self._nsstring(path.encode("utf-8"))),
                    )
                    self._send(None, urls, b"addObject:", (self.c.c_void_p, url))
                self._send(self.c.c_bool, board, b"writeObjects:", (self.c.c_void_p, urls))
            if text is not None:
                self._send(
                    self.c.c_bool,
                    board,
                    b"setString:forType:",
                    (self.c.c_void_p, self._nsstring(text.encode("utf-8"))),
                    (self.c.c_void_p, self._nsstring(self.TEXT)),
                )
            if png:
                data = self._nsdata(png)
                put(board, data, self.PNG)
                rep = self._image_rep(data)
                tiff = self._send(self.c.c_void_p, rep, b"TIFFRepresentation") if rep else None
                if tiff:
                    put(board, tiff, self.TIFF)  # for apps that only paste TIFF

        self._pooled(write)
