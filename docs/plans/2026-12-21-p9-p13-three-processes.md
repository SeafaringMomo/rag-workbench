# 切分/入库拆分 — 计划三：三进程与中台代理（P9–P13）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把已分层的一个进程拆成三个：中台（控制面，`:1579`）、`rag-split`（`:8101`）、`rag-ingest`（`:8102`）。中台只做目录、设置、代理与聚合；切分与入库各在自己的进程里运行。

**Architecture:** 中台用 `proxy/` 下的两个 httpx 客户端调用两个服务的 `/v1`；服务完成后回调中台的 `/internal/documents/{id}/state`。任务账本一分为三（中台 `usage.sqlite3`、`data/split.sqlite3`、`data/ingest.sqlite3`），`/api/jobs` 并行扇出三方并合并。旧线（`/api/documents` 等）改为调用 `rag-ingest` 的 `/v1/index/text`。

**Tech Stack:** Python 3.12、FastAPI、httpx、uvicorn、SQLite（标准库）、pytest。

**Spec:** `docs/SPLIT-INGEST-SERVICES.md`（§3 目标结构、§5 接口契约、§6 设置快照、§8 状态机、§12 P9–P13）；前置计划 `docs/plans/2026-12-21-p6-p8-strategies-and-layers.md`（必须先完成）。

## Global Constraints

- Python 3.12；`from rag_workbench...` 绝对导入；`logging` 而非 `print`；注释与日志用英文。
- 每个任务结束时 `.venv/bin/python -m pytest tests -q` 全绿（前置计划完成后重新记录基线）。
- 三个进程同一代码树、同一 `.venv`、同一 `.env`；切分与入库必须使用同一 LightRAG 与 tiktoken 版本，否则下载切片与索引边界不一致。
- `tests/test_api_surface.py` 与 `tests/test_web_ui.py` **不得修改**——它们证明公开接口面未变。
- 服务间调用携带 `X-Service-Token`；`SERVICE_TOKEN` 为空时仅允许回环（纵深防御，不是认证体系）。
- 回调接口只 UPDATE 不 INSERT：影响 0 行返回 `204`，避免迟到回调复活用户已删除的行。
- `SERVICE_CALL_TIMEOUT` 默认 1800 秒（旧线同步入库是阻塞调用）。
- `STALE_TASK_SECONDS` 默认 3600：超过该时长仍在 `running` 的任务判定为状态未确认。
- 新增配置项同步写入 `.env.example`。
- 提交信息英文，遵循 `feat:` / `fix:` / `refactor:` / `test:` / `chore:` 前缀。

## Review Focus

1. **服务不可用时中台不挂起**：任一服务下线，对应页面返回可读错误而非超时；`/api/jobs` 返回其余部分并带 `unavailable`。
2. **迟到的回调不复活已删除的行**：用户删除文档后才到达的回调必须返回 `204` 且不重建行。
3. **交接包完整性**：篡改任意一个字节后入库必须失败并报告文件名；缺失 `artifacts.json` 的旧暂存目录仍可入库。
4. **任务 id 前缀路由**：`sp_` / `qa_` → split，`in_` → ingest，其余 → 中台；无法识别的 id 返回 404 而不是猜。
5. **中台进程内不出现策略实例**：旧线迁移后，上传/重切/删除三个动作全部完成后，中台进程不应构造任何 LightRAG 引擎或持有存储连接。

---

### Task 1: 服务间调用客户端

**Files:**
- Create: `rag_workbench/proxy/__init__.py`、`rag_workbench/proxy/client.py`
- Modify: `rag_workbench/config.py`（`service_token`、`service_call_timeout`、`split_service_url`、`ingest_service_url`）
- Modify: `.env.example`
- Test: `tests/test_proxy_client.py`（新建）

**Interfaces:**
- Produces: `ServiceClient(base_url, token, timeout)`，方法 `request(method, path, **kw) -> dict`、`healthy() -> bool`；`ServiceError`（带 `status` 与可读 `message`）；`split_client()` / `ingest_client()`。
- Consumes: 无。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_proxy_client.py
"""A service call fails readably, never by timing out the request thread."""
from __future__ import annotations

import httpx
import pytest

from rag_workbench.proxy.client import ServiceClient, ServiceError


