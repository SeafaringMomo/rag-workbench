"""Layout smoke tests: packages import and paths do not depend on the cwd."""
from __future__ import annotations

from rag_core import paths
from rag_core.config import settings


def test_packages_import() -> None:
    import rag_workbench.api.app as api
    import rag_core.usage_store  # noqa: F401
    import rag_core.parsing.document_parser  # noqa: F401
    import rag_storage.runtime  # noqa: F401 - the storage selection point
    import rag_ingest  # noqa: F401 - the ingest plane as its own package
    import rag_split  # noqa: F401 - the split plane as its own package

    assert api.app.title == "RAG Model Workbench"


def test_paths_are_anchored_to_package_location() -> None:
    assert (paths.PROJECT_ROOT / "pyproject.toml").is_file()
    assert paths.WEBUI_DIR.is_dir()
    # The UI is an npm workspace; the control plane's app entry lives in base/.
    assert (paths.WEBUI_DIR / "base" / "index.html").is_file()
    assert paths.ENV_FILE.parent == paths.PROJECT_ROOT


def test_default_runtime_paths_live_under_project_root() -> None:
    # Relative values in `.env` resolve against the project root, not the cwd.
    assert settings.log_path == str(paths.LOGS_DIR / "app.log")
    assert settings.upload_dir == str(paths.DATA_DIR / "uploads")
    assert settings.database_path == str(paths.DATA_DIR / "usage.sqlite3")


def test_the_gateway_ca_path_resolves_against_the_project_root(monkeypatch) -> None:
    """The CA lives under `data/certs/`, a path `.env` writes relative.

    Regression: `rag_store_ca_cert` was a bare `os.getenv`, so a relative value
    resolved against whatever directory the process started in. A service
    launched from elsewhere then failed to *construct* the store client with
    `FileNotFoundError`, which the ingest page reported as "MinIO unavailable" —
    a storage outage for a certificate-path typo.

    The assertion is a static scan of the field's default, not a rebuilt
    `Settings`: every field default is evaluated once at class definition, so a
    `monkeypatch.setenv` cannot reach it (and a test that rebuilt the class would
    be testing `_path`, which already passed before the fix).
    """
    import inspect
    import re

    from rag_core import config as config_module

    source = inspect.getsource(config_module)
    field = re.search(r"^\s+rag_store_ca_cert:.*$", source, re.MULTILINE)
    assert field, "the CA setting disappeared"
    assert "_path(" in field.group(0), (
        "the CA path must go through `_path` like every other filesystem "
        "setting, or a relative value resolves against the process cwd: "
        f"{field.group(0)}")

    # And the helper does what the field now relies on.
    monkeypatch.setenv("RAG_STORE_CA_CERT", "data/certs/rag-store-ca.crt")
    resolved = config_module._path("RAG_STORE_CA_CERT", "")
    assert resolved == str(paths.PROJECT_ROOT / "data" / "certs" / "rag-store-ca.crt")
    monkeypatch.setenv("RAG_STORE_CA_CERT", "/etc/ssl/elsewhere/ca.crt")
    assert config_module._path("RAG_STORE_CA_CERT", "") == "/etc/ssl/elsewhere/ca.crt"


# ---------------------------------------------------------------- plane boundary
import ast
import pathlib

REPO = pathlib.Path(__file__).resolve().parents[2]
ROOTS = {"rag_core", "rag_storage", "rag_split", "rag_ingest", "rag_workbench"}


