"""Change tracking and clipboard size limits."""

import hashlib
import logging
import os
import threading
import time
import unicodedata

log = logging.getLogger(__name__)

MAX_CLIP_BYTES = 1_000_000  # larger clipboard text is not shared
MAX_IMAGE_BYTES = 16_000_000  # larger clipboard images (as PNG) are not shared
CLIP_POLL = 0.4  # seconds between clipboard change checks (macOS / Windows)


HELD_RETRY = 3  # seconds between attempts to place a clipboard item the OS refused


def file_key(path):
    try:
        info = os.stat(path)
        version = info.st_size, info.st_mtime_ns  # an edited file is worth sharing again
    except OSError:
        version = None
    return unicodedata.normalize("NFC", path), version


def clip_fingerprint(text, png, files=()):
    if files:
        # The OS may add a name or icon to copied files, so only the files count.
        return tuple(file_key(path) for path in files)
    return (
        hashlib.sha256(text.encode("utf-8")).digest() if text is not None else None,
        hashlib.sha256(png).digest() if png else None,
    )


def describe_clip(item):
    parts = []
    if item.get("text") is not None:
        parts.append("%d chars" % len(item["text"]))
    if item.get("image"):
        size = len(item["image"]) * 3 // 4  # base64 -> bytes, near enough for a log line
        parts.append("image %d KB" % (size // 1024) if size >= 1024 else "image %d bytes" % size)
    if item.get("files"):
        size = sum(len(entry["data"]) for entry in item["files"]) * 3 // 4
        parts.append("%d file(s), %d KB" % (len(item["files"]), (size + 1023) // 1024))
    return ", ".join(parts) or "empty"


class PolledClipboard:
    """Change tracking shared by the macOS and Windows clipboards.

    `last` fingerprints the item most recently seen or written here, so an item
    written from the network is not echoed back as a local copy. Subclasses
    provide `_change_count()`, `_read() -> (text, png, files, secret)` and
    `_write(text, png, files)`; reading back what `_write` stored must return the
    same file paths, or without files the same text and PNG bytes.
    """

    supports_files = True

    def __init__(self):
        self.lock = threading.Lock()
        self.last = None
        self.held = None  # newest item the clipboard would not take yet

    def _changed_item(self):
        text, png, files, secret = self._read()
        if secret:
            log.info("clipboard holds a password-manager secret; not shared")
            return None
        if text is None and png is None and not files:
            return None
        fingerprint = clip_fingerprint(text, png, files)
        if fingerprint == self.last:
            return None
        self.last = fingerprint
        return text, png, files

    def watch(self, on_copy):
        with self.lock:
            count = self._change_count()
            try:
                self.last = clip_fingerprint(*self._read()[:3])
            except Exception as error:
                log.warning("clipboard read failed: %s", error)
        attempted = 0.0
        while True:
            time.sleep(CLIP_POLL)
            with self.lock:
                if self.held is not None:
                    # Windows refuses all clipboard access while the session is locked;
                    # keep trying so the item lands when the user unlocks.
                    if time.time() - attempted < HELD_RETRY:
                        continue
                    attempted = time.time()
                    try:
                        self._write(*self.held)
                    except OSError:
                        continue
                    log.info("held clipboard item applied")
                    self.held = None
                    count = self._change_count()
                    continue
                now = self._change_count()
                if now == count:
                    continue
                count = now
                try:
                    item = self._changed_item()
                except Exception as error:
                    log.warning("clipboard read failed: %s", error)
                    continue
            if item is not None:
                on_copy(*item)
                del item

    def set(self, text, png, files=()):
        """Write the item. False means the clipboard refused it and it is held for later."""
        with self.lock:
            self.last = clip_fingerprint(text, png, files)
            try:
                self._write(text, png, files)
            except OSError as error:
                self.held = (text, png, files)
                log.info("clipboard unavailable (%s); holding the item", error)
                return False
            self.held = None
            return True
