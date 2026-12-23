# 微前端拆分与后端包级隔离 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把切分、入库从 `rag_workbench` 拆成 `rag_split` / `rag_ingest` 两个顶层包，并把三个前端拆成可独立构建、独立部署的 micro-app 微应用。

**Architecture:** 同仓库 uv workspace，五个包：`rag_core`（契约与共用层）、`rag_storage`（端口/适配器）、`rag_split`（切分 + 转换，:8101）、`rag_ingest`（入库 + 引擎，:8102）、`rag_workbench`（中台，:1579）。前端一个 npm workspace，四个包：`shared`（样式与 fetch 边界）、`base`、`split`、`ingest`。基座用 `<micro-app iframe router-mode="pure">` 加载两个控件，控件直连自己的 `/v1`。

**Tech Stack:** Python 3.12 / FastAPI / uv workspace / hatchling；React 19 / Vite 6 / TypeScript / @tanstack/react-query / `@micro-zoe/micro-app@1.0.0-rc.33` / vitest。

**Spec:** `docs/superpowers/specs/2026-12-23-micro-frontend-and-package-split-design.md`

## Global Constraints

- 依赖方向：`rag_core` 不 import 其余四者；`rag_storage → rag_core`；`rag_split → rag_core`（`rag_storage` 只允许出现在 `rag_split/artifacts.py` 内，且只在 MinIO 开关打开时 import）；`rag_ingest → rag_core, rag_storage`；`rag_workbench → rag_core, rag_storage`，且**不得** import `rag_split` / `rag_ingest`。
- 切分与问答模块（`rag_split/{split,qa,ai_chunking,jobs,routes}.py`）不得 import `rag_split.artifacts` 之外的存储代码，也不得 import 转换模块。
- 任务运行在 `RunSettings.snapshot()` 上；`None` 在服务边界表示"现在取一份"。
- 每个服务只读写自己的账本：中台 `data/usage.sqlite3`，切分 `data/split.sqlite3`，入库 `data/ingest.sqlite3`。
- 三个进程共用 `data/staging/<doc_id>/`，清单在 `manifest.json`；切分写、入库读。
- `SPLIT_MINIO_ENABLED` 默认 `false`：切分服务的转换产物默认写本地 `data/conversions/`，不 import `rag_storage`。
- 提交信息英文、conventional prefix；`.env`、`data/`、`dist/`、`.venv/` 不提交。
- 用户可见字符串可中文；代码注释、日志、提交信息英文。
- 每个新端点要有契约测试；每处 bug 修复要有回归钉。
- 前端 `shared/client.ts` 是唯一 fetch 边界；组件不拼 URL。

## Review Focus

1. **中台停机时直接打开 `http://host:8101`** 必须能完整切分、下载、改设置；页面不得向中台发任何请求。
2. **一次切分任务的写入根目录**：池线程必须在提交时绑定的 staging 根下写，绝不能落到部署的真实 `data/staging`。
3. **同一文档连续提交两次入库**：第二次必须 409，且待入库列表不再列出在途文档（native `insert_chunks(replace=False)` 会重复写）。
4. **iframe 沙箱里的 `/v1/...` 相对路径**：必须打到服务自己的源，不能打到基座；基座的 `/v1/*` 不存在，错误表现是 404 或返回 HTML。
5. **`SPLIT_MINIO_ENABLED=false` 时的转换**：上传、预览、下载、删除全部可用，且进程内没有加载 `rag_storage`。

---

## 文件结构

```
pyproject.toml                     workspace 根（rag-workbench 包仍在根）
rag_core/pyproject.toml, rag_core/
  config.py paths.py logging_config.py
  ledger.py usage_store.py usage_scope.py runtime_settings.py
  shared/{settings,chunks,staging}.py
  chunkers/{__init__,char,token,units}.py
  parsing/{document_parser,mineru_client}.py
  model_registry.py engines.py object_keys.py zip_headers.py
  proxy/client.py
rag_storage/pyproject.toml, rag_storage/
  ports/ adapters/ runtime/ audit/ object_store.py settings_store.py
rag_split/pyproject.toml, rag_split/
  __main__.py app.py web.py routes.py jobs.py split.py ai_chunking.py qa.py
  documents.py conversions.py artifacts.py settings.py http.py
rag_ingest/pyproject.toml, rag_ingest/
  __main__.py app.py web.py routes.py jobs.py ingest.py chat.py
  settings.py embedding.py strategies/ lightrag/ prefetch.py
rag_workbench/
  api/{app.py,routes/,runtime.py,services.py}
  proxy/jobs.py
webui/
  package.json  (workspaces: shared, base, split, ingest)
  shared/ base/ split/ ingest/
tests/  (control/, split/, ingest/, storage/)
```

---

### Task 1: 删除退役文档并修引用

**Files:**
- Delete: `docs/RAG-STORE-API-FEEDBACK.md`（已 `git rm` 的旧计划文件保持不变）
- Modify: `AGENTS.md:143,277`、`README.md:194,327,337`、`README.en.md:215,371,379`、`docs/SPLIT-INGEST-SERVICES.md`

**Interfaces:**
- Produces: 仓库内不再有指向 `docs/RAG-STORE-API-FEEDBACK.md` 的链接。

- [ ] **Step 1: 删除文件并全仓找残留引用**

```bash
git rm docs/RAG-STORE-API-FEEDBACK.md
grep -rn "RAG-STORE-API-FEEDBACK" --exclude-dir={.git,.venv,node_modules,LightRAG,data} .
```

Expected: 只列出上面 4 个文件里的 9 处。

- [ ] **Step 2: 改写 `AGENTS.md` 两处**

第 143 行 `(2026-12-21, \`docs/RAG-STORE-API-FEEDBACK.md\`)` → `(2026-12-21; 记录见 rag-store 仓库的 \`RAG-WORKBENCH-API-FEEDBACK.md\`)`。
第 277 行那句改为："write it into the \`rag-store\` repository's \`RAG-WORKBENCH-API-FEEDBACK.md\` (symptom, reproduction, expected behaviour, options with trade-offs) and tell the maintainer."

- [ ] **Step 3: 改写两个 README 的 6 处**

`README.md`：194 行、327 行的链接文字改为 `rag-store 仓库的 RAG-WORKBENCH-API-FEEDBACK.md`（纯文本，不加链接）；337 行整条删除。
`README.en.md`：215、371 行同法；379 行整条删除。