def make(handler):
    return ServiceClient(base_url="http://split.test:8101", token="t",
                         timeout=5, transport=httpx.MockTransport(handler))


def test_the_service_token_travels_as_a_header() -> None:
    seen: list[str] = []

    def handler(request):
        seen.append(request.headers.get("x-service-token", ""))
        return httpx.Response(200, json={"ok": True})

    make(handler).request("GET", "/v1/healthz")

    assert seen == ["t"]


def test_a_5xx_becomes_a_readable_error() -> None:
    def handler(request):
        return httpx.Response(503, json={"detail": "index store unavailable"})

    with pytest.raises(ServiceError, match="index store unavailable") as exc:
        make(handler).request("GET", "/v1/status")

    assert exc.value.status == 503


def test_a_connection_refusal_names_the_service() -> None:
    def handler(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ServiceError, match="rag-split"):
        make(handler).request("GET", "/v1/healthz")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_proxy_client.py -q`
Expected: `ModuleNotFoundError: No module named 'rag_workbench.proxy'`

- [ ] **Step 3: 实现**

`ServiceClient` 的名字来自构造参数 `name`（默认由 base_url 推导），用于错误消息。连接错误、超时、5xx 全部转为 `ServiceError`，`status` 对连接错误为 `None`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_proxy_client.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: add the inter-service client with readable failures"
```

---

### Task 2: 任务账本拆分

**Files:**
- Create: `rag_workbench/core/ledger.py`（可复用的 `connection()`/`init_db()`，参数化数据库路径）
- Modify: `rag_workbench/core/usage_store.py`（改为使用 `ledger`，中台仍写 `usage.sqlite3`）
- Test: 扩展 `tests/test_usage_domain.py`

**Interfaces:**
- Produces: `ledger.connection(path)`、`ledger.init_db(path)`、`ledger.configure(path)`；`usage_store` 保留现有函数名，路径来自配置。
- Consumes: 无。

- [ ] **Step 1: 写失败测试**

```python
def test_two_ledgers_do_not_share_tables(tmp_path) -> None:
    """The split service's jobs must not appear in the control plane's list."""
    from rag_workbench.core import ledger

    a = str(tmp_path / "a.sqlite3")
    b = str(tmp_path / "b.sqlite3")
    ledger.init_db(a)
    ledger.init_db(b)
    with ledger.connection(a) as db:
        db.execute("INSERT INTO jobs(id,kind,status,params,result,created_at,updated_at)"
                   " VALUES('j1','split','queued','{}','{}','t','t')")
    with ledger.connection(b) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_usage_domain.py -q -k two_ledgers`
Expected: FAIL —— `ModuleNotFoundError`

- [ ] **Step 3: 实现**

把 `usage_store.connection()` 的表创建与迁移逻辑抽到 `ledger.py`，`connection(path)` 接收显式路径；`usage_store.connection()` 变为 `ledger.connection(settings.database_path)`。所有既有测试必须仍通过——这是纯重构。

- [ ] **Step 4: 运行全量测试确认通过**

Run: `.venv/bin/python -m pytest tests -q`
Expected: 全绿，用例数不变。

- [ ] **Step 5: 提交**

```bash
git commit -m "refactor: parameterise the ledger so each service owns one"
```

---

### Task 3: 中台内部回调接口

**Files:**
- Create: `rag_workbench/api/routes/internal.py`
- Modify: `rag_workbench/api/app.py`（注册路由）
- Modify: `tests/test_api_surface.py`（登记新路由）
- Test: `tests/test_internal_callbacks.py`（新建）

**Interfaces:**
- Produces: `POST /internal/documents/{doc_id}/state`，负载见 §5.3；`204` 表示行不存在（不插入）。
- Consumes: `core/usage_store.py` 的 `documents` 表。

- [ ] **Step 1: 写失败测试**

```python
def test_a_late_callback_does_not_resurrect_a_deleted_row(client) -> None:
    """The user may delete a document while an ingest is still finishing."""
    body = {"status": "chunked", "chunks": 12, "chunker": "fixed",
            "staged_at": "2026-12-21T08:00:00Z", "job_id": "sp_1"}

    response = client.post("/internal/documents/gone/state", json=body)

    assert response.status_code == 204
    assert client.get("/api/documents").json() == []


def test_a_callback_updates_an_existing_row(client, staged_doc) -> None:
    client.post(f"/internal/documents/{staged_doc}/state",
                json={"status": "chunked", "chunks": 3, "staged_at": "2026-12-21T08:00:00Z"})

    rows = client.get("/api/documents").json()
    assert rows[0]["chunks"] == 3
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_internal_callbacks.py -q`
Expected: FAIL —— 404

