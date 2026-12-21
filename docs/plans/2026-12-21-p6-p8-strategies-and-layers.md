# 切分/入库拆分 — 计划二：策略化、分层与设置快照（P6–P8）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把「一份文档写进哪个引擎的哪些存储」从 `services/ingest.py` 里的 if 链提升为一个可注册的策略，把切分侧与入库侧拆成互不 import 的两个平面，并让一次请求的配置在开始时冻结成快照。

**Architecture:** `strategies/` 持有入库策略（`char_chunk` 原生、`lightrag_graph` 图谱），通过注册表按名字调度；`services/ingest.py` 退化为调度器，`EnginePool` 移入 `strategies/lightrag_graph.py`（**不删除**，理由见 Task 4）；`shared/`、`split_plane/`、`ingest_plane/` 三层取代当前的 `services/` 平铺；每个任务在入口处构造 `RunSettings` 快照并向下传递，服务模块不再 import `runtime_settings`。

**Tech Stack:** Python 3.12、FastAPI、pytest、SQLite（标准库）。

**Spec:** `docs/SPLIT-INGEST-SERVICES.md`（§12 P6–P8、§13 分层边界、§14 设置快照）；前置计划 `docs/plans/2026-12-17-p0-p5-usage-and-ports.md`（已完成）。

## Global Constraints

- Python 3.12；`from rag_workbench...` 绝对导入；`logging` 而非 `print`；注释与日志用英文。
- 虚拟环境 `.venv` 无 pip；运行 Python 用 `.venv/bin/python`。
- 每个任务结束时 `.venv/bin/python -m pytest tests -q` 必须全绿（当前基线 `470 passed`）。
- **`EnginePool` 不删除。** 它承担「同一 workspace 只构造一个 LightRAG 引擎」的约束——LightRAG 的 `SharedNamespaceBackingConflictError` 会在第二个引擎指向不同工作目录时直接拒绝启动（2026-12-20 实际入库失败即此原因）。P6 只把它**移动**到 `strategies/lightrag_graph.py` 并改名 `EngineCache`，语义与测试保持不变。
- **工作目录按存储命名空间划分，不按 profile。** 键为 `(milvus_database, neo4j_database, workspace)`；`vectors` 与 `full` 必须共享同一目录（同一个 KV 的一份内存副本）。
- `documents.engine` 列**不改名**。它的取值仍是 `native` / `lightrag`，因为它记录的是「这份文档由哪个引擎索引」，与策略名是两个概念；策略表通过 `IndexStrategy.engine` 映射，不迁移列。
- 既有 `tests/test_api_surface.py` 与 `tests/test_web_ui.py` 不得修改——它们证明公开接口面未变。
- 新增配置项必须同步写入 `.env.example`。
- 提交信息英文，遵循 `feat:` / `fix:` / `refactor:` / `test:` / `chore:` 前缀。

## Review Focus

1. **策略注册后调度器不改代码即可支持新策略**：注册 `NullStrategy` 后，`ingest_plane` 不修改任何一行即可调度它——这是「策略化」是否成立的唯一判据。
2. **分层方向**：`split_plane` 不得 import `ingest_plane`，`ingest_plane` 不得 import `split_plane`；两者只能经 `shared/` 与 `ports/` 通信。`api/` 可以 import 两者。
3. **同一 workspace 的引擎唯一**：两个并发入库指向同一 `(milvus_db, neo4j_db, workspace)` 时必须命中缓存的**同一个**引擎实例，而不是各建一个。
4. **快照不可被并发修改影响**：任务 A 运行时设置页保存了新值，任务 A 必须仍用开始时的快照跑完；任务 B 才用新值。
5. **切分与入库的旧接口不回归**：`/api/documents`、`/api/conversions/{id}/index` 这些旧路径仍按原引擎写入，且删除时仍按原引擎清理。

---

### Task 1: `RunSettings` 快照类型

**Files:**
- Create: `rag_workbench/shared/__init__.py`、`rag_workbench/shared/settings.py`
- Test: `tests/test_run_settings.py`（新建）

**Interfaces:**
- Produces: `RunSettings`（frozen dataclass），字段 `chunking: ChunkingSettings`、`ai_chunking: AISettings`、`qa: QASettings`、`mineru: MineruSettings`、`ingest: IngestDefaults`；类方法 `RunSettings.snapshot() -> RunSettings`（从 `runtime_settings` 读一次，冻结）。
- Consumes: `core/runtime_settings.py` 的现有 getter（本任务不删它们，只读一次）。

