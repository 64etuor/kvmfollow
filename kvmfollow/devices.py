"""Bluetooth and USB receiver backends."""

import glob
import logging
import os
import queue
import select
import sys
import threading
import time

from .hidpp import LOGITECH, RECEIVER_PIDS, HidppError, host_info, long_request, match_reply, set_host

log = logging.getLogger(__name__)

NOTIFY_RECHECK = 30  # seconds between checks that the receiver still notifies us


class HidrawBackend:
    """Bluetooth-direct devices on Linux: one /dev/hidrawN per connected device."""

    def __init__(self, kb_pid, mouse_pid, on_keyboard_arrived):
        self.kb_pid, self.mouse_pid, self.on_keyboard_arrived = kb_pid, mouse_pid, on_keyboard_arrived
        # BlueZ reports Connected ~8 s before the HID node appears (HID-over-GATT
        # setup), and reacting early lets the mouse reconnect in parallel.
        try:
            import dbus

            self.dbus = dbus
            self.bus = dbus.SystemBus()
        except Exception as error:  # python3-dbus missing or no system bus
            log.info("BlueZ D-Bus unavailable (%s); watching hidraw only", error)
            self.bus = None
        self.bluez_paths = {}

    def _bt_connected(self, pid):
        """BlueZ's Connected flag for the device with this product id, or None if unknown."""
        path = self.bluez_paths.get(pid)
        try:
            if path is None:
                want = "V%04XP%04X" % (LOGITECH, pid)
                manager = self.dbus.Interface(
                    self.bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager"
                )
                for object_path, interfaces in manager.GetManagedObjects().items():
                    device = interfaces.get("org.bluez.Device1")
                    if device and want in str(device.get("Modalias", "")).upper():
                        path = self.bluez_paths[pid] = object_path
                        break
                else:
                    return None
            properties = self.dbus.Interface(
                self.bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties"
            )
            return bool(properties.Get("org.bluez.Device1", "Connected"))
        except self.dbus.DBusException:
            self.bluez_paths.pop(pid, None)  # device removed or bluetoothd restarted
            return None

    def _keyboard_present(self):
        if self.bus is not None:
            connected = self._bt_connected(self.kb_pid)
            if connected is not None:
                return connected
        return self._node(self.kb_pid) is not None

    @staticmethod
    def _node(pid):
        want = "HID_ID=0005:%08X:%08X" % (LOGITECH, pid)
        for path in glob.glob("/sys/class/hidraw/hidraw*"):
            try:
                with open(path + "/device/uevent") as uevent:
                    if want in uevent.read():
                        return "/dev/" + os.path.basename(path)
            except OSError:
                pass
        return None

    def run(self):
        present = self._keyboard_present()
        log.info("keyboard %s at start", "present" if present else "absent")
        while True:
            now = self._keyboard_present()
            if now and not present:
                log.info("keyboard connected")
                self.on_keyboard_arrived()
            elif present and not now:
                log.info("keyboard disconnected")
            present = now
            time.sleep(0.3)

    def connect(self):
        pass

    def mouse_present(self):
        return self._node(self.mouse_pid) is not None

    def _with_device(self, pid, work):
        """Run `work(request)` against device `pid`; None if it is not connected here."""
        node = self._node(pid)
        if node is None:
            return None
        fd = os.open(node, os.O_RDWR)
        try:

            def request(dev, feature, fn, params=(), wait=True):
                os.write(fd, long_request(dev, feature, fn, params))
                deadline = time.time() + 2
                while wait and time.time() < deadline:
                    if select.select([fd], [], [], 0.2)[0]:
                        reply = match_reply(os.read(fd, 64), dev, feature)
                        if reply is not None:
                            return reply
                if wait:
                    raise HidppError("no reply from %s" % node)

            return work(request)
        finally:
            os.close(fd)

    def move(self, pid, host, cancel=None):
        """Send device `pid` to `host`; None if it is not connected here."""
        return self._with_device(pid, lambda request: set_host(request, 0xFF, host, cancel))

    def status(self, pid):
        """(connected here, its 1-based channel or None)."""
        info = self._with_device(pid, lambda request: host_info(request, 0xFF))
        return (False, None) if info is None else (True, info[2] + 1)


