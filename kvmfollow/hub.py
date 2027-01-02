"""Relay switch events without waiting for slow clipboard receivers."""

import json
import logging
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from .clipboard.base import describe_clip
from .clipboard.files import MAX_FILES

log = logging.getLogger(__name__)
PING_INTERVAL = 20
SEND_TIMEOUT = 5
MIN_SEND_RATE = 1_000_000  # bytes/s a peer must sustain beyond that, so large files can arrive
MAX_FRAME = 28_000_000  # base64 PNG plus escaped text and JSON overhead


@dataclass(eq=False)
class Peer:
    name: str
    conn: socket.socket
    clipboard: bool
    files: bool = False  # older and Linux nodes take only text and images
    follow: bool = True  # false on a link that only carries copies
    outbox: deque = field(default_factory=deque)
    ready: threading.Condition = field(default_factory=threading.Condition)
    closed: bool = False

    def enqueue(self, kind, data):
        """Keep control messages in order and supersede only unwritten copies."""
        with self.ready:
            if self.closed:
                return False
            if kind == "clip":
                for index, (queued, _) in enumerate(self.outbox):
                    if queued == "clip":
                        del self.outbox[index]
                        break
            if len(self.outbox) >= 8:
                return False
            self.outbox.append((kind, data))
            self.ready.notify()
            return True

    def stop(self):
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        with self.ready:
            self.closed = True
            self.outbox.clear()
            self.ready.notify()

    def write(self):
        while True:
            with self.ready:
                self.ready.wait_for(lambda: self.closed or self.outbox)
                if self.closed:
                    return
                _, data = self.outbox.popleft()
            # A socket-wide timeout would disconnect idle readers too.
            deadline = threading.Timer(SEND_TIMEOUT + len(data) / MIN_SEND_RATE, self.stop)
            deadline.start()
            try:
                self.conn.sendall(data)
            except OSError as error:
                log.warning("ending link to %s: %s", self.name, error)
                self.stop()
                return
            finally:
                deadline.cancel()
                del data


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
        plain = data
        if message.get("files"):
            rest = {key: value for key, value in message.items() if key != "files"}
            has_rest = rest.get("text") is not None or rest.get("image")
            plain = (json.dumps(rest) + "\n").encode() if has_rest else None
        stalled = []
        with self.lock:
            if sender and self.clients.get(sender.name) is not sender:
                return
            for peer in self.clients.values():
                if message["type"] == "clip" and (peer is sender or not peer.clipboard):
                    continue
                if message["type"] == "follow" and not peer.follow:
                    continue
                payload = data if peer.files else plain
                if payload is None:
                    continue
                if not peer.enqueue(message["type"], payload):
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
            files = message.get("files")
            if files is not None and not (
                isinstance(files, list)
                and len(files) <= MAX_FILES
                and all(
                    isinstance(entry, dict)
                    and isinstance(entry.get("name"), str)
                    and isinstance(entry.get("data"), str)
                    for entry in files
                )
            ):
                raise ValueError("invalid clipboard files")
            if text is None and not image and not files:
                return
            log.info("clipboard from %s (%s)", peer.name, describe_clip(message))
            item = {"type": "clip", "text": text, "image": image, "origin": peer.name}
            if files:
                item["files"] = files
            self.broadcast(item, peer)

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
                peer = Peer(
                    name,
                    conn,
                    hello.get("clipboard") is True,
                    hello.get("files") is True,
                    hello.get("follow") is not False,
                )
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