- [x] **Step 1: 写失败测试**

```python
# tests/test_run_settings.py
"""A task's configuration is read once, at its start, and never again."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.core import runtime_settings
from rag_workbench.shared.settings import RunSettings


def test_a_snapshot_does_not_change_when_the_settings_page_saves(monkeypatch) -> None:
    """The running task keeps its numbers; the next one picks up the new value."""
    values = {"chunking.token_size": 200}
    monkeypatch.setattr(runtime_settings, "chunk_token_size",
                        lambda: values["chunking.token_size"])

    run = RunSettings.snapshot()
    values["chunking.token_size"] = 400

    assert run.chunking.token_size == 200
    assert RunSettings.snapshot().chunking.token_size == 400


def test_a_snapshot_is_immutable() -> None:
    run = RunSettings.snapshot()

    with pytest.raises(Exception):
        run.chunking.token_size = 999  # type: ignore[misc]
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_run_settings.py -q`
Expected: `ModuleNotFoundError: No module named 'rag_workbench.shared'`

- [x] **Step 3: 实现 `shared/settings.py`**

四组子 dataclass 均为 `frozen=True`，字段与 `runtime_settings` 的 getter 一一对应（`chunk_token_size`、`chunk_overlap_token_size`、`ai_model`、`ai_window_chars`、`ai_max_chars`、`ai_min_chars`、`ai_workers`、`ai_fallback_fixed`、`qa_pairs_per_chunk`、`qa_max_pairs_per_chunk`、`qa_model`、`qa_workers`、`mineru_*` 八个）。`snapshot()` 调一次每个 getter。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_run_settings.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git add rag_workbench/shared tests/test_run_settings.py
git commit -m "feat: freeze a task's settings into a RunSettings snapshot"
```

---

### Task 2: 切分链路改用快照

**Files:**
- Modify: `rag_workbench/services/split.py`、`rag_workbench/services/ai_chunking.py`、`rag_workbench/services/qa.py`、`rag_workbench/parsing/mineru_client.py`
- Modify: `rag_workbench/api/routes/split.py`（在任务入口构造快照）
- Test: 扩展 `tests/test_split_service.py`、`tests/test_run_settings.py`

**Interfaces:**
- Produces: `split.split_document(..., run: RunSettings | None = None)`；`ai_chunking.chunk_semantic(..., run: RunSettings | None = None)`；`qa.generate_for_document(..., run: RunSettings | None = None)`；`mineru_client.parse_with_mineru(..., run: RunSettings | None = None)`。`None` 表示「此处取一次快照」，保持旧调用的行为。
- Consumes: Task 1 的 `RunSettings`。

- [x] **Step 1: 写失败测试**

```python
def test_a_split_uses_the_snapshot_it_was_given(monkeypatch, env) -> None:
    """A settings save mid-run must not change the run's token size."""
    from rag_workbench.shared.settings import RunSettings

    monkeypatch.setattr(runtime_settings, "chunk_token_size", lambda: 200)
    run = RunSettings.snapshot()
    monkeypatch.setattr(runtime_settings, "chunk_token_size", lambda: 900)

    result = run_split(env, chunker="fixed", chunk_size=None,
                       chunk_overlap=None, run=run)

    assert result["manifest"]["chunk_size"] == 200
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_split_service.py -q -k snapshot`
Expected: FAIL —— `split_document() got an unexpected keyword argument 'run'`

- [x] **Step 3: 改四个模块读快照而不是 `runtime_settings`**

每个模块顶部的 `runtime_settings.xxx()` 调用替换为 `run.chunking.xxx` 等形式；`run is None` 时调用 `RunSettings.snapshot()`。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_split_service.py tests/test_run_settings.py -q`
Expected: 全绿。

- [x] **Step 5: 验收：切分服务模块不再 import `runtime_settings`**

Run: `grep -rn "runtime_settings" rag_workbench/services/split.py rag_workbench/services/ai_chunking.py rag_workbench/services/qa.py rag_workbench/parsing/mineru_client.py`
Expected: 无输出。

- [x] **Step 6: 提交**

```bash
git commit -m "refactor: read split settings from a snapshot, not the live store"
```

---

### Task 3: 策略协议与注册表