# ------------------------------------------------- macOS / Windows: receiver


class HidapiReceiverIO:
    """Receiver reports through the `hidapi` package (macOS and Windows)."""

    def __init__(self):
        import hid  # the `hidapi` package

        self.hid = hid
        if sys.platform == "darwin":
            # hidapi's hid_init() seizes devices on macOS for backward compatibility,
            # which starves OpenLogi / Options+ of receiver reports. Initialise first
            # (enumerate calls hid_init), then switch to shared opens.
            import ctypes

            hid.enumerate(LOGITECH, 0)
            try:
                ctypes.CDLL(hid.__file__).hid_darwin_set_open_exclusive(0)
            except (OSError, AttributeError) as error:
                log.warning("cannot disable exclusive HID open (%s); other apps may lose the receiver", error)
        self.handles = []
        self.short = self.long = None
        self.alive = False

    def open(self):
        # The HID++ short (usage 1) and long (usage 2) collections are separate
        # paths on Windows but one shared path on macOS, so open each path once.
        handles, by_usage, serial = {}, {}, None
        # On Windows probing unrelated Logitech devices can hang hidapi.
        pids = RECEIVER_PIDS if sys.platform == "win32" else (0,)
        for pid in pids:
            devices = self.hid.enumerate(LOGITECH, pid)
            if any(d["usage_page"] == 0xFF00 and d["usage"] == 2 for d in devices):
                break
        for info in devices:
            if (
                info["product_id"] not in RECEIVER_PIDS
                or info["usage_page"] != 0xFF00
                or info["usage"] not in (1, 2)
            ):
                continue
            if serial is not None and info["serial_number"] != serial:
                continue  # only the first receiver
            path = info["path"]
            if path not in handles:
                device = self.hid.device()
                try:
                    device.open_path(path)
                except OSError as error:
                    log.warning("cannot open receiver interface %s: %s", path, error)
                    continue
                handles[path] = device
            serial = info["serial_number"]
            by_usage.setdefault(info["usage"], handles[path])
        if 2 not in by_usage:
            for device in handles.values():
                device.close()
            return False
        self.handles = list(handles.values())
        self.short, self.long = by_usage.get(1, by_usage[2]), by_usage[2]
        return True

    def start(self, dispatch, on_lost):
        self.alive = True
        self.readers = [
            threading.Thread(target=self._reader, args=(device, dispatch, on_lost), daemon=True)
            for device in self.handles
        ]
        for reader in self.readers:
            reader.start()

    def _reader(self, device, dispatch, on_lost):
        try:
            while self.alive:
                report = device.read(64, 500)
                if report:
                    dispatch(report)
        except (OSError, ValueError) as error:
            log.warning("receiver read failed: %s", error)
        self.alive = False
        on_lost()

    def write(self, data):
        (self.short if data[0] == 0x10 else self.long).write(data)

    def close(self):
        self.alive = False
        # Never free a hidapi handle underneath a blocking native read.
        for reader in getattr(self, "readers", []):
            reader.join(timeout=1)
            if reader.is_alive():
                log.warning("receiver read did not finish before close")
                return
        for device in self.handles:
            try:
                device.close()
            except Exception:
                pass
        self.handles, self.short, self.long = [], None, None


