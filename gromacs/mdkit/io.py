"""Shared output helpers: JSON printing and atomic JSON writes."""

from __future__ import annotations

import json
import os
import tempfile


def emit(data, as_json: bool = False) -> None:
    """Print a payload: JSON when ``as_json``, else as-is.

    JSON keeps insertion order (system/step order follows the input
    files) instead of sorting keys.
    """
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data)


def atomic_write_json(path: str, data: dict, prefix: str = ".tmp_") -> None:
    """Write ``data`` as JSON via a temp file + ``os.replace``.

    Keys are deliberately not sorted: systems/items order follows the
    input configuration file. ``prefix`` names the temp file so concurrent
    writers of different files stay distinguishable in the directory.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=prefix, dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
