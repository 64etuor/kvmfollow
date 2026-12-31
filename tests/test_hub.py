"""Exercise the wire protocol on real sockets, with no system clipboard access."""

import json
import socket
import threading
import unittest
from unittest.mock import patch

from kvmfollow.hub import Hub, read_message


class HubTests(unittest.TestCase):
    def setUp(self):
        self.hub = Hub("test")
        self.workers = {}

    def connect(self, name, clipboard=True):
        client, server = socket.socketpair()
        client.settimeout(2)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        worker = threading.Thread(target=self.hub.handle, args=(server,), daemon=True)
        worker.start()
        self.workers[name] = worker
        self.addCleanup(worker.join, 2)
        self.addCleanup(client.close)
        reader = client.makefile("rb")
        self.addCleanup(reader.close)
        self.send(client, type="hello", node=name, token="test", clipboard=clipboard)
        # A follow echo is a registration barrier, independent of scheduler timing.
        self.send(client, type="kb_arrived", channel=1)
        self.assertEqual(self.receive(reader)["origin"], name)
        return client, reader

    @staticmethod
    def send(sock, **fields):
        sock.sendall((json.dumps(fields) + "\n").encode())

    @staticmethod
    def receive(reader):
        return read_message(reader, 2_000_000)

    def test_stalled_clipboard_never_blocks_other_peers(self):
        with patch("kvmfollow.hub.SEND_TIMEOUT", 0.5):
            _, slow = self.connect("slow")
            source, _ = self.connect("source")
            _, target = self.connect("target")
            # Larger than the socket buffer. Only the healthy target drains it.
            self.send(source, type="clip", image="A" * 900000)
            self.send(source, type="kb_arrived", channel=3)
            self.assertEqual(len(self.receive(target)["image"]), 900000)
            self.assertEqual(self.receive(target)["channel"], 3)
            self.workers["slow"].join(2)
            self.assertFalse(self.workers["slow"].is_alive())
            self.assertLess(len(slow.read()), 900000)
            self.send(source, type="kb_arrived", channel=2)
            self.assertEqual(self.receive(target)["channel"], 2)

    def test_opt_in_and_no_echo(self):
        _, disabled = self.connect("disabled", False)
        _, target = self.connect("target")
        source, reader = self.connect("source")
        for stream in (disabled, disabled, target):
            self.receive(stream)
        self.send(source, type="clip", text="한글", image="YWJj")
        self.send(source, type="kb_arrived", channel=2)
        self.assertEqual(self.receive(target), dict(type="clip", text="한글", image="YWJj", origin="source"))
        for stream in (disabled, target, reader):
            self.assertEqual(self.receive(stream)["channel"], 2)

    def test_same_name_replaces_previous_connection(self):
        _, old = self.connect("desk")
        client, new = self.connect("desk")
        self.assertEqual(old.read(), b"")
        self.send(client, type="kb_arrived", channel=3)
        self.assertEqual(self.receive(new)["channel"], 3)

    def test_slow_peer_only_receives_latest_pending_copy_and_keeps_switch(self):
        from kvmfollow.hub import Peer

        client, server = socket.socketpair()
        with client, server, client.makefile("rb") as reader:
            client.settimeout(2)
            peer = Peer("slow", server, True)
            self.hub.clients[peer.name] = peer
            self.hub.broadcast({"type": "clip", "text": "obsolete"})
            self.hub.broadcast({"type": "follow", "channel": 2})
            self.hub.broadcast({"type": "clip", "text": "latest"})
            worker = threading.Thread(target=peer.write, daemon=True)
            worker.start()
            try:
                self.assertEqual(self.receive(reader), {"type": "follow", "channel": 2})
                self.assertEqual(self.receive(reader), {"type": "clip", "text": "latest"})
            finally:
                peer.stop()
                worker.join(2)
