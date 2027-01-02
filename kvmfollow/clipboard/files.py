"""Carry copied files between machines, whose paths mean nothing to each other."""

import base64
import os
import re
import shutil
import tempfile
import time
import unicodedata
from pathlib import Path

MAX_FILES_BYTES = 16_000_000  # larger selections are not shared
MAX_FILES = 100
RECEIVED = Path("~/.cache/kvmfollow/files")
RESERVED = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)", re.IGNORECASE)


def pack_files(paths):
    """Read regular files into message entries; ValueError if the selection is not shareable."""
    if len(paths) > MAX_FILES:
        raise ValueError("more than %d files" % MAX_FILES)
    if not all(os.path.isfile(path) for path in paths):
        raise ValueError("only regular files are supported, not folders")
    # Check sizes first: reading may download a cloud placeholder.
    if sum(os.path.getsize(path) for path in paths) > MAX_FILES_BYTES:
        raise ValueError("larger than %d MB in total" % (MAX_FILES_BYTES // 1_000_000))
    entries, left = [], MAX_FILES_BYTES
    for path in paths:
        with open(path, "rb") as stream:
            data = stream.read(left + 1)
        left -= len(data)
        if left < 0:
            raise ValueError("files grew while being read")
        entries.append({"name": os.path.basename(path), "data": base64.b64encode(data).decode("ascii")})
    return entries


def safe_name(name):
    """A single path component valid on every OS. macOS may send decomposed Hangul."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]', "_", unicodedata.normalize("NFC", name)).rstrip(". ")
    if not name or RESERVED.match(name):
        name = "_" + name
    if len(name) > 150:  # leave room for the directory within Windows' 260
        stem, suffix = os.path.splitext(name)
        suffix = suffix if len(suffix) <= 20 else ""
        name = stem[: 150 - len(suffix)].rstrip(". ") + suffix
    return name


def drop_old_files(max_age, root=None):
    """Delete received batches older than `max_age` seconds, including from earlier runs."""
    try:
        batches = [path for path in Path(root or RECEIVED).expanduser().iterdir() if path.is_dir()]
    except OSError:
        return
    for batch in batches:
        try:
            expired = time.time() - batch.stat().st_mtime > max_age
        except OSError:
            continue
        if expired:
            shutil.rmtree(batch, ignore_errors=True)


def unpack_files(entries, root=None):
    """Store received files in a private directory and return their paths.

    The clipboard refers to these paths until something else is copied. Keep the
    previous batch too, since a paste of it may still be running.
    """
    if len(entries) > MAX_FILES:
        raise ValueError("more than %d files" % MAX_FILES)
    if sum(len(entry["data"]) * 3 // 4 - 2 for entry in entries) > MAX_FILES_BYTES:
        raise ValueError("files are too large")
    root = Path(root or RECEIVED).expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    batches = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime_ns)
    for old in batches[:-1]:
        shutil.rmtree(old, ignore_errors=True)
    batch = Path(tempfile.mkdtemp(dir=root))
    try:
        paths, used = [], set()
        for entry in entries:
            name = safe_name(entry["name"])
            stem, suffix = os.path.splitext(name)
            number = 2
            while name.casefold() in used:
                name = "%s (%d)%s" % (stem, number, suffix)
                number += 1
            used.add(name.casefold())
            path = batch / name
            path.write_bytes(base64.b64decode(entry["data"], validate=True))
            paths.append(str(path))
        return paths
    except Exception:
        shutil.rmtree(batch, ignore_errors=True)
        raise