- [ ] **Step 4: 改写 `docs/SPLIT-INGEST-SERVICES.md` 的 8 处**

暂只改链接（整篇重写在 Task 17）：把 `docs/RAG-STORE-API-FEEDBACK.md` 换成纯文本指向 rag-store 仓库；把指向 `docs/plans/*`、`docs/superpowers/*` 的 6 处 Markdown 链接改成纯文本，保留叙述。

- [ ] **Step 5: 验证**

```bash
grep -rn "RAG-STORE-API-FEEDBACK" --exclude-dir={.git,.venv,node_modules,LightRAG,data} . ; echo "exit=$?"
```

Expected: 无输出（exit=1）。

- [ ] **Step 6: Commit**

```bash
git add -A docs AGENTS.md README.md README.en.md
git commit -m "docs: retire the store feedback log and stale plan links"
```

---

### Task 2: 建立 uv workspace 与四个空包

**Files:**
- Modify: `pyproject.toml`
- Create: `rag_core/pyproject.toml`, `rag_core/__init__.py`, `rag_storage/pyproject.toml`, `rag_storage/__init__.py`, `rag_split/pyproject.toml`, `rag_split/__main__.py`, `rag_split/app.py`, `rag_ingest/pyproject.toml`, `rag_ingest/__main__.py`, `rag_ingest/app.py`
- Test: `tests/control/test_layout.py`

**Interfaces:**
- Produces: 五个可安装包 `rag-core`、`rag-storage`、`rag-split`、`rag-ingest`、`rag-workbench`；控制台脚本 `rag-split`、`rag-ingest` 指向新模块。

- [ ] **Step 1: 写失败测试**

在 `tests/control/test_layout.py` 末尾追加：

```python
def test_every_package_is_importable() -> None:
    import rag_core, rag_ingest, rag_split, rag_storage  # noqa: F401
    assert rag_split.APP_NAME == "rag-split"
    assert rag_ingest.APP_NAME == "rag-ingest"
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/control/test_layout.py::test_every_package_is_importable -q`
Expected: FAIL `ModuleNotFoundError: No module named 'rag_core'`

- [ ] **Step 3: 建包骨架**

`rag_split/__init__.py`：`APP_NAME = "rag-split"`；`rag_ingest/__init__.py`：`APP_NAME = "rag-ingest"`；`rag_core/__init__.py`、`rag_storage/__init__.py` 为空 docstring。

四个 `pyproject.toml` 都用 hatchling，`[tool.hatch.build.targets.wheel] packages = ["<pkg>"]`，依赖：

```toml
# rag_core: fastapi, python-dotenv, httpx, openai, pymilvus, minio, mcp, neo4j, markitdown, openpyxl, xlrd, pymupdf
# rag_storage: rag-core, pymilvus, minio, neo4j, mcp
# rag_split: rag-core, rag-storage, fastapi, python-multipart, uvicorn[standard]
# rag_ingest: rag-core, rag-storage, fastapi, uvicorn[standard]
```

根 `pyproject.toml` 追加：

```toml
[tool.uv.workspace]
members = ["rag_core", "rag_storage", "rag_split", "rag_ingest"]

[tool.uv.sources]
rag-core = { workspace = true }
rag-storage = { workspace = true }
```

`[project.scripts]` 改为 `rag-split = "rag_split.app:main"`、`rag-ingest = "rag_ingest.app:main"`，删除 `rag_workbench.apps.*` 两行（两个 app 模块在 Task 5/7 删除）。

`rag_split/app.py`、`rag_ingest/app.py` 暂时只有：

```python
APP_VERSION = "0.1.0"

def main() -> None:
    raise SystemExit("not implemented until Task 5")
```

- [ ] **Step 4: 安装并验证**

