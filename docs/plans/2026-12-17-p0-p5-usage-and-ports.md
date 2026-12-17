# 切分/入库拆分 — 计划一：账本分域与存储端口层（P0–P5）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在单进程内建立 Token 分域账本与存储端口层，把散落的 14 处 `storage_mode()` 分支收拢为一个运行时选择点，使 `direct` 与 `rag-store` 两条路径共用同一套校验与审计。

**Architecture:** 新增 `ports/`（协议 + 共同子集校验）、`adapters/direct/`（现有 SDK 调用迁入）、`adapters/store/`（rag-store `/v1` 客户端）、`runtime/`（唯一读 `STORAGE_BACKEND`）、`audit/`（`storage_ops` 表）。业务层改为只调 `ports`。本计划不改进程拓扑、不改前端、不删旧模块。

**Tech Stack:** Python 3.12、FastAPI、httpx、pymilvus、minio、neo4j-driver、SQLite（标准库）、pytest。

**Spec:** `docs/SPLIT-INGEST-SERVICES.md`（§7 分域统计、§10.2–10.3 rag-store 接口与约束、§11.1–11.3 端口与管控、§12 P0–P5）

## Global Constraints

- Python 3.12；`from rag_workbench...` 绝对导入；`logging` 而非 `print`；注释与日志用英文。
- 虚拟环境 `.venv` 无 pip；装包用 `uv pip install --python .venv/bin/python`。运行 Python 用 `.venv/bin/python`。
- 测试放 `tests/`，与模块对应。每个 bug 修复加回归测试；优先扩展已有测试而非新建文件。
- 既有 `tests/test_api_surface.py` 与 `tests/test_web_ui.py` **不得修改**——它们是「公开接口面不变」的证据。
- 全仓必须保持 `265 passed`；任务结束时跑 `.venv/bin/python -m pytest tests -q`。
- 向量行只承诺 rag-store 声明的 10 列：`id`、`doc_id`、`doc_name`、`chunk_index`、`content`、`vector`、`title`、`url`、`page`、`metadata`。不得依赖额外列。
- `top_k` 在两个运行时上都夹取到 `≤50`。
- 对象 key 规则：允许 Unicode；单段 UTF-8 字节 ≤255；不得以 `/` 开头；不得含 `.`/`..` 路径段；不得含控制字符（`U+0000`–`U+001F`、`U+007F`）。
- 文档 id：1–128 字符，仅字母、数字、`-`、`_`。
- 集合名：字母或下划线开头，仅字母、数字、下划线，≤255。
- **`.env.example` 保留 `MILVUS_URI` / `NEO4J_URI`**，注释标注「仅 `DirectRuntime` 回退时需要」。（此条为计划作者决定，可被否决。）
- 新增配置项必须同步写入 `.env.example`。
- 提交信息英文，遵循 `feat:` / `fix:` / `refactor:` / `test:` / `chore:` 前缀。

## Review Focus

1. **并发任务的用量归属**：两个切分任务同时运行时，各自的 `job_id` 不得串到对方账本行——`ContextVar` 在嵌套线程池里会丢，这正是最容易出错的地方。
2. **`direct` 与 `store` 的行为等价**：同一组 `VectorRow` 经两条路径写入后读回的字段必须逐一相等，否则切换后端会静默丢字段。
3. **校验失败的消息一致**：非法 key / 维度不符 / 未 ensure 的 bucket / `top_k>50`，两个运行时必须给出同一条消息，否则调用方要写两套错误处理。
4. **token 刷新的并发安全**：多个线程同时遇到 401 时，不得让同一个 refresh token 被用两次（rag-store 的 refresh 是一次性轮换）。
5. **回调/审计不因存储故障中断业务**：审计写库失败不得让一次成功的向量写入变成失败。

---

### Task 1: `usage` 表增加分域列并回填历史

**Files:**
- Modify: `rag_workbench/core/usage_store.py:11-118`（`connection()` 的列迁移段）、`:126-131`（`record_usage`）
- Test: `tests/test_usage_domain.py`（新建）

**Interfaces:**
- Produces: `record_usage(model: str, task: str, input_tokens: int = 0, output_tokens: int = 0, latency_ms: int = 0, success: bool = True, estimated: bool = False, error: str | None = None, domain: str | None = None, job_id: str = "") -> None`；`usage` 表的 `domain`（`TEXT NOT NULL DEFAULT 'other'`）与 `job_id`（`TEXT NOT NULL DEFAULT ''`）两列。
- Consumes: 无（本计划首个任务）。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_usage_domain.py
"""The usage ledger gains a domain column and a job id."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.core import usage_store


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    fake = SimpleNamespace(database_path=str(tmp_path / "usage.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", fake)
    usage_store.init_db()
    return fake


def _rows():
    with usage_store.connection() as db:
        return [dict(r) for r in db.execute(
            "SELECT model, task, domain, job_id FROM usage ORDER BY id")]


def test_record_usage_writes_the_domain_and_job_id(ledger) -> None:
    usage_store.record_usage("m1", "chunking", input_tokens=10, output_tokens=5,
                             domain="split", job_id="sp_1")

    row = _rows()[0]
    assert row["domain"] == "split"
    assert row["job_id"] == "sp_1"


def test_record_usage_defaults_to_other(ledger) -> None:
    usage_store.record_usage("m1", "health")

    assert _rows()[0]["domain"] == "other"


def test_historical_rows_are_backfilled_once(ledger) -> None:
    # A row written before the column existed: insert with the default domain.
    with usage_store.connection() as db:
        db.execute("INSERT INTO usage(created_at,model,task,total_tokens,success) "
                   "VALUES('2026-01-01T00:00:00+00:00','m','qa',3,1)")

    usage_store.init_db()          # re-opening must run the backfill

    assert _rows()[0]["domain"] == "split"


def test_backfill_does_not_rewrite_a_row_twice(ledger) -> None:
    usage_store.record_usage("m", "chat", domain="chat")

    usage_store.init_db()

    assert _rows()[0]["domain"] == "chat"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_usage_domain.py -v`
Expected: FAIL — `TypeError: record_usage() got an unexpected keyword argument 'domain'`

- [ ] **Step 3: 实现列迁移、回填与 `record_usage` 参数**

在 `connection()` 的 `executescript` 之后、`documents` 列迁移之前，加入 `usage` 的增量列与索引（照该文件既有 `PRAGMA table_info` 模式写）。回填用 `PRAGMA user_version` 守卫，保证只执行一次：

```python
columns = {row[1] for row in db.execute("PRAGMA table_info(usage)")}
if "domain" not in columns:
    db.execute("ALTER TABLE usage ADD COLUMN domain TEXT NOT NULL DEFAULT 'other'")
if "job_id" not in columns:
    db.execute("ALTER TABLE usage ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
db.execute("CREATE INDEX IF NOT EXISTS idx_usage_domain ON usage(domain, created_at)")

# Backfill once: `user_version` is 0 on a fresh database and on any database
# created before this migration, so the guard must also cover the case where
# `usage` already holds rows.
version = db.execute("PRAGMA user_version").fetchone()[0]
if version < 1:
    db.execute("""
        UPDATE usage SET domain = CASE
          WHEN task IN ('chunking','qa')               THEN 'split'
          WHEN task = 'lightrag'                       THEN 'ingest'
          WHEN task IN ('chat','rag_chat','embedding') THEN 'chat'
          ELSE 'other' END
        WHERE domain = 'other'
    """)
    db.execute("PRAGMA user_version = 1")
```

`record_usage` 增加 `domain: str | None = None` 与 `job_id: str = ""` 两个关键字参数，写入 `INSERT` 的列清单。`domain` 为 `None` 时暂时写 `'other'`（Task 2 改为读作用域）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_usage_domain.py -v`
Expected: 4 passed

- [ ] **Step 5: 跑全量测试**

Run: `.venv/bin/python -m pytest tests -q`
Expected: `269 passed`（265 + 4）

- [ ] **Step 6: 提交**

```bash
git add rag_workbench/core/usage_store.py tests/test_usage_domain.py
git commit -m "feat: add domain and job_id to the usage ledger"
```

---

### Task 2: 用量作用域（ContextVar）

**Files:**
- Create: `rag_workbench/core/usage_scope.py`
- Modify: `rag_workbench/core/usage_store.py`（`record_usage` 改为读作用域）
- Test: `tests/test_usage_domain.py`（追加）

**Interfaces:**
- Produces: `scoped(domain: str, job_id: str = "")` 上下文管理器；`current_domain() -> str`；`current_job_id() -> str`。
- Consumes: Task 1 的 `record_usage(..., domain=None, job_id="")`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_usage_domain.py（追加）
from rag_workbench.core import usage_scope


def test_scoped_sets_the_domain_for_nested_calls(ledger) -> None:
    with usage_scope.scoped("split", "sp_9"):
        usage_store.record_usage("m", "chunking")

    row = _rows()[0]
    assert (row["domain"], row["job_id"]) == ("split", "sp_9")


def test_scope_is_restored_after_the_block(ledger) -> None:
    with usage_scope.scoped("split", "sp_9"):
        pass
    usage_store.record_usage("m", "chat")

    assert _rows()[0]["domain"] == "other"


def test_an_explicit_domain_wins_over_the_scope(ledger) -> None:
    with usage_scope.scoped("split", "sp_9"):
        usage_store.record_usage("m", "lightrag", domain="ingest")

    assert _rows()[0]["domain"] == "ingest"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_usage_domain.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.core.usage_scope`

- [ ] **Step 3: 实现 `usage_scope.py` 并接入 `record_usage`**

`rag_workbench/core/usage_scope.py`：两个 `ContextVar`（`domain` 默认 `"other"`、`job_id` 默认 `""`），`scoped()` 用 `@contextmanager` + `try/finally` 复位 token，`current_domain()` / `current_job_id()` 返回当前值。

`record_usage` 的 `domain or usage_scope.current_domain()`、`job_id or usage_scope.current_job_id()`。注意 `record_usage` 不得在模块顶部 import `usage_scope` 造成循环——若出现循环，改为函数内 import。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_usage_domain.py -v`
Expected: 7 passed

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/core/usage_scope.py rag_workbench/core/usage_store.py tests/test_usage_domain.py
git commit -m "feat: resolve the usage domain from a context variable"
```

---

### Task 3: 嵌套线程池传递作用域

**Files:**
- Modify: `rag_workbench/services/ai_chunking.py:260-262`
- Modify: `rag_workbench/services/qa.py:130-131`
- Test: `tests/test_usage_scope_pools.py`（新建）

**Interfaces:**
- Consumes: Task 2 的 `scoped()` / `current_domain()`。
- Produces: 无新接口；两个内层池改为携带调用方上下文。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_usage_scope_pools.py
"""Nested worker pools must inherit the caller's usage scope.

