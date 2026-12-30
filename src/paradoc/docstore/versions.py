"""The versions of a document: each publish makes one, in a folder of its own.

    <doc>/manifest.json             the manifest of the live version, with a "live" entry that names it
    <doc>/.versions/<id>/...        a whole bundle, with its own manifest.json

The "live" entry also has the versions that were live before, with the time each was replaced. So one write of the
document's manifest makes a version live, and says how long the one before it stays. A document without that entry has
its bundle beside the manifest: it was published file by file, or placed in the storage.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Iterable, Optional

VERSIONS_FOLDER = ".versions"
# How long a replaced version stays, and an upload that was never finished after its last file.
KEPT_S = 24 * 3600.0
# A version is only made live this long after its last file. The hour less than above keeps a clean-up, which another
# server process may be doing now, away from a version that is just being made live.
PUBLISH_WITHIN_S = KEPT_S - 3600

_LIVE = "live"


class VersionGoneError(Exception):
    """The version that was asked for is not stored (any more)."""


class PublishError(Exception):
    """A version can't be made live, or can't take a file. What is live has not changed; the text says why."""


class DocAtVersion(str):
    """A document id that stands for one version of the document; ``""`` is the bundle beside the manifest.

    The methods of a store that keeps versions take it as their ``doc_id``. ``asked`` says that the reader named the
    version, and must not get anything else.
    """

    version: str
    asked: bool

    def __new__(cls, doc_id: str, version: str, *, asked: bool = False) -> "DocAtVersion":
        self = super().__new__(cls, doc_id)
        self.version = version
        self.asked = asked
        return self


def is_version_id(text: object) -> bool:
    """Whether ``text`` has the one form of a version id: 32 hexadecimal digits in lower case."""
    return isinstance(text, str) and re.fullmatch(r"[0-9a-f]{32}", text) is not None


def parse_manifest(raw: Optional[bytes]) -> Optional[dict[str, Any]]:
    """The JSON object in ``raw``; None when there is none."""
    try:
        manifest = json.loads(raw or b"")
    except (ValueError, RecursionError):
        return None
    return manifest if isinstance(manifest, dict) else None


def plain_manifest(raw: bytes) -> bytes:
    """A manifest from outside, without a "live" entry: only a publish names the live version."""
    manifest = parse_manifest(raw)
    if manifest is None or _LIVE not in manifest:
        return raw
    del manifest[_LIVE]
    return json.dumps(manifest).encode("utf-8")


@dataclass(frozen=True)
class Root:
    """The ``manifest.json`` of a document as it is stored. ``tag`` changes with it, where the store can tell."""

    raw: Optional[bytes]
    tag: Optional[str] = None

    @cached_property
    def _manifest(self) -> dict[str, Any]:
        return parse_manifest(self.raw) or {}

    @cached_property
    def _live(self) -> dict[str, Any]:
        live = self._manifest.get(_LIVE)
        return live if isinstance(live, dict) else {}

    @property
    def is_object(self) -> bool:
        return parse_manifest(self.raw) is not None

    @property
    def version(self) -> str:
        """The live version; ``""`` when the bundle is beside the manifest, or nothing is live."""
        version = self._live.get("version")
        return version if is_version_id(version) else ""

    @property
    def is_placeholder(self) -> bool:
        """Whether it only holds the place of the manifest while the first version is being made live."""
        return self._live.get("placeholder") is True

    @property
    def replaced(self) -> dict[str, float]:
        """The versions that were live before, with the time each was replaced."""
        replaced = self._live.get("replaced")
        if not isinstance(replaced, dict):
            return {}
        return {v: float(t) for v, t in replaced.items() if isinstance(t, (int, float))}

    def _with(self, manifest: dict[str, Any], **live: Any) -> bytes:
        # The random part makes every content, and so every tag, a new one.
        live = {"version": self.version, "replaced": self.replaced, **live, "revision": uuid.uuid4().hex}
        return json.dumps({**manifest, _LIVE: live}, indent=2, sort_keys=True).encode("utf-8")

    def marked(self) -> bytes:
        """The same manifest in another revision, which makes every write that depends on this one fail."""
        placeholder = {"placeholder": True} if self.is_placeholder or not self.is_object else {}
        return self._with(self._manifest, **placeholder)

    def with_manifest(self, manifest: dict[str, Any]) -> bytes:
        """Another manifest for the version that is live now."""
        return self._with(manifest)

    def with_version(self, version: str, manifest: dict[str, Any], now: float) -> bytes:
        """The manifest that makes ``version`` live."""
        replaced = {v: t for v, t in self.replaced.items() if now - t < KEPT_S}
        if self.raw is not None and not self.is_placeholder:
            replaced[self.version] = now
        return self._with(manifest, version=version, replaced=replaced)


@dataclass(frozen=True)
class StoredEntry:
    """A file of a document: its path below the version's folder, and when it was last written."""

    version: str
    rel_path: str
    size: int
    modified: float


def unneeded(entries: Iterable[StoredEntry], root: Root, now: float) -> dict[str, list[str]]:
    """The files that a clean-up may remove, by version: no reader can have asked for them in the last ``KEPT_S``."""
    paths: dict[str, list[str]] = {}
    newest: dict[str, float] = {}
    for entry in entries:
        paths.setdefault(entry.version, []).append(entry.rel_path)
        newest[entry.version] = max(entry.modified, newest.get(entry.version, 0.0))
    replaced = root.replaced
    return {v: p for v, p in paths.items() if v != root.version and now - replaced.get(v, newest[v]) >= KEPT_S}
