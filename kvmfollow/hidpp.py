"""HID++ ChangeHost requests and reply parsing."""

import logging

log = logging.getLogger(__name__)

LOGITECH = 0x046D
RECEIVER_PIDS = (0xC548, 0xC52B, 0xC532)  # Bolt, Unifying, Unifying (older)
SW_ID = 0x0E  # HID++ software id, keeps our replies apart from other apps'
CHANGE_HOST = 0x1814


class HidppError(Exception):
    pass


def long_request(dev, feature, fn, params=()):
    return bytes([0x11, dev, feature, (fn << 4) | SW_ID] + list(params) + [0] * (16 - len(params)))


def match_reply(report, dev, feature):
    """Return the reply payload for a request to (dev, feature), raise on an error reply, else None."""
    if len(report) < 7 or report[1] != dev:
        return None
    # Error replies echo the request's feature and function/software-id bytes.
    ours = (report[4] & 0x0F) == SW_ID
    if report[0] == 0x11 and report[2] == 0xFF and report[3] == feature and ours:
        raise HidppError("HID++ 2.0 error 0x%02x" % report[5])
    if report[0] == 0x10 and report[2] == 0x8F and report[3] == feature and ours:
        raise HidppError("HID++ 1.0 error 0x%02x (device unreachable?)" % report[5])
    if report[0] == 0x11 and report[2] == feature and (report[3] & 0x0F) == SW_ID:
        return bytes(report[4:])
    return None


def host_info(request, dev):
    """(channel count, current channel) for one device, both 0-based counts."""
    index = request(dev, 0x00, 0, (CHANGE_HOST >> 8, CHANGE_HOST & 0xFF))[0]
    if index == 0:
        raise HidppError("device has no ChangeHost feature")
    count, current = request(dev, index, 0)[:2]
    return index, count, current


def set_host(request, dev, host, cancel=None):
    """Point one device at Easy-Switch `host` (0-based). `request(dev, feature, fn, params)` sends a long HID++ report."""
    index, count, current = host_info(request, dev)
    if not 0 <= host < count:
        raise HidppError("channel %d does not exist (device has %d)" % (host + 1, count))
    if current == host or (cancel is not None and cancel.is_set()):
        return False
    # setCurrentHost is fire-and-forget: the device drops off as soon as it obeys.
    request(dev, index, 1, (host,), wait=False)
    return True