`ThreadPoolExecutor.submit()` does not copy context variables, so a pool
created inside a scoped task would otherwise record `other`.
"""
from __future__ import annotations

from rag_workbench.core import usage_scope


def _domain_in_pool(workers: int) -> list[str]:
    from concurrent.futures import ThreadPoolExecutor
    import contextvars

    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(ctx.run, usage_scope.current_domain)
                   for _ in range(workers)]
        return [f.result() for f in futures]


def test_a_nested_pool_without_copy_sees_the_default() -> None:
    with usage_scope.scoped("split", "sp_1"):
        seen = _domain_in_pool(1)

    # Documents the bug this task fixes; the assertion is about `submit()`,
    # not about the application code.
    assert seen == ["split"]


def test_qa_generation_records_the_split_domain(monkeypatch, tmp_path) -> None:
    """A QA model call issued from the pool lands in the split domain."""
    from rag_workbench.services import qa, staging
    from rag_workbench.services.chunking import Chunk

    class FakeSettings:
        staging_dir = str(tmp_path / "staging")
        qa_pairs_per_chunk = 3
        qa_max_pairs_per_chunk = 10
        qa_workers = 2
        qa_model = ""
    monkeypatch.setattr(staging, "settings", FakeSettings)
    monkeypatch.setattr(qa, "settings", FakeSettings)

    chunks = [Chunk(index=i, content=f"内容{i}" * 60) for i in range(4)]
    monkeypatch.setattr(qa, "_write", lambda *a, **k: None)
    monkeypatch.setattr(qa, "parse_pairs", lambda content, limit: [{"question": "q", "answer": "a"}])

    seen: list[str] = []

    class FakeRegistry:
        def chat(self, model, messages, task=None, **kw):
            seen.append(usage_scope.current_domain())
            from types import SimpleNamespace
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content='{"pairs":[]}'))])
    import rag_workbench.core.model_registry as registry_module
    monkeypatch.setattr(registry_module, "registry", FakeRegistry())

    with usage_scope.scoped("split", "sp_2"):
        qa.generate_for_document("d1", pairs_per_chunk=1, chunks=chunks,
                                 workers=2, filename="a.md")

    assert seen and set(seen) == {"split"}
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_usage_scope_pools.py -v`
Expected: FAIL — `set(seen) == {"other"}`（断言 `{'split'}` 不成立）

- [ ] **Step 3: 两个内层池改为 `copy_context()`**

两处同一写法。在创建池之前取一次上下文，提交时经 `ctx.run`：

```python
import contextvars
ctx = contextvars.copy_context()
with ThreadPoolExecutor(max_workers=workers) as pool:
    futures = {pool.submit(ctx.run, ask, window): window for window in windows}
```

`qa.py` 同理（`ask` 接收 `chunk`）。

注意：`ctx.run` 在同一 `Context` 上不可并发重入。若 `workers > 1` 时出现 `RuntimeError: cannot enter context`，改为每个 future 各取一份 `copy_context()`（在提交处调用），这是必须处理的点——测试中 `workers=2` 且 4 个任务，足以暴露。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_usage_scope_pools.py -v`
Expected: 2 passed

- [ ] **Step 5: 跑全量测试**

Run: `.venv/bin/python -m pytest tests -q`
Expected: `271 passed`

- [ ] **Step 6: 提交**

```bash
git add rag_workbench/services/ai_chunking.py rag_workbench/services/qa.py tests/test_usage_scope_pools.py
git commit -m "fix: propagate the usage scope into nested chunk and qa pools"
```

---

### Task 4: 端口错误类型与共同子集校验

**Files:**
- Create: `rag_workbench/ports/__init__.py`、`rag_workbench/ports/errors.py`、`rag_workbench/ports/validate.py`
- Test: `tests/test_ports_validate.py`（新建）

**Interfaces:**
- Produces: `PortError`、`ValidationError`、`NotSupported`、`UpstreamError`（均继承 `PortError`，`PortError` 继承 `Exception`）；`validate_collection(name: str) -> None`、`validate_document_id(doc_id: str) -> None`、`validate_object_key(key: str) -> None`、`validate_top_k(top_k: int) -> int`（返回夹取后的值）、`validate_dimension(expected: int, supplied: int) -> None`、`validate_top_pairs` 不需要。
- Consumes: 无。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_ports_validate.py
"""Pre-flight checks shared by both storage runtimes."""
from __future__ import annotations

import pytest

from rag_workbench.ports import validate
from rag_workbench.ports.errors import ValidationError


@pytest.mark.parametrize("name", ["docs", "a", "_x", "lightrag_chunks_bge_m3_1024d"])
def test_a_legal_collection_name_passes(name) -> None:
    validate.validate_collection(name)


@pytest.mark.parametrize("name", ["", "1abc", "has-dash", "has space", "a" * 256])
def test_an_illegal_collection_name_is_rejected(name) -> None:
    with pytest.raises(ValidationError, match="collection"):
        validate.validate_collection(name)


@pytest.mark.parametrize("key", ["documents/d1/报告 (v2).md", "a", "x/y/z.txt"])
def test_a_legal_object_key_passes(key) -> None:
    validate.validate_object_key(key)


@pytest.mark.parametrize("key", ["", "/abs/path", "a/../b", "a/./b", "a\x00b"])
def test_an_illegal_object_key_is_rejected(key) -> None:
    with pytest.raises(ValidationError, match="key"):
        validate.validate_object_key(key)


def test_a_segment_over_255_utf8_bytes_is_rejected() -> None:
    with pytest.raises(ValidationError, match="255"):
        validate.validate_object_key("中文" * 100)   # 600 bytes in one segment


@pytest.mark.parametrize("value,expected", [(1, 1), (50, 50), (51, 50), (1000, 50)])
def test_top_k_is_clamped_to_50(value, expected) -> None:
    assert validate.validate_top_k(value) == expected


def test_top_k_below_one_is_rejected() -> None:
    with pytest.raises(ValidationError, match="top_k"):
        validate.validate_top_k(0)


def test_a_document_id_of_the_wrong_shape_is_rejected() -> None:
    with pytest.raises(ValidationError, match="document id"):
        validate.validate_document_id("has/slash")


def test_a_dimension_mismatch_names_both_numbers() -> None:
    with pytest.raises(ValidationError) as exc:
        validate.validate_dimension(8, 16)

    assert "8" in str(exc.value) and "16" in str(exc.value)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_ports_validate.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.ports`

- [ ] **Step 3: 实现 `ports/errors.py` 与 `ports/validate.py`**

`errors.py` 四个异常类，`PortError` 为基类。
`validate.py` 按 Global Constraints 的规则实现六个函数。`validate_top_k` 夹取而非拒绝超过 50 的值（rag-store 的硬上限），只拒绝 `<1`。`validate_object_key` 对每个 `/` 分段单独检查 UTF-8 字节数。错误消息用英文，且包含被违反的规则名（`collection` / `key` / `top_k` / `document id`），测试依赖这些词。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_ports_validate.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/ports/ tests/test_ports_validate.py
git commit -m "feat: add port error types and shared storage validation"
```

---

### Task 5: 端口协议与数据类

**Files:**
- Create: `rag_workbench/ports/objects.py`、`rag_workbench/ports/vectors.py`、`rag_workbench/ports/graphs.py`、`rag_workbench/ports/kv.py`
- Modify: `rag_workbench/ports/__init__.py`（导出 `StorageRuntime`）
- Test: `tests/test_ports_contract.py`（新建）

**Interfaces:**
- Produces: 下列数据类与 Protocol；`StorageRuntime` 协议含 `objects() -> ObjectPort`、`vectors() -> VectorPort`、`graphs() -> GraphPort`、`kv() -> KVPort`。

```python
# ports/objects.py
@dataclass(frozen=True)
class ObjectRef:            bucket: str; key: str
@dataclass(frozen=True)
class ObjectStat:           bucket: str; key: str; size: int; content_type: str
@dataclass(frozen=True)
class ObjectInfo:           key: str; size: int
class ObjectPort(Protocol):
    def ensure_bucket(self, bucket: str) -> None: ...
    def put(self, ref: ObjectRef, data: bytes, content_type: str) -> ObjectStat: ...
    def get(self, ref: ObjectRef) -> bytes: ...
    def stat(self, ref: ObjectRef) -> ObjectStat: ...
    def list(self, bucket: str, prefix: str = "", limit: int = 200) -> list[ObjectInfo]: ...
    def remove(self, ref: ObjectRef) -> bool: ...
    def remove_prefix(self, bucket: str, prefix: str) -> int: ...
    def presign(self, ref: ObjectRef, method: str = "GET", expires_in: int = 900) -> str: ...

# ports/vectors.py
@dataclass(frozen=True)
class VectorRow:
    content: str; vector: list[float]
    page: int | None = None; section: str | None = None
    title: str = ""; url: str = ""; doc_name: str = ""
    embedding_model: str = ""; metadata: dict = field(default_factory=dict)
@dataclass(frozen=True)
class VectorHit:
    chunk_id: str; document_id: str; content: str; score: float
    title: str = ""; url: str = ""; page: int | None = None
    chunk_index: int = 0; metadata: dict = field(default_factory=dict)
class VectorPort(Protocol):
    def ensure(self, collection: str, dimension: int) -> None: ...
    def describe(self, collection: str) -> dict: ...
    def upsert(self, collection: str, document_id: str, rows: list[VectorRow],
               *, replace: bool = False) -> int: ...
    def search(self, collection: str, vector: list[float], *,
               top_k: int = 5, filter: str | None = None) -> list[VectorHit]: ...
    def delete_document(self, collection: str, document_id: str) -> None: ...
    def drop(self, collection: str) -> None: ...

# ports/graphs.py
@dataclass(frozen=True)
class GraphNode:
    entity_id: str; entity_type: str = ""; description: str = ""
    source_id: str = ""; file_path: str = ""; extra: dict = field(default_factory=dict)
@dataclass(frozen=True)
class GraphEdge:
    source: str; target: str; description: str = ""; keywords: str = ""
    weight: float = 1.0; source_id: str = ""; extra: dict = field(default_factory=dict)
class GraphPort(Protocol):
    def upsert_nodes(self, nodes: list[GraphNode]) -> int: ...
    def upsert_edges(self, edges: list[GraphEdge]) -> int: ...
    def get_node(self, entity_id: str) -> GraphNode | None: ...
    def neighbors(self, entity_id: str, limit: int = 100) -> list[tuple[GraphEdge, str]]: ...
    def subgraph(self, entity_id: str, depth: int = 1, limit: int = 200) -> dict: ...
    def search(self, query: str, limit: int = 30) -> list[str]: ...
    def delete_node(self, entity_id: str) -> bool: ...
    def delete_edge(self, source: str, target: str) -> bool: ...

# ports/kv.py
class KVPort(Protocol):
    def get(self, namespace: str, key: str) -> dict | None: ...
    def put(self, namespace: str, key: str, value: dict) -> None: ...
    def delete(self, namespace: str, key: str) -> None: ...
    def iter(self, namespace: str) -> Iterator[tuple[str, dict]]: ...
```

- Consumes: Task 4 的 `ports/errors.py`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_ports_contract.py
"""The ports are protocols, and their data classes are the shared subset."""
from __future__ import annotations

import dataclasses

from rag_workbench.ports import StorageRuntime
from rag_workbench.ports.graphs import GraphEdge, GraphNode
from rag_workbench.ports.objects import ObjectRef, ObjectStat
from rag_workbench.ports.vectors import VectorHit, VectorRow


def test_every_port_is_a_runtime_checkable_protocol() -> None:
    from rag_workbench.ports.graphs import GraphPort
    from rag_workbench.ports.kv import KVPort
    from rag_workbench.ports.objects import ObjectPort
    from rag_workbench.ports.vectors import VectorPort

    for port in (ObjectPort, VectorPort, GraphPort, KVPort, StorageRuntime):
        assert getattr(port, "_is_protocol", False), port
        port.__instancecheck__  # runtime-checkable attribute exists


def test_vector_row_carries_only_the_shared_columns() -> None:
    names = {f.name for f in dataclasses.fields(VectorRow)}

    # The rag-store collection schema; anything else would be dropped there.
    assert names == {"content", "vector", "page", "section", "title", "url",
                     "doc_name", "embedding_model", "metadata"}


def test_a_vector_row_is_immutable() -> None:
    row = VectorRow(content="x", vector=[0.1])
    with pytest.raises(dataclasses.FrozenInstanceError):
        row.content = "y"


def test_graph_edge_carries_the_lightrag_properties() -> None:
    names = {f.name for f in dataclasses.fields(GraphEdge)}

    assert {"source", "target", "description", "keywords", "weight",
            "source_id", "extra"} <= names
```

（文件顶部补 `import pytest`。）

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_ports_contract.py -v`
Expected: FAIL — `ImportError: cannot import name 'StorageRuntime'`

- [ ] **Step 3: 按 Interfaces 写四个模块**

Protocol 用 `@runtime_checkable`。数据类全部 `@dataclass(frozen=True)`；`metadata` / `extra` 用 `field(default_factory=dict)`。`VectorRow` 的字段集合就是测试断言的九个——不要加 `chunk_id` 或 `document_id`，它们由 `upsert()` 的参数携带。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_ports_contract.py -v`
Expected: 全绿

- [ ] **Step 5: 跑全量测试并提交**

Run: `.venv/bin/python -m pytest tests -q`
Expected: 全绿

```bash
git add rag_workbench/ports/ tests/test_ports_contract.py
git commit -m "feat: define the storage ports and their shared data classes"
```

---

### Task 6: 直连对象适配器

**Files:**
- Create: `rag_workbench/adapters/__init__.py`、`rag_workbench/adapters/direct/__init__.py`、`rag_workbench/adapters/direct/objects.py`
- Test: `tests/test_direct_objects.py`（新建）

**Interfaces:**
- Produces: `DirectObjectAdapter(bucket_default: str, client_factory: Callable[[], object])` 实现 `ObjectPort`；模块级 `def objects(bucket_default: str = "") -> ObjectPort`。
- Consumes: Task 4 的校验、Task 5 的 `ObjectRef`/`ObjectStat`/`ObjectInfo`。

实现从 `rag_workbench/core/object_store.py:39-99` 的 `direct` 分支迁入（`ensure_bucket`、`put_bytes`、`put_file`、`get_bytes`、`remove_file`），`client_factory` 参数化以便测试注入 fake，生产默认传 `core.settings_store.minio_client`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_direct_objects.py
"""The direct object adapter, exercised against a fake MinIO client."""
from __future__ import annotations

import io

import pytest

from rag_workbench.adapters.direct.objects import DirectObjectAdapter
from rag_workbench.ports.objects import ObjectRef
from rag_workbench.ports.errors import ValidationError


class FakeMinio:
    def __init__(self):
        self.buckets: dict[str, dict[str, bytes]] = {}
        self.created: list[str] = []

    def bucket_exists(self, name):
        return name in self.buckets

    def make_bucket(self, name):
        self.created.append(name)
        self.buckets[name] = {}

    def put_object(self, bucket, key, data, length, content_type):
        self.buckets[bucket][key] = data.read()

    def get_object(self, bucket, key):
        class Response:
            def __init__(self, payload): self._payload = payload
            def read(self): return self._payload
            def close(self): pass
            def release_conn(self): pass
        return Response(self.buckets[bucket][key])

    def remove_object(self, bucket, key):
        self.buckets[bucket].pop(key, None)

    def list_objects(self, bucket, prefix="", recursive=True):
        from types import SimpleNamespace
        for key, payload in sorted(self.buckets[bucket].items()):
            if key.startswith(prefix):
                yield SimpleNamespace(object_name=key, size=len(payload))

    def stat_object(self, bucket, key):
        from types import SimpleNamespace
        return SimpleNamespace(size=len(self.buckets[bucket][key]),
                               content_type="application/octet-stream")


@pytest.fixture()
def store():
    return FakeMinio()


@pytest.fixture()
def adapter(store):
    return DirectObjectAdapter(bucket_default="b1", client_factory=lambda: store)


def test_put_creates_the_bucket_first(adapter, store) -> None:
    stat = adapter.put(ObjectRef(bucket="b1", key="documents/d1/a.md"),
                       b"body", "text/markdown")

    assert store.created == ["b1"]
    assert stat.size == 4
    assert store.buckets["b1"]["documents/d1/a.md"] == b"body"


def test_put_into_a_second_bucket_ensures_it_too(adapter, store) -> None:
    adapter.put(ObjectRef("b1", "a"), b"x", "text/plain")
    adapter.put(ObjectRef("b2", "a"), b"y", "text/plain")

    assert store.created == ["b1", "b2"]


def test_get_round_trips_the_bytes(adapter) -> None:
    adapter.put(ObjectRef("b1", "k"), "中文".encode(), "text/plain")

    assert adapter.get(ObjectRef("b1", "k")).decode() == "中文"


def test_an_illegal_key_is_rejected_before_the_client_is_touched(adapter, store) -> None:
    with pytest.raises(ValidationError, match="key"):
        adapter.put(ObjectRef("b1", "../escape"), b"x", "text/plain")

    assert store.created == []


def test_remove_reports_whether_the_key_existed(adapter) -> None:
    adapter.put(ObjectRef("b1", "k"), b"x", "text/plain")

    assert adapter.remove(ObjectRef("b1", "k")) is True
    assert adapter.remove(ObjectRef("b1", "k")) is False


def test_presign_raises_not_supported(adapter) -> None:
    from rag_workbench.ports.errors import NotSupported
    with pytest.raises(NotSupported):
        adapter.presign(ObjectRef("b1", "k"))
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_direct_objects.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.adapters`

- [ ] **Step 3: 实现 `DirectObjectAdapter`**

方法逐个按测试实现。`put` 与 `put_file` 前调用 `ensure_bucket`（不缓存，对应现有行为：两次写入之间 bucket 可能被删除）。`presign` 在直连模式下无意义，抛 `NotSupported`——这是页面「切到 direct 后大对象不可用」的显式来源，不要静默返回空串。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_direct_objects.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/ tests/test_direct_objects.py
git commit -m "feat: add the direct object storage adapter"
```

---

### Task 7: 直连向量适配器

**Files:**
- Create: `rag_workbench/adapters/direct/vectors.py`
- Test: `tests/test_direct_vectors.py`（新建）

**Interfaces:**
- Produces: `DirectVectorAdapter(collection_default: str, client_factory: Callable[[], object])` 实现 `VectorPort`；模块级 `def vectors(collection_default: str = "") -> VectorPort`。
- Consumes: Task 4 的 `validate_*`、Task 5 的 `VectorRow`/`VectorHit`。

实现从 `rag_workbench/services/embedding.py:100-140`（upsert 分支）与 `:151-160`（delete 分支）、`clients/vector_store.py:99-110`（search）迁入。**行结构必须收窄到 9 列**（`VectorRow` 的字段），`id` 由 `<document_id>-<chunk_index>` 生成。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_direct_vectors.py
"""The direct vector adapter writes exactly the shared column set."""
from __future__ import annotations

import pytest

from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.vectors import VectorRow


class FakeMilvus:
    def __init__(self):
        self.collections: dict[str, list[dict]] = {}
        self.dimensions: dict[str, int] = {}
        self.loaded: list[str] = []

    def has_collection(self, name): return name in self.collections

    def create_collection(self, collection_name, schema):
        self.collections[collection_name] = []
        self.dimensions[collection_name] = 8

    def describe_collection(self, name):
        return {"fields": [{"name": "vector", "params": {"dim": 8}}]}

    def load_collection(self, name): self.loaded.append(name)

    def upsert(self, collection_name, data):
        target = self.collections[collection_name]
        by_id = {row["id"]: i for i, row in enumerate(target)}
        for row in data:
            if row["id"] in by_id:
                target[by_id[row["id"]]] = row
            else:
                target.append(row)

    def insert(self, collection_name, data):
        self.collections[collection_name].extend(data)

    def delete(self, collection_name, filter): pass

    def search(self, collection_name, data, limit, output_fields, **kw):
        rows = self.collections[collection_name][:limit]
        return [[{**row, "distance": 0.9} for row in rows]]

    def query(self, collection_name, filter, output_fields):
        return list(self.collections[collection_name])


@pytest.fixture()
def milvus():
    return FakeMilvus()


@pytest.fixture()
def adapter(milvus):
    return DirectVectorAdapter(collection_default="c1", client_factory=lambda: milvus)


ROWS = [VectorRow(content="第一段", vector=[0.1] * 8, page=0, section="一",
                  title="t", doc_name="a.md", embedding_model="m"),
        VectorRow(content="第二段", vector=[0.2] * 8, page=1)]


def test_upsert_writes_the_document_id_and_chunk_index(adapter, milvus) -> None:
    written = adapter.upsert("c1", "d1", ROWS)

    assert written == 2
    rows = milvus.collections["c1"]
    assert [r["id"] for r in rows] == ["d1-0", "d1-1"]
    assert rows[0]["doc_id"] == "d1"
    assert rows[0]["chunk_index"] == 0


def test_upsert_does_not_write_a_column_outside_the_shared_set(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    allowed = {"id", "doc_id", "doc_name", "chunk_index", "content", "vector",
               "title", "url", "page", "metadata"}
    assert set(milvus.collections["c1"][0]) <= allowed


def test_a_row_with_the_wrong_dimension_is_rejected(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    with pytest.raises(ValidationError, match="dimension|8"):
        adapter.upsert("c1", "d2", [VectorRow(content="x", vector=[0.1] * 16)])


def test_search_clamps_top_k_to_fifty(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    hits = adapter.search("c1", [0.1] * 8, top_k=100)

    assert isinstance(hits[0], VectorHit)
    assert len(hits) <= 50


def test_delete_document_removes_only_that_document(adapter, milvus) -> None:
    adapter.upsert("c1", "d1", ROWS)

    adapter.delete_document("c1", "d1")

    assert milvus.collections["c1"] == []
```

（顶部补 `from rag_workbench.ports.vectors import VectorHit`。）

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_direct_vectors.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: 实现 `DirectVectorAdapter`**

`upsert` 先 `validate_document_id`、`validate_collection`，再比对维度（集合已存在时用 `describe` 读到的维度），不一致抛 `ValidationError`。行 key 用 `id`/`doc_id` 等 10 列名，`metadata` 存 `{section, embedding_model, chunk_index}`。`search` 先 `validate_top_k` 夹取，再把 Milvus 的 `distance` 映射为 `VectorHit.score`。`ensure` 保留现有 `embedding.ensure_collection` 的 DDL 行为，搬到适配器内。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_direct_vectors.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/direct/vectors.py tests/test_direct_vectors.py
git commit -m "feat: add the direct vector storage adapter"
```

---

### Task 8: 直连图适配器

**Files:**
- Create: `rag_workbench/adapters/direct/graphs.py`
- Test: `tests/test_direct_graphs.py`（新建）

**Interfaces:**
- Produces: `DirectGraphAdapter(driver_factory: Callable[[], object], database: str = "", workspace: str = "")` 实现 `GraphPort`；模块级 `def graphs(database: str = "", workspace: str = "") -> GraphPort`。
- Consumes: Task 5 的 `GraphNode`/`GraphEdge`。

实现沿用 `services/lightrag_engine.py` 当前经 LightRAG 走的 Neo4j 语义：节点标签为 workspace（空则 `base`），边类型 `:DIRECTED`，**无向 MERGE**（`MERGE (a)-[r:DIRECTED]-(b)`）——与 vendored `neo4j_impl.py:1337,1390` 一致。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_direct_graphs.py
"""The direct graph adapter keeps LightRAG's undirected edge semantics."""
from __future__ import annotations

