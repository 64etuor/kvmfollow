"""Change tracking and clipboard size limits."""

import hashlib
import json
import logging
import os
import threading
import time
import unicodedata

log = logging.getLogger(__name__)

MAX_CLIP_BYTES = 1_000_000  # larger clipboard text is not shared
MAX_IMAGE_BYTES = 16_000_000  # larger clipboard images (as PNG) are not shared
CLIP_POLL = 0.4  # seconds between clipboard change checks (macOS / Windows)


SAME_COPY = 2  # seconds in which identical changes count as one copy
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
        # Windows stores CRLF and reads back LF.
        hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).digest() if text is not None else None,
        hashlib.sha256(png).digest() if png else None,
    )


def state_key(fingerprint):
    return hashlib.sha256(repr(fingerprint).encode("utf-8")).hexdigest()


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
    written from the network is not echoed back as a local copy. Copying the same
    local item again does share it again: peers may have dropped it. Subclasses
    provide `_change_count()`, `_read() -> (text, png, files, secret)` and
    `_write(text, png, files)`; reading back what `_write` stored must return the
    same file paths, or without files the same text and PNG bytes. `_clear(count)`
    empties the clipboard unless its change count is no longer `count`.
    """

    supports_files = True

    def __init__(self):
        self.lock = threading.Lock()
        self.last = None
        self.received = False  # whether `last` came from the network
        self.seen = float("-inf")  # when `last` was last found on the clipboard
        self.written = None  # change count right after the last write from the network
        self.held = None  # newest item the clipboard would not take yet
        self.ttl = 0  # seconds to keep a received image or files; 0 keeps them
        self.expires = None  # when to clear the item on the clipboard, in wall-clock time
        self.held_expires = None
        self.state_path = None  # where to remember an expiry across restarts

    def _save_expiry(self):
        """Store only a hash of the item, never its content."""
        if self.state_path is None:
            return
        try:
            if self.expires is None:
                if self.state_path.exists():
                    self.state_path.unlink()
                return
            self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"item": state_key(self.last), "expires": self.expires}))
        except OSError as error:
            log.warning("could not store the clipboard expiry: %s", error)

    def _disown(self):
        """Stop the expiry, also for later runs."""
        if self.expires is not None:
            self.expires = None
            self._save_expiry()

    def _load_expiry(self):
        if self.state_path is None:
            return
        try:
            state = json.loads(self.state_path.read_text())
            if state["item"] == state_key(self.last):
                self.received, self.expires = True, float(state["expires"])
            else:
                self.state_path.unlink()  # replaced while this was not running
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _changed_item(self):
        text, png, files, secret = self._read()
        fingerprint = clip_fingerprint(text, png, files)
        if secret or fingerprint != self.last:
            self._disown()  # the received item is gone; never drop a local copy
        if secret:
            log.info("clipboard holds a password-manager secret; not shared")
            return None
        if text is None and png is None and not files:
            return None
        seen, self.seen = self.seen, time.monotonic()
        # One copy can change the clipboard more than once, for example when
        # Explorer renders a format only as it is read.
        again = self.seen - seen >= SAME_COPY and self._change_count() != self.written
        if fingerprint == self.last and (self.received or not again):
            if again:
                self._disown()  # the user copied the received item, so it is theirs now
            return None
        self.last, self.received = fingerprint, False
        return text, png, files

    def _drop_expired(self, count):
        """Clear a received item past its time; `count` is the last change count seen."""
        if self.expires is None or time.time() < self.expires:
            return
        try:
            self._clear(count)
        except OSError:  # locked or busy
            self.expires = time.time() + HELD_RETRY
            return
        self._disown()
        self.last = None
        log.info("received clipboard item expired; dropped")

    def _begin(self):
        """Take what is already on the clipboard as known; None if it is out of reach."""
        count = self._change_count()
        try:
            self.last = clip_fingerprint(*self._read()[:3])
        except OSError:  # locked or busy
            return None
        except Exception as error:
            log.warning("clipboard read failed: %s", error)
        else:
            self._load_expiry()
        return count

    def watch(self, on_copy):
        with self.lock:
            count = self._begin()
        attempted = 0.0
        busy = None  # change count last reported as unreadable
        while True:
            time.sleep(CLIP_POLL)
            with self.lock:
                if self.held_expires is not None and time.time() >= self.held_expires:
                    self.held = self.held_expires = None
                    log.info("held clipboard item expired; dropped")
                if self.held is not None:
                    # Windows refuses all clipboard access while the session is locked;
                    # keep trying so the item lands when the user unlocks.
                    if time.time() - attempted < HELD_RETRY:
                        continue
                    attempted = time.time()
                    try:
                        self._apply(self.held, self.held_expires)
                    except OSError:
                        continue
                    except Exception as error:  # a bad image must not end the watcher
                        self.held = self.held_expires = None
                        log.warning("could not apply held clipboard item: %s", error)
                        continue
                    log.info("held clipboard item applied")
                    continue
                if count is None:
                    count = self._begin()
                    continue
                now = self._change_count()
                if now == count:
                    self._drop_expired(count)
                    continue
                try:
                    item = self._changed_item()
                except OSError as error:  # in use by another application; read it next time
                    if busy != now:
                        busy = now
                        log.warning("clipboard read failed: %s", error)
                    continue
                except Exception as error:
                    count = now
                    self._disown()  # perhaps a local copy; never clear it
                    log.warning("clipboard read failed: %s", error)
                    continue
                count = now
            if item is not None:
                on_copy(*item)
                del item

    def _apply(self, item, expires):
        """Write an item, leaving the tracking of the current one alone if that fails."""
        previous, self.last = self.last, clip_fingerprint(*item)
        try:
            self._write(*item)
        except Exception:
            self.last = previous
            raise
        self.expires = expires
        self.received, self.seen, self.written = True, time.monotonic(), self._change_count()
        self.held = self.held_expires = None
        self._save_expiry()

    def set(self, text, png, files=()):
        """Write the item. False means the clipboard refused it and it is held for later."""
        with self.lock:
            # Text is small and often wanted later, so only images and files expire.
            expires = time.time() + self.ttl if self.ttl and (png or files) else None
            try:
                self._apply((text, png, files), expires)
            except OSError as error:
                self.held, self.held_expires = (text, png, files), expires
                log.info("clipboard unavailable (%s); holding the item", error)
                return False
            return True
