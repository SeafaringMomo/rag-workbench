"""MinerU's own artifacts must survive into the parse bundle.

Two defects made a workbench download a strict subset of what MinerU's UI
exports, both silent:

1. the request sent `return_middle_json=false` / `return_model_output=false`, so
   the layout and model JSON were never requested;
2. `build_mineru_document` attached them to `document["source"]`, but never the
   `content_list`, so `_capture_mineru` read an empty list and the bundle shipped
   markdown alone.

Neither raised: the download simply had fewer files and less in them.
"""
from __future__ import annotations

import io
import zipfile

from rag_core.parsing import document_parser, mineru_client
from rag_core.shared import staging
from rag_split import split as split_module


def test_the_request_asks_for_mineru_raw_artifacts() -> None:
    """Not asking is why they were missing in the first place."""
    params = mineru_client._params()

    assert params["return_middle_json"] == "true"
    assert params["return_model_output"] == "true"
    assert params["return_content_list"] == "true"


def test_the_document_keeps_every_artifact_mineru_returned() -> None:
    """`content_list` especially: the bundle reads it from `source`."""
    blocks = [{"type": "text", "text": "正文", "page_idx": 0}]

    document = document_parser.build_mineru_document(
        "a.pdf", b"raw", blocks, "# 正文",
        middle_json='{"pdf_info": []}', model_output='{"layout": []}')

    source = document["source"]
    assert source["content_list"] == blocks
    assert source["middle_json"] == '{"pdf_info": []}'
    assert source["model_output"] == '{"layout": []}'


def test_capture_writes_the_artifacts_into_the_download(tmp_path, monkeypatch) -> None:
    """End to end from a parsed document to the zip a user downloads."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")

    monkeypatch.setattr(staging, "settings", FakeSettings)
    document = document_parser.build_mineru_document(
        "a.pdf", b"raw", [{"type": "text", "text": "正文", "page_idx": 0}], "# 正文",
        middle_json='{"pdf_info": []}', model_output='{"layout": []}')

    split_module._capture_mineru("d1", document)

    with zipfile.ZipFile(io.BytesIO(staging.build_parse_zip("d1"))) as archive:
        names = set(archive.namelist())
        content_list = archive.read("content_list.json").decode()

    assert {"markdown.md", "content_list.json", "middle.json",
            "model_output.json"} <= names
    assert "正文" in content_list


def test_images_reach_the_download(tmp_path, monkeypatch) -> None:
    """MinerU's images live on the parsed document, not on the request.

    `_capture_mineru` used to read `options["images"]` — the MinerU *request*,
    which never carries image bytes — so `images/` was always absent from the
    bundle. The images are on `document["images"]` as `{name, data_uri}`.
    """
    import base64

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")

    monkeypatch.setattr(staging, "settings", FakeSettings)
    png = b"\x89PNG\r\n\x1a\n fake image bytes"
    document = document_parser.build_mineru_document(
        "a.pdf", b"raw", [{"type": "text", "text": "正文", "page_idx": 0}], "# 正文",
        images={"fig1.png": "data:image/png;base64," + base64.b64encode(png).decode()})

    split_module._capture_mineru("d1", document)

    with zipfile.ZipFile(io.BytesIO(staging.build_parse_zip("d1"))) as archive:
        names = set(archive.namelist())
        stored = archive.read("images/fig1.png")

    assert "images/fig1.png" in names
    assert stored == png


def test_an_undecodable_image_is_skipped_not_written(tmp_path, monkeypatch) -> None:
    """A corrupt image must not become a corrupt file in the bundle."""
    class FakeSettings:
        staging_dir = str(tmp_path / "staging")

    monkeypatch.setattr(staging, "settings", FakeSettings)
    image = {"name": "bad.png", "data_uri": "data:image/png;base64,!!!not-base64!!!"}

    assert split_module._decode_images([image]) == {}
