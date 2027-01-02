"""GTK clipboard bridge for a graphical Linux session."""

import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time

from .base import MAX_CLIP_BYTES, MAX_IMAGE_BYTES, clip_fingerprint

log = logging.getLogger(__name__)


class GtkClipboard:
    """Linux (GNOME on Wayland) through a GTK3 helper process running on XWayland.

    Wayland only lets the focused window use the clipboard, but Mutter bridges
    it to X11, where an unfocused client may watch it. The helper gets the
    session's DISPLAY/XAUTHORITY afresh at every start, since they change with
    each login.
    """

    supports_files = False  # the hub sends this node text and images only

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None

    @staticmethod
    def _session_env():
        try:
            out = subprocess.run(
                ["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=5
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
        pairs = (line.partition("=") for line in out.splitlines())
        return {key: value for key, _, value in pairs if key in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY")}

    def watch(self, on_copy):
        delay = 1
        while True:
            env = dict(os.environ, **self._session_env(), GDK_BACKEND="x11")
            proc = subprocess.Popen(
                [sys.executable, "-m", "kvmfollow", "clipboard-helper"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=env,
                text=True,
                encoding="utf-8",
            )
            with self.lock:
                self.proc = proc
            started = time.time()
            for line in proc.stdout:
                try:
                    item = json.loads(line)
                    on_copy(
                        item.get("text"), base64.b64decode(item["image"]) if item.get("image") else None, ()
                    )
                except (ValueError, KeyError):
                    pass
                finally:
                    line = item = None
            proc.wait()
            delay = 1 if time.time() - started > 60 else min(delay * 2, 60)
            log.warning("clipboard helper exited (%s); restarting in %ds", proc.returncode, delay)
            time.sleep(delay)

    def set(self, text, png, files=()):
        item = {"text": text, "image": base64.b64encode(png).decode("ascii") if png else None}
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                raise OSError("clipboard helper is not running")
            self.proc.stdin.write(json.dumps(item) + "\n")
            self.proc.stdin.flush()
            return True


def run_clipboard_helper():
    """GTK side of GtkClipboard: JSON lines out for local copies, in for items to set.

    A GTK clipboard holds either text or an image, so an item carrying both is
    written as text.
    """
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    if not Gtk.init_check()[0]:
        sys.exit("cannot open the X display")
    clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    secret_hint = Gdk.Atom.intern("x-kde-passwordManagerHint", False)  # KeePassXC and friends

    def pixel_key(pixbuf):
        # GTK re-encodes images it serves, so compare pixels rather than PNG bytes.
        if pixbuf is None:
            return None
        digest = hashlib.sha256(pixbuf.get_pixels()).hexdigest()
        return pixbuf.get_width(), pixbuf.get_height(), pixbuf.get_has_alpha(), digest

    def snapshot():
        ok, targets = clipboard.wait_for_targets()
        if not ok:
            return None, None, False
        if secret_hint in targets:
            return None, None, True
        text = clipboard.wait_for_text() if clipboard.wait_is_text_available() else None
        pixbuf = clipboard.wait_for_image() if clipboard.wait_is_image_available() else None
        return text, pixbuf, False

    text, pixbuf, _ = snapshot()
    state = {"last": (clip_fingerprint(text, None)[0], pixel_key(pixbuf)), "pending": False, "applied": 0}
    del text, pixbuf
    buffer = bytearray()

    def check():
        state["pending"] = False
        applied = state["applied"]
        text, pixbuf, secret = snapshot()
        if state["applied"] != applied:
            return False  # reading runs the main loop, and a remote item replaced this one
        if text and len(text.encode("utf-8")) > MAX_CLIP_BYTES:
            text = None
        if secret:
            sys.stderr.write("clipboard holds a password-manager secret; not shared\n")
            return False
        key = (clip_fingerprint(text, None)[0], pixel_key(pixbuf))
        if (text is None and pixbuf is None) or key == state["last"]:
            return False
        state["last"] = key
        png = pixbuf.save_to_bufferv("png", [], [])[1] if pixbuf else None
        if png and len(png) > MAX_IMAGE_BYTES:
            if text is None:
                return False
            png = None
        item = {"text": text, "image": base64.b64encode(png).decode("ascii") if png else None}
        sys.stdout.write(json.dumps(item) + "\n")
        sys.stdout.flush()
        return False

    def owner_changed(_board, _event):
        if not state["pending"]:  # let the new owner finish offering its formats
            state["pending"] = True
            GLib.timeout_add(150, check)

    clipboard.connect("owner-change", owner_changed)

    def apply(item):
        state["applied"] += 1
        if item.get("text") is not None:
            clipboard.set_text(item["text"], -1)
            state["last"] = clip_fingerprint(item["text"], None)
        elif item.get("image"):
            loader = GdkPixbuf.PixbufLoader.new_with_type("png")
            loader.write(base64.b64decode(item["image"]))
            loader.close()
            pixbuf = loader.get_pixbuf()
            clipboard.set_image(pixbuf)
            state["last"] = (None, pixel_key(pixbuf))

    def incoming(_channel, _condition):
        chunk = os.read(0, 1 << 20)
        if not chunk:
            Gtk.main_quit()
            return False
        # Split only the new chunk. Repeatedly copying and scanning the
        # accumulated PNG makes small pipe reads quadratic.
        parts = chunk.split(b"\n")
        for part in parts[:-1]:
            buffer.extend(part)
            try:
                apply(json.loads(buffer))
            except (ValueError, GLib.Error) as error:
                sys.stderr.write("could not set clipboard: %s\n" % error)
            finally:
                buffer.clear()
        buffer.extend(parts[-1])
        return True

    GLib.io_add_watch(
        GLib.IOChannel.unix_new(0),
        GLib.PRIORITY_DEFAULT,
        GLib.IOCondition.IN | GLib.IOCondition.HUP,
        incoming,
    )
    Gtk.main()