class HidrawReceiverIO:
    """Receiver reports through /dev/hidraw* (Linux), so hidapi is not needed.

    One interface of the receiver carries the HID++ reports; the others are its
    plain keyboard and mouse endpoints. The right node is the one whose report
    descriptor declares the vendor page with both HID++ report ids.
    """

    def __init__(self):
        self.fd = None
        self.alive = False

    @staticmethod
    def _node():
        for path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                with open(path + "/device/uevent") as uevent:
                    hid_id = next((line for line in uevent if line.startswith("HID_ID=")), "")
                if not any(hid_id.strip().endswith(":%08X" % pid) for pid in RECEIVER_PIDS):
                    continue
                with open(path + "/device/report_descriptor", "rb") as descriptor:
                    report_descriptor = descriptor.read()
            except OSError:
                continue
            if (
                b"\x06\x00\xff" in report_descriptor
                and b"\x85\x10" in report_descriptor
                and b"\x85\x11" in report_descriptor
            ):
                return "/dev/" + os.path.basename(path)
        return None

    def open(self):
        node = self._node()
        if node is None:
            return False
        try:
            self.fd = os.open(node, os.O_RDWR)
        except OSError as error:
            log.warning("cannot open receiver node %s: %s", node, error)
            return False
        log.info("receiver node %s", node)
        return True

    def start(self, dispatch, on_lost):
        self.alive = True
        threading.Thread(target=self._reader, args=(dispatch, on_lost), daemon=True).start()

    def _reader(self, dispatch, on_lost):
        try:
            while self.alive:
                if select.select([self.fd], [], [], 0.5)[0]:
                    report = os.read(self.fd, 64)
                    if report:
                        dispatch(report)
        except OSError as error:
            log.warning("receiver read failed: %s", error)
        self.alive = False
        on_lost()

    def write(self, data):
        os.write(self.fd, data)

    def close(self):
        self.alive = False
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def make_receiver_io():
    return HidrawReceiverIO() if sys.platform.startswith("linux") else HidapiReceiverIO()


