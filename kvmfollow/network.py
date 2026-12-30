"""Client transport and reconnection after network changes."""

import json
import logging
import socket
import threading
import time

from .hub import MAX_FRAME, PING_INTERVAL, read_message

log = logging.getLogger(__name__)
HUB_TIMEOUT = 3 * PING_INTERVAL
RECONNECT_MAX = 5


class HubLink:
    """Node-side connection to the hub, reconnecting forever."""

    def __init__(self, address, token, node, on_follow, on_clip, on_connect=None):
        self.address, self.token, self.node = address, token, node
        self.on_follow, self.on_clip, self.on_connect = on_follow, on_clip, on_connect
        self.conn = None
        self.lock = threading.Lock()
        self.last_heard = 0.0  # wall clock, so time spent asleep counts

    def send(self, msg):
        """Recheck keyboard ownership on reconnect instead of replaying stale arrivals."""
        with self.lock:
            silent = time.time() - self.last_heard
            if self.conn is not None and silent > HUB_TIMEOUT:
                # The hub pings every PING_INTERVAL, so this machine was probably asleep
                # and the hub may have dropped a link this side still thinks is open;
                # data sent into it would vanish. Reconnect first (the reader wakes on
                # shutdown), and recheck device state on the new link.
                log.info("hub silent for %ds (asleep?); reconnecting before sending", silent)
                try:
                    self.conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.conn.close()
                self.conn = None
            if self.conn is not None:
                try:
                    self.conn.sendall((json.dumps(msg) + "\n").encode())
                    return
                except OSError as error:
                    log.warning("hub send failed: %s", error)
                    try:
                        self.conn.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            log.warning("hub not connected; dropped %s", msg.get("type"))

    def run(self):
        host, port = self.address.rsplit(":", 1)
        delay = 1
        while True:
            try:
                conn = socket.create_connection((host, int(port)), timeout=10)
                conn.settimeout(HUB_TIMEOUT)
                conn.sendall(
                    (
                        json.dumps(
                            {
                                "type": "hello",
                                "node": self.node,
                                "token": self.token,
                                "clipboard": self.on_clip is not None,
                            }
                        )
                        + "\n"
                    ).encode()
                )
                with self.lock:
                    self.conn = conn
                    self.last_heard = time.time()
                log.info("connected to hub %s", self.address)
                delay = 1
                if self.on_connect:
                    threading.Thread(target=self.on_connect, daemon=True).start()
                with conn.makefile("rb") as reader:
                    while True:
                        msg = read_message(reader, MAX_FRAME)
                        self.last_heard = time.time()
                        if msg.get("type") == "follow":
                            self.on_follow(int(msg["channel"]), msg.get("origin"))
                        elif msg.get("type") == "clip" and self.on_clip:
                            threading.Thread(
                                target=self.on_clip, args=(msg, msg.get("origin")), daemon=True
                            ).start()
            except (OSError, ValueError, EOFError) as error:
                with self.lock:
                    if self.conn is not None:
                        self.conn.close()
                    self.conn = None
                log.info("hub link down (%s); retrying in %ds", error, delay)
                time.sleep(delay)
                # A short cap: outages here are laptops changing network and PCs waking,
                # and the link should be back within seconds of the network returning.
                delay = min(delay * 2, RECONNECT_MAX)
