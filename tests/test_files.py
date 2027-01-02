"""Copied files: packing, storage, native formats and delivery. No system clipboard access."""

import os
import struct
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_hostile_names_stay_inside_the_batch(self):
        names = ["../../evil", "..\\evil", "/etc/passwd", "..", "", "C:x", "NUL.csv", "a.csv", "A.csv"]
        entries = [{"name": name, "data": "YQ=="} for name in names]
        paths = files.unpack_files(entries, self.root / "in")
        self.assertEqual(len({path.casefold() for path in paths}), len(names))
        self.assertEqual(len({os.path.dirname(os.path.realpath(path)) for path in paths}), 1)
        self.assertEqual(files.safe_name("NUL.csv"), "_NUL.csv")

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
        other = self.root / "b #1%.csv"
        other.write_bytes(b"b")
        paths = [str(self.source), str(other)]
        for png in (None, b"not decoded"):
            clipboard.set(None, png, paths)
            _, image, found, _ = clipboard._read()
            self.assertEqual([unicodedata.normalize("NFC", path) for path in found], paths)
            self.assertEqual(image, png)
            self.assertIsNone(clipboard._changed_item())
        clipboard.set("text", None)
        self.assertEqual(clipboard._read(), ("text", None, [], False))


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