class ReceiverBackend:
    """Devices paired to a Logi Bolt / Unifying receiver."""

    def __init__(self, kb_pid, mouse_pid, on_keyboard_arrived, io=None):
        self.io = io or make_receiver_io()
        self.kb_pid, self.mouse_pid, self.on_keyboard_arrived = kb_pid, mouse_pid, on_keyboard_arrived
        self.slots = {}  # slot -> (wpid, online)
        self.replies = queue.Queue(maxsize=64)
        self.request_lock = threading.Lock()
        self.alive = False
        self.settled = False

    on_mouse_arrived = None
    reopened = False

    def mouse_present(self):
        return self._online(self.mouse_pid)

    def _on_lost(self):
        self.alive = False

    def _ensure_notifications(self, announce=True):
        """Keep the receiver's wireless-notification flag (register 0x00, 0x000100) set.

        Logi Options+ and friends write this register for their own purposes, and
        a cleared flag would silently stop every arrival from reaching us. Other
        bits are left as they are. Returns whether the flag had to be restored.
        """
        flags = self._register(0x81, 0x00)
        if flags is None or flags[1] & 0x01:
            return False
        log.info("receiver notifications were switched off (another Logitech app?); re-enabling")
        self._register(0x80, 0x00, (flags[0], flags[1] | 0x01, flags[2]))
        if announce:
            self._register(0x80, 0x02, (0x02, 0, 0))  # resync the slots we may have missed
        return True

    def _dispatch(self, r):
        if r[0] == 0x10 and r[2] == 0x41 and len(r) >= 7:
            slot, online, wpid = r[1], not (r[4] & 0x40), (r[6] << 8) | r[5]
            was_online = self._online(wpid)
            self.slots[slot] = (wpid, online)
            name = {self.kb_pid: "keyboard", self.mouse_pid: "mouse"}.get(wpid)
            if name and self.settled:
                if online and not was_online:
                    log.info("%s connected (slot %d)", name, slot)
                    if wpid == self.kb_pid:
                        self.on_keyboard_arrived()
                    elif wpid == self.mouse_pid and self.on_mouse_arrived:
                        self.on_mouse_arrived()
                elif not online and was_online and not self._online(wpid):
                    log.info("%s disconnected (slot %d)", name, slot)
        else:
            # Ignore unsolicited reports between HID++ requests. Never
            # block the receiver reader behind a flood of unrelated reports.
            if self.request_lock.locked():
                try:
                    self.replies.put_nowait(r)
                except queue.Full:
                    pass

    def _online(self, wpid):
        return any(w == wpid and on for w, on in self.slots.values())

    def _register(self, sub_id, register, params=(0, 0, 0)):
        with self.request_lock:
            while not self.replies.empty():
                self.replies.get_nowait()
            self.io.write(bytes([0x10, 0xFF, sub_id, register] + list(params)))
            deadline = time.time() + 1
            while time.time() < deadline:
                try:
                    r = self.replies.get(timeout=0.1)
                except queue.Empty:
                    continue
                if r[0] != 0x10 or r[1] != 0xFF:
                    continue
                if r[2] == sub_id and r[3] == register:
                    return bytes(r[4:7])
                if r[2] == 0x8F and r[3] == sub_id and r[4] == register:
                    log.warning("receiver register 0x%02x error 0x%02x", register, r[5])
                    return None
        return None

    def _request(self, dev, feature, fn, params=(), wait=True):
        with self.request_lock:
            while not self.replies.empty():
                self.replies.get_nowait()
            self.io.write(long_request(dev, feature, fn, params))
            deadline = time.time() + 2
            while wait and time.time() < deadline:
                try:
                    reply = match_reply(self.replies.get(timeout=0.1), dev, feature)
                except queue.Empty:
                    continue
                if reply is not None:
                    return reply
        if wait:
            raise HidppError("no reply from device %d" % dev)
        return None

    def connect(self):
        """Open the receiver and learn which paired devices are online."""
        if not self.io.open():
            return False
        self.alive, self.settled, self.slots = True, False, {}
        self.io.start(self._dispatch, self._on_lost)
        # Wireless connection notifications are what tells us a device arrived,
        # then ask the receiver to announce every paired device so we learn the
        # current state.
        self._ensure_notifications(announce=False)
        self._register(0x80, 0x02, (0x02, 0, 0))
        time.sleep(1.5)
        self.settled = True
        return True

    def run(self):
        while True:
            try:
                connected = self.connect()
            except OSError as error:  # unplugged during setup
                log.warning("receiver setup failed: %s", error)
                self.alive = False
                self.io.close()
                connected = False
            if not connected:
                log.info("no Logitech receiver found; retrying")
                self.reopened = True  # the hub link may have looked for the keyboard already
                time.sleep(5)
                continue
            log.info(
                "receiver open; keyboard %s, mouse %s",
                "online" if self._online(self.kb_pid) else "offline",
                "online" if self._online(self.mouse_pid) else "offline",
            )
            if self._online(self.kb_pid) and self.reopened:
                self.on_keyboard_arrived(wake=False)
            elif self.mouse_present() and self.on_mouse_arrived:
                self.on_mouse_arrived()
            self.reopened = True
            checked = time.time()
            while self.alive:
                time.sleep(1)
                if time.time() - checked >= NOTIFY_RECHECK:
                    checked = time.time()
                    try:
                        self._ensure_notifications()
                    except OSError as error:
                        log.warning("notification check failed: %s", error)
            log.warning("receiver lost; reopening")
            self.io.close()
            time.sleep(2)

    def _slot(self, pid):
        return next((s for s, (w, on) in self.slots.items() if w == pid and on), None)

    def move(self, pid, host, cancel=None):
        """Send device `pid` to `host`; None if it is not online on this receiver."""
        slot = self._slot(pid)
        return None if slot is None else set_host(self._request, slot, host, cancel)

    def status(self, pid):
        """(online on this receiver, its 1-based channel or None)."""
        slot = self._slot(pid)
        return (False, None) if slot is None else (True, host_info(self._request, slot)[2] + 1)


def make_backend(cfg, kb_pid, mouse_pid, on_keyboard_arrived):
    """Config `transport`: "receiver" (Bolt / Unifying) or "bluetooth" (paired directly)."""
    transport = cfg.get("transport", "receiver")
    if transport == "bluetooth":
        return HidrawBackend(kb_pid, mouse_pid, on_keyboard_arrived)
    if transport != "receiver":
        raise SystemExit("unknown transport %r in the config" % transport)
    return ReceiverBackend(kb_pid, mouse_pid, on_keyboard_arrived)
