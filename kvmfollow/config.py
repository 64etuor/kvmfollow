"""Validate configuration before opening devices or network sockets."""

import json
import os
import re
import sys
from pathlib import Path


def required_string(cfg, key):
    value = cfg.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a nonempty string")
    return value


def validate(cfg, role):
    if not isinstance(cfg, dict):
        raise ValueError("expected a JSON object")
    address = "listen" if role == "hub" else "hub"
    host, _, port = required_string(cfg, address).rpartition(":")
    if not host or ":" in host or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError(f"{address} must be a hostname or IPv4 address followed by :port")
    if required_string(cfg, "token") == "CHANGE_ME":
        raise ValueError("replace the sample token or set KVMFOLLOW_TOKEN")
    if role == "hub":
        return
    if not required_string(cfg, "node").isprintable():
        raise ValueError("node must be printable")
    if type(cfg.get("channel")) is not int or cfg["channel"] not in (1, 2, 3):
        raise ValueError("channel must be 1, 2 or 3")
    for key in ("keyboard_pid", "mouse_pid"):
        if not re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{4}", required_string(cfg, key)):
            raise ValueError(f"{key} must contain a four-digit hexadecimal ID")
    if int(cfg["keyboard_pid"], 16) == int(cfg["mouse_pid"], 16):
        raise ValueError("keyboard_pid and mouse_pid must differ")
    transport = cfg.get("transport", "receiver")
    if transport not in ("receiver", "bluetooth"):
        raise ValueError("transport must be receiver or bluetooth")
    if transport == "bluetooth" and not sys.platform.startswith("linux"):
        raise ValueError("direct Bluetooth requires Linux")
    for key in ("clipboard", "wake_display"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise ValueError(f"{key} must be true or false")
    minutes = cfg.get("clipboard_expire_minutes", 0)
    if type(minutes) not in (int, float) or not 0 <= minutes <= 10080:
        raise ValueError("clipboard_expire_minutes must be a number from 0 to 10080")
    if "monitor" in cfg:
        monitor = cfg["monitor"]
        if not isinstance(monitor, dict):
            raise ValueError("monitor must be an object")
        required_string(monitor, "command")
        required_string(monitor, "serial")
        inputs = monitor.get("inputs")
        if (
            not isinstance(inputs, dict)
            or not inputs
            or any(
                key not in ("1", "2", "3") or type(value) is not int or not 1 <= value <= 255
                for key, value in inputs.items()
            )
        ):
            raise ValueError("monitor.inputs must map channel numbers to input codes from 1 to 255")


def load_config(path, role):
    cfg = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if "KVMFOLLOW_TOKEN" in os.environ and isinstance(cfg, dict):
        cfg["token"] = os.environ["KVMFOLLOW_TOKEN"]
    validate(cfg, role)
    return cfg
