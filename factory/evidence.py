"""Locally retained screenshots bind a review result to immutable evidence bytes."""
from __future__ import annotations

import hashlib
import re


def screenshots(directory):
    if directory.is_symlink():
        return []
    screenshots = []
    for path in sorted(directory.glob("*.png")):
        if (path.is_symlink() or not path.is_file()
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.png", path.name)
                or not 8 < path.stat().st_size <= 20 * 1024 * 1024):
            continue
        with path.open("rb") as stream:
            if stream.read(8) == b"\x89PNG\r\n\x1a\n":
                screenshots.append(path)
    return screenshots



def screenshot_digest(images):
    if not images:
        return ""
    digest = hashlib.sha256()
    for path in images:
        digest.update(path.name.encode("ascii") + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()
