"""Relay switch events without waiting for slow clipboard receivers."""

import json
import logging
import queue
import socket
import threading
import time
from dataclasses import dataclass, field

from .clipboard.base import describe_clip

log = logging.getLogger(__name__)
PING_INTERVAL = 20
SEND_TIMEOUT = 5
MAX_FRAME = 28_000_000  # base64 PNG plus escaped text and JSON overhead


@dataclass(eq=False)
class Peer:
    name: str
    conn: socket.socket
    clipboard: bool
    outbox: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=8))

    def stop(self):
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.outbox.put_nowait(None)
        except queue.Full:
            pass  # shutdown makes the next send fail

    def write(self):
        for data in iter(self.outbox.get, None):
            # A socket-wide timeout would disconnect idle readers too.
            deadline = threading.Timer(SEND_TIMEOUT, self.stop)
            deadline.start()
            try:
                self.conn.sendall(data)
            except OSError as error:
                log.warning("ending link to %s: %s", self.name, error)
                self.stop()
                return
            finally:
                deadline.cancel()


def read_message(reader, limit):
    line = reader.readline(limit + 1)
    if not line:
        raise EOFError
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("incomplete or oversized message")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("expected a JSON object")
    return message


class Hub:
    def __init__(self, token):
        self.token = token
        self.clients = {}
        self.lock = threading.Lock()

    def broadcast(self, message, sender=None):
        data = (json.dumps(message) + "\n").encode()
        stalled = []
        with self.lock:
            if sender and self.clients.get(sender.name) is not sender:
                return
            for peer in self.clients.values():
                if message["type"] == "clip" and (peer is sender or not peer.clipboard):
                    continue
                try:
                    peer.outbox.put_nowait(data)
                except queue.Full:
                    stalled.append(peer)
        for peer in stalled:
            log.warning("outbound queue full for %s", peer.name)
            peer.stop()

    def relay(self, peer, message):
        if message.get("type") == "kb_arrived":
            channel = message.get("channel")
            if type(channel) is not int or channel not in (1, 2, 3):
                raise ValueError("invalid channel")
            log.info("keyboard arrived at %s (ch%d)", peer.name, channel)
            self.broadcast({"type": "follow", "channel": channel, "origin": peer.name}, peer)
        elif message.get("type") == "clip" and peer.clipboard:
            text, image = message.get("text"), message.get("image")
            if any(value is not None and not isinstance(value, str) for value in (text, image)):
                raise ValueError("invalid clipboard item")
            if text is None and not image:
                return
            log.info("clipboard from %s (%s)", peer.name, describe_clip(message))
            self.broadcast({"type": "clip", "text": text, "image": image, "origin": peer.name}, peer)

    def handle(self, conn):
        peer = None
        try:
            with conn.makefile("rb") as reader:
                conn.settimeout(10)
                hello = read_message(reader, 4096)
                name = hello.get("node")
                if hello.get("type") != "hello" or hello.get("token") != self.token:
                    log.warning("rejected hub connection")
                    return
                if not isinstance(name, str) or not name.strip() or not name.isprintable():
                    raise ValueError("invalid node name")
                conn.settimeout(None)
                peer = Peer(name, conn, hello.get("clipboard") is True)
                with self.lock:
                    previous = self.clients.get(name)
                    self.clients[name] = peer
                if previous:
                    previous.stop()
                threading.Thread(target=peer.write, daemon=True).start()
                log.info("node %s connected", name)
                while True:
                    self.relay(peer, read_message(reader, MAX_FRAME))
        except EOFError:
            pass
        except (OSError, ValueError) as error:
            log.warning("hub connection ended: %s", error)
        finally:
            if peer:
                with self.lock:
                    if self.clients.get(peer.name) is peer:
                        del self.clients[peer.name]
                peer.stop()
                log.info("node %s disconnected", peer.name)
            conn.close()

    def serve(self, server):
        next_ping = time.monotonic() + PING_INTERVAL
        while True:
            if time.monotonic() >= next_ping:
                self.broadcast({"type": "ping"})
                next_ping = time.monotonic() + PING_INTERVAL
            server.settimeout(max(0.01, next_ping - time.monotonic()))
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()


def run_hub(listen, token):
    host, port = listen.rsplit(":", 1)
    with socket.create_server((host, int(port))) as server:
        log.info("hub listening on %s", listen)
        Hub(token).serve(server)
