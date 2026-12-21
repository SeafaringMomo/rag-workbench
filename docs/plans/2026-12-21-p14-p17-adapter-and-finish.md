# 切分/入库拆分 — 计划四：LightRAG 适配器与收尾（P14–P17）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 LightRAG 的向量与图谱也经存储端口层写入（自包含 httpx 适配器，放在 vendored 树内），补齐前端余项，并清掉迁移期的临时开关。

**Architecture:** 在 `LightRAG/lightrag/kg/` 下新增三个文件：一个单体 httpx 客户端、两个存储实现（`RestVectorDBStorage` 8 个抽象方法、`RestGraphStorage` 18 个抽象方法 + 3 个批量方法覆盖）、一个注册模块。适配器不 import 平台代码，只依赖 `httpx` 与 rago-store 的 `/v1`。平台侧通过 `vector_db_storage_cls_kwargs` 注入审计头，任务结束后对账。

**Tech Stack:** Python 3.12、httpx、pytest；LightRAG（vendored，MIT）。

**Spec:** `docs/SPLIT-INGEST-SERVICES.md`（§10.4–10.6 rag-store 约束、自包含适配器、可审计性；§12 P14–P17）；前置计划 `docs/plans/2026-12-21-p9-p13-three-processes.md`。

## Global Constraints

- Python 3.12；`from rag_workbench...` 绝对导入（**适配器文件除外**——它们在 vendored 树内，不得 import 平台代码）；`logging` 而非 `print`；注释与日志用英文。
- 每个任务结束时 `.venv/bin/python -m pytest tests -q` 全绿。
- **适配器自包含**：`LightRAG/lightrag/kg/rest_store_*.py` 不得出现 `from rag_workbench` 或 `import rag_workbench`；这是「vendored 树与平台无循环依赖」的判据。
- **注册必须两处都写**：只写 `STORAGES` 会让 `verify_storage_implementation` 抛错；还必须追加到 `STORAGE_IMPLEMENTATIONS["<type>"]["implementations"]`。
- 适配器请求携带 `X-Rag-Doc-Id` / `X-Rag-Job-Id` / `X-Rag-Trace`，使 rag-store 审计表可按文档过滤。
- 三个批量方法（`get_nodes_batch`、`node_degrees_batch`、`get_edges_batch`）必须覆盖；默认实现逐项调用，一次检索约 80–120 次往返。
- `tests/test_api_surface.py` 与 `tests/test_web_ui.py` 不得修改。
- 新增配置项同步写入 `.env.example`。
- 提交信息英文，遵循 `feat:` / `fix:` / `refactor:` / `test:` / `chore:` 前缀。

## Review Focus

1. **适配器与平台无循环依赖**：vendored 树里不出现任何 `rag_workbench` 引用——否则打包成轮子时会反向依赖平台。
2. **`verify_storage_implementation` 通过**：只注册 `STORAGES` 不够，白名单也必须追加；否则 LightRAG 在构造阶段直接拒绝。
3. **检索往返数**：批量方法覆盖后，一次检索的 HTTP 往返 ≤ 5；不覆盖会退化到 80–120 次。
4. **审计可追溯**：rag-store 审计表能按 `doc_id` 过滤到某次入库的全部请求；任务结束有汇总行。
5. **读回对账**：入库后读回的 chunks 与 `chunks.jsonl` 逐条相等；不等时记 `status=mismatch` 而不是静默通过。

---

### Task 1: 自包含 HTTP 客户端

**Files:**
- Create: `LightRAG/lightrag/kg/rest_store_client.py`
- Test: `tests/test_rest_store_client.py`（新建）

**Interfaces:**
- Produces: `RestStoreClient(base_url, token_provider, *, verify, timeout)`，方法 `get/post/put/delete(path, **kw) -> dict`；`RestStoreError(status, message, detail)`；模块常量 `HEADER_DOC_ID = "X-Rag-Doc-Id"` 等。
- Consumes: 仅 `httpx`、标准库。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_rest_store_client.py
"""The adapter client is self-contained: no platform imports, no shared code."""
from __future__ import annotations

import pathlib

import httpx
import pytest


def test_the_adapter_tree_imports_no_platform_code() -> None:
    """A vendored tree that imported rag_workbench could not ship as a wheel."""
    root = pathlib.Path("LightRAG/lightrag/kg")
    hits = [str(p) for p in root.glob("rest_store_*.py")
            if "rag_workbench" in p.read_text()]
    assert hits == []


