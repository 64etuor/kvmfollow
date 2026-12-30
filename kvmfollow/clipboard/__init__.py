"""Select the native clipboard for this node."""

import sys

from .linux import GtkClipboard
from .macos import MacClipboard
from .windows import WindowsClipboard


def make_clipboard():
    if sys.platform == "darwin":
        return MacClipboard()
    if sys.platform == "win32":
        return WindowsClipboard()
    return GtkClipboard()