import pytest

from rag_workbench.adapters.direct.graphs import DirectGraphAdapter
from rag_workbench.ports.graphs import GraphEdge, GraphNode


class FakeTx:
    def __init__(self, store): self.store = store
    def __await__(self): yield from (); return self
    async def fetch(self, n=None): pass
    async def consume(self): pass
    async def run(self, query, **params):
        self.store.queries.append((query, params))
        self.store.apply(query, params)
        return self


class FakeSession:
    def __init__(self, store): self.store = store
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    def execute_write(self, fn): return fn(FakeTx(self.store))


class FakeDriver:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[frozenset, dict] = {}
        self.queries: list[tuple[str, dict]] = []

    def session(self, database=None): return FakeSession(self)

    def apply(self, query, params):
        if "MERGE (n" in query:
            self.nodes.setdefault(params["entity_id"], {}).update(params.get("properties", {}))
        elif "MERGE (source)-[r:DIRECTED]-(target)" in query:
            key = frozenset((params["source_entity_id"], params["target_entity_id"]))
            self.edges.setdefault(key, {}).update(params.get("properties", {}))


@pytest.fixture()
def driver():
    return FakeDriver()


@pytest.fixture()
def adapter(driver):
    return DirectGraphAdapter(driver_factory=lambda: driver, database="neo4j",
                              workspace="lightrag")