def imports_of(package_dir: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    """Every module a package's source files actually import.

    Read with `ast`, not with a regex. A string literal that merely *names* a
    module is not an import: `api/services.py` spawns a child with
    ``module="rag_ingest.app"``, and the vendored LightRAG tree and docstrings
    name packages freely. A raw-text scan of the control plane would flag those
    and the boundary test would have to be weakened to tolerate a real violation;
    the parser can tell the two apart.

    Collected: `import x`, `from x import y` (both the module `x` and `x.y`),
    `from .x import y` resolved against the file's package via `node.level`,
    and `__import__("x")` / `importlib.import_module("x")` with a string
    constant argument.
    """
    found: list[tuple[pathlib.Path, str]] = []
    for path in sorted(package_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        parts = path.relative_to(REPO).with_suffix("").parts
        package = parts[:-1]  # the package the file itself lives in
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.extend((path, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    # `from .x import y` in `a/b/c.py` -> package `a.b`, x appended.
                    parent = package[: len(package) - (node.level - 1)]
                    module = ".".join(filter(None, (parent + (node.module or "",))))
                else:
                    module = node.module or ""
                if module:
                    found.append((path, module))
                found.extend((path, f"{module}.{alias.name}") for alias in node.names
                             if module)
            elif isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                if (name in {"__import__", "import_module"} and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    found.append((path, node.args[0].value))
    return sorted(set(found))


def _hits(package: str, forbidden: set[str]) -> list[str]:
    """Imports of `forbidden` from `package`; also refuses a vacuous scan.

    A missing package directory, or one the parser finds no imports in, used to
    make every boundary test pass by returning `[]` — which would silently
    green-light a rename that broke the arrow diagram. Both are asserted here so
    the scan is only *absent* of hits when it actually looked at something.
    """
    directory = REPO / package
    assert directory.is_dir(), f"package directory is missing: {directory}"
    imports = imports_of(directory)
    assert imports, f"no imports found under {package}; the scan is vacuous"
    return [f"{path.relative_to(REPO)}: {module}"
            for path, module in imports
            if module.split(".")[0] in forbidden]


# ---------------------------------------------------------------- dependency rules
def test_core_imports_none_of_the_other_four() -> None:
    """`rag_core` is the bottom of the stack; nothing above it may be named."""
    assert _hits("rag_core", ROOTS - {"rag_core"}) == []


def test_storage_imports_only_core() -> None:
    assert _hits("rag_storage", {"rag_split", "rag_ingest", "rag_workbench"}) == []


def test_the_control_plane_never_imports_a_plane() -> None:
    """Every split and ingest is an HTTP call to its own service.

    `api/services.py` spawns `rag_ingest.app` / `rag_split.app` as subprocesses
    via ``module="..."`` string arguments; those are spawn targets, not imports,
    and this AST scan deliberately does not count them.
    """
    assert _hits("rag_workbench", {"rag_split", "rag_ingest"}) == []


def test_split_does_not_import_ingest_or_the_control_plane() -> None:
    assert _hits("rag_split", {"rag_ingest", "rag_workbench"}) == []


def test_ingest_does_not_import_split_or_the_control_plane() -> None:
    assert _hits("rag_ingest", {"rag_split", "rag_workbench"}) == []


def test_split_storage_access_is_confined_to_artifacts() -> None:
    """`artifacts.py` is the split service's one door to the store (downloads);
    the splitter itself touches no storage."""
    imports = imports_of(REPO / "rag_split")
    hits = [f"{path.relative_to(REPO)}: {module}" for path, module in imports
            if module.split(".")[0] == "rag_storage" and path.name != "artifacts.py"]
    assert hits == []
    # The exemption is load-bearing: artifacts.py really is the one importer, so
    # removing its import (or the allow-list) must be visible rather than moot.
    assert any(module.split(".")[0] == "rag_storage" and path.name == "artifacts.py"
               for path, module in imports), \
        "no rag_storage import attributed to rag_split/artifacts.py"


def test_split_splitter_and_qa_do_not_import_conversions_or_storage() -> None:
    """The three producing modules depend on parsing only."""
    hits = [f"{path.relative_to(REPO)}: {module}"
            for path, module in imports_of(REPO / "rag_split")
            if path.name in {"split.py", "qa.py", "ai_chunking.py"}
            and (module.split(".")[0] == "rag_storage"
                 or module.startswith("rag_split.conversions"))]
    assert hits == []


def test_the_strategies_layer_imports_no_storage_adapter() -> None:
    """A strategy addresses ports; the adapter is chosen in `runtime/`."""
    hits = [f"{path.relative_to(REPO)}: {module}"
            for path, module in imports_of(REPO / "rag_ingest" / "strategies")
            if ".adapters." in module or module.startswith("rag_storage.adapters")]
    assert hits == []


# ---------------------------------------------------------------- workspace packages
def test_the_split_service_and_the_ingest_plane_are_importable() -> None:
    import rag_ingest
    import rag_split

    assert rag_split.split.SPLITTERS
    assert rag_ingest.ingest.PROFILES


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
