"""Receive and verify a handoff package before anything reaches a store.

The split process writes the package and its digests; this process checks the
bytes it received against them. A mismatch is reported by file name and nothing
is written: an index built from a truncated `text.txt` is worse than a failed
ingest, because it looks like a successful one.

A package with no `artifacts.json` still verifies, with a warning. A staging
directory written before this version has no digests, and refusing it would make
the upgrade lossy for documents that were already staged.
"""
from __future__ import annotations

import hashlib
import io
import logging
import zipfile
from pathlib import Path

from rag_workbench.shared import staging

logger = logging.getLogger(__name__)


class HandoffError(RuntimeError):
    """The package is missing, malformed, or does not match its digests."""


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def verify_zip(path: str | Path) -> dict:
    """Check every artifact in `path` against its recorded digest.

    Returns the parsed `artifacts.json` (or an empty dict when it is absent).
    """
    source = Path(path)
    if not source.is_file():
        raise HandoffError(f"handoff package not found: {source}")
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            if "artifacts.json" not in names:
                logger.warning("Handoff package has no artifacts.json path=%s; "
                               "verifying only that the artifacts are present",
                               source)
                missing = [name for name in staging.ARTIFACTS if name not in names]
                if missing:
                    raise HandoffError(
                        f"handoff package is missing {', '.join(missing)}")
                return {}

            import json
            try:
                record = json.loads(archive.read("artifacts.json"))
            except ValueError as exc:
                raise HandoffError(f"artifacts.json is not valid JSON: {exc}") from exc

            expected = record.get("artifacts") or {}
            if not expected:
                raise HandoffError("artifacts.json records no artifacts")
            for name, entry in expected.items():
                if name not in names:
                    raise HandoffError(f"handoff package is missing {name}")
                payload = archive.read(name)
                if len(payload) != int(entry.get("bytes", -1)):
                    raise HandoffError(
                        f"{name} is {len(payload)} bytes, expected {entry['bytes']}")
                actual = _digest(payload)
                if actual != entry.get("sha256"):
                    raise HandoffError(
                        f"{name} does not match its recorded sha256 "
                        f"(expected {entry.get('sha256')}, got {actual})")
            return record
    except zipfile.BadZipFile as exc:
        raise HandoffError(f"handoff package is not a zip: {exc}") from exc


def unpack(path: str | Path, into: str | Path) -> Path:
    """Verify, then extract into `into`; returns that directory.

    Verification happens first, so a tampered package never writes a partial
    directory that a later step could mistake for a staged document.
    """
    verify_zip(path)
    target = Path(into)
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as archive:
        archive.extractall(target)
    return target


def verify_directory(directory: str | Path) -> dict:
    """Check a staged directory in place (the same-host deployment).

    The service received the bytes from the control plane rather than a zip, so
    it re-reads the digests that `save_chunkset` wrote and compares the files on
    disk. Absent `artifacts.json` warns and passes, as for a zip.
    """
    root = Path(directory)
    record_path = root / "artifacts.json"
    if not record_path.is_file():
        logger.warning("Staged directory has no artifacts.json path=%s", root)
        return {}
    import json
    record = json.loads(record_path.read_text(encoding="utf-8"))
    for name, entry in (record.get("artifacts") or {}).items():
        file_path = root / name
        if not file_path.is_file():
            raise HandoffError(f"staged directory is missing {name}")
        payload = file_path.read_bytes()
        if _digest(payload) != entry.get("sha256"):
            raise HandoffError(f"{name} does not match its recorded sha256")
    return record


def fetch_via(zip_bytes: bytes, into: str | Path) -> Path:
    """Verify and unpack bytes already in memory, for the HTTP handoff.

    Extract to a scratch directory and verify there before moving into place, so
    a tampered package never leaves a half-written staging directory that a
    later step could mistake for a real one.
    """
    import shutil
    import tempfile

    target = Path(into)
    scratch = Path(tempfile.mkdtemp(prefix="handoff-", dir=str(target.parent)))
    try:
        buffer = io.BytesIO(zip_bytes)
        try:
            with zipfile.ZipFile(buffer) as archive:
                archive.extractall(scratch)
        except zipfile.BadZipFile as exc:
            raise HandoffError(f"handoff package is not a zip: {exc}") from exc
        record = verify_directory(scratch)
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(scratch), str(target))
        return target
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)
