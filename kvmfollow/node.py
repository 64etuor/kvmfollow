"""Coordinate keyboard arrivals, local devices and optional clipboard sharing."""

import base64
import logging
import threading
import time
from pathlib import Path

from .clipboard import make_clipboard
from .clipboard.base import MAX_CLIP_BYTES, MAX_IMAGE_BYTES, describe_clip
from .clipboard.files import MAX_FILES_BYTES, drop_old_files, pack_files, unpack_files
from .devices import ReceiverBackend, make_backend
from .follow import Follower, wake_display
from .hidpp import HidppError
from .network import HubLink

log = logging.getLogger(__name__)
EXPIRE_MINUTES = 10  # default life of a received image or files
FILE_GRACE = 60  # seconds files outlive their clipboard entry, for a paste still running


def run_node(cfg):
    channel = int(cfg["channel"])
    kb_pid, mouse_pid = int(cfg["keyboard_pid"], 16), int(cfg["mouse_pid"], 16)
    link = copies = None

    def keyboard_arrived(wake=True):
        cancel = follower.select(channel)
        if cancel is None:
            return

        if wake and cfg.get("wake_display", True):
            threading.Thread(target=wake_display, args=(cancel,), daemon=True).start()

        def announce():
            for delay in (0, 2, 4, 8):
                if cancel.wait(delay):
                    return
                if delay:
                    if backend.mouse_present():
                        return
                    try:
                        here, current = backend.status(kb_pid)
                    except (HidppError, OSError) as error:
                        log.warning("keyboard recheck: %s", error)
                        continue
                    if not here or current != channel or cancel.is_set():
                        return
                    log.info("mouse absent; re-announcing keyboard on ch%d", channel)
                link.send({"type": "kb_arrived", "channel": channel})
            if not cancel.wait(3) and not backend.mouse_present():
                log.warning("mouse not detected after keyboard arrival on ch%d", channel)

        threading.Thread(target=announce, daemon=True).start()

    def follow(target, origin):
        # The hub echoes our own announcement. Local arrivals already handled it.
        if target != channel:
            follower.select(target)

    clipboard = None
    ttl = cfg.get("clipboard_expire_minutes", EXPIRE_MINUTES) * 60
    if cfg.get("clipboard", False):
        try:
            clipboard = make_clipboard()
            clipboard.ttl = ttl
            clipboard.state_path = Path("~/.cache/kvmfollow/received.json").expanduser()
        except Exception as error:
            log.warning("clipboard sharing unavailable: %s", error)

    def local_copy(text, png, files=()):
        item = {"type": "clip"}
        if files:
            try:
                item["files"] = pack_files(files)
            except (OSError, ValueError) as error:
                log.warning("copied files not shared: %s", getattr(error, "strerror", None) or error)
            else:
                text = None  # just the file names
                size = sum(len(entry["data"]) for entry in item["files"]) * 3 // 4
                if png and size + len(png) > MAX_FILES_BYTES:
                    png = None  # both would not fit in one message
        if text is not None:
            if len(text.encode("utf-8")) > MAX_CLIP_BYTES:
                log.info("clipboard text of %d chars is too large to share", len(text))
            else:
                item["text"] = text
        if png:
            if len(png) > MAX_IMAGE_BYTES:
                log.info("clipboard image of %d KB is too large to share", len(png) // 1024)
            else:
                item["image"] = base64.b64encode(png).decode("ascii")
        if len(item) == 1:
            return
        log.info("clipboard copied here (%s); sharing", describe_clip(item))
        copies.send(item)

    def expire_files():
        while True:
            time.sleep(30)  # first let the clipboard forget files that expired while stopped
            drop_old_files(ttl + FILE_GRACE)

    def remote_copy(item, origin):
        try:
            applied = clipboard.set(
                item.get("text"),
                base64.b64decode(item["image"]) if item.get("image") else None,
                unpack_files(item["files"]) if item.get("files") else (),
            )
        except Exception as error:  # a bad image must not take the link thread down
            log.warning("could not set clipboard from %s: %s", origin, error)
            return
        log.info(
            "clipboard received from %s (%s)%s",
            origin,
            describe_clip(item),
            "" if applied is not False else "; held until the clipboard is reachable",
        )

    def announce_keyboard():
        """Say where the keyboard is whenever the link comes up.

        A switch that happened while the hub was unreachable left the mouse on
        another machine with nobody to tell; re-announcing heals that as soon as
        the link is back.
        """
        for _ in range(20):  # the receiver may still be opening
            if getattr(backend, "settled", True):
                break
            time.sleep(0.5)
        if isinstance(backend, ReceiverBackend):
            # A sleeping keyboard may ignore HID++ despite an online Bolt slot.
            here = backend.settled and backend.alive and backend._online(kb_pid)
        else:
            try:
                here, _ = backend.status(kb_pid)
            except (HidppError, OSError) as error:
                log.warning("cannot check the keyboard after reconnect: %s", error)
                return
        if here:
            log.info("keyboard is here; announcing it after connecting")
            keyboard_arrived(wake=False)

    backend = make_backend(cfg, kb_pid, mouse_pid, keyboard_arrived)
    follower = Follower(backend, channel, cfg.get("monitor", {}))
    if isinstance(backend, ReceiverBackend):
        backend.on_mouse_arrived = follower.mouse_arrived
    link = HubLink(
        cfg["hub"],
        cfg["token"],
        cfg["node"],
        follow,
        None,
        announce_keyboard,
    )
    threading.Thread(target=link.run, daemon=True).start()
    if clipboard:
        # A large copy takes seconds to send. On its own connection it cannot hold up
        # a switch, which would then arrive late and pull the mouse back. The name
        # differs because the hub keeps one connection per name.
        copies = HubLink(
            cfg["hub"],
            cfg["token"],
            cfg["node"] + " clipboard",
            lambda channel, origin: None,
            remote_copy,
            files=clipboard.supports_files,
            control=False,
        )
        threading.Thread(target=copies.run, daemon=True).start()
        threading.Thread(target=clipboard.watch, args=(local_copy,), daemon=True).start()
        if ttl and clipboard.supports_files:
            threading.Thread(target=expire_files, daemon=True).start()
    log.info(
        "node %s on ch%d using %s, clipboard %s",
        cfg["node"],
        channel,
        type(backend).__name__,
        type(clipboard).__name__ if clipboard else "off",
    )
    backend.run()