- [ ] **Step 3: 实现**

只列 UPDATE 的字段白名单（`status`、`chunks`、`chunker`、`parse_engine`、`qa_pairs`、`staged_at`、`ingest_profile`、`milvus_database`、`neo4j_database`、`collection_name`、`error`、`state_updated_at`）。未知字段忽略并记 warning。校验 `X-Service-Token`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_internal_callbacks.py tests/test_api_surface.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: accept document state callbacks from the two services"
```

---

### Task 4: `/api/jobs` 扇出聚合

**Files:**
- Create: `rag_workbench/proxy/jobs.py`
- Modify: `rag_workbench/api/routes/split.py`（`/api/jobs`、`/api/jobs/{id}` 换源）
- Test: `tests/test_jobs_fanout.py`（新建）

**Interfaces:**
- Produces: `aggregate(kind, limit) -> dict`，返回 `{"jobs": [...], "unavailable": [...]}`；`route_by_prefix(job_id) -> str`（`"split"` / `"ingest"` / `"control"`）。
- Consumes: Task 1 的客户端。

- [ ] **Step 1: 写失败测试**

```python
def test_one_service_down_still_returns_the_others(monkeypatch) -> None:
    from rag_workbench.proxy import jobs as fanout

    monkeypatch.setattr(fanout, "_fetch_split", lambda kind, limit: (_ for _ in ()).throw(
        fanout.ServiceError("rag-split unreachable")))
    monkeypatch.setattr(fanout, "_fetch_ingest", lambda kind, limit: [{"id": "in_1"}])
    monkeypatch.setattr(fanout, "_fetch_control", lambda kind, limit: [{"id": "c1"}])

    result = fanout.aggregate(None, 10)

    assert [job["id"] for job in result["jobs"]] == ["in_1", "c1"]
    assert result["unavailable"] == ["split"]


def test_a_job_id_routes_by_its_prefix() -> None:
    from rag_workbench.proxy.jobs import route_by_prefix

    assert route_by_prefix("sp_1") == "split"
    assert route_by_prefix("qa_1") == "split"
    assert route_by_prefix("in_1") == "ingest"
    assert route_by_prefix("abc") == "control"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_jobs_fanout.py -q`
Expected: FAIL —— 模块不存在

- [ ] **Step 3: 实现**

三个取数函数并行（`asyncio.gather`，各自 `to_thread`），按 `created_at` 倒序合并后截断。前缀无法识别 → 404。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_jobs_fanout.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: fan /api/jobs out to the two services"
```

---

### Task 5: `rag-split` 进程

**Files:**
- Create: `rag_workbench/apps/__init__.py`、`rag_workbench/apps/split_app.py`
- Create: `rag_workbench/split_plane/routes.py`、`rag_workbench/split_plane/jobs.py`
- Modify: `pyproject.toml`（`rag-split` 入口）
- Test: `tests/test_split_app.py`（新建）

**Interfaces:**
- Produces: 端口 8101 上的 `/v1/*`（§5.1）；启动时把遗留 `running` 任务标为失败并重发回调。
- Consumes: Task 2 的 `ledger`、Task 3 的回调契约。

- [ ] **Step 1: 写失败测试**

```python
def test_the_split_service_survives_storage_being_down(monkeypatch, client) -> None:
    """Splitting must not touch Milvus, MinIO or Neo4j at all."""
    from rag_workbench import runtime

    def boom():
        raise AssertionError("the split service must not reach storage")

    monkeypatch.setattr(runtime, "runtime", boom)

    assert client.get("/v1/healthz").json()["status"] == "ok"


def test_a_restart_fails_orphaned_running_jobs(split_ledger) -> None:
    from rag_workbench.apps import split_app

    split_app.recover_orphans()

    assert split_service_jobs()[0]["status"] == "failed"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_split_app.py -q`
Expected: FAIL —— 模块不存在

- [ ] **Step 3: 实现**

