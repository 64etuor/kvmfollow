"""A real hub and node over loopback, with fake devices and clipboard."""

import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from kvmfollow import node
from kvmfollow.devices import ReceiverBackend
from kvmfollow.hub import read_message
from tests import test_hub


class NodeTests(unittest.TestCase):
    def test_switch_overtakes_a_large_copy(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        address = "127.0.0.1:%d" % server.getsockname()[1]
        reading = threading.Event()
        accepted = []

        def slow_hub():  # accepts the copy connection but does not read past its hello
            for _ in range(2):
                conn, _ = server.accept()
                reader = conn.makefile("rb")
                hello = read_message(reader, 4096)
                accepted.append((hello, conn, reader))
            reading.set()

        threading.Thread(target=slow_hub, daemon=True).start()
        clipboard = Mock(supports_files=True)
        backend, done = Mock(settled=True), threading.Event()
        backend.status.return_value = (False, None)
        backend.run = done.wait
        arrived = []

        def make(cfg, keyboard, mouse, callback):
            arrived.append(callback)
            return backend

        cfg = dict(node="a", channel=2, hub=address, token="test", keyboard_pid="0001", mouse_pid="0002")
        with (
            patch.object(node, "make_clipboard", return_value=clipboard),
            patch.object(node, "make_backend", make),
        ):
            threading.Thread(
                target=node.run_node, args=(dict(cfg, clipboard=True, wake_display=False),), daemon=True
            ).start()
            self.assertTrue(reading.wait(5))
        try:
            links = {hello["node"]: (hello, reader) for hello, _, reader in accepted}
            self.assertEqual(set(links), {"a", "a clipboard"})
            self.assertFalse(links["a"][0]["clipboard"])
            self.assertFalse(links["a clipboard"][0]["follow"])
            time.sleep(0.1)
            copy = clipboard.watch.call_args[0][0]
            threading.Thread(target=copy, args=(None, b"x" * 15_000_000), daemon=True).start()
            time.sleep(0.3)  # the copy now fills its socket
            arrived[0]()
            accepted_conn = {hello["node"]: conn for hello, conn, _ in accepted}["a"]
            accepted_conn.settimeout(2)
            self.assertEqual(read_message(links["a"][1], 4096), {"type": "kb_arrived", "channel": 2})
        finally:
            for _, conn, reader in accepted:
                reader.close()
                conn.close()

    def test_receiver_failure_during_setup_is_retried(self):
        backend = ReceiverBackend(1, 2, Mock(), io=Mock())
        backend.connect = Mock(side_effect=OSError("unplugged"))
        with patch("kvmfollow.devices.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                backend.run()
        backend.io.close.assert_called_once()
        self.assertTrue(backend.reopened)


class CopyLinkTests(unittest.TestCase):
    setUp = test_hub.HubTests.setUp
    connect = test_hub.HubTests.connect
    send = staticmethod(test_hub.HubTests.send)
    receive = staticmethod(test_hub.HubTests.receive)

    def test_copy_link_gets_no_switches(self):
        _, target = self.connect("target")
        source, _ = self.connect("source")
        self.receive(target)
        self.hub.clients["target"].follow = False
        self.send(source, type="kb_arrived", channel=2)
        self.send(source, type="clip", text="x")
        self.assertEqual(self.receive(target)["type"], "clip")