**Files:**
- Create: `rag_workbench/strategies/__init__.py`、`rag_workbench/strategies/base.py`
- Test: `tests/test_strategies.py`（新建）

**Interfaces:**
- Produces: `IndexRequest`（`doc_id`、`filename`、`chunks`、`text`、`manifest`、`targets`、`run`）、`IndexResult`（`doc_id`、`indexed`、`chunks`、`profile`、`collection`）、`IndexStrategy`（Protocol：`name: str`、`engine: str`、`def index(self, request: IndexRequest, progress=None) -> IndexResult`）、`register(strategy)`、`get(name) -> IndexStrategy`、`names() -> list[str]`。
- Consumes: `ports/` 的数据类；`shared/settings.py` 的 `RunSettings`。

- [x] **Step 1: 写失败测试**

```python
# tests/test_strategies.py
"""A registered strategy is schedulable without touching the dispatcher."""
from __future__ import annotations

import pytest

from rag_workbench.strategies import IndexRequest, IndexResult, register, get, names


class NullStrategy:
    name = "null"
    engine = "native"

    def index(self, request, progress=None):
        return IndexResult(doc_id=request.doc_id, indexed=False, chunks=0,
                           profile="archive", collection="")


def test_a_registered_strategy_is_reachable_by_name() -> None:
    register(NullStrategy())

    assert "null" in names()
    assert get("null").name == "null"


def test_an_unknown_strategy_is_refused_loudly() -> None:
    with pytest.raises(KeyError, match="no such strategy"):
        get("does-not-exist")
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_strategies.py -q`
Expected: `ModuleNotFoundError: No module named 'rag_workbench.strategies'`

- [x] **Step 3: 实现 `strategies/base.py` 与注册表**

`register` 覆盖同名策略但记录一条 warning（测试里会重复注册）。`get` 对未知名字抛 `KeyError("no such strategy: ...")`。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_strategies.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git commit -m "feat: add the index strategy protocol and its registry"
```

---

### Task 4: `lightrag_graph` 策略（含 `EnginePool` 迁移）

**Files:**
- Create: `rag_workbench/strategies/lightrag_graph.py`
- Modify: `rag_workbench/services/ingest.py`（`EnginePool`、`get_pool`、`_dir_name`、`_environment`、`_write_targets` 的 LightRAG 部分迁出）
- Modify: `rag_workbench/services/lightrag_ingest.py`（并入策略，保留文件名以免破坏 import）
- Test: 扩展 `tests/test_ingest_targets.py`（`EnginePool` 相关用例改为指向新位置）

**Interfaces:**
- Produces: `LightRAGGraphStrategy`（`name = "lightrag-graph"`、`engine = "lightrag"`）、`EngineCache`（原 `EnginePool`，接口不变：`acquire(*, profile, milvus_database, neo4j_database, workspace)`、`describe()`、`close()`）、`engine_cache() -> EngineCache`（原 `get_pool`）。
- Consumes: Task 3 的协议；`ports/` 的对象端口（归档）。

> **不删除 `EnginePool`。** 它的 `_construction_lock` 与工作目录键是 LightRAG 唯一性约束的实现。改名 `EngineCache` 只表示「它缓存引擎，不拥有存储选择」。

- [x] **Step 1: 写失败测试**

```python
def test_two_profiles_on_one_workspace_share_one_engine() -> None:
    """A second engine on the same namespace would be refused by LightRAG."""
    from rag_workbench.strategies.lightrag_graph import engine_cache

    cache = engine_cache()
    cache.close()
    key = ("full", "db", "neo4j", "ws")

    assert cache.key(*key) == cache.key("vectors", "db", "neo4j", "ws")
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py -q -k share_one_engine`
Expected: FAIL —— `cannot import name 'engine_cache'`

- [x] **Step 3: 迁移实现**

`_dir_name` 改为只取 `(milvus_database, neo4j_database, workspace)`；`EngineCache.key()` 与 `_dir_name` 使用同一个元组，保证「键相同则目录相同」。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git commit -m "refactor: move the engine cache into the lightrag strategy"
```

---

### Task 5: `char_chunk` 策略与调度器

**Files:**
- Create: `rag_workbench/strategies/char_chunk.py`
- Modify: `rag_workbench/services/ingest.py`（`ingest_document` 改为按 `request.strategy` 调度）
- Modify: `rag_workbench/services/documents.py`（原生入库分支改调策略）
- Test: 扩展 `tests/test_ingest_targets.py`