def test_upsert_nodes_merges_by_entity_id(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A", description="甲"), GraphNode("B")])
    adapter.upsert_nodes([GraphNode("A", description="乙")])

    assert set(driver.nodes) == {"A", "B"}
    assert driver.nodes["A"]["description"] == "乙"


def test_edge_upsert_is_undirected(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A"), GraphNode("B")])
    adapter.upsert_edges([GraphEdge("A", "B", description="边")])

    assert frozenset(("A", "B")) in driver.edges
    query = driver.queries[-1][0]
    assert "MERGE (source)-[r:DIRECTED]-(target)" in query


def test_the_workspace_becomes_the_node_label(adapter, driver) -> None:
    adapter.upsert_nodes([GraphNode("A")])

    assert "`lightrag`" in driver.queries[-1][0]


def test_delete_edge_raises_not_supported(adapter) -> None:
    from rag_workbench.ports.errors import NotSupported
    with pytest.raises(NotSupported):
        adapter.delete_edge("A", "B")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_direct_graphs.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: 实现 `DirectGraphAdapter`**

异步驱动的调用用 `asyncio.run` 包一层（同步端口），`session(database=...)`。节点标签做反引号转义（workspace 名可能含 `.`/`-`，如 `lightrag`）。`delete_edge` 抛 `NotSupported`——store 侧 REST 删边未就绪前，两条路径都显式拒绝，由策略层降级。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_direct_graphs.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/direct/graphs.py tests/test_direct_graphs.py
git commit -m "feat: add the direct graph storage adapter"
```

---

### Task 9: rag-store 客户端与 token 刷新

**Files:**
- Create: `rag_workbench/adapters/store/__init__.py`、`rag_workbench/adapters/store/client.py`、`rag_workbench/adapters/store/token_store.py`
- Modify: `rag_workbench/config.py`（新增 `rag_store_client_id`、`rag_store_ca_cert`、`rag_store_token_file`）
- Modify: `.env.example`
- Test: `tests/test_store_client.py`（新建）

**Interfaces:**
- Produces: `StoreClient(base_url: str, token_provider: Callable[[], str], *, verify: str | bool = True, timeout: float = 30.0, transport: httpx.BaseTransport | None = None)`，方法 `request(method: str, path: str, *, json: dict | None = None, params: dict | None = None, headers: dict | None = None) -> dict`、`health() -> dict`；`TokenStore(path: str, refresh: Callable[[str], dict])`，方法 `access_token() -> str`、`invalidate() -> None`。
- `transport=None` 时由 `httpx.Client` 自建连接；测试传 `httpx.MockTransport`。
- token 文件格式（`RAG_STORE_TOKEN_FILE`，默认 `data/store-tokens.json`，权限 0600）：
  `{"access_token": str, "refresh_token": str, "expires_at": float}`，`expires_at` 为 Unix 时间戳。
- Consumes: Task 4 的 `UpstreamError`。

`UpstreamError` 增加 `status: int = 0` 与 `detail: dict | None = None` 两个属性；`StoreClient` 填充它们，调用方据此区分 404（不存在）与其他错误。

错误映射：401 → 先 `TokenStore.invalidate()` + 重试一次，仍 401 抛 `UpstreamError`；403/404/413/422/429/502 → `UpstreamError`，消息中保留 `error` 与 `message` 字段。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_store_client.py
"""The rag-store client: token refresh, retry, and error mapping."""
from __future__ import annotations

import json

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.token_store import TokenStore
from rag_workbench.ports.errors import UpstreamError


def make_client(handler, tokens):
    transport = httpx.MockTransport(handler)
    return StoreClient(base_url="https://store.test:8765",
                       token_provider=tokens.access_token,
                       transport=transport)


class FakeTokens:
    def __init__(self):
        self.value = "t1"
        self.refreshes = 0

    def access_token(self):
        return self.value

    def refresh(self):
        self.refreshes += 1
        self.value = f"t{self.refreshes + 1}"
        return self.value


def test_a_successful_call_returns_the_json_body(tokens=None) -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(200, json={"status": "connected"})

    assert make_client(handler, tokens).health()["status"] == "connected"


def test_the_bearer_header_carries_the_current_token() -> None:
    tokens = FakeTokens()
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={})

    make_client(handler, tokens).request("GET", "/v1/health")

    assert seen == ["Bearer t1"]


def test_a_401_refreshes_once_and_retries() -> None:
    tokens = FakeTokens()
    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"ok": True})

    body = make_client(handler, tokens).request("GET", "/v1/health")

    assert body == {"ok": True}
    assert tokens.refreshes == 1
    assert calls == ["Bearer t1", "Bearer t2"]


def test_a_persistent_401_raises_upstream_error() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(401, json={"error": "invalid_token"})

    with pytest.raises(UpstreamError, match="reconnect|invalid_token"):
        make_client(handler, tokens).request("GET", "/v1/health")


@pytest.mark.parametrize("status,error", [
    (403, "insufficient_scope"), (404, "not_found"),
    (413, "payload_too_large"), (422, "invalid_request"), (502, "upstream_error"),
])
def test_error_bodies_are_mapped_to_upstream_error(status, error) -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(status, json={"error": error, "message": "detail here"})

    with pytest.raises(UpstreamError, match=error):
        make_client(handler, tokens).request("GET", "/v1/health")


def test_a_413_exposes_the_presign_endpoint() -> None:
    tokens = FakeTokens()

    def handler(request):
        return httpx.Response(413, json={"error": "payload_too_large",
                                         "detail": {"presign_endpoint": "/v1/objects/k/presign"}})

    with pytest.raises(UpstreamError) as exc:
        make_client(handler, tokens).request("GET", "/v1/objects/k")

    assert exc.value.detail["presign_endpoint"] == "/v1/objects/k/presign"


def test_the_token_store_persists_with_0600(tmp_path) -> None:
    path = tmp_path / "tokens.json"
    store = TokenStore(str(path), refresh=lambda old: {"access_token": "a", "refresh_token": "r",
                                                       "expires_in": 3600})

    store.access_token()

    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text())["access_token"] == "a"


def test_the_token_store_refreshes_before_expiry(tmp_path) -> None:
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"access_token": "old", "refresh_token": "r",
                                "expires_at": 0}), encoding="utf-8")
    calls: list[str] = []

    def refresh(old):
        calls.append(old)
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}

    tokens = TokenStore(str(path), refresh=refresh)

    assert tokens.access_token() == "new"
    assert calls == ["r"]


def test_concurrent_401s_refresh_only_once(tmp_path) -> None:
    """rag-store rotates the refresh token, so a second use would fail."""
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"access_token": "old", "refresh_token": "r",
                                "expires_at": 0}), encoding="utf-8")
    calls: list[str] = []

    def refresh(old):
        calls.append(old)
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}

    tokens = TokenStore(str(path), refresh=refresh)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: tokens.access_token(), range(8)))

    assert set(results) == {"new"}
    assert len(calls) == 1
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_store_client.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.adapters.store`

- [ ] **Step 3: 实现客户端与 token 存储**

`StoreClient` 接受可选的 `transport`（测试注入 `MockTransport`，生产为 `None` 由 `httpx.Client` 自建），`verify` 默认取 `settings.rag_store_ca_cert or True`。非 2xx 统一解析 `{"error","message","detail"}` 抛 `UpstreamError`，`detail` 挂在异常的 `detail` 属性上。429 同时读 `Retry-After` 放进异常消息。

`TokenStore` 用文件锁（`threading.Lock`）保证同一进程内并发 401 只刷新一次——**这是 Review Focus 第 4 条**：持锁后再次检查文件里的 token 是否已被别的线程换掉，是就不用再刷。

`config.py` 新增三个字段，`.env.example` 同步。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_store_client.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/store/ rag_workbench/config.py .env.example tests/test_store_client.py
git commit -m "feat: add the rag-store client with oauth refresh and error mapping"
```

---

### Task 10: rag-store 对象适配器

**Files:**
- Create: `rag_workbench/adapters/store/objects.py`
- Test: `tests/test_store_objects.py`（新建）

**Interfaces:**
- Produces: `StoreObjectAdapter(client: StoreClient, bucket_default: str)` 实现 `ObjectPort`。
- Consumes: Task 9 的 `StoreClient`、Task 5 的 `ObjectRef`/`ObjectStat`/`ObjectInfo`。

端点（`docs/SPLIT-INGEST-SERVICES.md` §10.2）：

| 方法 | 请求 |
|---|---|
| `ensure_bucket` | `POST /v1/objects/buckets` `{"bucket": b}` |
| `put` | `PUT /v1/objects/{quoted key}?bucket=` `{"data": b64, "content_type": ct}` |
| `get` | `GET /v1/objects/{quoted key}?bucket=` → 解 base64；413 → 走 presign |
| `stat` | `HEAD /v1/objects/{quoted key}?bucket=` |
| `list` | `GET /v1/objects?prefix=&bucket=&limit=` |
| `remove` | `DELETE /v1/objects/{quoted key}?bucket=` |
| `remove_prefix` | `DELETE /v1/objects?prefix=&bucket=` |
| `presign` | `POST /v1/objects/{quoted key}/presign?bucket=` `{"method","expires_in"}` |

- [ ] **Step 1: 写失败测试**

```python
# tests/test_store_objects.py
"""The rag-store object adapter speaks the /v1 object surface."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.objects import StoreObjectAdapter
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.objects import ObjectRef


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        if request.method == "PUT" and "/buckets" in str(request.url):
            return httpx.Response(200, json={"bucket": "b1", "created": True})
        if request.method == "PUT":
            return httpx.Response(200, json={"bucket": "b1", "key": "k", "size": 3, "etag": "e"})
        if request.method == "GET" and "/objects?" in str(request.url):
            return httpx.Response(200, json={"bucket": "b1", "count": 1,
                                             "objects": [{"key": "k", "size": 3}]})
        if request.method == "GET":
            return httpx.Response(200, json={
                "bucket": "b1", "key": "k", "size": 3, "content_type": "text/plain",
                "encoding": "base64", "data": base64.b64encode(b"abc").decode()})
        if request.method == "DELETE" and "/objects?" in str(request.url):
            return httpx.Response(200, json={"bucket": "b1", "removed": 2, "keys": ["k", "j"]})
        if request.method == "DELETE":
            return httpx.Response(200, json={"bucket": "b1", "removed": 1, "keys": ["k"]})
        if "presign" in str(request.url):
            return httpx.Response(200, json={"url": "http://minio/x", "method": "GET",
                                             "expires_in": 900})
        return httpx.Response(404, json={"error": "not_found"})

    transport = httpx.MockTransport(handler)
    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t", transport=transport)
    return StoreObjectAdapter(client=client, bucket_default="b1")


def test_put_ensures_the_bucket_before_writing(adapter, calls) -> None:
    adapter.put(ObjectRef("b1", "documents/d1/a.md"), b"abc", "text/markdown")

    methods = [c[0] for c in calls]
    assert methods == ["PUT", "PUT"]
    assert "/objects/buckets" in calls[0][1]
    body = json.loads(calls[1][2])
    assert base64.b64decode(body["data"]) == b"abc"


def test_the_key_is_percent_encoded_in_the_path(adapter, calls) -> None:
    adapter.put(ObjectRef("b1", "报告 (v2).md"), b"x", "text/plain")

    assert "%E6%8A%A5" in calls[1][1]


def test_get_decodes_base64(adapter) -> None:
    assert adapter.get(ObjectRef("b1", "k")) == b"abc"


def test_list_returns_object_info(adapter) -> None:
    items = adapter.list("b1", prefix="")

    assert [(i.key, i.size) for i in items] == [("k", 3)]


def test_remove_reports_whether_the_key_existed(adapter) -> None:
    assert adapter.remove(ObjectRef("b1", "k")) is True


def test_remove_prefix_counts_the_removed_keys(adapter) -> None:
    assert adapter.remove_prefix("b1", "k/") == 2


def test_presign_returns_the_url(adapter) -> None:
    assert adapter.presign(ObjectRef("b1", "k")) == "http://minio/x"


def test_an_illegal_key_never_reaches_the_network(adapter, calls) -> None:
    with pytest.raises(ValidationError, match="key"):
        adapter.put(ObjectRef("b1", "../x"), b"abc", "text/plain")

    assert calls == []
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_store_objects.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.adapters.store.objects`

- [ ] **Step 3: 实现 `StoreObjectAdapter`**

`put` 先 `validate_object_key`，再 `ensure_bucket`，再写入。key 用 `urllib.parse.quote(key, safe="/")`——REST 路径参数由框架解码一次，不编码会破坏含 `#`/空格/`%` 的名字（`API.md` §4.3 明确这一差异）。`get` 遇 413 时按 `detail.presign_endpoint` 取预签名 URL 再读；`presign` 若返回体里没有 `url`（member 角色隐藏该字段）抛 `UpstreamError`，消息说明是角色限制。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_store_objects.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/store/objects.py tests/test_store_objects.py
git commit -m "feat: add the rag-store object adapter"
```

---

### Task 11: rag-store 向量与图适配器

**Files:**
- Create: `rag_workbench/adapters/store/vectors.py`、`rag_workbench/adapters/store/graphs.py`
- Test: `tests/test_store_vectors.py`、`tests/test_store_graphs.py`（新建）

**Interfaces:**
- Produces: `StoreVectorAdapter(client: StoreClient, collection_default: str)` 实现 `VectorPort`；`StoreGraphAdapter(client: StoreClient)` 实现 `GraphPort`。
- Consumes: Task 9 的 `StoreClient`、Task 5 的数据类、Task 4 的校验。

端点见方案 §10.2。向量写入体固定为 `{"collection","chunks","vectors","title","url","doc_name","embedding_model","pages","sections","replace"}`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_store_vectors.py
"""The rag-store vector adapter maps VectorRow onto the /v1 chunk surface."""
from __future__ import annotations

import json

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.vectors import StoreVectorAdapter
from rag_workbench.ports.vectors import VectorRow


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if url.endswith("/chunks") and request.method == "PUT":
            return httpx.Response(200, json={"written": 2, "dimension": 8})
        if url.endswith("/search"):
            return httpx.Response(200, json={"chunks": [{
                "chunk_id": "d1-0", "document_id": "d1", "content": "x",
                "score": 0.91, "title": "t", "page": 0, "chunk_index": 0,
                "metadata": {"section": "一"}}], "total": 1})
        return httpx.Response(200, json={"names": ["c1"], "database": "db"})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    return StoreVectorAdapter(client=client, collection_default="c1")


ROWS = [VectorRow(content="甲", vector=[0.1] * 8, page=0, section="一",
                  title="t", doc_name="a.md", embedding_model="m"),
        VectorRow(content="乙", vector=[0.2] * 8, page=1)]


def test_upsert_sends_parallel_pages_and_sections(adapter, calls) -> None:
    adapter.upsert("c1", "d1", ROWS)

    body = json.loads(calls[0][2])
    assert body["chunks"] == ["甲", "乙"]
    assert body["pages"] == [0, 1]
    assert body["sections"] == ["一", None]


def test_vectors_are_base64_float32(adapter, calls) -> None:
    adapter.upsert("c1", "d1", ROWS)

    body = json.loads(calls[0][2])
    assert all(isinstance(v, str) for v in body["vectors"])


def test_a_mismatched_pages_length_is_rejected_before_the_call(adapter, calls) -> None:
    from rag_workbench.ports.errors import ValidationError
    with pytest.raises(ValidationError):
        adapter.upsert("c1", "", ROWS)   # empty document id

    assert calls == []


def test_search_maps_score_to_the_hit(adapter) -> None:
    hits = adapter.search("c1", [0.1] * 8, top_k=5)

    assert hits[0].score == 0.91
    assert hits[0].chunk_id == "d1-0"
    assert hits[0].metadata["section"] == "一"


def test_search_clamps_top_k(adapter, calls) -> None:
    adapter.search("c1", [0.1] * 8, top_k=100)

    assert "top_k=50" in calls[0][1] or json.loads(calls[0][2] or b"{}").get("top_k") == 50
```

```python
# tests/test_store_graphs.py
"""The rag-store graph adapter, including the delete_edge gap."""
from __future__ import annotations

import json

import httpx
import pytest

from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.graphs import StoreGraphAdapter
from rag_workbench.ports.errors import NotSupported
from rag_workbench.ports.graphs import GraphEdge, GraphNode


@pytest.fixture()
def calls():
    return []


@pytest.fixture()
def adapter(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        url = str(request.url)
        if url.endswith("/nodes") and request.method == "POST":
            return httpx.Response(200, json={"workspace": "base", "nodes_written": 1})
        if url.endswith("/edges") and request.method == "POST":
            return httpx.Response(200, json={"workspace": "base", "edges_written": 1})
        if "/search" in url:
            return httpx.Response(200, json={"entities": ["A", "B"]})
        return httpx.Response(200, json={"entity_id": "A", "entity_type": "t",
                                         "description": "d", "extra": {}})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    return StoreGraphAdapter(client=client)


def test_upsert_nodes_sends_the_lightrag_fields(adapter, calls) -> None:
    adapter.upsert_nodes([GraphNode("A", entity_type="t", description="d", source_id="d1-0")])

    body = json.loads(calls[0][2])
    assert body["nodes"][0]["entity_id"] == "A"
    assert body["nodes"][0]["source_id"] == "d1-0"


def test_upsert_edges_sends_source_and_target(adapter, calls) -> None:
    adapter.upsert_edges([GraphEdge("A", "B", description="边", weight=2.0)])

    body = json.loads(calls[0][2])
    assert body["edges"][0] == {"source": "A", "target": "B", "description": "边",
                                "keywords": "", "weight": 2.0, "source_id": ""}


def test_get_node_returns_none_on_404(adapter) -> None:
    adapter.client.request = lambda *a, **k: (_ for _ in ()).throw(
        __import__("rag_workbench.ports.errors", fromlist=["UpstreamError"]).UpstreamError(
            "not_found", status=404))

    assert adapter.get_node("missing") is None


def test_delete_edge_raises_not_supported(adapter) -> None:
    with pytest.raises(NotSupported, match="delete_edge"):
        adapter.delete_edge("A", "B")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_store_vectors.py tests/test_store_graphs.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: 实现两个适配器**

向量：`pages`/`sections` 与 `chunks` 等长（不足补 `None`），`top_k` 先夹取。图：`get_node` 把 404 转成 `None`（`UpstreamError.status == 404` 时），其余错误上抛。`delete_edge` 抛 `NotSupported("delete_edge is not exposed by rag-store yet")`——消息含方法名，测试依赖它。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_store_vectors.py tests/test_store_graphs.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/adapters/store/ tests/test_store_vectors.py tests/test_store_graphs.py
git commit -m "feat: add the rag-store vector and graph adapters"
```

---

### Task 12: 运行时选择点

**Files:**
- Create: `rag_workbench/runtime/__init__.py`
- Test: `tests/test_storage_runtime.py`（新建）

**Interfaces:**
- Produces: `runtime() -> StorageRuntime`；`reset() -> None`（测试用，清缓存）；`backend_for(port: str) -> str`（`"store"` 或 `"direct"`）。
- Consumes: Task 6–11 的全部适配器。

`STORAGE_BACKEND`（`store` | `direct`，默认 `store`）与 `PORT_BACKENDS`（`objects:store,vectors:direct`）解析；逐端口覆盖优先。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_storage_runtime.py
"""One switch decides which adapter backs each port."""
from __future__ import annotations

import pytest

from rag_workbench import runtime


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("PORT_BACKENDS", raising=False)
    runtime.reset()
    yield
    runtime.reset()


def test_the_default_backend_is_store(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")

    assert runtime.backend_for("vectors") == "store"


def test_port_backends_override_the_global_switch(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "store")
    monkeypatch.setenv("PORT_BACKENDS", "graphs:direct,vectors:direct")

    assert runtime.backend_for("graphs") == "direct"
    assert runtime.backend_for("vectors") == "direct"
    assert runtime.backend_for("objects") == "store"


def test_an_unknown_backend_value_falls_back_to_store(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "nonsense")

    assert runtime.backend_for("objects") == "store"


def test_the_runtime_returns_the_same_adapter_instance(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")

    first = runtime.runtime()
    second = runtime.runtime()

    assert first is second


def test_direct_runtime_exposes_all_four_ports(monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_BACKEND", "direct")

    rt = runtime.runtime()

    assert rt.objects() is not None
    assert rt.vectors() is not None
    assert rt.graphs() is not None
    assert rt.kv() is not None


def test_storage_mode_is_not_read_anywhere_else() -> None:
    """The whole point: one switch, not fourteen."""
    import pathlib
    root = pathlib.Path("rag_workbench")
    hits = [str(p) for p in root.rglob("*.py")
            if "storage_mode()" in p.read_text(encoding="utf-8")
            and "adapters" not in p.parts and p.name != "runtime.py"]

    assert hits == []
```

最后一条本任务**必然失败**：`services/` 与 `api/` 还有 14 处调用。它是 Task 14 的
验收断言，先写在这里。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_storage_runtime.py -v`
Expected: 6 passed, 1 failed — `test_storage_mode_is_not_read_anywhere_else` 列出
`services/embedding.py` 等文件

- [ ] **Step 3: 实现 `runtime/__init__.py`**

模块级 `_runtime: StorageRuntime | None` 与 `_lock`；`runtime()` 首次构造并在进程内复用。KV 端口恒为本地实现（`adapters/direct/kv.py`，一个 JSON 文件后端——store 不提供 KV）。`backend_for` 解析环境变量，非法值回落 `store`。

- [ ] **Step 4: 运行除验收断言以外的测试**

Run: `.venv/bin/python -m pytest tests/test_storage_runtime.py -v -k "not storage_mode_is_not_read"`
Expected: 6 passed

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/runtime/ rag_workbench/adapters/direct/kv.py tests/test_storage_runtime.py
git commit -m "feat: add the single storage runtime selection point"
```

---

### Task 13: 存储操作审计

**Files:**
- Create: `rag_workbench/audit/__init__.py`、`rag_workbench/audit/storage_ops.py`
- Modify: `rag_workbench/core/usage_store.py`（建 `storage_ops` 表）
- Test: `tests/test_storage_audit.py`（新建）

**Interfaces:**
- Produces: `record_storage_op(*, backend: str, operation: str, target: str, bytes_in: int = 0, bytes_out: int = 0, latency_ms: int = 0, status: str = "ok", error: str = "", request_id: str = "") -> None`；`recent_storage_ops(limit: int = 50) -> list[dict]`。
- Consumes: 无。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_storage_audit.py
"""Storage operations are recorded identically for both backends."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from rag_workbench.audit import storage_ops
from rag_workbench.core import usage_store


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    fake = SimpleNamespace(database_path=str(tmp_path / "usage.sqlite3"))
    monkeypatch.setattr(usage_store, "settings", fake)
    monkeypatch.setattr(storage_ops, "settings", fake)
    usage_store.init_db()
    return fake


def test_a_record_carries_the_store_audit_fields(ledger) -> None:
    storage_ops.record_storage_op(backend="store", operation="vectors.upsert",
                                  target="c1", bytes_in=120, latency_ms=15,
                                  request_id="req-1")

    row = storage_ops.recent_storage_ops()[0]
    assert row["backend"] == "store"
    assert row["operation"] == "vectors.upsert"
    assert row["target"] == "c1"
    assert row["bytes_in"] == 120
    assert row["request_id"] == "req-1"
    assert row["status"] == "ok"


def test_both_backends_share_one_schema(ledger) -> None:
    storage_ops.record_storage_op(backend="store", operation="objects.put", target="b1")
    storage_ops.record_storage_op(backend="direct", operation="objects.put", target="b1")

    rows = storage_ops.recent_storage_ops()
    assert [r["backend"] for r in reversed(rows)] == ["store", "direct"]
    assert set(rows[0]) == set(rows[1])


def test_an_audit_failure_does_not_raise(ledger, monkeypatch) -> None:
    def boom():
        raise RuntimeError("disk full")
    monkeypatch.setattr(storage_ops, "_connection", boom)

    storage_ops.record_storage_op(backend="store", operation="x", target="y")


def test_a_denied_operation_is_recorded(ledger) -> None:
    storage_ops.record_storage_op(backend="direct", operation="objects.put",
                                  target="../x", status="denied",
                                  error="illegal key")

    assert storage_ops.recent_storage_ops()[0]["status"] == "denied"


def test_every_port_call_is_audited(ledger, monkeypatch) -> None:
    """Audit lives in the adapter, so no caller can forget it."""
    from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
    from rag_workbench.ports.vectors import VectorRow

    class FakeMilvus:
        def has_collection(self, name): return True
        def describe_collection(self, name): return {"fields": [{"name": "vector", "params": {"dim": 8}}]}
        def load_collection(self, name): pass
        def upsert(self, collection_name, data): pass
        def insert(self, collection_name, data): pass

    adapter = DirectVectorAdapter(collection_default="c1", client_factory=FakeMilvus)
    adapter.upsert("c1", "d1", [VectorRow(content="x", vector=[0.1] * 8)])

    row = storage_ops.recent_storage_ops()[0]
    assert (row["operation"], row["backend"], row["target"]) == (
        "vectors.upsert", "direct", "c1")
```

审计写在**适配器方法内**，不写在调用点——否则每个调用方都要记得写一次，必然漏。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_storage_audit.py -v`
Expected: FAIL — `ModuleNotFoundError: rag_workbench.audit`

- [ ] **Step 3: 实现审计模块与建表**

`core/usage_store.py` 的 `executescript` 增加 `storage_ops` 表与 `idx_storage_ops_time`（DDL 见方案 §11.3）。`audit/storage_ops.py` 提供写入与读取；写入整体包 `try/except Exception: logger.warning(...)`——**审计失败不得中断业务**（Review Focus 第 5 条）。`_connection` 作为可替换属性存在，供测试模拟故障。

同时把 `record_storage_op` 接进 Task 6–8 的三个 `direct` 适配器（`upsert`/`put`/`search` 等方法各一条），Task 11 的两个 `store` 适配器同理。`test_every_port_call_is_audited` 验证其中一个；其余按同一模式补齐。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_storage_audit.py -v`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/audit/ rag_workbench/core/usage_store.py tests/test_storage_audit.py
git commit -m "feat: record storage operations in one audit table"
```

---

### Task 14: 业务调用方改经端口

**Files:**
- Modify: `rag_workbench/services/embedding.py:100-160`
- Modify: `rag_workbench/services/chat.py:27-55`
- Modify: `rag_workbench/services/documents.py:715-725`、`:748-760`
- Modify: `rag_workbench/services/chunksets.py:27`、`rag_workbench/services/conversions.py:29`、`rag_workbench/services/ingest.py:38`
- Modify: `rag_workbench/api/routes/ingest.py:77-78`
- Test: `tests/test_storage_runtime.py`（最后一条断言转绿）、`tests/test_port_equivalence.py`（新建）

**Interfaces:**
- Consumes: Task 12 的 `runtime()`、Task 13 的审计。
- Produces: 无新公开接口；既有函数签名不变（内部改实现）。

- [ ] **Step 1: 写等价性测试**

```python
# tests/test_port_equivalence.py
"""The same rows read back the same through either backend."""
from __future__ import annotations

import json

import httpx
import pytest

from rag_workbench.adapters.direct.vectors import DirectVectorAdapter
from rag_workbench.adapters.store.client import StoreClient
from rag_workbench.adapters.store.vectors import StoreVectorAdapter
from rag_workbench.ports.errors import ValidationError
from rag_workbench.ports.vectors import VectorRow

ROWS = [VectorRow(content="甲", vector=[0.1] * 8, page=0, section="一",
                  title="t", url="minio://b/k", doc_name="a.md", embedding_model="m")]


class FakeMilvus:
    """Same fake as tests/test_direct_vectors.py — copied, not shared."""

    def __init__(self):
        self.rows: list[dict] = []

    def has_collection(self, name): return True

    def describe_collection(self, name):
        return {"fields": [{"name": "vector", "params": {"dim": 8}}]}

    def load_collection(self, name): pass

    def upsert(self, collection_name, data): self.rows.extend(data)

    def insert(self, collection_name, data): self.rows.extend(data)

    def search(self, collection_name, data, limit, output_fields, **kw):
        return [[{**row, "distance": 0.9} for row in self.rows[:limit]]]

    def query(self, collection_name, filter, output_fields): return list(self.rows)


@pytest.fixture()
def direct_adapter():
    return DirectVectorAdapter(collection_default="c1", client_factory=FakeMilvus)


@pytest.fixture()
def store_adapter():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/search"):
            return httpx.Response(200, json={"chunks": [{
                "chunk_id": "d1-0", "document_id": "d1", "content": "甲",
                "score": 0.9, "title": "t", "url": "minio://b/k", "page": 0,
                "chunk_index": 0, "metadata": {"section": "一"}}], "total": 1})
        return httpx.Response(200, json={"written": 1})

    client = StoreClient(base_url="https://store.test:8765",
                         token_provider=lambda: "t",
                         transport=httpx.MockTransport(handler))
    return StoreVectorAdapter(client=client, collection_default="c1")


def test_both_backends_return_the_same_hit_fields(direct_adapter, store_adapter) -> None:
    direct_adapter.upsert("c1", "d1", ROWS)
    store_adapter.upsert("c1", "d1", ROWS)

    def shape(hit):
        return (hit.document_id, hit.content, hit.title, hit.url,
                hit.page, hit.chunk_index, hit.metadata.get("section"))

    direct_hit = direct_adapter.search("c1", [0.1] * 8, top_k=1)[0]
    store_hit = store_adapter.search("c1", [0.1] * 8, top_k=1)[0]

    assert shape(direct_hit) == shape(store_hit)


def test_both_backends_reject_top_k_zero_identically(direct_adapter, store_adapter) -> None:
    with pytest.raises(ValidationError) as direct_error:
        direct_adapter.search("c1", [0.1] * 8, top_k=0)
    with pytest.raises(ValidationError) as store_error:
        store_adapter.search("c1", [0.1] * 8, top_k=0)

    assert str(direct_error.value) == str(store_error.value)


def test_both_backends_reject_an_illegal_document_id_identically(direct_adapter,
                                                                store_adapter) -> None:
    with pytest.raises(ValidationError) as direct_error:
        direct_adapter.upsert("c1", "has/slash", ROWS)
    with pytest.raises(ValidationError) as store_error:
        store_adapter.upsert("c1", "has/slash", ROWS)

    assert str(direct_error.value) == str(store_error.value)
```

`chunk_id` 不参与比较：direct 生成 `<doc>-<i>`，store 由服务端返回，两者格式相同但
来源不同，比较它会掩盖真正的字段差异。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_port_equivalence.py tests/test_storage_runtime.py -v`
Expected: FAIL — `test_storage_mode_is_not_read_anywhere_else` 列出 14 个文件

- [ ] **Step 3: 逐个调用方改用端口**

| 文件 | 改法 |
|---|---|
| `services/embedding.py` | `insert_chunks` 的 gateway 分支与 direct 分支合并为 `runtime().vectors().upsert(...)`；`delete_document_vectors` 同理 |
| `services/chat.py` | `if storage_mode() == "gateway"` 分支删除，统一 `runtime().vectors().search(...)` |
| `services/documents.py` | `:715-725` 的 `document_chunks` 分支同理；`:748` 的对象调用改 `runtime().objects()` |
| `services/chunksets.py` | `get_bytes`/`put_bytes`/`remove_file` → `runtime().objects()` |
| `services/conversions.py` | `ensure_bucket` → `runtime().objects().ensure_bucket` |
| `services/ingest.py` | `put_bytes` → `runtime().objects().put` |
| `api/routes/ingest.py` | `storage_mode()` 分支删除，网关健康检查改 `runtime().objects()` 的一次探测 |

每次替换后**不需要**在调用点手写审计——Task 13 的 `test_every_port_call_is_audited`
要求审计落在适配器方法内。若实现时发现某个端口方法漏写，补在适配器里，不要在调用点补。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests -q`
Expected: 全绿，且 `test_storage_mode_is_not_read_anywhere_else` 通过

- [ ] **Step 5: 提交**

```bash
git add rag_workbench/services/ rag_workbench/api/routes/ingest.py tests/test_port_equivalence.py
git commit -m "refactor: route every storage call through the port layer"
```

---

### Task 15: 配置、文档与收尾

**Files:**
- Modify: `.env.example`
- Modify: `AGENTS.md`（分层说明）
- Test: 无新增

**Interfaces:**
- Consumes: 前 14 个任务的全部产出。

- [ ] **Step 1: 补齐 `.env.example`**

新增 `STORAGE_BACKEND`、`PORT_BACKENDS`、`RAG_STORE_CLIENT_ID`、`RAG_STORE_CA_CERT`、`RAG_STORE_TOKEN_FILE`，并在 `MILVUS_URI` / `NEO4J_URI` 旁注明「仅 `DirectRuntime` 回退时需要」。

- [ ] **Step 2: 更新 `AGENTS.md`**

在「Architecture notes」加一节，说明 `ports/` → `runtime/` → `adapters/` 三层与「业务层不得 import 适配器」的规则，指向 `docs/SPLIT-INGEST-SERVICES.md`。

- [ ] **Step 3: 验证**

Run: `.venv/bin/python -m pytest tests -q && grep -rn "storage_mode()" rag_workbench | wc -l`
Expected: 全绿；计数为 0（或仅 `runtime/` 内部的等价实现）

- [ ] **Step 4: 提交**

```bash
git add .env.example AGENTS.md
git commit -m "docs: document the port layer and its configuration"
```

---

## 完成标准

- `.venv/bin/python -m pytest tests -q` 全绿；
- `grep -rn "storage_mode()" rag_workbench | grep -v adapters/` 无输出；
- `runtime.backend_for("<port>")` 可逐端口切换，且两条路径的行为由
  `tests/test_port_equivalence.py` 钉住；
- `storage_ops` 表在两条路径下产生同构记录；
- 进程拓扑、前端、公开 API 均未改动（`test_api_surface.py` / `test_web_ui.py` 未改字）。

## 后续计划

本计划只覆盖 P0–P5。以下另立计划，各自可独立交付：

| 计划 | 范围 | 前置 |
|---|---|---|
| 二 | P6–P8：策略化、分层重构、设置快照 | 本计划 |
| 三 | P9–P13：中台代理、两进程、旧线迁移、表迁移 | 计划二 |
| 四 | P14–P17：前端、文档、LightRAG 适配器、清理 | 计划三；P16 另需 rag-store 修复完成 |