def test_a_401_refreshes_once_and_retries() -> None:
    from lightrag.kg.rest_store_client import RestStoreClient

    tokens = {"value": "old"}
    calls: list[str] = []

    def handler(request):
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"ok": True})

    def refresh() -> str:
        tokens["value"] = "new"
        return tokens["value"]

    client = RestStoreClient(base_url="https://store.test:8765",
                             token_provider=lambda: tokens["value"],
                             refresh=refresh,
                             transport=httpx.MockTransport(handler))

    assert client.get("/v1/health") == {"ok": True}
    assert calls == ["Bearer old", "Bearer new"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_rest_store_client.py -q`
Expected: `ModuleNotFoundError: lightrag.kg.rest_store_client`

- [ ] **Step 3: 实现**

TLS 用 `ssl.create_default_context(cafile=...)`（httpx 已弃用直接传路径）；刷新 token 用可调用对象，不在客户端内持久化——持久化属于平台（`TokenStore`）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_rest_store_client.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: add the self-contained store client for the vendored tree"
```

---

### Task 2: `RestVectorDBStorage`

**Files:**
- Create: `LightRAG/lightrag/kg/rest_store_impl.py`
- Test: `tests/test_rest_vector_storage.py`（新建）

**Interfaces:**
- Produces: `RestVectorDBStorage`（继承 `BaseVectorStorage`），实现 `query`、`upsert`、`delete_entity`、`delete_entity_relation`、`get_by_id`、`get_by_ids`、`delete`、`get_vectors_by_ids`；属性 `counters: dict[str, int]`。
- Consumes: Task 1。

- [ ] **Step 1: 写失败测试**

```python
def test_upsert_and_query_round_trip(stub_store) -> None:
    from lightrag.kg.rest_store_impl import RestVectorDBStorage

    storage = RestVectorDBStorage(namespace="entities", workspace="lightrag",
                                  global_config=stub_store.config)
    asyncio.run(storage.upsert({"e1": {"content": "甲", "entity_name": "E1"}}))
    rows = asyncio.run(storage.query("甲", top_k=3))

    assert rows[0]["entity_name"] == "E1"
    assert storage.counters["upsert"] == 1


def test_delete_entity_relation_filters_rather_than_reading_every_row(stub_store) -> None:
    """Per-row reads would be one HTTP call per entity; the filter is one."""
    storage = RestVectorDBStorage(namespace="entities", workspace="lightrag",
                                  global_config=stub_store.config)

    asyncio.run(storage.delete_entity_relation("E1"))

    assert stub_store.calls == [("DELETE", "/v1/vector/chunks")]


def test_all_eight_abstract_methods_are_implemented() -> None:
    from lightrag.base import BaseVectorStorage
    from lightrag.kg.rest_store_impl import RestVectorDBStorage

    assert not getattr(RestVectorDBStorage, "__abstractmethods__", set())
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_rest_vector_storage.py -q`
Expected: FAIL —— 类不存在

- [ ] **Step 3: 实现**

命名空间映射：`entities` / `relationships` / `chunks` → rag-store 的三个 collection。`query` 返回 LightRAG 期望的 `list[dict]`（含 `id`、`distance`、`created_at` 及各字段）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_rest_vector_storage.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: back LightRAG's vector storage with the store's REST API"
```

---

### Task 3: `RestGraphStorage` 与批量覆盖

**Files:**
- Modify: `LightRAG/lightrag/kg/rest_store_impl.py`
- Test: `tests/test_rest_graph_storage.py`（新建）

**Interfaces:**
- Produces: `RestGraphStorage`（继承 `BaseGraphStorage`），实现 18 个抽象方法，覆盖 `get_nodes_batch`、`node_degrees_batch`、`get_edges_batch`。
- Consumes: Task 1、2。

- [ ] **Step 1: 写失败测试**

```python
def test_all_eighteen_abstract_methods_are_implemented() -> None:
    from lightrag.kg.rest_store_impl import RestGraphStorage

    assert not getattr(RestGraphStorage, "__abstractmethods__", set())


def test_a_retrieval_uses_a_bounded_number_of_http_calls(stub_store) -> None:
    """The default batch implementations call items one at a time: 80-120 round trips."""
    from lightrag.kg.rest_store_impl import RestGraphStorage

    storage = RestGraphStorage(namespace="chunk_entity_relation",
                               workspace="lightrag", global_config=stub_store.config)
    asyncio.run(storage.get_nodes_batch(["A", "B", "C", "D", "E"]))

    assert len(stub_store.calls) == 1
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_rest_graph_storage.py -q`
Expected: FAIL —— 类不存在

- [ ] **Step 3: 实现**

无向边语义：`upsert_edge` 两端按字典序规范化；`delete_edge` 用 `DELETE /v1/graph/edges?source=&target=`。批量方法各自一次请求，服务端不支持时才回退逐项。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_rest_graph_storage.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: back LightRAG's graph storage with the store's REST API"
```

---

### Task 4: 注册与白名单

**Files:**
- Create: `LightRAG/lightrag/kg/rest_store_register.py`
- Modify: `LightRAG/lightrag/kg/__init__.py`（导入注册模块）
- Test: 扩展 `tests/test_rest_graph_storage.py`

**Interfaces:**
- Produces: `register_rest_storages()`，写入 `STORAGES` 并追加 `STORAGE_IMPLEMENTATIONS`。
- Consumes: Task 2、3。

- [ ] **Step 1: 写失败测试**

```python
def test_only_registering_storages_is_not_enough() -> None:
    """`verify_storage_implementation` reads the whitelist, not STORAGES."""
    from lightrag.kg import STORAGES, STORAGE_IMPLEMENTATIONS
    import lightrag.kg.rest_store_register  # noqa: F401 - import side effect

    assert "RestVectorDBStorage" in STORAGES
    names = [item["implementation"] for item in
             STORAGE_IMPLEMENTATIONS["VectorStorage"]["implementations"]]
    assert "RestVectorDBStorage" in names


def test_verification_passes_for_both_custom_names() -> None:
    from lightrag.kg import verify_storage_implementation
    import lightrag.kg.rest_store_register  # noqa: F401

    verify_storage_implementation("VectorStorage", "RestVectorDBStorage")
    verify_storage_implementation("GraphStorage", "RestGraphStorage")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_rest_graph_storage.py -q -k whitelist`
Expected: FAIL —— 白名单里没有这两个名字

- [ ] **Step 3: 实现**

注册在模块导入时执行（LightRAG 按名字查找发生在构造阶段，晚于导入）。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_rest_graph_storage.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: register the REST storages with LightRAG"
```

---

### Task 5: 平台侧注入审计头与对账

**Files:**
- Modify: `rag_workbench/services/lightrag_engine.py`（`start()` 注入 `doc_id`/`job_id`/`trace_id`）
- Modify: `rag_workbench/strategies/lightrag_graph.py`（入库前后写审计、读回对账）
- Modify: `.env.example`（`LIGHTRAG_VECTOR_STORAGE`、`LIGHTRAG_GRAPH_STORAGE`、`PORT_BACKENDS`）
- Test: 扩展 `tests/test_ingest_targets.py`

**Interfaces:**
- Produces: `LIGHTRAG_VECTOR_STORAGE=RestVectorDBStorage`、`LIGHTRAG_GRAPH_STORAGE=RestGraphStorage`；`storage_ops` 每次入库结束一行 `status=verified` 或 `mismatch`。
- Consumes: Task 1–4。

- [ ] **Step 1: 写失败测试**

```python
def test_a_finished_ingest_records_a_reconciliation_row(ledger, staged_doc) -> None:
    from rag_workbench.audit import storage_ops

    run_ingest(staged_doc)

    row = storage_ops.recent_storage_ops(limit=1)[0]
    assert row["operation"] == "vectors.verify"
    assert row["status"] in {"ok", "error"}


def test_a_mismatch_is_recorded_not_swallowed(ledger, staged_doc, monkeypatch) -> None:
    monkeypatch.setattr(strategy, "_read_back", lambda *a: ["different"])

    run_ingest(staged_doc)

    assert "mismatch" in str(storage_ops.recent_storage_ops(limit=1)[0])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py -q -k reconciliation`
Expected: FAIL —— 没有该审计行

- [ ] **Step 3: 实现**

`lightrag_engine.start()` 把三个头的值放进 `vector_db_storage_cls_kwargs`；适配器在每次请求上带出。入库结束后按 `doc_id` 读回 chunks 与 `chunks.jsonl` 比对。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_ingest_targets.py -q`
Expected: 全绿。

- [ ] **Step 5: 手工验证一次真实入库**

切换 `LIGHTRAG_*_STORAGE` 后跑一份文档，确认：`storage_ops` 有汇总行；rag-store 审计可按 `doc_id` 过滤到对应请求。

- [ ] **Step 6: 提交**

```bash
git commit -m "feat: audit and reconcile LightRAG's store traffic"
```

---

### Task 6: 前端余项

**Files:**
- Modify: `webui/src/pages/OverviewPage.tsx`（总量下增加切分/入库两行）
- Modify: `webui/src/pages/SplitPage.tsx`、`IngestPage.tsx`（任务进入终态时 `invalidateQueries(['usage'])`）
- Modify: `webui/src/api/types.ts`（健康报告增加两个服务项）
- Test: 扩展 `webui/src/**/*.test.tsx`

**Interfaces:**
- Consumes: 计划三的 `/api/health`、`/api/jobs` 聚合。

> 侧栏重组、设置页分段、本域 Token 卡片、按域用量表、任务列表「本次 tokens」列已在 2026-12-20 完成，不在本任务范围。

- [ ] **Step 1: 写失败测试**

```tsx
it('shows a non-blocking notice when a service is unavailable', async () => {
  server.use(http.get('/api/jobs', () => HttpResponse.json({
    jobs: [], unavailable: ['split'],
  })))

  render(<SplitPage />)

  expect(await screen.findByText(/切分服务未连接/)).toBeInTheDocument()
})
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd webui && npm test -- --run`
Expected: FAIL —— 没有该提示

- [ ] **Step 3: 实现**

提示用既有的 toast 或行内 hint，不阻塞页面其余部分。任务终态时失效 `['usage']`，使本域卡片立即更新。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd webui && npm test -- --run`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: surface service availability and refresh usage on completion"
```

---

### Task 7: 文档与清理

**Files:**
- Modify: `AGENTS.md`（三层分层、两套存储接入、LightRAG 适配器位置）
- Modify: `README.md`、`README.en.md`（三进程启动、`.env` 新增项）
- Modify: `docs/SPLIT-INGEST-SERVICES.md`（标记 P14–P17 完成）
- Modify: `rag_workbench/runtime/`、`apps/`（删除 `SPLIT_SERVICE_MODE` / `INGEST_SERVICE_MODE`）

**Interfaces:**
- Consumes: 全部前置任务。

- [ ] **Step 1: 删除迁移期开关**

两个开关只在计划三的迁移期用于「同进程 / 分进程」切换；三进程稳定后删除。

- [ ] **Step 2: 验证**

```bash
.venv/bin/python -m pytest tests -q
grep -rn "SPLIT_SERVICE_MODE\|INGEST_SERVICE_MODE" rag_workbench | wc -l
grep -rn "rag_workbench" LightRAG/lightrag/kg/rest_store_*.py | wc -l
cd webui && npm run build
```
Expected: 全绿；两个计数均为 0；构建成功。

- [ ] **Step 3: 提交**

```bash
git commit -m "docs: finish the split/ingest service split"
```

---

## 完成标准

- `.venv/bin/python -m pytest tests -q` 全绿；
- `grep -rn "rag_workbench" LightRAG/lightrag/kg/rest_store_*.py` 返回 0；
- `verify_storage_implementation` 对两个自定义名通过；
- 一次检索的 HTTP 往返 ≤ 5；
- 入库后 `storage_ops` 有一行 `vectors.verify`，`status` 为 `ok` 或 `error`（`mismatch` 时不得静默通过）；
- rag-store 审计可按 `doc_id` 过滤到对应请求；
- `SPLIT_SERVICE_MODE` / `INGEST_SERVICE_MODE` 出现 0 次；
- 前端构建与 vitest 通过。

## 已完成项（不在本计划范围）

| 项 | 完成日期 |
|---|---|
| 侧栏重组、设置页分段 | 2026-12-20 |
| 本域 Token 卡片、按域用量表 | 2026-12-20 |
| 任务列表「本次 tokens」列 | 2026-12-21 |
| 删除 `scripts/slim_lightrag.sh` 及其引用（原 P17） | 2026-12-18 |
| `tests/conftest.py` 的 tiktoken 前置检查 | 2026-12-18 |