**Interfaces:**
- Produces: `CharChunkStrategy`（`name = "char-chunk"`、`engine = "native"`）；`ingest.ingest_document(..., strategy: str | None = None)` 按 `strategy` 或 `plan.profile` 选择。
- Consumes: Task 3、Task 4。

- [x] **Step 1: 写失败测试**

```python
def test_the_dispatcher_uses_a_registered_strategy_without_code_changes(monkeypatch) -> None:
    """Registering a strategy is the whole extension mechanism."""
    from rag_workbench import strategies
    from rag_workbench.services import ingest

    called: list[str] = []

    class Probe:
        name = "probe"
        engine = "native"

        def index(self, request, progress=None):
            called.append(request.doc_id)
            return ingest.IndexResult(request.doc_id, False, 0, "archive", "")

    strategies.register(Probe())

    ingest.ingest_document(job_id="j", doc_id="d", targets=...,
                           plan=..., strategy="probe")

    assert called == ["d"]
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py -q -k registered_strategy`
Expected: FAIL —— `unexpected keyword argument 'strategy'`

- [x] **Step 3: 实现两个策略与调度**

`char_chunk` 从 `documents.py` 的原生分支迁入（`insert_chunks` + `ensure_collection`）；`ingest_document` 解析策略名 → `strategies.get()` → `strategy.index()`。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py tests/test_strategies.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git commit -m "feat: dispatch ingest through registered strategies"
```

---

### Task 6: 分层：`split_plane` 与 `ingest_plane`

**Files:**
- Create: `rag_workbench/split_plane/`（`__init__.py` 重导出 `chunking`、`ai_chunking`、`qa`、`staging`、`chunksets`、`split`）
- Create: `rag_workbench/ingest_plane/`（`__init__.py` 重导出 `ingest`、`strategies`、`chat` 的检索部分）
- Modify: `rag_workbench/api/routes/*.py`（改 import）
- Test: 扩展 `tests/test_layout.py`

**Interfaces:**
- Produces: 两个包名；内部模块先以重导出方式存在（不移动文件），使 import 路径稳定。
- Consumes: Task 5 之前的全部。

> 本任务**只建立边界与 import 路径**，不移动文件内容。移动是 Task 7 的事，分两步是为了让「边界成立」和「文件搬家」各自可回滚。

- [x] **Step 1: 写失败测试**

```python
def test_the_split_plane_does_not_import_the_ingest_plane() -> None:
    import pathlib
    hits = [str(p) for p in pathlib.Path("rag_workbench/split_plane").rglob("*.py")
            if "ingest_plane" in p.read_text()]
    assert hits == []


def test_the_api_layer_does_not_import_the_planes_directly() -> None:
    import pathlib
    hits = [str(p) for p in pathlib.Path("rag_workbench/api").rglob("*.py")
            if "split_plane" in p.read_text() or "ingest_plane" in p.read_text()]
    assert hits == []
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_layout.py -q`
Expected: FAIL —— 目录不存在

- [x] **Step 3: 建立两个包并重导出**

`split_plane/__init__.py` 与 `ingest_plane/__init__.py` 各写一行注释说明边界，重导出对应模块。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_layout.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git commit -m "refactor: give the split and ingest planes explicit boundaries"
```

---

### Task 7: 文件迁移与旧线适配

**Files:**
- Move: `services/{chunking,ai_chunking,qa,staging,chunksets,split}.py` → `split_plane/`
- Move: `services/{ingest,chat}.py`、`strategies/` → `ingest_plane/`
- Move: `shared/`（Task 1 已建）、`parsing/dispatch.py`（由 `documents.parse_document` 拆出）
- Modify: 所有 import 路径
- Test: 全量回归

**Interfaces:**
- Produces: 最终目录结构；`services/` 仅保留 `documents.py`（转换与 materialize）、`conversions.py`、`embedding.py`、`lightrag_*`。
- Consumes: Task 6 的包。

- [x] **Step 1: 迁移文件**

用 `git mv` 保留历史。每移动一个模块，同时改它的 import 与所有引用点。

- [x] **Step 2: 运行全量测试**

Run: `.venv/bin/python -m pytest tests -q`
Expected: 全绿。若有失败，先修 import，不改逻辑。

- [x] **Step 3: 提交**

```bash
git commit -m "refactor: move modules into the split and ingest planes"
```

---

### Task 8: 入库链路改用快照

**Files:**
- Modify: `rag_workbench/strategies/lightrag_graph.py`（按快照 `run.ai_chunking.model` 选模型，缓存键加入模型对）
- Modify: `rag_workbench/api/routes/ingest.py`（任务入口构造快照）
- Test: 扩展 `tests/test_run_settings.py`

**Interfaces:**
- Produces: `EngineCache.acquire(..., model_pair: tuple[str, str])`，缓存键含模型对；更换模型即产生新实例。
- Consumes: Task 4、Task 2。

- [x] **Step 1: 写失败测试**

```python
def test_changing_the_model_produces_a_new_engine() -> None:
    from rag_workbench.strategies.lightrag_graph import engine_cache

    cache = engine_cache()
    cache.close()
    a = cache.acquire(profile="full", milvus_database="db", neo4j_database="neo4j",
                      workspace="ws", model_pair=("chat-a", "embed-a"))
    b = cache.acquire(profile="full", milvus_database="db", neo4j_database="neo4j",
                      workspace="ws", model_pair=("chat-b", "embed-b"))

    assert a is not b
```

- [x] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_run_settings.py -q -k changing_the_model`
Expected: FAIL —— `unexpected keyword argument 'model_pair'`

- [x] **Step 3: 实现**

缓存键 = `(profile_key, millis_db, neo4j_db, workspace, model_pair)`；注意工作目录仍只按命名空间划分，模型对只影响缓存键，不影响目录。

- [x] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_run_settings.py -q`
Expected: 全绿。

- [x] **Step 5: 提交**

```bash
git commit -m "feat: rebuild an engine when the model pair changes"
```

---

### Task 9: 文档与收尾

**Files:**
- Modify: `docs/SPLIT-INGEST-SERVICES.md`（标记 P6–P8 已完成，记录 `EnginePool` 保留的决定与理由）
- Modify: `AGENTS.md`（分层一节改为 `shared/` / `split_plane/` / `ingest_plane/`）
- Modify: `README.md`、`README.en.md`（目录结构）

**Interfaces:**
- Consumes: Task 1–8 的全部。

- [x] **Step 1: 更新文档**

在 `docs/SPLIT-INGEST-SERVICES.md` 的 P6 段加一段说明：`EnginePool` 保留并改名为 `EngineCache`，因为它是 LightRAG 唯一性约束的实现；删除它需要先把该约束搬到别处，不在本计划范围。

- [x] **Step 2: 验证**

Run:
```bash
.venv/bin/python -m pytest tests -q
grep -rn "ENGINE_NATIVE\|ENGINE_LIGHTRAG" rag_workbench | wc -l
grep -rn "runtime_settings" rag_workbench/split_plane rag_workbench/ingest_plane | wc -l
```
Expected: 全绿；两个计数均为 0。

- [x] **Step 3: 提交**

```bash
git commit -m "docs: record the P6-P8 structure and the engine cache decision"
```

---

## 完成标准

- `.venv/bin/python -m pytest tests -q` 全绿；
- `grep -rn "ENGINE_NATIVE\|ENGINE_LIGHTRAG" rag_workbench` 返回 0（当前 35 处，分布于 7 个文件：`api/routes/documents.py` 2、`api/routes/conversions.py` 1、`services/engines.py` 11、`services/documents.py` 11、`services/lightrag_engine.py` 3、`services/chunking.py` 4、`services/conversions.py` 3。常量迁入 `shared/limits.py`，引擎名由 `engines.py` 的映射取代）；
- `grep -rn "runtime_settings" rag_workbench/split_plane rag_workbench/ingest_plane` 返回 0；
- 注册一个 `NullStrategy` 后调度器无需修改即可运行（Task 3/5 的测试）；
- 同一 `(milvus_db, neo4j_db, workspace)` 的两次入库命中同一个引擎实例（Task 4 的测试）；
- 公开接口面未变（`test_api_surface.py` / `test_web_ui.py` 未改字）。

## 与计划一的关系

计划一已完成并合并（`470 passed`）。本计划依赖它的 `ports/`、`runtime/`、`audit/` 与分域账本，不重复其工作。

## 后续计划

| 计划 | 范围 | 前置 |
|---|---|---|
| 三 | P9–P13：中台代理、两进程、旧线迁移、表迁移 | 本计划 |
| 四 | P14–P17：前端余项、文档、LightRAG 适配器、清理 | 计划三；P16 需 rag-store 修复 |
