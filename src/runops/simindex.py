"""The simulator index that ``runo init NAME`` reads (SPEC §7.3).

The index (https://github.com/Nkzono99/runops-index) has one ``simulators/<name>.toml``
per simulator: the package that carries its runops adapter, the executable, whether
installing the package also installs the executable, and how far the simulator is
verified. runops keeps no list of its own: a simulator added to the index is found by
``runo init`` without a runops release.

``RUNOPS_INDEX`` names another index: a base URL, or the directory of a checkout.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runops.util import tomllib

INDEX_ENV = "RUNOPS_INDEX"
DEFAULT_INDEX = "https://raw.githubusercontent.com/Nkzono99/runops-index/main"
INDEX_PAGE = "https://github.com/Nkzono99/runops-index/blob/main/INDEX.md"
TIMEOUT_S = 10.0
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass
class IndexEntry:
    name: str
    title: str
    package: str
    executable: str
    ships_executable: bool
    level: str
    access: str
    docs: str


def index_location() -> str:
    return os.environ.get(INDEX_ENV, "").strip() or DEFAULT_INDEX


def lookup(name: str) -> tuple[IndexEntry | None, str]:
    """The index entry for simulator *name*, and why the index could not be read.

    ``(None, "")`` means the index has no such simulator; a non-empty second item
    means the index could not be read (network, a malformed entry).
    """
    if not _NAME.match(name):
        return None, ""
    where = index_location()
    try:
        text = _read(where, f"simulators/{name}.toml")
    except FileNotFoundError:
        return None, ""
    except (OSError, urllib.error.URLError, ValueError) as exc:
        return None, f"{where}: {exc}"
    if text is None:
        return None, ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return None, f"{where}: simulators/{name}.toml: {exc}"
    return _entry(name, data), ""


def _read(where: str, rel: str) -> str | None:
    if "://" not in where:
        path = Path(where).expanduser() / rel
        return path.read_text(encoding="utf-8") if path.is_file() else None
    url = f"{where.rstrip('/')}/{rel}"
    request = urllib.request.Request(url, headers={"User-Agent": "runops"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            body: bytes = response.read()
            return body.decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _entry(name: str, data: dict[str, Any]) -> IndexEntry:
    adapter = data.get("adapter", {}) if isinstance(data.get("adapter"), dict) else {}
    check = data.get("verification", {}) if isinstance(data.get("verification"), dict) else {}
    return IndexEntry(
        name=name,
        title=str(data.get("title", name)),
        package=str(adapter.get("package", "")),
        executable=str(adapter.get("executable", "")),
        ships_executable=bool(adapter.get("ships_executable", True)),
        level=str(check.get("level", "")),
        access=str(data.get("access", "")),
        docs=str(data.get("docs", "") or data.get("source", "")),
    )
