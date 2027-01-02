"""Copied files: packing, storage, native formats and delivery. No system clipboard access."""

import os
import shlex
import struct
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kvmfollow.clipboard import files
from kvmfollow.clipboard.base import PolledClipboard
from kvmfollow.clipboard.macos import MacClipboard
from kvmfollow.clipboard.windows import build_hdrop, parse_hdrop
from tests import test_hub

NAME = "스물 장소 3f77_all.csv"


class FileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / NAME
        self.source.write_bytes(b"\xef\xbb\xbfa,b\r\n1,2\r\n")

    def test_round_trip_keeps_name_and_bytes(self):
        entries = files.pack_files([str(self.source)])
        entries[0]["name"] = unicodedata.normalize("NFD", NAME)
        (path,) = files.unpack_files(entries, self.root / "in")
        self.assertEqual(os.path.basename(path), NAME)
        self.assertEqual(Path(path).read_bytes(), self.source.read_bytes())

    def test_refuses_folders_and_large_files(self):
        with self.assertRaisesRegex(ValueError, "folders"):
            files.pack_files([str(self.source), str(self.root)])
        with patch.object(files, "MAX_FILES_BYTES", 5), self.assertRaisesRegex(ValueError, "larger"):
            files.pack_files([str(self.source)])

    def test_receiver_enforces_limits_before_writing(self):
        entry = {"name": "a", "data": "YWFhYWFhYWFh"}
        with self.assertRaises(ValueError):
            files.unpack_files([entry] * 101, self.root / "in")
        with patch.object(files, "MAX_FILES_BYTES", 5), self.assertRaises(ValueError):
            files.unpack_files([entry], self.root / "in")
        self.assertFalse((self.root / "in").exists())

    def test_hostile_names_stay_inside_the_batch(self):
        names = ["../../evil", "..\\evil", "/etc/passwd", "..", "", "C:x", "NUL.csv", "a.csv", "A.csv"]
        entries = [{"name": name, "data": "YQ=="} for name in names]
        paths = files.unpack_files(entries, self.root / "in")
        self.assertEqual(len({path.casefold() for path in paths}), len(names))
        self.assertEqual(len({os.path.dirname(os.path.realpath(path)) for path in paths}), 1)
        self.assertEqual(files.safe_name("NUL.csv"), "_NUL.csv")
        self.assertEqual(files.safe_name("a\x7f\x9bb\n.csv"), "a__b_.csv")

    def test_only_long_names_are_shortened(self):
        name = "1. Meeting notes for January 2027"
        self.assertEqual(files.safe_name(name), name)
        self.assertEqual(files.safe_name("a" * 300 + ".csv"), "a" * 146 + ".csv")

    def test_only_two_batches_remain(self):
        entries = files.pack_files([str(self.source)])
        for _ in range(4):
            latest = files.unpack_files(entries, self.root / "in")
        self.assertEqual(len(list((self.root / "in").iterdir())), 2)
        self.assertTrue(os.path.exists(latest[0]))

    def test_hdrop_layout(self):
        paths = ["C:\\Users\\me\\" + NAME, "D:\\b.csv"]
        raw = build_hdrop(paths)
        self.assertEqual(struct.unpack_from("<I", raw)[0], 20)
        self.assertEqual(parse_hdrop(raw + b"\x00" * 6), paths)
        self.assertEqual(parse_hdrop(build_hdrop([])), [])

    def test_received_files_are_not_echoed_but_edits_are_shared(self):
        class Fake(PolledClipboard):
            def _change_count(self):
                return 1

            def _write(self, text, png, paths):
                self.item = "added by the OS", None, paths, False

            def _read(self):
                return self.item

        clipboard = Fake()
        clipboard.set(None, None, [str(self.source)])
        self.assertIsNone(clipboard._changed_item())
        self.source.write_bytes(b"edited")
        self.assertEqual(clipboard._changed_item()[2], [str(self.source)])

    @unittest.skipUnless(sys.platform == "darwin", "needs NSPasteboard")
    def test_private_macos_pasteboard(self):
        clipboard = MacClipboard()
        c = clipboard.c
        board = clipboard._send(c.c_void_p, clipboard._class(b"NSPasteboard"), b"pasteboardWithUniqueName")
        clipboard._send(c.c_void_p, board, b"retain")
        self.addCleanup(clipboard._send, None, board, b"releaseGlobally")
        clipboard._board = lambda: board
        other = self.root / "b #1% $(id)'s.csv"
        other.write_bytes(b"b")
        paths = [str(self.source), str(other)]
        for png in (None, b"not decoded"):
            clipboard.set(None, png, paths)
            text, image, found, _ = clipboard._read()
            self.assertEqual(text, " ".join(shlex.quote(path) for path in paths))
            self.assertEqual([unicodedata.normalize("NFC", path) for path in found], paths)
            self.assertEqual(image, png)
            self.assertIsNone(clipboard._changed_item())
        count = clipboard._change_count()
        clipboard._clear(count - 1)  # something newer was copied
        self.assertEqual(len(clipboard._read()[2]), 2)
        clipboard._clear(count)
        self.assertEqual(clipboard._read(), (None, None, [], False))
        clipboard.set("text", None)
        self.assertEqual(clipboard._read(), ("text", None, [], False))


