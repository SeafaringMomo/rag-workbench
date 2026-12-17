# Properties vendored from LightRAG

`LightRAG/` is a trimmed copy of [LightRAG](https://github.com/HKUDS/LightRAG)
(`lightrag-hku`), MIT licensed, upstream authors Zirui Guo, Lianghao Xia,
Yanhua Yu, Tu Ao and Chao Huang. It is checked in so a fresh clone can run
without a second checkout; the workbench imports `lightrag` from it at runtime
(`rag_workbench/services/lightrag_runtime.py`).

## What was removed

The tree was trimmed by hand to the modules the workbench imports.
Removed: the upstream server stack (`lightrag/api/*`, except `__init__.py`), its
web UI (`lightrag_webui/`), tests, examples, docs, scripts, evaluation and tools,
plus build artifacts.

`lightrag/api/__init__.py` must stay: `lightrag/llm/openai.py`,
`ollama.py` and `anthropic.py` import `__api_version__` from it.

## Re-syncing

`LightRAG/` was taken from upstream and trimmed; it is **not** a git checkout, so
there is no upstream history here. To update, replace the tree with a fresh
upstream copy and re-apply the removals above, keeping
`lightrag/api/__init__.py`.

The version in use is recorded by `lightrag/__init__.py` (`1.5.9`).
