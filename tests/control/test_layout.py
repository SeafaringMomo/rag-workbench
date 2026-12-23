"""Layout smoke tests: packages import and paths do not depend on the cwd."""
from __future__ import annotations

from rag_core import paths
from rag_core.config import settings


def test_packages_import() -> None:
    import rag_workbench.api.app as api
    import rag_core.usage_store  # noqa: F401
    import rag_core.parsing.document_parser  # noqa: F401
    import rag_storage.runtime  # noqa: F401 - the storage selection point
    import rag_workbench.services.documents  # noqa: F401

    assert api.app.title == "RAG Model Workbench"


def test_paths_are_anchored_to_package_location() -> None:
    assert (paths.PROJECT_ROOT / "pyproject.toml").is_file()
    assert paths.WEBUI_DIR.is_dir()
    assert (paths.WEBUI_DIR / "index.html").is_file()
    assert paths.ENV_FILE.parent == paths.PROJECT_ROOT


def test_default_runtime_paths_live_under_project_root() -> None:
    # Relative values in `.env` resolve against the project root, not the cwd.
    assert settings.log_path == str(paths.LOGS_DIR / "app.log")
    assert settings.upload_dir == str(paths.DATA_DIR / "uploads")
    assert settings.database_path == str(paths.DATA_DIR / "usage.sqlite3")


# ---------------------------------------------------------------- plane boundary
import pathlib
import re

_REPO = pathlib.Path(__file__).resolve().parents[2]
_ROOT = _REPO / "rag_workbench"


def _imports_text(root: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    """Every `rag_*` module string named anywhere under `root`."""
    found = []
    for path in root.rglob("*.py"):
        text = path.read_text()
        for match in re.finditer(
                r"(?:rag_core|rag_storage|rag_split|rag_ingest|rag_workbench)"
                r"(?:\.\w+)+", text):
            found.append((path, match.group(0)))
    return found


def _imports(package: str, *, root: pathlib.Path | None = None) -> list[tuple[pathlib.Path, str]]:
    """Every `rag_workbench...` module string named in a package's files."""
    found = []
    for path in ((root or _ROOT) / package).rglob("*.py"):
        text = path.read_text()
        for match in re.finditer(r"rag_workbench(?:\.\w+)+", text):
            found.append((path, match.group(0)))
    return found


def test_the_split_service_does_not_import_the_ingest_plane() -> None:
    """A split must work while ingest is down or absent.

    `rag_split` is the half that has no storage dependency; a reach into the
    ingest plane would drag a graph store into it. Task 9 formalises this scan
    for all five packages; here it points at the service that now owns the
    splitter.
    """
    import rag_split

    root = pathlib.Path(rag_split.__file__).resolve().parent
    hits = [f"{p}: {m}" for p, m in _imports_text(root)
            if m.startswith("rag_ingest")
            or m.startswith("rag_workbench.ingest_plane")
            or m.startswith("rag_workbench.strategies")]

    assert hits == []


def test_the_ingest_plane_does_not_re_split_a_document() -> None:
    """Slices arrive from staging; ingest never produces them.

    `staging` and `chunksets` are allowed on purpose: they are the handoff
    format between the planes, an agreed artifact rather than the machinery that
    made it. Reading the artifact does not make the ingest side depend on the
    splitter -- it is what lets a document be split on one host and ingested on
    another. The splitters and QA, which *produce* that artifact, are the line.
    """
    hits = [f"{p}: {m}" for p, m in _imports("ingest_plane")
            if m.startswith("rag_split")
            or m.startswith("rag_workbench.split_plane")
            or m.startswith("rag_workbench.services.split")
            or m.startswith("rag_workbench.services.qa")
            or m.startswith("rag_workbench.services.ai_chunking")]

    assert hits == []


def test_the_split_service_and_the_ingest_plane_are_importable() -> None:
    import rag_split
    import rag_workbench.ingest_plane as ingest_plane

    assert rag_split.split.SPLITTERS
    assert ingest_plane.ingest.PROFILES


def test_the_strategies_layer_imports_no_storage_adapter() -> None:
    """A strategy addresses ports; the adapter is chosen in `runtime/`."""
    hits = [f"{p}: {m}" for p, m in _imports("strategies")
            if ".adapters." in m]

    assert hits == []


def test_the_strategies_layer_imports_neither_plane() -> None:
    hits = [f"{p}: {m}" for p, m in _imports("strategies")
            if m.startswith("rag_split")
            or m.startswith("rag_workbench.split_plane")
            or m.startswith("rag_workbench.ingest_plane")]

    assert hits == []


def test_the_shared_layer_imports_neither_plane_nor_an_adapter() -> None:
    # The shared contract layer lives in `rag_core`; it may name neither plane,
    # an adapter nor a strategy.
    hits = [f"{p}: {m}" for p, m in _imports_text(_REPO / "rag_core" / "shared")
            if m.startswith("rag_split")
            or m.startswith("rag_workbench.split_plane")
            or m.startswith("rag_workbench.ingest_plane")
            or ".adapters." in m
            or m.startswith("rag_workbench.strategies")]

    assert hits == []


# ---------------------------------------------------------------- workspace packages
def test_every_package_is_importable() -> None:
    import rag_core, rag_ingest, rag_split, rag_storage  # noqa: F401
    assert rag_split.APP_NAME == "rag-split"
    assert rag_ingest.APP_NAME == "rag-ingest"


def test_the_zip_headers_helper_lives_in_the_contract_layer() -> None:
    """The download header is a contract both the control plane and the split
    service build, so its definition belongs below both of them."""
    from rag_core.zip_headers import zip_headers

    header = zip_headers("报表.pdf")["Content-Disposition"]

    assert "filename*=UTF-8''" in header
    assert "attachment" in header