class ExpiryTests(unittest.TestCase):
    class Fake(PolledClipboard):
        def __init__(self):
            super().__init__()
            self.ttl, self.count, self.item, self.locked = 60, 0, (None, None, ()), False

        def _change_count(self):
            return self.count

        def _read(self):
            return (*self.item, False)

        def _write(self, *item):
            if self.locked:
                raise OSError("locked")
            self.count, self.item = self.count + 1, item

        def _clear(self, count):
            if self.count == count:
                self._write(None, None, ())

    def expire(self, clipboard, after=61):
        with patch("kvmfollow.clipboard.base.time.time", return_value=time.time() + after):
            clipboard._drop_expired(clipboard.count)

    def test_received_image_expires_but_text_and_local_copies_stay(self):
        clipboard = self.Fake()
        clipboard.set(None, b"png")
        clipboard._drop_expired(clipboard.count)
        self.assertEqual(clipboard.item[1], b"png")
        self.assertIsNone(clipboard._changed_item())  # the watcher sees our own write
        self.expire(clipboard)
        self.assertEqual(clipboard.item, (None, None, ()))

        clipboard.set("text", None)
        self.expire(clipboard)
        self.assertEqual(clipboard.item[0], "text")

        clipboard.set(None, b"png")
        clipboard._write(None, b"local", ())
        self.assertEqual(clipboard._changed_item()[1], b"local")
        self.expire(clipboard)
        self.assertEqual(clipboard.item[1], b"local")

    def test_locked_clipboard(self):
        clipboard = self.Fake()
        clipboard.set(None, b"png")
        clipboard.locked = True
        self.expire(clipboard)
        self.assertIsNotNone(clipboard.expires)  # retried later
        self.assertFalse(clipboard.set(None, b"held"))
        clipboard.locked = False
        self.expire(clipboard, 120)  # the older item still expires on its own
        self.assertEqual(clipboard.item, (None, None, ()))

    def test_failed_write_never_expires_local_content(self):
        clipboard = self.Fake()
        clipboard.item = (None, b"local", ())
        with patch.object(clipboard, "_write", side_effect=ValueError("bad image")):
            with self.assertRaises(ValueError):
                clipboard.set(None, b"png")
        self.assertIsNone(clipboard.expires)

    def watch(self, clipboard, steps):
        """Run the real loop, calling one step per poll and then stopping."""
        steps = iter(steps)
        copies = []

        def sleep(_):
            step = next(steps, None)
            if step is None:
                raise KeyboardInterrupt
            step()

        with patch("kvmfollow.clipboard.base.time.sleep", sleep), self.assertRaises(KeyboardInterrupt):
            clipboard.watch(lambda *item: copies.append(item))
        return copies

    def test_watch_drops_held_item_when_expired(self):
        clipboard = self.Fake()
        clipboard.locked, clipboard.ttl = True, -1
        copies = self.watch(clipboard, [lambda: clipboard.set(None, b"held"), lambda: None])
        self.assertIsNone(clipboard.held)
        self.assertEqual(copies, [])

    def test_watch_keeps_local_copy_it_could_not_read(self):
        clipboard = self.Fake()

        def copy_unreadable():
            clipboard._write("local", None, ())
            clipboard._read = lambda: 1 / 0

        def expire():
            self.expire(clipboard)

        self.watch(clipboard, [lambda: clipboard.set(None, b"png"), copy_unreadable, expire])
        self.assertEqual(clipboard.item[0], "local")

    def test_watch_shares_a_repeated_copy_once_each(self):
        clipboard = self.Fake()
        clipboard.item = (None, None, ("same.csv",))  # already there when the node starts
        now = [100.0]

        def copy(seconds):
            now[0] += seconds
            clipboard._write(None, None, ("same.csv",))

        steps = [lambda: copy(0), lambda: copy(0.4), lambda: copy(60), lambda: None]
        with patch("kvmfollow.clipboard.base.time.monotonic", lambda: now[0]):
            copies = self.watch(clipboard, steps)
        self.assertEqual(len(copies), 2)

        def rewrite():  # a clipboard manager storing the received item again
            now[0] += 60
            clipboard._write(None, b"png", ())

        with patch("kvmfollow.clipboard.base.time.monotonic", lambda: now[0]):
            copies = self.watch(clipboard, [lambda: clipboard.set(None, b"png"), rewrite, lambda: None])
        self.assertEqual(copies, [])

    def test_expiry_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as root:
            first, second, other = self.Fake(), self.Fake(), self.Fake()
            for clipboard in (first, second, other):
                clipboard.state_path = Path(root, "state.json")
            first.set(None, b"png")
            self.assertNotIn("png", first.state_path.read_text())
            second.item, other.item = first.item, (None, b"local", ())
            self.watch(other, [lambda: self.expire(other)])
            self.assertEqual(other.item[1], b"local")
            self.assertFalse(other.state_path.exists())
            first.set(None, b"png")
            self.watch(second, [lambda: self.expire(second)])
            self.assertEqual(second.item, (None, None, ()))
            self.assertFalse(second.state_path.exists())
            first.set("text", None)
            self.assertFalse(first.state_path.exists())

    def test_user_recopy_of_received_item_is_kept(self):
        clipboard = self.Fake()
        with patch("kvmfollow.clipboard.base.time.monotonic", side_effect=[10, 10.4, 60]):
            clipboard.set(None, b"png")
            self.assertIsNone(clipboard._changed_item())
            self.assertIsNotNone(clipboard.expires)
            clipboard._write(None, b"png", ())
            self.assertIsNone(clipboard._changed_item())
        self.assertIsNone(clipboard.expires)

    def test_late_look_at_our_own_write_keeps_the_expiry(self):
        clipboard = self.Fake()
        with patch("kvmfollow.clipboard.base.time.monotonic", side_effect=[10, 60]):
            clipboard.set(None, b"png")
            self.assertIsNone(clipboard._changed_item())
        self.assertIsNotNone(clipboard.expires)

    def test_restart_on_a_locked_desktop_restores_the_expiry(self):
        with tempfile.TemporaryDirectory() as root:
            first, second = self.Fake(), self.Fake()
            first.state_path = second.state_path = Path(root, "state.json")
            first.set(None, b"png")
            second.item, read = first.item, second._read
            second._read = Mock(side_effect=OSError("locked"))

            def unlock():
                second._read = read

            copies = self.watch(second, [lambda: None, unlock, lambda: None])
            self.assertEqual((second.expires, copies), (first.expires, []))

    def test_crlf_text_is_not_echoed(self):
        clipboard = self.Fake()
        clipboard.set("a\r\nb", None)
        clipboard.item = ("a\nb", None, ())
        self.assertIsNone(clipboard._changed_item())

    def test_watch_retries_a_busy_clipboard(self):
        clipboard = self.Fake()
        reads = [OSError("busy"), None]
        read = clipboard._read

        def flaky():
            error = reads.pop(0) if reads else None
            if error:
                raise error
            return read()

        def copy():
            clipboard._write("local", None, ())
            clipboard._read = flaky

        self.assertEqual(self.watch(clipboard, [copy, lambda: None]), [("local", None, ())])

    def test_watch_applies_held_item_without_echo(self):
        clipboard = self.Fake()
        clipboard.locked = True

        def unlock():
            clipboard.locked = False

        with patch("kvmfollow.clipboard.base.HELD_RETRY", 0):
            copies = self.watch(clipboard, [lambda: clipboard.set(None, b"held"), unlock, lambda: None])
        self.assertEqual((clipboard.item[1], clipboard.held, copies), (b"held", None, []))
        self.assertIsNotNone(clipboard.expires)

    def test_old_batches_are_deleted(self):
        with tempfile.TemporaryDirectory() as root:
            old, new = Path(root, "old"), Path(root, "new")
            old.mkdir()
            new.mkdir()
            os.utime(old, (1, 1))
            files.drop_old_files(60, root)
            self.assertEqual([path.name for path in Path(root).iterdir()], ["new"])
            files.drop_old_files(60, Path(root, "missing"))


class FileRelayTests(unittest.TestCase):
    setUp = test_hub.HubTests.setUp
    connect = test_hub.HubTests.connect
    send = staticmethod(test_hub.HubTests.send)
    receive = staticmethod(test_hub.HubTests.receive)

    def test_files_reach_only_capable_peers(self):
        _, old = self.connect("old")
        _, target = self.connect("target")
        self.hub.clients["target"].files = True
        source, _ = self.connect("source")
        for stream in (old, old, target):
            self.receive(stream)
        entries = [{"name": NAME, "data": "YQ=="}]
        self.send(source, type="clip", files=entries)
        self.send(source, type="clip", files=entries, image="YWJj")
        self.send(source, type="kb_arrived", channel=2)
        message = self.receive(old)
        self.assertEqual((message["image"], "files" in message), ("YWJj", False))
        # The second copy may supersede the first while it waits in the outbox.
        self.assertEqual(self.receive(target)["files"], entries)

    def test_malformed_files_end_the_connection(self):
        source, reader = self.connect("source")
        self.send(source, type="clip", files=[{"name": 1, "data": "YQ=="}])
        self.assertEqual(reader.read(), b"")


if __name__ == "__main__":
    unittest.main()