```bash
uv sync
.venv/bin/python -m pytest tests/control/test_layout.py -q
```

Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml uv.lock rag_core rag_storage rag_split rag_ingest tests/control/test_layout.py
git commit -m "build: add the uv workspace and the four package skeletons"
```

---

### Task 3: 抽出 `rag_core`

**Files:**
- Move: `rag_workbench/{config,paths,logging_config}.py` → `rag_core/`
- Move: `rag_workbench/core/{ledger,usage_store,usage_scope,runtime_settings,model_registry,object_keys}.py` → `rag_core/`
- Move: `rag_workbench/shared/*.py` → `rag_core/shared/`
- Move: `rag_workbench/services/engines.py` → `rag_core/engines.py`
- Move: `rag_workbench/parsing/{document_parser,mineru_client}.py` → `rag_core/parsing/`
- Move: `rag_workbench/proxy/client.py` → `rag_core/proxy/client.py`
- Create: `rag_core/chunkers/{__init__,char,token,units}.py`、`rag_core/zip_headers.py`
- Test: `tests/split/test_chunking.py`、`tests/control/test_runtime_settings.py`

**Interfaces:**
- Produces: `rag_core.config.settings`、`rag_core.paths.{PROJECT_ROOT,DATA_DIR,WEBUI_*}`、`rag_core.shared.settings.RunSettings`、`rag_core.shared.chunks.Chunk`、`rag_core.shared.staging`、`rag_core.ledger`、`rag_core.usage_store`、`rag_core.proxy.client.{split_client,ingest_client,control_client}`、`rag_core.chunkers.units.chunk_unit(engine) -> "char"|"token"`、`rag_core.chunkers.char.split_text(text, size, overlap)`、`rag_core.chunkers.token.{split_lightrag,lightrag_text,require_lightrag_chunker}`。

- [ ] **Step 1: 先搬机械依赖，保持行为**

用 `git mv` 逐个搬（保留历史），把包内 `rag_workbench.core.X` → `rag_core.X`、`rag_workbench.shared.X` → `rag_core.shared.X`、`rag_workbench.config` → `rag_core.config`、`rag_workbench.paths` → `rag_core.paths`、`rag_workbench.parsing.X` → `rag_core.parsing.X`、`rag_workbench.services.engines` → `rag_core.engines`、`rag_workbench.proxy.client` → `rag_core.proxy.client`。全仓用 `sed -i` 后跑：

```bash
.venv/bin/python -m pytest tests -q -x
```

Expected: 除 `rag_core.chunkers` 尚未存在外全部通过；此时先不建 chunkers。

- [ ] **Step 2: 写失败测试（分块器）**

`tests/split/test_chunking.py` 顶部改为 import 新路径，并加：

```python
def test_both_chunkers_live_below_both_planes() -> None:
    from rag_core.chunkers import char, token, units
    assert units.chunk_unit("lightrag") == "token"
    assert units.chunk_unit("native") == "char"
    assert char.split_text("a b c", 5, 0) == ["a b c"]
    assert token.MIN_LIGHTRAG_CHUNK_TOKENS == 64
```

- [ ] **Step 3: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/split/test_chunking.py::test_both_chunkers_live_below_both_planes -q`
Expected: FAIL `No module named 'rag_core.chunkers'`

- [ ] **Step 4: 建 chunkers**

`char.py`：`split_text` 与 `content_hash` 从 `rag_workbench/services/embedding.py` 原样搬来（这两个函数不碰存储）。
`units.py`：`ENGINE_NATIVE`、`ENGINE_LIGHTRAG`、`MIN_LIGHTRAG_CHUNK_TOKENS = 64`、`chunk_unit`。
`token.py`：`use_vendored_tokenizer_cache`、`lightrag_tokenizer`、`lightrag_text`、`require_lightrag_chunker`、`split_lightrag` 从 `split_plane/chunking.py` 搬来，import 改为 `rag_core.services...` → `rag_core.chunkers.char`、`rag_core.parsing.*`。
`split_plane/chunking.py` 保留 `chunk_document`，改为从 `rag_core.chunkers` 取三件事，公式不变。

- [ ] **Step 5: 验证**

Run: `.venv/bin/python -m pytest tests/split tests/control -q`
Expected: PASS。

- [ ] **Step 6: Commit**

```bash
git add -A rag_core rag_workbench tests
git commit -m "refactor: move the shared contract layer into rag_core"
```

---

### Task 4: 抽出 `rag_storage`

**Files:**
- Move: `rag_workbench/{ports,adapters,runtime,audit}/` → `rag_storage/`
- Move: `rag_workbench/core/{object_store,settings_store}.py` → `rag_storage/`
- Test: `tests/storage/*`

**Interfaces:**
- Consumes: `rag_core.config`, `rag_core.engines`, `rag_core.object_keys`
- Produces: `rag_storage.runtime.runtime()`、`rag_storage.ports.*`、`rag_storage.object_store`、`rag_storage.settings_store`。

- [ ] **Step 1: 搬并改 import**

`git mv` 四个目录与两个文件；把 `rag_workbench.ports` → `rag_storage.ports`、`rag_workbench.runtime` → `rag_storage.runtime`、`rag_workbench.adapters` → `rag_storage.adapters`、`rag_workbench.audit` → `rag_storage.audit`、`rag_workbench.core.object_store` → `rag_storage.object_store`、`rag_workbench.core.settings_store` → `rag_storage.settings_store`。其余包（rag_split/ingest/workbench 尚未搬的代码）按 Task 8/9 后续处理，本步先让 `rag_workbench` 侧临时 import 新路径。

- [ ] **Step 2: 验证**

Run: `.venv/bin/python -m pytest tests/storage -q && .venv/bin/python -m pytest tests -q -x`
Expected: PASS（此时三个平面仍在 `rag_workbench` 内，但已 import 新包）。

- [ ] **Step 3: 断言 runtime 的唯一入口没被破坏**

`tests/storage/test_storage_runtime.py` 现有断言 `storage_mode()` 只出现在 runtime——保持不变并确认通过。

- [ ] **Step 4: Commit**

```bash
git add -A rag_storage rag_workbench tests
git commit -m "refactor: move the storage port layer into rag_storage"
```

---

### Task 5: `rag_split` 接管切分（不含转换）

**Files:**
- Move: `rag_workbench/split_plane/{split,jobs,routes,ai_chunking,qa}.py` → `rag_split/`
- Move: `rag_workbench/apps/split_app.py` → `rag_split/app.py`
- Create: `rag_split/http.py`（`zip_headers`）、`rag_split/settings.py`
- Modify: `rag_split/routes.py`（删掉 `rag_workbench.api.routes.conversions` 的 import）
- Delete: `rag_workbench/apps/`、`rag_workbench/split_plane/`、`rag_workbench/api/routes/split.py`
- Test: `tests/split/test_split_app.py`、`tests/split/test_split_settings.py`（新）

**Interfaces:**
- Produces: `rag_split.app.app`、`rag_split.app:main`、`rag_split.settings.GROUPS`、`/v1/settings/*`、`/v1/config`。
- Consumes: `rag_core.*`、`rag_core.shared.*`。

- [ ] **Step 1: 写失败测试（设置归位）**

`tests/split/test_split_settings.py`：

```python
def test_the_split_service_owns_the_four_groups(client):
    groups = client.get("/v1/settings/groups").json()
    assert set(groups) == {"chunking", "ai-chunking", "qa", "mineru", "split-model"}


def test_a_saved_value_is_what_the_next_snapshot_reads(client):
    client.put("/v1/settings/qa", json={"values": {"workers": 3}})
    from rag_core.shared.settings import RunSettings
    assert RunSettings.snapshot().qa.workers == 3
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/split/test_split_settings.py -q`
Expected: FAIL 404.

- [ ] **Step 3: 搬切分平面并建 app**

`git mv` 五个模块与 app。`app.py` 的 lifespan 保留 `ledger.configure(settings.split_ledger_path)`；`main()` 改为

```python
uvicorn.run("rag_split.app:app", host=os.getenv("SPLIT_HOST", settings.host), port=8101, log_config=None)
```

`routes.py` 里 `from rag_workbench.api.routes.conversions import zip_headers` 改为 `from rag_split.http import zip_headers`；`_zip` 函数留在 `http.py`。

- [ ] **Step 4: 写 `rag_split/settings.py`**

把 `rag_workbench/api/routes/settings.py` 的 `GROUPS` 中 `chunking`/`ai-chunking`/`qa`/`mineru` 四组、`current`、`_coerce`、`_validate`、`_serialise` 原样搬来，新增：

```python
"split-model": {"chat_model": ("split.chat_model", settings.chat_model, str)},
```

`routes.py` 增加五个路由（`/v1/settings/groups`、`/v1/settings/{group}` GET/PUT/DELETE、`/v1/settings/effective/ai-chunking`）与 `/v1/config`（`models`、`upload_max_mb`、`mineru_configured`、`mineru_extensions`）。

- [ ] **Step 5: 让 AI 切分与问答对读本服务的模型设置**

`ai_chunking` 里 `settings.chat_model` 兜底改为 `runtime_settings`-style 读取：在 `rag_split/settings.py` 加 `split_chat_model() -> str`（`get_setting("split.chat_model", settings.chat_model)`），`ai_chunking.py:472` 与 `qa.py:321` 改用它。

- [ ] **Step 6: 验证并删除旧入口**

```bash
.venv/bin/python -m pytest tests/split -q
.venv/bin/python -m rag_split
```

Expected: 测试 PASS；第二条打印 uvicorn 启动行（Ctrl-C 退出）。

- [ ] **Step 7: Commit**

```bash
git add -A rag_split rag_workbench tests
git commit -m "refactor: move the split plane into rag_split and give it its settings"
```

---

### Task 6: 转换搬进 `rag_split`，MinIO 写入可选

**Files:**
- Move: `rag_workbench/services/conversions.py` → `rag_split/conversions.py`（删 `index_conversion`、`mirror_conversion_artifacts`）
- Move: `rag_workbench/api/routes/conversions.py` 的处理函数 → `rag_split/conversions_routes.py`
- Create: `rag_split/artifacts.py`
- Delete: `rag_workbench/api/routes/conversions.py`、`rag_workbench/services/documents.py`
- Test: `tests/split/test_conversions_local.py`（新）

**Interfaces:**
- Produces: `rag_split.artifacts.{put_bytes,get_bytes,remove,local_root}`；`/v1/conversions*`。
- Consumes: `rag_core.parsing.document_parser`、`rag_core.zip_headers`。

- [ ] **Step 1: 写失败测试（无 MinIO 也能转换）**

```python
def test_conversion_artifacts_are_local_when_minio_is_off(client, monkeypatch, tmp_path):
    monkeypatch.setenv("SPLIT_MINIO_ENABLED", "false")
    import sys
    sys.modules.pop("rag_storage", None)
    from rag_split import artifacts
    artifacts.put_bytes(b'{"markdown":"hi"}', "conversions/x1/document.json", "application/json")
    assert artifacts.get_bytes("conversions/x1/document.json") == b'{"markdown":"hi"}'
    assert "rag_storage" not in sys.modules
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/split/test_conversions_local.py -q`
Expected: FAIL `No module named 'rag_split.artifacts'`

- [ ] **Step 3: 写 `rag_split/artifacts.py`**

```python
def local_root() -> Path: return Path(settings.data_dir) / ""  # DATA_DIR
def _path(key: str) -> Path: return DATA_DIR / key
def put_bytes(payload: bytes, key: str, content_type: str) -> str
def get_bytes(key: str) -> bytes
def remove(key: str) -> None
```

开关：`settings.split_minio_enabled`。`put_bytes` 先写本地（`_path(key).parent.mkdir(parents=True, exist_ok=True)`），开关打开时再 `from rag_storage import object_store` 镜像到 MinIO。`get_bytes` 先读本地，缺失且开关打开时回落 MinIO。

- [ ] **Step 4: 搬转换服务与路由**

`conversions.py` 中所有 `object_store.*` 调用换成 `artifacts.*`；`document_parser` 相关函数从 `services/documents.py` 取 `parse_document`、`conversion_object_keys`、`save_conversion_artifacts`、`load_conversion_json`、`build_conversion_zip` 一并搬入 `rag_split/conversions.py`。路由前缀 `/api/conversions` → `/v1/conversions`，`zip_headers` 来自 `rag_split.http`；`runtime.submit_conversion` 改成 `rag_split/app.py` 里的本地线程池（把 `api/runtime.py` 的 `conversion_pool`、`submit_conversion`、`recover_stale_conversions` 搬来）。

- [ ] **Step 5: 注册路由并验证**

`app.py` 加 `app.include_router(conversions_router)`。Run: `.venv/bin/python -m pytest tests/split -q`
Expected: PASS（含新测试）。

- [ ] **Step 6: Commit**

```bash
git add -A rag_split rag_workbench tests
git commit -m "feat: move conversions into rag_split with local artifacts by default"
```

---

### Task 7: `rag_ingest` 接管入库

**Files:**
- Move: `rag_workbench/ingest_plane/{ingest,jobs,routes,chat,prefetch}.py` → `rag_ingest/`
- Move: `rag_workbench/strategies/` → `rag_ingest/strategies/`
- Move: `rag_workbench/services/{embedding,lightrag_bridge,lightrag_engine,lightrag_ingest,lightrag_runtime}.py` → `rag_ingest/lightrag/`（`embedding.py` 留在 `rag_ingest/`）
- Move: `rag_workbench/apps/ingest_app.py` → `rag_ingest/app.py`
- Create: `rag_ingest/settings.py`
- Delete: `rag_workbench/ingest_plane/`、`rag_workbench/strategies/`、`rag_workbench/services/`（除 `conversions.py` 已在 Task 6 搬走）
- Test: `tests/ingest/test_ingest_documents.py`（新）、`tests/ingest/test_ingest_settings.py`（新）

**Interfaces:**
- Produces: `rag_ingest.app.app`、`/v1/documents`、`/v1/settings/ingest-model`、`/v1/query`（含 `temperature`/`max_tokens`）、`/v1/targets`。
- Consumes: `rag_core.*`、`rag_storage.*`。

- [ ] **Step 1: 写失败测试（待入库列表与防重入）**

```python
def test_staged_documents_exclude_ones_in_flight(client, staged, monkeypatch):
    monkeypatch.setattr(routes, "_in_flight", lambda: {staged["id"]})
    body = client.get("/v1/documents").json()
    assert staged["id"] not in {row["id"] for row in body["documents"]}


def test_submitting_an_in_flight_document_is_409(client, staged, monkeypatch):
    monkeypatch.setattr(routes, "_in_flight", lambda: {staged["id"]})
    response = client.post("/v1/jobs", json={"doc_ids": [staged["id"]], "targets": {"milvus": True}})
    assert response.status_code == 409
    assert staged["id"] in response.json()["detail"]
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/ingest/test_ingest_documents.py -q`
Expected: FAIL `/v1/documents` 缺失。

- [ ] **Step 3: 搬入库平面**

`git mv` 上述模块，import 改为 `rag_core.*` / `rag_storage.*`。`strategies/` 内部 import 改 `rag_ingest.lightrag.*`。`app.py` 的 `main()` 用 `SPLIT_HOST` 同款 `INGEST_HOST`，端口 8102。

- [ ] **Step 4: 写 `rag_ingest/settings.py`**

`ingest` 组（bucket/milvus_database/milvus_workspace/neo4j_database/neo4j_workspace）+ 新 `ingest-model` 组（`chat_model`、`embedding_model`、`engine`）。提供 `ingest_model() -> tuple[str, str]`、`ingest_engine() -> str`。`ingest.py:419` 与 `lightrag_graph.py:50` 的 `model_pair` 改用它；`engines.lightrag_collection` 的 `model` 参数由调用方传入该值。

- [ ] **Step 5: 实现 `/v1/documents` 与 409**

`_in_flight() -> set[str]`：查本服务 `jobs` 中 `status in ('running','queued')` 的 `job_items.doc_id`。`/v1/documents` 扫 `staging` 中 `manifest.json` 存在的目录，减去本服务 `documents` 里 `status='ready'` 的，再减 `_in_flight()`。`POST /v1/jobs` 在 `_in_flight()` 命中时 `HTTPException(409, detail="documents already in flight: <ids>")`。

- [ ] **Step 6: 扩展 `/v1/query` 并补 `/v1/targets`**

`QueryRequest` 加 `temperature: float | None`、`max_tokens: int | None`，传给 `chat.answer`；响应补 `model`、`usage`。`/v1/targets` 增加现有中台 `/api/ingest/targets` 的可用性探测逻辑（MinIO `runtime().objects().list`、Milvus `list_databases`、集合名、`profiles`）。

- [ ] **Step 7: 验证**

```bash
.venv/bin/python -m pytest tests/ingest -q
.venv/bin/python -m rag_ingest
```

Expected: PASS；第二条打印 uvicorn 启动行。

- [ ] **Step 8: Commit**

```bash
git add -A rag_ingest rag_workbench tests
git commit -m "refactor: move the ingest plane and the engine stack into rag_ingest"
```

---

### Task 8: 中台瘦身

**Files:**
- Delete: `rag_workbench/api/routes/{documents,internal,settings}.py`、`rag_workbench/core/reconcile.py`、`rag_workbench/proxy/jobs.py` 中 split/ingest 源（改为 HTTP 聚合）
- Modify: `rag_workbench/api/{app.py,runtime.py}`、`rag_workbench/api/routes/{chat,system,usage}.py`
- Test: `tests/control/test_api_surface.py`、`tests/control/test_jobs_fanout.py`、`tests/control/test_usage_domain.py`

**Interfaces:**
- Produces: 中台只保留 `/api/{config,chat,graph,usage,jobs,health,storage,services,logs}`。
- Consumes: `rag_core.proxy.client`。

- [ ] **Step 1: 写失败测试**

在 `tests/control/test_api_surface.py` 追加：

```python
def test_the_retired_surfaces_are_gone() -> None:
    gone = {
        ("GET", "/api/documents"), ("POST", "/api/documents"),
        ("POST", "/api/documents/{doc_id}/materialize"),
        ("POST", "/internal/documents/{doc_id}/state"),
        ("GET", "/api/settings/groups"), ("GET", "/api/split/jobs"),
        ("GET", "/api/ingest/targets"), ("POST", "/api/conversions"),
    }
    assert not (gone & endpoint_pairs())
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/control/test_api_surface.py::test_the_retired_surfaces_are_gone -q`
Expected: FAIL。

- [ ] **Step 3: 删除与改写**

删三个路由文件与 `reconcile.py`；`app.py` 取消对应 `include_router`；`runtime.startup()` 去掉 `reconcile.reconcile()` 与 `recover_stale_conversions()`（转换已搬走）；`chat.py` 的 native 分支改为 `ingest_client().request("POST", "/v1/query", json=...)`；`system.py` 的 `/api/config` 去掉 `engines` 字段与 `mineru_*`（改由切分服务提供），保留 `models`、`chat_model`、`embedding_model`、`version`；`/api/health` 保留三进程探测。

- [ ] **Step 4: `/api/jobs` 与 `/api/usage` 改为跨服务合并**

`proxy/jobs.py` 已按前缀合并，保留；`usage.py` 的 `usage_summary()` 改为 `rag_core.usage_store.usage_summary()` 与两个服务 `/v1/usage/summary` 相加，某服务不答时把名字放进 `X-Unavailable-Services`。

- [ ] **Step 5: 验证**

Run: `.venv/bin/python -m pytest tests/control -q`
Expected: PASS。

- [ ] **Step 6: Commit**

```bash
git add -A rag_workbench tests
git commit -m "refactor: drop the retired control-plane surfaces and merge cross-service usage"
```

---

### Task 9: 静态边界与三套接口表面

**Files:**
- Modify: `tests/control/test_layout.py`
- Create: `tests/split/test_split_surface.py`、`tests/ingest/test_ingest_surface.py`
- Modify: `tests/fake_services.py`

**Interfaces:**
- Produces: 依赖方向与 `/v1` 表面的可执行断言。

- [ ] **Step 1: 写失败测试**

`tests/control/test_layout.py` 追加（`_ROOT` 改为仓库根，扫描五个包）：

```python
def test_the_control_plane_never_imports_a_plane() -> None:
    hits = [f"{p}: {m}" for p, m in _imports("rag_workbench")
            if m.startswith("rag_split") or m.startswith("rag_ingest")]
    assert hits == []


def test_split_does_not_import_ingest_or_the_control_plane() -> None:
    for package in ("rag_split", "rag_ingest"):
        assert [m for p, m in _imports(package)
                if m.startswith("rag_workbench")] == []
    assert [m for p, m in _imports("rag_split") if m.startswith("rag_ingest")] == []


def test_split_storage_access_is_confined_to_artifacts() -> None:
    hits = [f"{p}: {m}" for p, m in _imports("rag_split")
            if m.startswith("rag_storage") and p.name != "artifacts.py"]
    assert hits == []
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/control/test_layout.py -q`
Expected: FAIL（存在残留 import）。

- [ ] **Step 3: 修到通过**

逐个清掉残留 import（多半在 `rag_workbench/api/routes/system.py` 与 `rag_split/artifacts.py` 之外）。

- [ ] **Step 4: 写三套表面测试**

`tests/split/test_split_surface.py`：

```python
def test_split_surface() -> None:
    from fastapi.testclient import TestClient
    from rag_split.app import app
    paths = set(TestClient(app).get("/openapi.json").json()["paths"])
    assert {"/v1/jobs", "/v1/documents/{doc_id}/chunks", "/v1/settings/groups",
            "/v1/conversions", "/v1/estimate", "/v1/staging"} <= paths
    assert not {p for p in paths if p.startswith("/api/")}
```

`tests/ingest/test_ingest_surface.py` 同法断言 `/v1/documents`、`/v1/settings/ingest-model`、`/v1/targets`、`/v1/query`、`/v1/graph/status`。

- [ ] **Step 5: 更新 `tests/fake_services.py`**

模块列表里删掉已不存在的 `rag_workbench.api.routes.{split,ingest}`、`core.reconcile`、`services.documents`、`services.conversions`，加 `rag_workbench.api.routes.{chat,usage}`。

- [ ] **Step 6: 验证并提交**

```bash
.venv/bin/python -m pytest tests -q
git add -A tests
git commit -m "test: pin the package boundaries and the three service surfaces"
```

---

### Task 10: 前端验证 spike（先于搬迁）

**Files:**
- Create: `webui/spike/`（临时，验证后删除）

**Interfaces:**
- Produces: 一个结论——Vite 控件的 `/assets/*` 在 micro-app iframe 沙箱里是否从控件自己的源加载；不通过时记录退路（相对 `base: './'` 或服务端重写）。

- [ ] **Step 1: 起两个最小应用**

`webui/spike/base`（Vite + react，`<micro-app name="child" url="http://127.0.0.1:5181/" iframe router-mode="pure">`）与 `webui/spike/child`（Vite + react，`base: '/'`，页面显示 `document.scripts[0].src`）。

- [ ] **Step 2: 验证**

```bash
cd webui/spike/child && npm i && npx vite --port 5181 --host 0.0.0.0
cd webui/spike/base && npm i && npx vite --port 5180
```

浏览器打开 `:5180`，在 iframe 内执行 `document.scripts[0].src`。
Expected: 字符串以 `:5181` 开头。若以 `:5180` 开头，采用退路：child 改 `base: './'`，或服务端把 `index.html` 里的 `/assets/` 重写为绝对地址，并重跑本步确认。

- [ ] **Step 3: 记录结论**

把实测结果（哪条路、依据）写进 `docs/superpowers/specs/2026-12-23-micro-frontend-and-package-split-design.md` §7 的风险段。

- [ ] **Step 4: 删除 spike 并提交**

```bash
rm -rf webui/spike
git add -A docs/superpowers/specs
git commit -m "docs: record the micro-app + vite iframe verification result"
```

---

### Task 11: 前端 workspace 骨架

**Files:**
- Modify: `webui/package.json`、`webui/vite.config.ts`（保留作 base 的临时配置）
- Create: `webui/shared/{package.json,src/{tokens.css,app.css,ui.tsx,client.ts,types.ts}}`、`webui/{base,split,ingest}/{package.json,index.html,vite.config.ts,src/main.tsx,src/App.tsx}`
- Test: `webui/shared/src/client.test.ts`

**Interfaces:**
- Produces: `@rag-workbench/ui` 包，导出 `get/post/put/del/postForm/download`、`ApiError`、`Card/Badge/Empty/formatTime`、`window.__API_BASE__` 前缀逻辑。

- [ ] **Step 1: 写失败测试**

`webui/shared/src/client.test.ts`：

```ts
it('prefixes every request with the injected API base', async () => {
  const calls: string[] = []
  vi.stubGlobal('fetch', (url: string) => { calls.push(url); return Promise.resolve(new Response('{}')) })
  ;(window as any).__API_BASE__ = 'http://127.0.0.1:8101'
  await get('/v1/jobs')
  expect(calls[0]).toBe('http://127.0.0.1:8101/v1/jobs')
})
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd webui && npm i && npx vitest run shared/src/client.test.ts`
Expected: FAIL（`shared/` 不存在）。

- [ ] **Step 3: 建 workspace 与 shared**

`webui/package.json` 加 `"workspaces": ["shared", "base", "split", "ingest"]` 与脚本 `"build": "npm run build -w base && npm run build -w split && npm run build -w ingest"`、`"test": "vitest run"`。把现有 `src/api/client.ts`、`src/styles/*`、`src/components/ui.tsx`、`src/api/types.ts` 搬进 `shared/src`，`client.ts` 的 `BASE` 改为 `(window as any).__API_BASE__ ?? ''`。

- [ ] **Step 4: 三个应用各自最小可构建**

每个 `package.json` 依赖 `@rag-workbench/ui: "*"`、react、react-dom、`@tanstack/react-query`；`vite.config.ts` 端口分别为 5173/5181/5182。

- [ ] **Step 5: 验证**

```bash
cd webui && npm i && npm run build -w split -w ingest && npx vitest run shared/src/client.test.ts
```

Expected: 构建成功；测试 PASS。

- [ ] **Step 6: Commit**

```bash
git add webui
git commit -m "build: split the web UI into a workspace with a shared package"
```

---

### Task 12: 迁移基座页面

**Files:**
- Move: `webui/src/pages/{OverviewPage,ChatPage,GraphPage,UsagePage,SettingsPage,StoragePage}.tsx`、`webui/src/components/{Shell,ServiceControls,ServiceNotice,DomainUsageCard,PageBoundary}.tsx`、`webui/src/App.tsx`、`webui/src/store.ts` → `webui/base/src/`
- Modify: `webui/base/src/api/endpoints.ts`（删掉 split/ingest/conversions/settings 端点）
- Test: `tests/control/test_web_ui.py`

**Interfaces:**
- Produces: 基座路由 `/`、`/chat`、`/graph`、`/usage`、`/settings`、`/storage`，以及 `/split`、`/ingest`、`/conversions` 三个占位（Task 15 接控件）。

- [ ] **Step 1: 搬并修剪**

把上列文件搬进 `base/src`；`endpoints.ts` 只留 `/api/{config,chat,graph,usage,jobs,health,storage,services,logs}`；`Shell.tsx` 的 NAV 去掉已搬走的入口，保留「文档切分」「文档入库」「文档转换」三项（指向基座路由）。

- [ ] **Step 2: 验证构建与对账**

```bash
cd webui && npm run build -w base
.venv/bin/python -m pytest tests/control/test_web_ui.py -q
```

Expected: 构建成功；对账测试 PASS（Task 15 里再改为按应用扫描）。

- [ ] **Step 3: Commit**

```bash
git add webui tests
git commit -m "refactor: move the control-plane pages into the base app"
```

---

### Task 13: 迁移切分与入库控件（含转换页签）

**Files:**
- Move: `webui/src/pages/SplitPage.tsx`、`webui/src/components/split/*`、`webui/src/pages/ConversionsPage.tsx` → `webui/split/src/`
- Move: `webui/src/pages/IngestPage.tsx`、`webui/src/components/ingest/*` → `webui/ingest/src/`
- Create: `webui/split/src/{api/endpoints.ts,App.tsx}`、`webui/ingest/src/{api/endpoints.ts,App.tsx}`
- Test: `webui/split/src/pages.test.tsx`、`webui/ingest/src/pages.test.tsx`

**Interfaces:**
- Consumes: `@rag-workbench/ui`。
- Produces: 切分控件两个页签（`tab: 'split' | 'conversions'`，读 `window.microApp?.getData()?.tab`）；入库控件单页。

- [ ] **Step 1: 写失败测试**

`webui/split/src/pages.test.tsx`：

```tsx
it('renders the conversions tab when the base app asks for it', () => {
  ;(window as any).microApp = { getData: () => ({ tab: 'conversions' }) }
  render(<App />)
  expect(screen.getByText('文档转换')).toBeInTheDocument()
})
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd webui && npx vitest run split/src/pages.test.tsx`
Expected: FAIL。

- [ ] **Step 3: 搬页面并改端点前缀**

`split/src/api/endpoints.ts` 把所有 `/api/split/...` 改为 `/v1/...`，`/api/settings/{group}` 改为 `/v1/settings/{group}`，`/api/usage?domain=split` 改为 `/v1/usage/summary`，`/api/conversions*` 改为 `/v1/conversions*`。`SettingsPage` 的四个切分组搬成 `split/src/SettingsPanel.tsx`（页内抽屉，替代跳转）。

`ingest/src/api/endpoints.ts` 改为 `/v1/{documents,targets,jobs}`、`/v1/settings/ingest-model`、`/v1/usage/summary`；设置入口改为页内抽屉。

- [ ] **Step 4: 验证**

```bash
cd webui && npx vitest run split ingest
```

Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add webui
git commit -m "refactor: move the split and ingest pages into their own apps"
```

---

### Task 14: 三个服务托管 SPA 并注入 API 基址

**Files:**
- Create: `rag_core/webui.py`（`spa_index(dist, api_base) -> HTMLResponse`、`mount_assets(app, dist)`）
- Modify: `rag_core/paths.py`（`WEBUI_BASE_DIST`、`WEBUI_SPLIT_DIST`、`WEBUI_INGEST_DIST`、`WEBUI_DIST = WEBUI_BASE_DIST` 兼容）
- Modify: `rag_split/web.py`、`rag_ingest/web.py`、`rag_workbench/api/app.py`
- Modify: `rag_core/config.py`（`split_public_url`、`ingest_public_url`、`webui_base_origin`、`split_minio_enabled`）
- Test: `tests/split/test_split_web.py`、`tests/ingest/test_ingest_web.py`、`tests/control/test_web_ui.py`

**Interfaces:**
- Produces: 三个服务各自 `GET /` 返回注入 `window.__API_BASE__` 的 `index.html`；未构建时 503；`/api/*` 与 `/v1/*` 未知路径仍 404。

- [ ] **Step 1: 写失败测试**

`tests/split/test_split_web.py`：

```python
def test_the_split_service_injects_its_own_api_base(client, monkeypatch) -> None:
    monkeypatch.setattr(split_web, "api_base", lambda: "http://127.0.0.1:8101")
    html = client.get("/").text
    assert 'window.__API_BASE__' in html
    assert "http://127.0.0.1:8101" in html


def test_an_unknown_api_path_is_404_not_html(client) -> None:
    response = client.get("/v1/definitely-not-a-route")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
```

- [ ] **Step 2: 跑测试看失败**

Run: `.venv/bin/python -m pytest tests/split/test_split_web.py -q`
Expected: FAIL 404（`/` 未挂载）。

- [ ] **Step 3: 实现 `rag_core/webui.py` 与三个服务的挂载**

`spa_index` 读 `dist/index.html`，用一次字符串替换在 `<head>` 后插入
`<script>window.__API_BASE__ = "<base>";</script>`；构建缺失时返回 503 与 `npm run build` 提示。
`mount_assets(app, dist)` 挂 `/assets`（`check_dir=False`）。每个服务的兜底路由只服务非 `/api/`、非 `/v1/` 的路径。

- [ ] **Step 4: 加 CORS**

三个服务都加 `CORSMiddleware(allow_origins=settings.webui_base_origin_list, allow_methods=["*"], allow_headers=["*"])`；空列表时不加。

- [ ] **Step 5: 验证**

Run: `.venv/bin/python -m pytest tests/split tests/ingest tests/control -q`
Expected: PASS。

- [ ] **Step 6: Commit**

```bash
git add -A rag_core rag_split rag_ingest rag_workbench tests
git commit -m "feat: serve each app from its own service with the API base injected"
```

---

### Task 15: 微前端接入

**Files:**
- Create: `webui/base/src/microapps.tsx`（`<MicroAppHost name url />`）、`webui/shared/src/microapp.ts`
- Modify: `webui/base/src/App.tsx`、`webui/base/src/api/endpoints.ts`（`fetchConfig` 增加 `microapps`）
- Modify: `rag_workbench/api/routes/system.py`（`/api/config` 返回 `microapps: {split, ingest}`）
- Test: `webui/base/src/microapps.test.tsx`、`tests/control/test_web_ui.py`

**Interfaces:**
- Consumes: `config.microapps.{split,ingest}`（服务对外基址）。
- Produces: `/split`、`/conversions` 渲染 `<micro-app name="split" iframe router-mode="pure">`，`/ingest` 渲染 `ingest`；切控件时 `microApp.setData('split', {theme, tab})`。

- [ ] **Step 1: 写失败测试**

```tsx
it('mounts the split micro app on both split routes', () => {
  render(<MicroAppHost name="split" url="http://127.0.0.1:8101" tab="conversions" />)
  const el = document.querySelector('micro-app')!
  expect(el.getAttribute('name')).toBe('split')
  expect(el.getAttribute('iframe')).not.toBeNull()
})
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd webui && npx vitest run base/src/microapps.test.tsx`
Expected: FAIL。

- [ ] **Step 3: 实现 Host 与桥**

`microapps.tsx`：`microApp.start()` 在基座入口执行一次；Host 组件在挂载后 `microApp.setData(name, { theme, tab })`，主题变化时再发一次。`shared/microapp.ts` 提供 `useHostData<T>()`、`useTheme()`（控件侧），控件在收到 `theme` 时设置 `document.documentElement.dataset.theme`。

- [ ] **Step 4: 基座路由与侧栏**

`App.tsx` 加 `/split`、`/conversions`、`/ingest`；两个切分路由共用同一个挂载点（布局层渲染，路由切换只改 `tab`）。控件不可用时（`/api/services` 说没起）渲染提示与「直接打开」链接。

- [ ] **Step 5: `/api/config` 返回基址**

`microapps: {"split": settings.split_public_url, "ingest": settings.ingest_public_url}`。

- [ ] **Step 6: 前端对账改按应用**

`tests/control/test_web_ui.py` 改为分别扫描 `webui/base/src/api/endpoints.ts`（对中台 OpenAPI）、`webui/split/src/api/endpoints.ts`（对 `rag_split.app` 的 OpenAPI）、`webui/ingest/src/api/endpoints.ts`（对 `rag_ingest.app` 的 OpenAPI）。

- [ ] **Step 7: 验证**

```bash
cd webui && npm run build && npx vitest run
.venv/bin/python -m pytest tests -q
```

Expected: 全绿。

- [ ] **Step 8: Commit**

```bash
git add webui tests rag_workbench
git commit -m "feat: load the split and ingest apps as micro apps from the base shell"
```

---

### Task 16: 手工联调清单

**Files:** 无（记录到 `docs/superpowers/specs` 的设计文档 §12）

**Interfaces:** 无。

- [ ] **Step 1: 三进程起** `AUTO_START_SERVICES=true .venv/bin/python -m rag_workbench.api.app`，确认 `:1579`、`:8101`、`:8102` 都在。
- [ ] **Step 2: 基座内走一遍** `/split` 上传一份 PDF、下载 chunks、切到 `/conversions` 上传、预览；`/ingest` 选一份入库；`/usage` 三个域都有数。
- [ ] **Step 3: 关掉中台**，直接打开 `:8101`：上传、切分、下载、改设置全部可用，Network 里没有任何发往 `:1579` 的请求。再打开 `:8102` 入库。
- [ ] **Step 4: 关掉 rag-split**，打开基座 `/split`：页面显示"切分服务未连接"，不白屏。
- [ ] **Step 5: `SPLIT_MINIO_ENABLED=false`** 下转换，`data/conversions/<id>/` 有文件，下载成功；`=true` 时 MinIO 里也有同名 key。
- [ ] **Step 6: 同一文档连点两次入库**：第二次 409，列表刷新后在途文档消失。

---

### Task 17: 文档收尾

**Files:**
- Rewrite: `docs/SPLIT-INGEST-SERVICES.md`
- Modify: `AGENTS.md`（Layout / Commands / Architecture notes / Configuration / Testing 五节）、`README.md`、`README.en.md`、`.env.example`

**Interfaces:** 无。

- [ ] **Step 1: `.env.example` 加新键**

```dotenv
SPLIT_MINIO_ENABLED=false
SPLIT_PUBLIC_URL=          # 空 = http://{HOST}:8101，HOST 通配时回落 127.0.0.1
INGEST_PUBLIC_URL=
WEBUI_BASE_ORIGIN=         # 空 = 由 HOST/PORT 推出
```

- [ ] **Step 2: 重写 `docs/SPLIT-INGEST-SERVICES.md`**

按设计文档 §6–§9 写：五个包与依赖方向、三个进程与端口、三个前端与加载方式、`/v1` 接口清单、数据与设置归属、已下线清单（旧上传链路、中台 `documents`、`/internal` 回调、转换入库）。

- [ ] **Step 3: 改 `AGENTS.md`**

Layout 树换成五包；Commands 换三条启动命令（`python -m rag_split` / `python -m rag_ingest`）；Architecture notes 中"三个进程"与"共用层"段落按新包名改写；Configuration 加三个新键；Testing 保持分组但把 `rag_split`/`rag_ingest` 写进对应行。

- [ ] **Step 4: 两个 README 同步**

- [ ] **Step 5: 验证并提交**

```bash
git add -A docs AGENTS.md README.md README.en.md .env.example
git commit -m "docs: describe the five-package layout and the micro-frontend split"
```

---

### Task 18: 清理 `data/`（需人工确认）

**Files:** `data/` 下运行时产物，不提交。

**Interfaces:** 无。

- [ ] **Step 1: 逐项确认后删除**

```
data/uploads/*                                 167 个 4 字节临时残留文件（都是 4 字节，无原件）
data/lightrag.cleared-1797818377/              旧 LightRAG 工作目录备份
data/lightrag.drift-backup-1797779735/         同上，5.8MB
data/mcp_audit.sqlite3                         旧 MCP 审计库（网关已独立，本仓库不写它）
```

保留：`usage.sqlite3`、`split.sqlite3`、`ingest.sqlite3`、`staging/`、`lightrag/`（当前引擎工作目录）、`services.json`、`services.lock`、`store-tokens.json*`。

- [ ] **Step 2: 执行**

```bash
rm -f data/uploads/* data/mcp_audit.sqlite3
rm -rf data/lightrag.cleared-1797818377 data/lightrag.drift-backup-1797779735
du -sh data/*
```

Expected: `data/` 只剩上面保留项。

---

## 自检

- 设计 §6.1 五个包 → Task 2–7；§6.2 前端 workspace → Task 11–13；§6.3 端口与托管 → Task 14；§7 运行时 → Task 10、15；§8.1/8.2 接口 → Task 5–7；§8.3/8.4 删除与代理 → Task 8；§9 数据归属 → Task 7、14、17；§10 删除清单 → Task 1、6、8；§11 测试 → Task 3、9、15；§13 阶段 → 与任务一一对应；补充要求"切分写 MinIO 可选" → Task 6；"删两份文档目录" → 已 `git rm`，Task 1 只修引用；"清理 data" → Task 18。
- Review Focus 五条各自的测试：① Task 16 Step 3 + Task 15 Step 4；② Task 5 Step 1（`staging_root` 绑定已有测试）与 `tests/split/test_split_app.py`；③ Task 7 Step 1；④ Task 11 Step 1 + Task 14 Step 1；⑤ Task 6 Step 1。
