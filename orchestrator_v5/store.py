"""Artifact and event storage.  The graph state only receives small refs."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


class ArtifactStore:
    """Write immutable-ish versioned artifacts beneath one unit directory."""

    def __init__(self, root: str | os.PathLike):
        # Use abspath rather than resolve(): on Windows resolve() may prepend
        # the \\?\ extended-length prefix for longer paths, making a strict
        # relative_to check against a shorter root fail intermittently.
        self.root = Path(os.path.abspath(str(root)))
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, relative: str) -> Path:
        p = Path(os.path.abspath(str(self.root / relative)))
        try:
            p.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"artifact path escapes unit root: {relative}") from exc
        return p

    def _write(self, relative: str, data: bytes) -> dict:
        path = self._path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return {
            "path": str(path),
            "relative_path": relative,
            "sha256": sha256_bytes(data),
            "bytes": len(data),
        }

    def write_text(self, relative: str, text: str, *, kind: str = "text",
                   meta: dict | None = None) -> dict:
        ref = self._write(relative, text.encode("utf-8"))
        ref["kind"] = kind
        if meta:
            ref["meta"] = dict(meta)
        return ref

    def write_json(self, relative: str, value: Any, *, kind: str = "json",
                   meta: dict | None = None) -> dict:
        return self.write_text(relative, _json_dumps(value), kind=kind, meta=meta)

    def write_bytes(self, relative: str, data: bytes, *, kind: str = "bytes",
                    meta: dict | None = None) -> dict:
        ref = self._write(relative, data)
        ref["kind"] = kind
        if meta:
            ref["meta"] = dict(meta)
        return ref

    def ref_for(self, relative: str, *, kind: str = "file",
                meta: dict | None = None) -> dict:
        path = self._path(relative)
        data = path.read_bytes()
        ref = {
            "path": str(path),
            "relative_path": relative,
            "sha256": sha256_bytes(data),
            "bytes": len(data),
            "kind": kind,
        }
        if meta:
            ref["meta"] = dict(meta)
        return ref

    def verify(self, ref: dict) -> bool:
        try:
            path = Path(str(ref.get("path") or ""))
            if not path.is_file():
                return False
            return sha256_file(path) == ref.get("sha256")
        except OSError:
            return False

    def read_json(self, ref_or_path: dict | str | os.PathLike) -> Any:
        path = ref_or_path.get("path") if isinstance(ref_or_path, dict) else ref_or_path
        return json.loads(Path(str(path)).read_text(encoding="utf-8"))

    def read_text(self, ref_or_path: dict | str | os.PathLike) -> str:
        path = ref_or_path.get("path") if isinstance(ref_or_path, dict) else ref_or_path
        return Path(str(path)).read_text(encoding="utf-8")


class EventLog:
    """Append-only JSONL facts used by knowledge and evaluation."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def append(self, event: str, **fields: Any) -> dict:
        rec = {"t": time.time(), "event": event, **fields}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
        return rec

    def read(self) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out


def json_file_size(path: str | os.PathLike) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0
