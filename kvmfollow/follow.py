"""Switch devices independently and cancel superseded transitions."""

import logging
import subprocess
import sys
import threading
import time

from .hidpp import HidppError

log = logging.getLogger(__name__)


def wake_display(cancel):
    """Wake on a physical keyboard arrival only, never on a hub reconnect."""
    if cancel.is_set():
        return
    try:
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/caffeinate", "-u", "-t", "5"], check=True, timeout=7)
        elif sys.platform == "win32":
            import ctypes

            # ES_DISPLAY_REQUIRED alone is a one-shot request, not an idle inhibitor.
            if not ctypes.windll.kernel32.SetThreadExecutionState(0x00000002):
                raise OSError("SetThreadExecutionState failed")
        elif sys.platform.startswith("linux"):
            name = "org.gnome.Mutter.DisplayConfig"
            prop = [name, "/org/gnome/Mutter/DisplayConfig", name, "PowerSaveMode"]
            for delay in (0, 1, 3):
                if cancel.wait(delay):
                    return
                try:
                    subprocess.run(
                        ["/usr/bin/busctl", "--user", "set-property", *prop, "i", "0"],
                        check=True,
                        timeout=2,
                        capture_output=True,
                    )
                    if cancel.wait(0.4):
                        return
                    state = subprocess.check_output(
                        ["/usr/bin/busctl", "--user", "get-property", *prop], text=True, timeout=2
                    )
                    if state.strip() == "i 0":
                        log.info("GNOME display awake")
                        return
                except (OSError, subprocess.SubprocessError) as error:
                    log.warning("GNOME display wake: %s", error)
            log.error("GNOME display wake not confirmed after 3 attempts")
            return
        else:
            return
        log.info("display wake requested on %s", sys.platform)
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("display wake failed: %s", error)


class Follower:
    """Serialize each device independently. A newer channel cancels old retries."""

    def __init__(self, backend, channel, monitor):
        self.backend = backend
        self.channel = channel
        self.monitor = monitor
        self.lock = threading.Lock()
        self.mouse_lock = threading.Lock()
        self.display_lock = threading.Lock()
        self.cancel = threading.Event()
        self.target = None
        self.started = 0

    def select(self, target):
        if target not in (1, 2, 3):
            return
        with self.lock:
            now = time.monotonic()
            if target == self.target and target != self.channel and now - self.started < 0.5:
                return
            self.cancel.set()
            self.cancel = threading.Event()
            self.target, self.started = target, now
            if target != self.channel:
                self._start(self.move_mouse, target)
            source = self.monitor.get("inputs", {}).get(str(target))
            if source is not None:
                self._start(self.switch_display, source)
            return self.cancel

    def _start(self, work, value):
        threading.Thread(target=work, args=(value, self.cancel), daemon=True).start()

    def mouse_arrived(self):
        # A sleeping mouse may not have been available during the handoff.
        with self.lock:
            if self.target and self.target != self.channel and time.monotonic() - self.started < 60:
                self._start(self.move_mouse, self.target)

    def move_mouse(self, target, cancel):
        with self.mouse_lock:
            mouse = self.backend.mouse_pid
            sent = False
            for delay in (0, 0.45, 1, 2):
                if cancel.wait(delay):
                    return
                try:
                    moved = self.backend.move(mouse, target - 1, cancel)
                    if moved is False:
                        return
                    if moved is None:
                        if sent:
                            log.info("mouse left local receiver after switch to ch%d", target)
                            return
                        continue
                    sent = True
                    log.info("mouse sent to ch%d", target)
                except (HidppError, OSError) as error:
                    log.warning("mouse switch to ch%d: %s", target, error)
            if not cancel.wait(0.5) and self.backend.mouse_present():
                log.warning("mouse still here after retries for ch%d", target)

    def ddc(self, *args):
        command = [
            self.monitor["command"],
            "--read-wait",
            "150",
            "display",
            "serial=" + self.monitor["serial"],
            *args,
        ]
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=3).stdout

    def switch_display(self, source, cancel):
        with self.display_lock:
            for delay in (0.15, 1, 2):
                if cancel.wait(delay):
                    return
                try:
                    # Some monitors encode the active input in the low byte.
                    try:
                        current = int(self.ddc("get", "input")) & 0xFF
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
                        # An inactive port may still accept writes when reads time out.
                        current = None
                    if current != source:
                        if cancel.is_set():
                            return
                        self.ddc("set", "input", str(source))
                    # Auto-select can bounce back while the other GPU wakes up.
                    if cancel.wait(2 if source == self.monitor["inputs"].get(str(self.channel)) else 7):
                        return
                    if int(self.ddc("get", "input")) & 0xFF == source:
                        log.info("display input %d confirmed", source)
                        return
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    log.warning("display input %d: %s", source, error)
            log.error("could not confirm display input %d after 3 attempts", source)