`split_app.py` 装配一个精简 FastAPI（不挂 WebUI、不挂中台路由），复用 `split_plane` 的服务函数。路由层与中台的 `routes/split.py` 保持相同的请求/响应字段。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_split_app.py -q`
Expected: 全绿。

- [ ] **Step 5: 手工验证**

```bash
.venv/bin/python -m rag_workbench.apps.split_app &
curl -s localhost:8101/v1/healthz
```

Expected: `{"status":"ok"}`；此时 Milvus/Neo4j 全部下线也不影响。

- [ ] **Step 6: 提交**

```bash
git commit -m "feat: run the split plane as its own process"
```

---

### Task 6: `rag-ingest` 进程与交接包

**Files:**
- Create: `rag_workbench/apps/ingest_app.py`
- Create: `rag_workbench/ingest_plane/routes.py`、`rag_workbench/ingest_plane/jobs.py`、`rag_workbench/ingest_plane/prefetch.py`
- Create: `rag_workbench/split_plane/artifacts.py`（生成并校验 `artifacts.json`）
- Modify: `pyproject.toml`（`rag-ingest` 入口）
- Test: `tests/test_ingest_app.py`、`tests/test_handoff_package.py`（新建）

**Interfaces:**
- Produces: 端口 8102 上的 `/v1/*`（§5.2）；交接包 `GET /v1/documents/{id}/chunkset.zip`；`prefetch.fetch(doc_id) -> Path`（校验 sha256）。
- Consumes: Task 5 的交接包端点。

- [ ] **Step 1: 写失败测试**

```python
def test_a_tampered_handoff_package_is_refused(package) -> None:
    """One changed byte must fail before anything is written to a store."""
    from rag_workbench.ingest_plane import prefetch

    package.corrupt("chunks.jsonl")

    with pytest.raises(prefetch.HandoffError, match="chunks.jsonl"):
        prefetch.verify(package.path)


def test_a_package_without_artifacts_json_still_ingests(package) -> None:
    """A staging directory written before this version has no artifact hashes."""
    package.remove("artifacts.json")

    prefetch.verify(package.path)  # warns, does not raise
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_handoff_package.py -q`
Expected: FAIL —— 模块不存在

- [ ] **Step 3: 实现**

`artifacts.json` 在 `staging.save_chunkset` 写入时生成，不在下载时计算（§5.4）。校验在解包之后、构造策略之前。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_handoff_package.py tests/test_ingest_app.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: run ingest as its own process with a verified handoff package"
```

---

### Task 7: 中台改为代理

**Files:**
- Modify: `rag_workbench/api/routes/split.py`、`rag_workbench/api/routes/ingest.py`
- Modify: `rag_workbench/api/routes/chat.py`、`rag_workbench/api/routes/graph.py`（换源为 ingest）
- Test: 扩展 `tests/test_split_ingest_routes.py`

**Interfaces:**
- Produces: 中台路由的公开契约不变，内部改为 `split_client()` / `ingest_client()` 调用；创建行、回滚、`ingesting` 置位按 §5.3 的规则。
- Consumes: Task 1、4、5、6。

- [ ] **Step 1: 写失败测试**

```python
def test_a_down_split_service_answers_502_not_a_timeout(client, monkeypatch) -> None:
    from rag_workbench.proxy.client import ServiceError
    from rag_workbench.api.routes import split as split_routes

    def boom(*a, **k):
        raise ServiceError("rag-split unreachable")

    monkeypatch.setattr(split_routes, "split_client", lambda: SimpleNamespace(
        request=boom))

    response = client.post("/api/split/jobs", files={"file": ("a.md", b"x")})

    assert response.status_code == 502
    assert "rag-split" in response.json()["detail"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_split_ingest_routes.py -q -k down_split_service`
Expected: FAIL —— 路由仍在本进程执行

- [ ] **Step 3: 实现换源**

保留既有请求/响应字段与状态码；`/v1/jobs` 返回 4xx 时删除创建的行，5xx 或超时保留并置 `split_failed`。

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_split_ingest_routes.py tests/test_api_surface.py -q`
Expected: 全绿。

- [ ] **Step 5: 提交**

```bash
git commit -m "refactor: make the control plane a proxy over the two services"
```

---

### Task 8: 旧线迁移与 documents 表

**Files:**
- Modify: `rag_workbench/services/documents.py`（`_ingest_lightrag`、`_reindex_lightrag`、`materialize` 的 lightrag 分支）
- Modify: `rag_workbench/services/conversions.py:217`（删除改为 `DELETE /v1/documents/{id}`）
- Modify: `rag_workbench/api/runtime.py`（移除 `ingest.shutdown_pool()`、`lightrag_engine.shutdown_engine()`）
- Modify: `rag_workbench/core/usage_store.py`（`staged_at`、`state_updated_at`）
- Create: `rag_workbench/core/reconcile.py`
- Test: 扩展 `tests/test_engine_isolation.py`、`tests/test_ingest_targets.py`

**Interfaces:**
- Produces: 旧线四个动作全部经 `/v1`；`documents` 表新增两列并为既有 `chunked` 行回填；中台启动时对齐终态。
- Consumes: Task 6、7。

- [ ] **Step 1: 写失败测试**

```python
def test_the_control_plane_builds_no_lightrag_engine(monkeypatch) -> None:
    """After the migration the control plane only proxies."""
    from rag_workbench.services import lightrag_engine

    def boom(*a, **k):
        raise AssertionError("the control plane must not construct an engine")

    monkeypatch.setattr(lightrag_engine.LightRAGEngine, "__init__", boom)

    run_the_old_line_upload()  # 经 /api/documents，engine=lightrag

    # 到达这里是成功：没有构造引擎。


def test_a_staged_at_backfill_keeps_existing_rows_in_the_pick_list(client, legacy_row) -> None:
    rows = client.get("/api/ingest/documents").json()["documents"]
    assert [row["id"] for row in rows] == [legacy_row]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_engine_isolation.py -q -k builds_no_lightrag`
Expected: FAIL —— 仍在本进程构造引擎

- [ ] **Step 3: 实现**

`staged_at` 回填用 `PRAGMA user_version` 一次性执行；`reconcile.py` 在中台启动时读两个服务的终态并更新本表，超时行标 `unconfirmed`。

- [ ] **Step 4: 运行全量测试确认通过**

Run: `.venv/bin/python -m pytest tests -q`
Expected: 全绿。

- [ ] **Step 5: 验收**

```bash
grep -rn "get_pool\|query_engine" rag_workbench/api | wc -l
```
Expected: `0`

- [ ] **Step 6: 提交**

```bash
git commit -m "refactor: route the legacy line through the ingest service"
```

---

### Task 9: 三进程文档与启动脚本

**Files:**
- Modify: `README.md`、`README.en.md`（三进程启动、端口、`.env` 新增项）
- Modify: `AGENTS.md`（拓扑与依赖规则）
- Modify: `docs/PIPELINE-DOCX.md`（拓扑图）
- Modify: `.env.example`（`SERVICE_TOKEN`、`SERVICE_CALL_TIMEOUT`、`STALE_TASK_SECONDS`、`SPLIT_SERVICE_URL`、`INGEST_SERVICE_URL`）

- [ ] **Step 1: 更新文档**

写明「三个进程由同一代码树、同一 `.venv`、同一 `.env` 启动」，以及「切分与入库必须同版本，否则边界不一致」。

- [ ] **Step 2: 手工三进程验证**

```bash
.venv/bin/python -m rag_workbench.apps.split_app &
.venv/bin/python -m rag_workbench.apps.ingest_app &
.venv/bin/python app.py &
curl -s localhost:1579/api/jobs | head
```
Expected: 三个进程都起来，`/api/jobs` 合并三方结果。

- [ ] **Step 3: 提交**

```bash
git commit -m "docs: describe the three-process deployment"
```

---

## 完成标准

- `.venv/bin/python -m pytest tests -q` 全绿；
- `tests/test_api_surface.py` 与 `tests/test_web_ui.py` 未改字通过；
- 三个进程可独立启动，任一服务下线时中台返回可读错误；
- `grep -rn "get_pool\|query_engine" rag_workbench/api` 返回 0；
- 旧线上传、重切、删除各执行一次，中台进程内不构造策略实例；
- 篡改交接包一个字节后入库失败并报告文件名。

## 后续计划

| 计划 | 范围 | 前置 |
|---|---|---|
| 四 | P14–P17：前端余项、文档、LightRAG 适配器、清理 | 本计划；P16 需 rag-store 修复 |
