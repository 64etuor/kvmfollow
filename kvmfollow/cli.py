"""Follow a Logitech Easy-Switch keyboard across computers."""

import argparse
import logging
import sys
from pathlib import Path

from .clipboard.linux import run_clipboard_helper
from .config import load_config
from .devices import ReceiverBackend, make_backend
from .hidpp import HidppError
from .hub import run_hub
from .node import run_node

log = logging.getLogger(__name__)


def run_switch(cfg, target):
    """Software Easy-Switch: send the keyboard connected here to channel `target` (for testing)."""
    kb_pid, mouse_pid = int(cfg["keyboard_pid"], 16), int(cfg["mouse_pid"], 16)
    backend = make_backend(cfg, kb_pid, mouse_pid, lambda: None)
    if backend.connect() is False:
        sys.exit("no Logitech receiver found")
    moved = backend.move(kb_pid, target - 1)
    if moved is None:
        sys.exit("keyboard is not connected to this machine")
    print("keyboard sent to ch%d" % target if moved else "keyboard already on ch%d" % target)


def run_status(cfg):
    """What this machine sees right now — for checking a switch that did not follow."""
    kb_pid, mouse_pid = int(cfg["keyboard_pid"], 16), int(cfg["mouse_pid"], 16)
    backend = make_backend(cfg, kb_pid, mouse_pid, lambda: None)
    if backend.connect() is False:
        sys.exit("no receiver found")
    print("node %s, ch%s, %s" % (cfg["node"], cfg["channel"], type(backend).__name__))
    for name, pid in (("keyboard", kb_pid), ("mouse", mouse_pid)):
        try:
            here, channel = backend.status(pid)
        except (HidppError, OSError) as error:
            print("%-8s error: %s" % (name, error))
            continue
        print("%-8s %s%s" % (name, "here" if here else "elsewhere", " on ch%d" % channel if channel else ""))


def discover():
    """List receiver slots without changing device channels."""
    receiver = ReceiverBackend(None, None, lambda: None)
    if not receiver.connect():
        sys.exit("No compatible USB receiver found. Check device access and try again.")
    try:
        for slot, (pid, online) in sorted(receiver.slots.items()):
            print(f"slot {slot}: {pid:04X} ({'online' if online else 'offline'})")
        if not receiver.slots:
            sys.exit("No paired slots reported. Wake the devices and retry.")
    finally:
        receiver.io.close()


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if argv == ["clipboard-helper"]:
        run_clipboard_helper()
        return
    parser = argparse.ArgumentParser(prog="kvmfollow", description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("devices", help="list paired USB receiver slots and IDs")
    for mode, description in [
        ("hub", "relay events between nodes"),
        ("node", "follow the keyboard on this computer"),
        ("status", "inspect local keyboard and mouse channels"),
        ("switch", "move the local keyboard to another channel"),
        ("check", "validate a config without opening devices or sockets"),
    ]:
        command = commands.add_parser(mode, help=description)
        command.add_argument("--config", type=Path)
        command.add_argument("--log-file")
        if mode == "switch":
            command.add_argument("channel", type=int, choices=[1, 2, 3])
        if mode == "check":
            command.add_argument("role", choices=["hub", "node"])
    args = parser.parse_args(argv)
    try:
        if args.mode == "devices":
            discover()
            return
        role = getattr(args, "role", "hub" if args.mode == "hub" else "node")
        path = args.config or Path.home() / ".config" / "kvmfollow" / f"{role}.json"
        cfg = load_config(path, role)
        if args.mode == "check":
            print(f"Valid {role} configuration")
            return
        if args.log_file:
            from logging.handlers import RotatingFileHandler

            handler = RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        else:
            handler = logging.StreamHandler()
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[handler]
        )
        if args.mode == "hub":
            run_hub(cfg["listen"], cfg["token"])
        elif args.mode == "switch":
            run_switch(cfg, args.channel)
        elif args.mode == "status":
            run_status(cfg)
        else:
            run_node(cfg)
    except (OSError, ValueError, ImportError, HidppError) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return
