"""The handoff package: what one process writes, the other verifies.

`rag-split` stages a document; `rag-ingest` may run on the same host or a
different one. The package is the only thing that crosses, so one changed byte
must fail before anything reaches a store -- reporting *which* file, or an
operator has a 40 MB archive and no idea which slice to look at.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from rag_workbench.shared import chunks, staging


@pytest.fixture()
def package(tmp_path, monkeypatch):
    """A staged document plus the handoff zip built from it."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        max_upload_mb = 10
        upload_dir = str(tmp_path / "uploads")

    import os
    os.makedirs(FakeSettings.upload_dir, exist_ok=True)
    monkeypatch.setattr(staging, "settings", FakeSettings)
    slices = [chunks.Chunk(index=0, content="第一片"),
              chunks.Chunk(index=1, content="第二片")]
    staging.save_chunkset(doc_id="d1", chunks=slices, text="第一片\n第二片",
                          manifest={"filename": "a.md", "chunker": "fixed"})
    zip_path = Path(tmp_path) / "package.zip"
    zip_path.write_bytes(staging.build_handoff_zip("d1"))

    class Package:
        path = zip_path
        directory = tmp_path

        @staticmethod
        def corrupt(name: str) -> None:
            """Rewrite one artifact inside the staged directory, then rezip."""
            (Path(FakeSettings.staging_dir) / "d1" / name).write_text("tampered")
            zip_path.write_bytes(staging.build_handoff_zip("d1"))

        @staticmethod
        def remove(name: str) -> None:
            (Path(FakeSettings.staging_dir) / "d1" / name).unlink()
            zip_path.write_bytes(staging.build_handoff_zip("d1"))

    return Package()


def test_a_tampered_handoff_package_is_refused(package) -> None:
    from rag_workbench.ingest_plane import prefetch

    package.corrupt("chunks.jsonl")

    with pytest.raises(prefetch.HandoffError, match="chunks.jsonl"):
        prefetch.verify_zip(package.path)


def test_a_package_without_artifacts_json_still_ingests(package) -> None:
    """A staging directory written before this version has no artifact hashes."""
    from rag_workbench.ingest_plane import prefetch

    package.remove("artifacts.json")

    prefetch.verify_zip(package.path)  # warns, does not raise


def test_an_intact_package_verifies(package) -> None:
    from rag_workbench.ingest_plane import prefetch

    prefetch.verify_zip(package.path)


def test_artifacts_json_records_every_artifact(package) -> None:
    """The hashes are written at staging time, not computed at download."""
    with zipfile.ZipFile(package.path) as archive:
        artifacts = json.loads(archive.read("artifacts.json"))

    assert set(artifacts["artifacts"]) == {"chunks.jsonl", "chunks.md", "text.txt",
                                           "manifest.json"}
    assert artifacts["schema"] == "rag.chunkset.artifacts"
