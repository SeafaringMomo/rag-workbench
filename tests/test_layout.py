"""Layout smoke tests: packages import and paths do not depend on the cwd."""
from __future__ import annotations

from rag_workbench import paths
from rag_workbench.config import settings


def test_packages_import() -> None:
    import rag_workbench.api.app as api
    import rag_workbench.core.usage_store  # noqa: F401
    import rag_workbench.parsing.document_parser  # noqa: F401
    import rag_workbench.runtime  # noqa: F401 - the storage selection point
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
