# 切分与入库服务拆分及存储框架化技术方案

| 项 | 内容 |
|---|---|
| 文档版本 | v1.0 |
| 日期 | 2026-12-17 |
| 分支 | `feat/split-ingest-service-split` |
| 状态 | 待评审（评审通过前不实施） |
| 适用范围 | `rag-workbench` 仓库；`rag-store` 网关仅作为外部依赖 |

---

## 1. 背景与范围

本方案覆盖三部分：

1. 切分与入库拆分为独立进程，由中台统一代理与监控；
2. 平台框架化：索引策略可插拔，解除与 `native` / `lightrag` 的直接耦合；
3. 存储接入抽象为两套运行时（直连 / rag-store），两者均经平台端口层校验并产生
   同构审计记录。

---

## 2. 现状基线

以下事实用于确定方案约束，均通过代码阅读或运行验证取得。

| 项 | 观测结果 | 来源 |
|---|---|---|
| 切分侧导入期依赖 | 单独 import `services/split.py` 时 `pymilvus`/`neo4j`/`minio`/`mcp`/LightRAG 存储类均未加载 | `sys.modules` 检查 |
| token 切分依赖 | 仅 `lightrag.chunker` 与 `tiktoken` | 同上 |
| 切分与入库交互方式 | 无进程内对象引用；仅经 `staging` 目录、`documents` 行、`jobs` 表 | 代码阅读 |
| 检索实现位置 | `routes/chat.py:92`、`routes/graph.py:45,59,81` 均经 `lightrag_engine.get_engine()` → `ingest.query_engine()` | 代码阅读 |
| 旧线 LightRAG 分支 | `services/documents.py:328,556,799`、`services/conversions.py:217` 均构造 LightRAG 引擎并打开 `data/lightrag/` | 代码阅读 |
| contextvars 传播 | `ThreadPoolExecutor.submit()` 不传播；`run_coroutine_threadsafe` 与 `asyncio.to_thread` 传播 | 运行验证 |
| 嵌套线程池 | `ai_chunking.py:261`、`qa.py:130` 的内层池丢失外层作用域；`copy_context()` 可修复 | 运行验证 |
| 设置缓存可见性 | `core/runtime_settings.py:80` 为进程内 `lru_cache`，`set_settings` 仅本地 `invalidate()` | 代码阅读 |
| 任务行自愈 | `runtime.recover_stale_conversions()` 仅处理 `conversions`，不处理 `jobs/job_items` | 代码阅读 |
| `documents` 表列 | 无 `staged_at`、无 `state_updated_at` | `core/usage_store.py:103-114` |
| UI 任务列表入口 | `SplitPage`/`IngestPage` 调用 `/api/jobs?kind=…`，`OverviewPage` 调用 `/api/jobs?limit=8` | 前端代码阅读 |
| `ENGINE_*` 分派点 | 30 处，分布于 7 个文件 | `grep -c` |
| `storage_mode()` 分支 | 14 处，含 3 个同名函数各自判定 | `grep` |

---

## 3. 目标结构

### 3.1 部署拓扑

```
                        ┌───────────────────────────────────────────┐
  浏览器 ── :1579 ────▶ │ rag-workbench  中台（控制面）              │
                        │  UI / 目录 documents / 设置 / 账本        │
                        │  /api/split/*  /api/ingest/*  ── 代理 ──┐  │
                        │  /api/chat(lightrag) /api/graph/* ──────┼──┼──▶
                        │  旧线 LightRAG 分支 ────────────────────┼──┼──▶
                        └───────────────────────────────────────────┘  │
                             ▲  /internal/documents/{id}/state（回调）   │
                             │                                          │
        ┌────────────────────┴─────────┐        ┌──────────────────────▼────────┐
        │ rag-split   :8101             │        │ rag-ingest   :8102            │
        │ 解析（MinerU/本地）           │        │ 策略调度 / data/lightrag/     │
        │ 固定 token / AI 语义切分      │        │ MinIO 归档 / 向量+图谱写入    │
        │ 问答对生成                    │◀───────│ 检索（问答 / 图谱）           │
        │ data/staging / data/split.db  │ 拉取   │ data/ingest.db                │
        │ 不访问存储后端                │ chunk- │                               │
        └───────────────────────────────┘ set 包 └───────────────────────────────┘
```

三个进程由同一代码树、同一 `.venv`、同一 `.env` 启动（`config.py` 将相对路径
锚定至 `PROJECT_ROOT`）。该约束为强制项：切分与入库必须使用同一 LightRAG 版本与
同一 tiktoken 版本，否则固定切分在入库侧重切得到的边界将与下载切片不一致。

### 3.2 分层

```
                 ┌──────────────────────────────────────────┐
   业务层        │ split_plane / ingest_plane               │
                 │ 仅调用 Ports，不感知后端                  │
                 └──────────────────┬───────────────────────┘
                                    │  Protocol
                 ┌──────────────────▼───────────────────────┐
   端口层        │ ports/: ObjectPort VectorPort GraphPort  │
                 │          KVPort / validate               │
                 └──────────────────┬───────────────────────┘
                                    │ 由 Runtime 绑定
                 ┌──────────────────▼───────────────────────┐
   运行时        │ runtime/: DirectRuntime | StoreRuntime    │
                 │ 唯一读取 STORAGE_BACKEND 的位置           │
                 └────────┬─────────────────────┬───────────┘
                          ▼                     ▼
                ┌──────────────────┐  ┌──────────────────────┐
   适配器       │ adapters/direct/ │  │ adapters/store/      │
                │ pymilvus, minio, │  │ rag-store /v1 (httpx)│
                │ neo4j SDK        │  │ + OAuth + TLS        │
                └──────────────────┘  └──────────────────────┘

   策略层      strategies/
                 char_chunk.py      字符切分 + 自建集合（原 native）
                 lightrag_graph.py  token 切分 + 图（原 lightrag）
                 （新增策略 = 新增文件 + 注册一行）
```

### 3.3 依赖规则

由 `tests/test_layout.py` 静态断言强制。

| 层 | 允许 import | 禁止 |
|---|---|---|
| `shared` | 标准库、第三方非存储库 | 任何存储 SDK |
| `ports` | `shared` | SDK、适配器 |
| `runtime` | `shared`、`ports`、`adapters` | 业务层 |
| `adapters/*` | `shared`、`ports` | 彼此（`direct` 不得 import `store`） |
| `strategies/*` | `shared`、`ports` | SDK、适配器 |
| `split_plane` | `shared` | 存储概念 |
| `ingest_plane` | `shared`、`ports`、`strategies` | 适配器 |
| `api`（中台） | `shared`、`ports`、`proxy` | `split_plane`、`ingest_plane` |

`api/` 保持现路径不变：`tests/test_api_surface.py` 与 `tests/test_web_ui.py` 均
import `rag_workbench.api.app`，多个测试通过 monkeypatch 操作
`rag_workbench.api.routes.*`。移动该包将使两个测试必须修改，而这两个测试是
「公开接口面不变」的验收依据。

### 3.4 入口

```
[project.scripts]
rag-workbench = "rag_workbench.api.app:main"   # 不变
rag-split     = "rag_workbench.apps.split_app:main"
rag-ingest    = "rag_workbench.apps.ingest_app:main"
```

---

## 4. 数据归属

每个表或目录仅有一个写者。

| 表 / 目录 | 所有者 | 说明 |
|---|---|---|
| `documents` | 中台 | 唯一写者；切分/入库经回调上报状态 |
| `app_settings` | 中台 | 设置页唯一写入点；值以快照下发 |
| `usage`（split 域） | `rag-split` | `data/split.sqlite3` |
| `usage`（ingest/chat 域） | `rag-ingest` | `data/ingest.sqlite3` |
| `usage`（问答/转换/旧线） | 中台 | `data/usage.sqlite3` |
| `jobs/job_items/job_steps`（split、qa） | `rag-split` | `data/split.sqlite3` |
| `jobs/job_items/job_steps`（ingest、旧线 LightRAG） | `rag-ingest` | `data/ingest.sqlite3` |
| 旧线原生任务（`ingest_tasks`、conversions） | 中台 | 不变 |
| `data/staging/<doc_id>/` | `rag-split` | 入库经 HTTP 取包，不读该目录 |
| `data/lightrag/` | `rag-ingest` | 唯一所有者；中台与旧线仅经 `/v1` |
| `storage_ops`（存储操作审计） | 中台 | 两条存储路径共用 |

---

## 5. 接口契约

服务间调用携带 `X-Service-Token`（来自 `SERVICE_TOKEN`，空值表示仅允许回环）。
回环部署下为纵深防御措施，不构成认证体系。

### 5.1 rag-split `:8101`

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/jobs` | multipart，请求字段与 `/api/split/jobs` 保持一致；新增必填 `doc_id` 与 `settings` 快照（§6） |
| GET | `/v1/jobs`、`/v1/jobs/{id}` | 任务列表/详情 |
| GET | `/v1/documents/{id}/chunks`、`/chunks.zip`、`/parse.zip`、`/qa`、`/qa.zip` | 同上 |
| POST | `/v1/documents/{id}/qa` | 问答对任务 |
| DELETE | `/v1/documents/{id}` | 删除 staging；「已入库拒绝删除」判定由中台执行 |
| GET | `/v1/documents/{id}/chunkset.zip` | 交接包（§5.4） |
| POST | `/v1/estimate` | 成本预估 |
| GET | `/v1/staging` | 暂存区占用 |
| GET | `/v1/usage/summary` | 本域账本汇总 |
| GET | `/v1/healthz` | 存活探针 |

任务 id 前缀 `sp_`；问答对任务前缀 `qa_`。

### 5.2 rag-ingest `:8102`

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/jobs` | `{doc_ids, targets, settings}`；任务 id 前缀 `in_` |
| GET | `/v1/jobs`、`/v1/jobs/{id}` | 任务列表/详情 |
| GET | `/v1/targets` | 目标解析与可用性 |
| POST | `/v1/index/text` | 旧线同步入库；返回写入结果 |
| DELETE | `/v1/documents/{id}` | 删除索引 |
| POST | `/v1/query` | `{message, mode, top_k, …}` → `{answer, sources, entities}` |
| POST | `/v1/graph/subgraph`、`/labels/popular`、`/labels/search` | 请求与响应结构沿用 `routes/graph.py` |
| GET | `/v1/status` | 策略实例状态 |
| GET | `/v1/usage/summary` | `by_domain: {ingest, chat}` |
| GET | `/v1/healthz` | 存活探针 |

### 5.3 中台内部回调 `:1579`

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/internal/documents/{doc_id}/state` | 仅更新、不插入的幂等接口 |

负载：

```json
{"status":"chunked","chunks":128,"chunker":"fixed","parse_engine":"mineru",
 "qa_pairs":0,"staged_at":"2026-12-17T08:00:00Z","ingest_profile":"full",
 "milvus_database":"apptest_database","neo4j_database":"neo4j",
 "collection_name":"…","error":null,"job_id":"sp_…"}
```

约束：

- `UPDATE … WHERE id=?` 影响 0 行时返回 `204` 并记录 warning，避免迟到回调复活
  用户已删除的行；
- 中台在创建行时写入 `name`/`sha256`/`created_at`/`staging_key`；上传字节经中台
  转发，sha256 在转发时计算，无额外 IO；
- `/v1/jobs` 返回 4xx 时中台删除该行；返回 5xx 或超时时保留行并置
  `split_failed`；
- `ingesting` 由中台在提交入库任务时写入；`/v1/jobs` 返回 409 时回退为 `chunked`。

### 5.4 交接包 `GET /v1/documents/{id}/chunkset.zip`

`manifest.json` 不可包含指向自身的 sha256，因此哈希置于独立文件
`artifacts.json`，manifest 仅将 `schema_version` 升为 `1.2`。

```
chunkset.zip
  chunks.jsonl / chunks.md / text.txt / manifest.json
  artifacts.json
  source.<ext>            （存在则包含）
  parse.zip               （存在则包含）
```

```json
{
  "schema": "rag.chunkset.artifacts",
  "schema_version": "1.0",
  "doc_id": "…",
  "artifacts": {
    "chunks.jsonl":  {"sha256": "…", "bytes": 8123},
    "chunks.md":     {"sha256": "…", "bytes": 9001},
    "text.txt":      {"sha256": "…", "bytes": 41002},
    "manifest.json": {"sha256": "…", "bytes": 812}
  }
}
```

`artifacts.json` 由 `staging.save_chunkset` 在写入时生成，不在下载时计算。入库侧
逐件校验，不一致即失败并报告文件名；缺失 `artifacts.json` 时记录 warning 并继续，
使升级前的暂存目录仍可入库。

### 5.5 旧线 LightRAG 分支

`services/documents.py` 的 `_ingest_lightrag` / `_reindex_lightrag`、`materialize`
的 `engine=lightrag` 分支、`services/conversions.py:217` 的删除逻辑，改为调用
`rag-ingest`：

| 旧线动作 | 目标接口 |
|---|---|
| 上传/转换后 `engine=lightrag` 入库 | `POST /v1/index/text` |
| `POST /api/documents/{id}/reindex`（lightrag 行） | `DELETE /v1/documents/{id}` 后 `POST /v1/index/text` |
| `POST /api/documents/{id}/materialize`（`mode=graph`） | `POST /v1/index/text`（`skip_kg=false`） |
| 删除 lightrag 文档 | `DELETE /v1/documents/{id}` |

影响：

- 中台不再构造 LightRAG 引擎；`runtime.shutdown()` 移除
  `ingest.shutdown_pool()` 与 `lightrag_engine.shutdown_engine()`；
- 旧线 `ingest_tasks` 步骤降为粗粒度（调用前后各记一次）；逐片进度需流式协议，
  本期不实现；
- 旧线调用为同步阻塞，超时采用 `SERVICE_CALL_TIMEOUT`（默认 1800 秒）。

### 5.6 `/api/jobs` 聚合

`/api/jobs?kind=&limit=` 由中台并行聚合三方：`rag-split`、`rag-ingest` 的同名接口
与本进程 `list_jobs`；按 `created_at` 倒序合并并截断至 `limit`。任一服务不可用时
返回其余部分，并在响应中携带 `"unavailable": ["split"]`。

`/api/jobs/{job_id}` 按前缀路由：`sp_`/`qa_` → split，`in_` → ingest，其余 →
本进程；前缀不匹配任何服务时返回 404。

---

## 6. 设置快照

`app_settings` 仅由中台写入；两个服务不访问该表。中台按
`app_settings > .env` 的既有解析顺序生成快照，随任务请求下发。

```json
"settings": {
  "chunking":    {"chunk_token_size": 1200, "chunk_overlap_token_size": 100},
  "ai_chunking": {"model": "", "window_chars": 3000, "max_chars": 1500,
                  "min_chars": 200, "workers": 3, "fallback_fixed": true},
  "qa":          {"pairs_per_chunk": 3, "max_pairs_per_chunk": 10,
                  "model": "", "workers": 3},
  "mineru":      {"backend": "pipeline", "parse_method": "auto", "lang": "ch",
                  "formula_enable": true, "table_enable": true,
                  "image_analysis": true, "timeout": 900, "fallback": true},
  "models":      {"chat_model": "…", "embedding_model": "…"},
  "upload":      {"max_mb": 100, "allowed_extensions": [".docx", "…"]}
}
```

边界：部署值（MinerU 地址、存储端点与凭据、端口）仍由各进程从 `.env` 读取。快照
仅包含 UI 可编辑项；三进程共享同一 `.env`，部署值天然一致。

读取点改造：

| 位置 | 现状 | 改造 |
|---|---|---|
| `services/split.py:_limits` / `estimate` | 函数内读取 `runtime_settings` | 接受 `settings.chunking` 参数 |
| `services/ai_chunking.py:_options` | 同上 | 接受 `settings.ai_chunking` |
| `services/qa.py:generate_for_document` | 同上 | 接受 `settings.qa` |
| `parsing/mineru_client.py:_params` | 同上 | 接受 `settings.mineru` |
| `ingest` 的 `chunk_token_size` 兜底 | 同上 | 优先使用 manifest 值，缺失时使用快照 |

`models` 进入快照的原因：`lightrag_bridge.build_binding()` 当前仅读取 `.env`，
设置页选择的模型对入库不生效。改造后入库按快照构造绑定，策略实例缓存键相应加入
`(chat_model, embedding_model)`，否则更换模型仍命中旧实例。

---

## 7. Token 分域统计

### 7.1 账本结构

`usage` 表增量迁移：

```sql
ALTER TABLE usage ADD COLUMN domain TEXT NOT NULL DEFAULT 'other';
ALTER TABLE usage ADD COLUMN job_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_usage_domain ON usage(domain, created_at);
```

`job_id` 使单任务用量可在并发场景下精确归属（`GROUP BY job_id`），无需按时间窗
估算。

历史行回填：

```sql
UPDATE usage SET domain = CASE
  WHEN task IN ('chunking','qa')                THEN 'split'
  WHEN task = 'lightrag'                        THEN 'ingest'
  WHEN task IN ('chat','rag_chat','embedding')  THEN 'chat'
  ELSE 'other' END
WHERE domain = 'other';
```

回填后 `data/usage.sqlite3` 同时包含历史 `ingest` 行与新库中的入库用量，域累计按
三库求和。

### 7.2 作用域传递

`shared/usage.py` 提供 `ContextVar`（域 + `job_id`）与
`scoped(domain, job_id)` 上下文管理器；`record_usage(domain=None, job_id=None)`
未显式传值时读取当前作用域。

| 位置 | 实现方式 |
|---|---|
| 切分任务外层 `split_pool` | 任务体内部 `scoped("split", job_id)`；`submit()` 不继承调用方上下文 |
| `ai_chunking.py:261` 内层池 | `pool.submit(contextvars.copy_context().run, fn, arg)` |
| `qa.py:130` 内层池 | 同上 |
| 入库 `engine.insert(...)` | 外层 `scoped("ingest", job_id)`；LightRAG loop 线程经 `run_coroutine_threadsafe` 继承 |
| 入库进程检索 | 默认 `chat` |
| 中台问答/转换/旧线 | `chat` / `other` |

全部使用 `try/finally` 复位，避免跨任务泄漏。

### 7.3 呈现

- 任务完成时写入 `result.usage = {calls, input_tokens, output_tokens,
  total_tokens}`，由服务侧 `GROUP BY job_id` 计算；页面沿用现有 2500ms 轮询；
- 中台 `/api/usage` 聚合三库，返回
  `by_domain: {split, ingest, chat, other}` 与 `unavailable: []`；
- 切分页与入库页增加本域用量卡片与「本次 tokens」列；`Token 用量` 页增加按域
  分组；`总览` 页总量下增加切分/入库两行。

---

## 8. 状态机与对账

```
（中台上传时创建）splitting ──成功──▶ chunked ──提交入库──▶ ingesting ──成功──▶ ready
                      │                  ▲                    │
                    失败                 └── 409 / 提交失败 ───┘
                      ▼                                       ▼
                 split_failed                            ingest_failed
```

- 行在创建时即存在（`name`/`sha256`/`created_at`/`staging_key`），目录完整性不依赖
  任何服务回调；
- 新增列 `state_updated_at`，每次状态转移写入；
- 对账机制：
  1. 每个服务启动时将账本中遗留的 `running` 任务标为失败，并对终态任务重发一次
     回调；
  2. 中台启动时读取两个服务的 `/v1/jobs?limit=200`，对齐 `splitting`/`ingesting`
     行的终态；
  3. 行停留超过 `STALE_TASK_SECONDS`（默认 1800）时页面标记「状态未确认」，并提供
     手动「重新核对」入口；
- 待入库列表判定改为 `status='chunked' AND staged_at IS NOT NULL`（中台不再访问
  staging 目录）；迁移时为既有 `chunked` 行回填 `staged_at = created_at`。

---

## 9. 前端结构

侧栏只列「去哪里做事」；设置收进一个入口，页内按阶段分段。初版设计把五个设置组
平铺进侧栏，与页面同级，导致导航过长且分不清「工作」与「配置」。

```
总览                                   ← 保留
处理
  文档切分                             /split
  文档入库                             /ingest
使用
  知识问答                             /chat
  知识图谱                             /graph
工具
  文档转换                             /conversions
  Token 用量                           /usage（按域分组）
存储设置 / 设置                        ← 页脚
```

设置页 `/settings/:group`：

```
设置
  切分
    迅速切分 / AI 辅助切分 / 问答对生成 / MinerU 解析
  入库
    入库默认值
```

- 设置页保持单一页面；`GroupSpec` 增加 `section: 'split' | 'ingest'`，页内子导航
  按两组渲染，卡片副标题带阶段标记；
- 两个数据面各增加本域 Token 卡片与任务列表「本次 tokens」列；任务进入终态时
  `invalidateQueries(['usage'])`；
- 中台 `/api/health` 增加「切分服务」「入库服务」两项；服务不可用时页面显示明确
  提示；
- `/api/jobs` 返回 `unavailable` 时，三个使用该接口的页面显示非阻塞提示。

**已完成**（2026-12-20）：侧栏重组、设置页分段、本域 Token 卡片、按域用量表、
任务列表「本次 tokens」列。仍是单进程，`/api/jobs` 尚未扇出。

---

## 10. rag-store 接入

### 10.1 环境参数

| 项 | 值 |
|---|---|
| 网关地址 | `https://10.63.59.6:8765` |
| TLS | 网关自带 CA；根证书 `rag-store-ca.crt`；SAN 含 `IP:10.63.59.6`，有效期至 2027-12-14 |
| 认证 | `oauth`（授权码 + PKCE S256） |
| client_id | `workbench` |
| token | access 3600 秒；refresh 30 天，每次轮换 |
| scope | `rag:read rag:write` |
| 后端 | Milvus / MinIO / Neo4j 由网关连接 |
| 网络 | 工作台 → `8765`；大对象预签名需 → MinIO `9000` |

配置项：

```dotenv
STORAGE_BACKEND=store
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_CLIENT_ID=workbench
RAG_STORE_CA_CERT=/path/to/rag-store-ca.crt
RAG_STORE_MAX_INLINE_KB=1024
PORT_BACKENDS=objects:store,vectors:store,graphs:direct,kv:local
```

`rag-store` 修复完成前，`PORT_BACKENDS` 将 `graphs` 与 LightRAG 所需向量指向
`direct`；修复完成后改为全 `store`，策略代码不变。

### 10.2 已验证接口

| 能力 | 接口 | 结果 |
|---|---|---|
| 健康 | `GET /v1/health` | 三后端 `connected` |
| 建集合 | `POST /v1/vector/collections` | 201；维度不符 422 且不改写既有集合 |
| 写片段 | `PUT .../documents/{id}/chunks` | 200；`pages`/`sections` 生效 |
| 检索 | `POST /v1/vector/chunks/search` | 200；返回 `score` 与 `distance`；`radius` 生效；`top_k` 上限 200（可配置） |
| 读回/删文档/删集合 | `GET`/`DELETE` | 通过 |
| 对象读写 | `PUT`/`GET`/`HEAD`/`DELETE /v1/objects/{key}?bucket=` | 中文/空格/括号 key 原样往返；HEAD 头给对象大小，2 MiB 对象亦为 200 |
| bucket 语义 | 写入不存在 bucket 返回 404，须先 `POST /v1/objects/buckets` | 与文档一致 |
| 大对象 | 超内联上限返回 413，`detail.presign_endpoint` 提供预签名路径 | 可用；`HEAD` 不受此限 |
| 图节点/边 | `POST /v1/graph/nodes`、`POST /v1/graph/edges` | MERGE 幂等 |
| 删节点 | `DELETE /v1/graph/nodes/{id}` | DETACH |

### 10.3 接入约束（依据 rag-store 0.2.0 修复后版本）

**(a) 向量行结构固定，未知字段被拒绝。** 请求体为 `extra="forbid"`：
`PUT .../chunks` 携带未声明字段（如 `entity_name`）返回 **422** 并点名该字段；
`POST /v1/vector/collections` 携带 `fields`、检索携带 `output_fields` 同样返回 422。
`VectorPort` 仅承诺 rag-store 声明的 10 列，任何策略不得依赖额外列。适配器必须在
本地拒绝这些字段，避免把 422 当成上游故障。

**(b) 图边为无向。** 端点按字典序规范化后 `MERGE (lo)-[r:DIRECTED]-(hi)`；重复写
`A→B` 与 `B→A` 只保留一条关系。写入时给出的方向存于关系属性，读取时按该方向返回；
未给方向的历史边 `neighbors.direction` 为 `both`。`GraphPort` 的
`upsert_edges` / `neighbors` / `delete_edge` 按无向语义实现，两条运行时一致。

**(c) REST 删边已提供。** `DELETE /v1/graph/edges?source=&target=` 返回
`{"removed": n}`；无向匹配，给出任一端即可；边不存在返回 `removed: 0`（幂等）。
`GraphPort.delete_edge` 在两个运行时上都必须实现，不再有 `NotSupported` 降级。

**(d) `top_k` 上限由 `RAG_STORE_MAX_TOP_K` 决定，默认 200。** 超限返回 422 并在
消息中给出现值。端口层的 `validate_top_k` 默认上限取 200，可通过
`TOP_K_LIMIT` 配置覆盖；`direct` 运行时遵守同一上限，保证切换后检索结果一致。

**(e) 检索返回 `score` 与 `distance`。** `score` 为余弦相似度（越大越相似），
`distance = 1 - score`（越小越接近）。`chunks_list` 的读回不是相似度检索，
其 `distance` 为 `null`。`VectorHit` 携带两者，`distance` 可空。

**(f) `radius` 为可选余弦相似度下限。** 低于它的命中被丢弃；省略则不过滤。
`VectorPort.search` 接受 `radius: float | None = None`，两个运行时都映射到底层
能力（`direct` 在结果侧过滤）。

**(g) 认证需实现 refresh。** access token 有效期 3600 秒且 refresh 轮换。
`StoreRuntime` 维护 `token_store`（0600 文件 + 内存缓存），在过期前 60 秒刷新；
收到 401 时先刷新并重试一次，仍失败则标记「需要重新连接」。

**(h) TLS 通过 `verify` 参数。** `httpx` 默认仅信任 `certifi`。工作台新增
`RAG_STORE_CA_CERT`，`StoreClient` 用它构造一次 `ssl.create_default_context(cafile=)`
传给 `httpx.Client(verify=<context>)`（httpx 已弃用直接传路径）；不使用
`SSL_CERT_FILE`，避免影响访问模型服务的连接。证书路径不存在时立即报错，不退化为
「不校验」。

**(i) 大对象经预签名直连 MinIO。** 超过 `RAG_STORE_MAX_INLINE_KB` 的对象，网关
返回 413 并在 `detail.presign_endpoint` 给出预签名端点；字节在 workbench 与
MinIO `9000` 之间直接传输，不经过网关，**不在网关审计范围内**。因此
`StoreObjectAdapter.get` 走预签名后必须由平台自行记审计（`operation=objects.get`，
`bytes_out` 为实际字节数）。`direct` 运行时的 `presign` 同样抛 `NotSupported`，
但 `get` 不限大小。**注意与 (k) 的区别**：`stat` 不受内联上限约束，`get` 受。

**(j) 角色可自查。** `GET /v1/me` 返回 subject、scopes、role 与 grants。平台启动
自检时调用一次，把 role 记入日志；`member` 角色下 `presign.url` 被字段策略隐藏，
大对象将无法读取——自检发现 `member` 时给出明确告警。

**(k) `HEAD` 返回对象元数据头，不受内联上限约束。** 响应无 body，元数据在头里：
`Content-Length`（对象字节数）、`Content-Type`、`ETag`、`Last-Modified`、
`X-Object-Bucket`、`X-Object-Key`。`StoreObjectAdapter.stat` 只读这些头，因此
**超过内联上限的大对象也能取到大小**。不得再用 GET 全文来求 size。

**(l) 图搜索返回 `hits[]`，`total` 是返回条数。** 响应为
`{"workspace","query","total","truncated","hits":[{"entity_id","score","entity_type","description"}]}`。
`total == len(hits)` 恒成立；判断「是否还有更多」只能读 `truncated`。`score` 是
匹配等级（`1.0` 命中 `entity_id`，`0.5` 仅命中 `description`），不是相似度。
`limit` 默认 20、上限 100，按 `entity_id` 升序返回，不支持分页与类型过滤。
`GraphPort.search_page` 返回 `GraphSearchResult(hits, truncated)`；`search` 是只取
id 的便捷方法。

**(m) 授权：设备码优先。** `/.well-known/oauth-authorization-server` 的
`grant_types_supported` 含 `urn:ietf:params:oauth:grant-type:device_code` 时，
`../create-oauth/store_authorize.py` 走 RFC 8628：申请 → 运维在浏览器批准 → 轮询 `/token`。
轮询按 `authorization_pending` / `slow_down` 继续，其余错误终止；一个设备码只
签发一次 token。旧网关没有该 grant 时回落为驱动同意页表单（依赖其 HTML 结构，
仅作过渡）。`/authorize` 的错误码已可区分：未登记 client 为 `unauthorized_client`，
未登记 redirect 为 `invalid_request`。

### 10.4 阻塞项（已全部解决）

| 项 | 修复 | 实测 |
|---|---|---|
| 未知字段静默丢弃 | 请求体 `extra="forbid"` → 422 并点名 | 通过 |
| `fields` 参数被忽略 | 同上 → 422 | 通过 |
| 图边有向 | 无向后重复写只保留一条；`edges` 去重 | 通过 |
| 无 REST 删边 | 新增 `DELETE /v1/graph/edges`，幂等 | 通过 |
| `top_k` 上限 50 | 配置项 `RAG_STORE_MAX_TOP_K`，默认 200 | 通过（`top_k=100` 返回 200） |
| 无 `distance`、无 `radius` | 两者均已提供 | 通过 |
| 无法自查角色 | 新增 `GET /v1/me` | 通过（`role=admin`） |
| `HEAD` 不返回对象元数据 | 路由顺序修正 + 重写为返回真实头 | 通过（3 字节对象恒为 `cl=3`；2 MiB 对象 `200 cl=2097152`） |
| 图搜索响应未文档化 | 补文档 + OpenAPI；`total` 改为返回条数并新增 `truncated` | 通过（`total=1, truncated=true`；`hits[]`） |
| 无浏览器无法取长期凭据 | 新增 RFC 8628 设备码授权；`store_token.py --json` | 通过（待批准 → `authorization_pending` → 签发） |
| `/authorize` 错误码不区分 | 未登记 client → `unauthorized_client` | 通过 |

无剩余阻塞项。P16 可与其他计划同时排期。

> 修复记录见 store 侧 `rag-store-document/RAG-WORKBENCH-DOCUMENT.md`；
> 本仓库的原始反馈存档在 `docs/RAG-STORE-API-FEEDBACK.md`。

### 10.5 LightRAG 接入方式：自包含适配层（甲方案）

LightRAG 侧不 import 平台代码，自包含一个 `httpx` 客户端，直接调 rag-store
`/v1`。适配层置于 vendored 树内，随 `lightrag` 轮子发布。

**安装方式确认**：`lightrag` 以 editable 方式装入 venv
（`__editable___lightrag_hku_1_5_9_finder.py` 的 `MAPPING` 指向
`LightRAG/lightrag`），因此树内改动即时生效；轮子重建仅属发布流程。

**扩展点**（两处，均无需修改上游逻辑）：

| 检查 | 位置 | 处理 |
|---|---|---|
| 名称→模块路径 | `kg/__init__.py:162` `STORAGES` | 写入 `"lightrag.kg.rest_store_impl"` |
| 兼容性白名单 | `kg/__init__.py:193` `verify_storage_implementation` | 追加名称到 `STORAGE_IMPLEMENTATIONS[<type>]["implementations"]` |
| 环境变量要求 | `utils.py:7715` `check_storage_env_vars` | 自定义名不在 `STORAGE_ENV_REQUIREMENTS` 中，无需变量 |

仅注册 `STORAGES` 不足：`verify_storage_implementation` 会因名称不在白名单而
抛 `ValueError`；两处同时注册后验证通过（验证环境：`lightrag` 1.5.9，
editable 安装）。

**文件布局**

```
LightRAG/lightrag/kg/
  rest_store_client.py      新增：单体 httpx 客户端（OAuth 刷新、TLS、错误映射）
  rest_store_impl.py        新增：RestVectorDBStorage、RestGraphStorage
  rest_store_register.py    新增：两处注册；导入即生效
```

模块路径写 `lightrag.kg.rest_store_impl`，由 `factory.py:40` 的
`importlib.import_module(import_path, package="lightrag")` 在包内解析，平台无需
将自己加入 `sys.path`；wheel 的 `packages.find` 已含 `lightrag*`，部署无额外步骤。

**必须实现的方法**

| 基类 | abstract | 必须覆盖的批量方法 |
|---|---|---|
| `BaseVectorStorage` | 8（`query`/`upsert`/`delete_entity`/`delete_entity_relation`/`get_by_id`/`get_by_ids`/`delete`/`get_vectors_by_ids`） | — |
| `BaseGraphStorage` | 18（`has_node`/`has_edge`/`node_degree`/`edge_degree`/`get_node`/`get_edge`/`get_node_edges`/`upsert_node`/`upsert_edge`/`delete_node`/`remove_nodes`/`remove_edges`/`get_all_labels`/`get_knowledge_graph`/`get_all_nodes`/`get_all_edges`/`get_popular_labels`/`search_labels`） | `get_nodes_batch`、`node_degrees_batch`、`get_edges_batch`（默认实现为逐项调用，一次检索约 80–120 次往返） |

**启用方式**：`LIGHTRAG_VECTOR_STORAGE=RestVectorDBStorage`、
`LIGHTRAG_GRAPH_STORAGE=RestGraphStorage`。`EngineCache`（P6 由 `EnginePool` 改名）
与 `lightrag_engine.py` 无需修改——它们已支持传入存储类名。

**维护约定**：`LightRAG/` 为 vendored MIT 树，重新同步上游时须保留上述三个文件，
并在 `VENDOR.md` 登记为本地新增。

### 10.6 LightRAG 路径的可审计性

甲方案下平台不拦截 LightRAG 发出的 HTTP 请求，审计证据由四个落点构成。

**证据链**

| 落点 | 记录内容 | 存储 |
|---|---|---|
| 读取暂存文件 | `doc_id`、字节数、`sha256(text)` | 平台 `storage_ops` |
| `engine.insert()` 前后 | `trace_id`、`doc_id`、`job_id`、耗时、适配器计数器汇总 | 平台 `storage_ops` |
| 适配器每次请求 | `X-Rag-Doc-Id` / `X-Rag-Job-Id` / `X-Rag-Trace` 请求头 | rag-store 审计表（含 `request_id`，平台只读） |
| 入库完成后 | `row_count` / `node_count` 与 LightRAG 报告值对账 | 平台 `storage_ops`（`status=verified\|mismatch`） |

**审计信封注入**。LightRAG 支持向存储类注入 kwargs：
`vector_db_storage_cls_kwargs`、`graph_storage_cls_kwargs`（`lightrag.py:1259`），
经 `_build_global_config()`（`:1855` 的 `asdict(self)`）进入 `global_config`，适配器
在构造时读取。`LightRAGEngine.start()`（`lightrag_engine.py:125-130`）已传递这两个
参数，无需修改 LightRAG：

```python
vector_db_storage_cls_kwargs={
    "doc_id": doc_id, "job_id": job_id, "trace_id": trace_id,
}
```

**适配器计数器**。适配器由平台传入的类负责构造，平台可在任务结束后读取其汇总：

```python
class RestVectorDBStorage(BaseVectorStorage):
    counters: ClassVar[Counter] = Counter()   # 请求数、字节数、失败数、last_error
```

`engine.insert()` 返回后由 `ingest_plane` 读取并写一条汇总记录，而非每次请求一条。

**事后对账**。入库完成后查询 `GET /v1/vector/collections/{c}` 的 `row_count` 与
`GET /v1/graph/health` 的 `node_count`，与 LightRAG 报告的 `chunks_count` 比对，
不一致记 `status=mismatch`。该检查用于发现「LightRAG 报告成功而 store 未完整写入」
的情形。

**不可覆盖的项**：单次 HTTP 的耗时细节、请求体内容、重试过程。前两项由
rag-store 审计表（携带 `X-Rag-Doc-Id`）覆盖，第三项由适配器的 `last_error` 覆盖。
请求体内容不需要记录——交接包 `artifacts.json` 已提供内容的 sha256 基线。

### 10.7 LightRAG 与切分中间文件的关系

LightRAG 不读取 `data/staging/`。数据入口是平台传入的内存字符串：

```
data/staging/<doc_id>/text.txt          （仅由 rag-split 写入）
        │  services/ingest.py:174  staging.load_text(doc_id)
        ▼
   内存 str
        │  services/ingest.py:228-238  index_document_lightrag(..., {"markdown": text})
        ▼
   lightrag_ingest.index_document_lightrag  → engine.insert(ids=[doc_id], file_paths=[filename])
        ▼
   LightRAG: chunk → embed → RestVectorDBStorage / RestGraphStorage → /v1
```

由此形成三个可断言的约束：

1. **入口唯一**：LightRAG 仅接收 `text`、`doc_id`、`filename`，不接收文件路径，
   无法读取其他文件；
2. **内容可证**：调用前断言 `sha256(text)` 等于 `artifacts.json` 中 `text.txt` 的
   哈希；
3. **切片可证**：入库后 `GET /v1/vector/collections/{c}/documents/{doc_id}/chunks`
   读回，与 `chunks.jsonl` 逐条比对。


## 11. 框架化设计

### 11.1 端口定义

```python
# ports/vectors.py
class VectorPort(Protocol):
    def ensure(self, collection: str, dimension: int) -> None: ...
    def upsert(self, collection: str, document_id: str, rows: list[VectorRow],
               *, replace: bool = False) -> int: ...
    def search(self, collection: str, vector: list[float], *,
               top_k: int = 5, filter: str | None = None) -> list[VectorHit]: ...
    def delete_document(self, collection: str, document_id: str) -> None: ...
    def drop(self, collection: str) -> None: ...
```

`VectorRow` 仅包含 rag-store 声明的 10 列。`DirectRuntime` 按同一结构写入，保证
切换运行时后字段不丢失。

| 端口 | 方法 | 共同子集约束 |
|---|---|---|
| `ObjectPort` | `ensure_bucket` / `put` / `get` / `stat` / `list` / `remove` / `remove_prefix` / `presign` | key 遵循 S3 规则：允许 Unicode，单段 ≤255 字节，不以 `/` 开头，不含 `..` |
| `GraphPort` | `upsert_nodes` / `upsert_edges` / `get_node` / `neighbors` / `subgraph` / `search` / `delete_node` / `delete_edge` | 节点键 `entity_id`；边属性 `description`/`keywords`/`weight`/`source_id`/`extra` |
| `KVPort` | `get` / `put` / `delete` / `iter` | 本地或 store 支持时启用 |

`GraphPort.delete_edge` 在两个运行时上都必须实现：store 侧已提供
`DELETE /v1/graph/edges`（无向、幂等），`direct` 侧用无向 `DELETE` 匹配。
保留 `NotSupported` 类型仅用于「运行时确实不具备该能力」的情形，当前没有这样的
端口方法。

### 11.2 运行时切换

```python
# runtime/__init__.py
def runtime() -> StorageRuntime:
    backend = os.getenv("STORAGE_BACKEND", "store").strip().lower()
    return _store_runtime() if backend == "store" else _direct_runtime()
```

`PORT_BACKENDS` 支持逐端口覆盖，格式 `objects:store,vectors:store,graphs:direct`。
全仓仅此一处读取 `STORAGE_BACKEND`；现有 14 处 `storage_mode()` 分支与 3 个同名
函数在迁移中移除。

### 11.3 平台管控

管控实现位于 `ports` 层，两套运行时共用同一份代码。

**前置校验**（`ports/validate.py`）：

- 向量维度与集合维度一致；
- 对象 key 合法（无 `..` 段、单段 ≤255 字节、不以 `/` 开头、不含控制字符）；
- bucket 写入前必须 `ensure`（`direct` 同样执行，保持语义一致）；
- `top_k` 夹取至 ≤200（`TOP_K_LIMIT` 可配置）；
- 文档 id 符合 1–128 字符、字母/数字/`-`/`_`。

**存储操作审计**（`audit/storage_ops.py`，落于中台账本）：

```sql
CREATE TABLE IF NOT EXISTS storage_ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    backend TEXT NOT NULL,          -- store | direct
    operation TEXT NOT NULL,        -- vectors.upsert / objects.put / graphs.upsert_nodes
    target TEXT NOT NULL,           -- collection / bucket / node id
    bytes_in INTEGER NOT NULL DEFAULT 0,
    bytes_out INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,           -- ok | denied | error
    error TEXT,
    request_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_storage_ops_time ON storage_ops(created_at);
```

字段与 rag-store 审计条目对齐（`target`/`status`/`latency_ms`/`bytes_in`/
`bytes_out`/`request_id`），使两条路径的记录可直接并列查看。

`rag-store` 侧已实现校验与审计；平台侧记录的用途是覆盖 `direct` 路径——切换到
`direct` 后网关审计不再产生，平台审计是唯一的跨路径证据。

### 11.4 LightRAG 隔离

LightRAG 为 vendored 第三方树（`LightRAG/`，MIT），平台无法改造其内部实现，只能
控制其存储后端。已确认其存储可注册：`LightRAG/lightrag/kg/__init__.py:162` 的
`STORAGES` 字典，`kg/factory.py:40` 通过
`importlib.import_module(import_path, package="lightrag")` 加载，值为绝对模块
路径即可。

```
adapters/lightrag/
  vector.py    StoreVectorStorage(BaseVectorStorage)
  graph.py     StoreGraphStorage(BaseGraphStorage)
  registry.py  注册进 lightrag.kg.STORAGES
```

必须实现的方法数：

| 基类 | abstract 方法 | 基类提供的默认实现 |
|---|---|---|
| `BaseVectorStorage` | 8 | 9 |
| `BaseGraphStorage` | 18 | 12 |

`BaseGraphStorage` 的批量方法（`get_nodes_batch`、`node_degrees_batch`、
`get_edges_batch`）默认实现为逐项调用，在 HTTP 适配器上产生约 80–120 次往返/次
检索。适配器必须覆盖批量方法，否则检索性能不可接受。

该适配器依赖 rag-store 的自定义列与无向边先就绪。就绪前，
`strategies/lightrag_graph` 经 `ports` 绑定 `DirectRuntime`，仍是策略而非平台
一等概念。

**解耦的可检验定义**（写入 `tests/test_layout.py`）：

1. `strategies/` 目录无 `pymilvus` / `minio` / `neo4j` import，无
   `rag_workbench.adapters` import；
2. 业务层不出现 `storage_mode` 标识符；
3. `ENGINE_NATIVE` / `ENGINE_LIGHTRAG` 全仓出现次数为 0；
4. 注册一个 `NullStrategy` 后，`ingest_plane` 不作修改即可调度。

### 11.5 策略接口

```python
# strategies/base.py
@dataclass(frozen=True)
class IndexRequest:
    doc_id: str
    filename: str
    text: str
    chunks: list[str] | None
    chunk_size: int
    chunk_overlap: int
    targets: TargetSelection
    settings: dict

class IndexStrategy(Protocol):
    name: str
    def plan(self, req: IndexRequest) -> IndexPlan: ...
    def index(self, req: IndexRequest, plan: IndexPlan,
              rt: StorageRuntime, progress=None) -> IndexResult: ...
    def delete(self, doc_id: str, rt: StorageRuntime) -> None: ...
    def query(self, question: str, rt: StorageRuntime, **opts) -> QueryResult: ...
```

注册表：

```python
STRATEGIES = {"char_chunk": CharChunkStrategy(),
              "lightrag_graph": LightRAGStrategy()}
```

`documents.engine` 列迁移为 `strategy`，映射 `native → char_chunk`、
`lightrag → lightrag_graph`；API 响应保留 `engine` 别名字段一个版本。

---

## 12. 实施计划

### 优先级定义

| 级别 | 含义 |
|---|---|
| P0 | 阻塞前置。未完成时后续步骤无法开始 |
| P1 | 框架化主体。单进程内完成，不拆服务 |
| P2 | 服务拆分。在 P1 完成后可独立回滚 |
| P3 | 收尾。文档、清理、外部依赖项 |

### P0 — 账本与 Token 作用域

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/core/usage_store.py` | `usage` 表增加 `domain`、`job_id` 列与索引；执行历史回填 |
| `rag_workbench/core/usage.py`（新增或并入 usage_store） | `ContextVar`、`scoped()` 上下文管理器、`record_usage(domain=None, job_id=None)` |
| `rag_workbench/core/model_registry.py` | 4 处 `record_usage` 调用改为透传作用域 |
| `rag_workbench/services/ai_chunking.py:261` | 内层池改用 `contextvars.copy_context()` |
| `rag_workbench/services/qa.py:130` | 同上 |

**验收**

- AI 切分与问答对的模型调用在账本中记录 `domain='split'` 且 `job_id` 正确；
- 入库抽取经 LightRAG loop 线程记录 `domain='ingest'`；
- 并发两个任务时各自用量可独立聚合。

### P1 — 端口层

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/ports/__init__.py` | `StorageRuntime` 协议 |
| `rag_workbench/ports/objects.py` | `ObjectPort` 与 `ObjectKey` 数据类 |
| `rag_workbench/ports/vectors.py` | `VectorPort`、`VectorRow`、`VectorHit`（10 列） |
| `rag_workbench/ports/graphs.py` | `GraphPort`、`GraphNode`、`GraphEdge` |
| `rag_workbench/ports/kv.py` | `KVPort` |
| `rag_workbench/ports/validate.py` | 维度、key、bucket、`top_k`、文档 id 校验 |
| `rag_workbench/ports/errors.py` | `NotSupported`、`ValidationError`、`UpstreamError` |

**验收**

- 端口层不 import 任何 SDK；
- `validate()` 对 5 类非法输入各有一条失败测试。

### P2 — 直连适配器

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/adapters/direct/objects.py` | 由 `core/object_store.py` 的 direct 分支迁入 |
| `rag_workbench/adapters/direct/vectors.py` | 由 `services/embedding.py` 与 `clients/vector_store.py` 的 direct 分支迁入 |
| `rag_workbench/adapters/direct/graphs.py` | 由 `services/lightrag_engine.py` 的 Neo4j 调用迁入 |
| `rag_workbench/adapters/direct/__init__.py` | `DirectRuntime` |

**验收**

- 既有 265 个测试全部通过；
- direct 适配器按 `VectorRow` 的 10 列写入，与 store 路径字段一致。

### P3 — rag-store 适配器

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/adapters/store/client.py` | `httpx.Client` 封装；`X-Request-ID` 透传；错误码映射为端口异常 |
| `rag_workbench/adapters/store/token_store.py` | OAuth token 持久化（0600）、过期前 60 秒刷新、401 重试一次 |
| `rag_workbench/adapters/store/objects.py` | `/v1/objects/*`；413 → 预签名 |
| `rag_workbench/adapters/store/vectors.py` | `/v1/vector/*` |
| `rag_workbench/adapters/store/graphs.py` | `/v1/graph/*`，含 `delete_edge`（`DELETE /v1/graph/edges`，幂等） |
| `rag_workbench/adapters/store/__init__.py` | `StoreRuntime` |

**验收**

- `httpx.MockTransport` 覆盖 401→刷新→重试、403、404、413、422、429、502、超时；
- 同一组 `VectorRow` 经 `DirectRuntime`（fake SDK）与 `StoreRuntime`
  （`MockTransport`）写入后，读回的 10 个字段逐一相等；
- TLS：`RAG_STORE_CA_CERT` 生效，缺失时给出可操作错误。

### P4 — 运行时收拢

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/runtime/__init__.py` | 新增；唯一读取 `STORAGE_BACKEND` 与 `PORT_BACKENDS` 的位置 |
| `rag_workbench/core/object_store.py` | 删除；调用方改为经 `ports` |
| `rag_workbench/clients/object_store.py` | 删除；能力并入 `adapters/store/objects.py` |
| `rag_workbench/clients/vector_store.py` | 删除；能力并入两个适配器 |
| `rag_workbench/clients/gateway.py` | 删除；MCP 客户端不再使用 |
| `rag_workbench/core/settings_store.py` | 仅保留端点解析；删除 `milvus_client()` / `minio_client()` 的调用方 |
| `rag_workbench/services/chat.py:27` | 改为经 `ports` |
| `rag_workbench/services/embedding.py:100,151` | 同上 |
| `rag_workbench/services/documents.py:716` | 同上 |
| `rag_workbench/api/routes/ingest.py:78` | 同上 |

**验收**

- `grep "storage_mode()" rag_workbench` 返回 0；
- `tests/test_mcp_clients.py` 重写或删除（MCP 客户端移除）。

### P5 — 存储操作审计

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/audit/__init__.py`、`storage_ops.py` | 新增；`storage_ops` 表与写入函数 |
| `rag_workbench/ports/*.py` | 每个端口方法在调用适配器前后各记一条 |

**验收**

- 同一操作在 `store` 与 `direct` 运行时下产生字段结构相同的记录；
- `status` 覆盖 `ok` / `denied` / `error`。

### P6–P8 — 策略化、分层与设置快照

这三项合并为一组，详细任务拆分见
[`docs/plans/2026-12-21-p6-p8-strategies-and-layers.md`](plans/2026-12-21-p6-p8-strategies-and-layers.md)。
**状态：已完成。** 本节记录范围、与初版设计不同的决定，以及执行中才暴露的两点。

**范围**

| 项 | 内容 |
|---|---|
| P6 策略化 | `strategies/` 协议与注册表；`char_chunk`、`lightrag_graph` 两个策略；`ingest_plane/ingest.py` 退化为调度器 |
| P7 分层 | `shared/`、`split_plane/`、`ingest_plane/` 三层；依赖方向由 `tests/test_layout.py` 静态断言 |
| P8 快照 | `RunSettings` 在任务入口冻结；切分与入库服务模块不再 import `runtime_settings` |

**执行中才暴露的两点**

1. **缓存键含模型对，工作目录不含。** 引擎的模型绑定在构造时固定，键里不含模型
   对时会用旧模型继续嵌入。但工作目录必须仍只按命名空间划分：LightRAG 允许同一
   namespace 上的多个引擎，前提是它们共用一个工作目录。`query_engine()` 必须传
   同一模型对，否则读路径会另建实例。
2. **`staging` 与 `Chunk` 属于 `shared/`，不属于 `split_plane/`。** 它们是两个
   plane 之间的交接格式。留在 `split_plane/` 会让入库侧依赖切分侧——正是分层要
   禁止的方向。`shared/chunks.py` 持有 `Chunk` 与两个渲染器，`chunking` 重导出
   它们。

**决定一：`EnginePool` 保留，移动并改名为 `EngineCache`。**

初版设计写「删除 `EnginePool`」。不改。它承担的是 LightRAG 的
`SharedNamespaceBackingConflictError` 约束——同一 workspace 的 namespace 只允许
一个内存副本承载一个文件，第二个引擎指向不同工作目录时 LightRAG 直接拒绝启动
（2026-12-20 的实际入库失败即此原因）。删除它等于先拆掉约束再另找位置重建，风险
不对等。改为：移动到 `strategies/engine_cache.py`，改名 `EngineCache`、入口
`engine_cache()`，`_construction_lock` 与工作目录键保持不变；工作目录键为
`(milvus_database, neo4j_database, workspace)`，不含 profile，使 `vectors` 与
`full` 共享目录。

**决定二：`documents.engine` 列不改名。**

初版设计写 `documents.engine → strategy` 迁移。不改。该列记录「这份文档由哪个引擎
索引」，与「用哪个策略」是两个概念——一个引擎可以有多套策略。列值仍为
`native` / `lightrag`，由 `IndexStrategy.engine` 做映射；不新增列、不迁移数据。

**验收（P6–P8 完成状态）**

- 注册 `NullStrategy` 后调度器无需修改即可调度 —— 已满足（探测策略用例）；
- `split_plane` 不 import `ingest_plane` —— 已满足（`tests/test_layout.py`）；
- `runtime_settings` 在两个平面内出现 0 次 —— 已满足；
- 同一 `(milvus_db, neo4j_db, workspace, model_pair)` 的两次入库命中同一引擎实例 ——
  已满足；模型对变化则重建；
- 任务运行中修改设置不影响该任务的快照，下一次任务使用新值 —— 已满足。

**未满足、留给 P9–P13 的一项：**

- `grep -r "ENGINE_NATIVE\|ENGINE_LIGHTRAG" rag_workbench` 返回 0。当前 35 处，
  全部位于旧线（`services/documents.py`、`services/conversions.py`、`services/engines.py`
  的常量定义）与 `split_plane/chunking.py` 的 `chunk_unit()`。新线（`ingest_plane`、
  `strategies`）已无分派点。旧线随 P9–P13 一并移除，届时该项自然成立；P6 不改旧线。

另外两项与初版设计不同：`api` 仍直接 import 两个平面（P9–P13 会把路由改为代理后
再收紧），工作目录键不含模型对（原因见上文「执行中才暴露的两点」）。

### P9 — 中台代理与回调

> 详细任务拆分见
> [`docs/plans/2026-12-21-p9-p13-three-processes.md`](plans/2026-12-21-p9-p13-three-processes.md)
> （P9–P13 合并为一份计划，共 9 个任务）。

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/proxy/split.py`、`ingest.py` | 两个 httpx 客户端，带 `X-Service-Token` |
| `rag_workbench/proxy/jobs.py` | `/api/jobs` 扇出合并与 `unavailable` 字段 |
| `rag_workbench/api/routes/internal.py` | `/internal/documents/{doc_id}/state` |
| `rag_workbench/api/routes/split.py`、`ingest.py` | 换源为代理；创建行、回滚、`ingesting` 置位 |
| `rag_workbench/api/routes/chat.py`、`graph.py` | 换源为入库服务 |

**验收**

- 公开接口面不变（`test_api_surface.py` 不改字通过）；
- 服务 5xx → 中台 502 且消息可读；
- 回调对已删除行返回 204 且不复活行；
- 一个服务下线时 `/api/jobs` 返回其余部分并带 `unavailable`。

### P10 — rag-split 进程

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/apps/split_app.py` | FastAPI 装配、`main()`、启动自愈与回调重发 |
| `rag_workbench/split_plane/jobs.py` | 独立账本 `data/split.sqlite3` |
| `rag_workbench/split_plane/routes.py` | `/v1/*` 路由 |
| `pyproject.toml` | 增加 `rag-split` 入口 |

**验收**

- 切分页在 Milvus / Neo4j / MinIO 全部不可用时仍可用；
- 杀掉 split 进程后中台返回明确错误而非超时；
- 重启后遗留 `running` 任务被标为失败并重发回调。

### P11 — rag-ingest 进程

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/apps/ingest_app.py` | FastAPI 装配、`main()`、启动自愈与回调重发 |
| `rag_workbench/ingest_plane/jobs.py` | 独立账本 `data/ingest.sqlite3` |
| `rag_workbench/ingest_plane/routes.py` | `/v1/*` 路由，含 `/v1/index/text`、`/v1/query`、`/v1/graph/*` |
| `rag_workbench/ingest_plane/prefetch.py` | 按 `doc_id` 拉取交接包并校验 sha256，缓存到本地工作目录 |
| `pyproject.toml` | 增加 `rag-ingest` 入口 |

**验收**

- 问答与图谱经入库服务返回来源与实体；
- 篡改交接包一个字节后入库失败并报告文件名；
- 缺失 `artifacts.json` 的 v1.1 包仍可入库。

### P12 — 旧线迁移至 `/v1`

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/services/documents.py` | `_ingest_lightrag`、`_reindex_lightrag`、`materialize` 的 lightrag 分支改为调 `rag-ingest` |
| `rag_workbench/services/conversions.py:217` | 删除逻辑改为调 `DELETE /v1/documents/{id}` |
| `rag_workbench/api/runtime.py` | 移除 `ingest.shutdown_pool()`、`lightrag_engine.shutdown_engine()` |

**验收**

- 旧线上传、重切、删除各执行一次，中台进程内不出现策略实例；
- `grep "get_pool\|query_engine" rag_workbench/api` 返回 0。

### P13 — documents 表迁移

**修改点**

| 文件 | 变更 |
|---|---|
| `rag_workbench/core/usage_store.py` | 增加 `staged_at`、`state_updated_at`；为既有 `chunked` 行回填 |
| `rag_workbench/api/routes/ingest.py` | 待入库列表判定改为 `staged_at IS NOT NULL` |
| `rag_workbench/core/reconcile.py` | 新增；中台启动时对齐两个服务的任务终态 |

**验收**

- 迁移后既有 `chunked` 行仍出现在待入库列表；
- 入库中的文档从列表消失；
- 停摆超时的行显示「状态未确认」。

### P14 — 前端

> 详细任务拆分见
> [`docs/plans/2026-12-21-p14-p17-adapter-and-finish.md`](plans/2026-12-21-p14-p17-adapter-and-finish.md)
> （P14–P17 合并为一份计划；其中侧栏、设置页、本域 Token 卡片已于 2026-12-20 完成）。

**修改点**

| 文件 | 变更 | 状态 |
|---|---|---|
| `webui/src/components/Shell.tsx` | 侧栏分为「处理 / 使用 / 工具」，设置收进单一入口 | 已完成 |
| `webui/src/pages/SettingsPage.tsx` | `GroupSpec` 增加 `section`；子导航按两组渲染 | 已完成 |
| `webui/src/pages/SplitPage.tsx`、`IngestPage.tsx` | 本域 Token 卡片、任务列表「本次 tokens」列 | 已完成 |
| `webui/src/pages/UsagePage.tsx` | 按域分组 | 已完成 |
| `webui/src/pages/OverviewPage.tsx` | 总量下增加切分/入库两行 | 已完成（2026-12-21） |
| `webui/src/api/endpoints.ts` | 新增用量与健康字段 | 已完成（`fetchJobsWithAvailability`） |
| `/api/health` | 增加「切分服务」「入库服务」两行 | 已完成（2026-12-21） |
| 三个任务页面 | `/api/jobs` 缺服务时显示非阻塞提示 | 已完成（2026-12-21） |

**验收**

- 侧栏分组与小标题符合 §9；
- 任务完成后页面即时显示本次用量；
- 前端测试与既有 vitest 用例通过。

**执行记录（2026-12-21）**：`/api/jobs` 的响应体保持纯列表，缺失的服务名在
`X-Unavailable-Services` 响应头（计划三已发布并由 `tests/test_jobs_fanout.py`
固定），前端因此新增一个读响应头的 `getWithHeaders`，而不是把响应体改成
`{jobs, unavailable}`。用量刷新按「进入终态的边沿」触发，页面打开时已经完成的
任务不会触发重取。

### P15 — 文档与清理

**修改点**

| 文件 | 变更 |
|---|---|
| `AGENTS.md` | 更新架构说明、三层分层、两套存储接入 |
| `README.md`、`README.en.md` | 三进程启动方式、`.env` 新增项 |
| `.env.example` | `STORAGE_BACKEND`、`PORT_BACKENDS`、`RAG_STORE_CLIENT_ID`、`RAG_STORE_CA_CERT`、`SERVICE_TOKEN`、`SERVICE_CALL_TIMEOUT`、`STALE_TASK_SECONDS` |
| `docs/PIPELINE-DOCX.md` | 拓扑图更新（已有，见该文档 §1） |
| `rag_workbench/runtime/`、`apps/` | 删除 `SPLIT_SERVICE_MODE`、`INGEST_SERVICE_MODE` 开关（已删除） |

**验收**

- 静态检查：中台不 import 两个平面；
- `pytest tests -q` 全绿；
- 前端构建与 vitest 通过。

**状态（2026-12-22）：已完成。** `SPLIT_SERVICE_MODE` / `INGEST_SERVICE_MODE`
与其本地分支已删除，三进程是唯一部署：

- `api/routes/split.py` / `ingest.py` 只保留代理路径，进程内的 `split_pool`、
  `run_split_job`、`run_qa_job`、`run_ingest_job` 已移走（服务侧 `split_plane/jobs.py`
  与 `ingest_plane/jobs.py` 本来就是同一实现，且带回写状态，删除的是重复品）；
- `services/documents.py`、`services/conversions.py` 的旧线 LightRAG 分支不再在
  进程内调用 `lightrag_ingest`，一律走 `rag-ingest`；
- `services/documents.py` 的 `_ingest_lightrag_remote` 有一处此前从未执行到的
  `save_chunkset(doc_id, ...)` 位置参数错误，本次一并修正；
- `/api/chat`、`/api/graph/*`、`/api/lightrag/status` 此前仍在中台构造引擎（计划三
  Task 7 把它们标为已完成，但实际只迁移了旧线的四个动作）。本次补齐：`rag-ingest`
  增加 `/v1/query`（`engine=lightrag`）、`/v1/graph/{labels/popular,labels/search,
  subgraph,status}`，中台改为代理；`tests/test_engine_isolation.py` 的
  `test_reads_reach_the_engine_through_rag_ingest` 固定这一点；
- `proxy/dispatch.py` 删除（唯一用途就是这两个开关）；`core/reconcile.py`、
  `runtime.shutdown()`、`/api/jobs`、`/api/health` 中的条件分支一并去掉。

验收：`grep -rn "SERVICE_MODE" rag_workbench` 为 0，其余两项全绿。

**后续（同日）：进程启停，而不是回到进程内。** 三进程要求开三个终端，日常不便。新增
`api/services.py`：中台启动时拉起两个服务（`AUTO_START_SERVICES`，默认开），总览页
「服务」卡片提供启动/停止。它**不改调用方式**：中台仍经 HTTP 调用，按钮只决定进程是否
存在，因此与被删除的 local/remote 开关性质相反。状态分三种——本进程启动的（可停止）、
外部启动的（只观察）、未运行的。有任务在跑时停止返回 409 并给出数量，`force=true` 才
取消；跨进程用 `data/services.lock` 的 `flock` 保证只有一个中台管理子进程。设计与计划见
`docs/superpowers/specs/2026-12-22-service-process-control-design.md` 与
`docs/superpowers/plans/2026-12-22-service-process-control.md`。

同期发现并修复一个与部署有关的缺陷：`CONTROL_SERVICE_URL` 原默认硬编码
`http://127.0.0.1:1579`，而 `.env` 里 `HOST=192.168.137.96`，中台并不监听回环地址，
服务回调必然失败、文档停在 `splitting`。现默认由 `HOST`/`PORT` 推导（通配地址取回环）。

### P16 — LightRAG 存储适配器（自包含，外部依赖）

**前置条件**：rag-store 完成自定义列、无向边、REST 删边三项修复。

**修改点**

| 文件 | 变更 |
|---|---|
| `LightRAG/lightrag/kg/rest_store_client.py` | 新增：单体 `httpx` 客户端（OAuth refresh、TLS `verify`、错误码映射、审计请求头） |
| `LightRAG/lightrag/kg/rest_store_impl.py` | 新增：`RestVectorDBStorage`（8 个 abstract + 计数器）、`RestGraphStorage`（18 个 abstract + 3 个批量方法覆盖） |
| `LightRAG/lightrag/kg/rest_store_register.py` | 新增：写入 `STORAGES` 并追加 `STORAGE_IMPLEMENTATIONS` 白名单 |
| `LightRAG/VENDOR.md` | 登记三个本地新增文件；移除对 `slim_lightrag.sh` 的引用 |
| `scripts/slim_lightrag.sh` | **删除**；重新同步上游时改为手工保留清单（`VENDOR.md` 说明） |
| `rag_workbench/services/lightrag_engine.py` | `start()` 向 `vector_db_storage_cls_kwargs` / `graph_storage_cls_kwargs` 注入 `doc_id`/`job_id`/`trace_id`；任务结束后读取适配器 `counters` |
| `rag_workbench/strategies/lightrag_graph.py` | 入库前后写审计记录、读回对账 |
| `.env.example` | `LIGHTRAG_VECTOR_STORAGE=RestVectorDBStorage`、`LIGHTRAG_GRAPH_STORAGE=RestGraphStorage`；`PORT_BACKENDS` 默认改为全 `store` |

**验收**

- entities / relationships / chunks 三个命名空间 upsert → query → delete 往返通过；
- `delete_entity_relation` 发出按字段过滤删除而非逐条读；
- 批量读覆盖后单次检索的 HTTP 往返数 ≤ 5；
- `verify_storage_implementation` 对两个自定义名返回通过；
- 适配器发出的请求携带 `X-Rag-Doc-Id` / `X-Rag-Job-Id` / `X-Rag-Trace`，
  rag-store 审计表可按 `doc_id` 过滤到对应条目；
- 任务结束后 `storage_ops` 存在一行 `status=verified`（或 `mismatch`）汇总。

**状态：部分完成（2026-12-21），被 rag-store 阻塞。**

对运行中的网关（0.2.0，`10.63.59.6:8765`）逐项实测：`/v1/openapi.json` 共 20 条
路由，上述验收项依赖的能力**一条都不存在**——集合不接受自定义列（`fields`、
`id_mode` 均 422）、没有按条件删除向量行的路由、读回与检索都不返回向量、没有
按 id 批量读节点/边。此外还有两条既有缺陷：`GET /v1/graph/edges` 与
`GET /v1/graph/nodes` 静默忽略查询参数，以及 REST 写入无法写入 Milvus 直接
创建的集合。完整复现见 `docs/RAG-STORE-API-FEEDBACK.md`（V1、V2、V3、G3、D1–D4）。

按 `AGENTS.md` 的「rag-store 的问题只上报、不在 workbench 里绕开」，P16 在存储侧
补齐前不实施：

- **已完成**：`LightRAG/lightrag/kg/rest_store_client.py`（自包含 httpx 客户端：
  TLS、401 刷新重试、错误映射、审计头），由 `tests/test_rest_store_client.py` 固定；
- **未实施**：`rest_store_impl.py`、`rest_store_register.py`、审计注入与读回对账；
- `LIGHTRAG_VECTOR_STORAGE` / `LIGHTRAG_GRAPH_STORAGE` 保持
  `MilvusVectorDBStorage` / `Neo4JStorage`。

### P17 — 清理 slim 脚本引用

**修改点**

| 文件 | 变更 |
|---|---|
| `.gitignore:26` | 移除 `slim_lightrag.sh` 注释 |
| `AGENTS.md:67` | 移除脚本引用，改为 `VENDOR.md` 的保留清单 |
| `README.md:217-218`、`README.en.md:238-239` | 移除脚本使用示例 |
| `LightRAG/VENDOR.md:11,26` | 改为「替换整树 + 手工保留本地新增文件」 |

**验收**

- `grep -r "slim_lightrag" .` 返回 0（除历史提交）。

---

## 13. 测试

### 13.1 新增测试

| 编号 | 断言 | 对应步骤 |
|---|---|---|
| T1 | `strategies/` 无 SDK import；业务层无 `storage_mode` | P6、P7 |
| T2 | 切分任务体与**内层池**的调用落 `domain='split'`；入库抽取落 `ingest` | P0 |
| T3 | 注册 `NullStrategy` 后 `ingest_plane` 无需修改即可调度 | P6 |
| T4 | 同一组 `VectorRow` 经两个运行时写入后读回字段逐一相等 | P2、P3 |
| T5 | 维度不符、非法 key、未 ensure 的 bucket、`top_k` 超上限在两个运行时均被拒绝且消息一致 | P1 |
| T6 | 两条路径产生字段结构相同的 `storage_ops` 行 | P5 |
| T7 | `delete_edge` 在 store 侧调 `DELETE /v1/graph/edges`、在 direct 侧用无向匹配；两侧均幂等 | P1、P3 |
| T8 | OAuth：401→刷新→重试；刷新失败→需重新连接；token 文件权限 0600 | P3 |
| T9 | TLS：`RAG_STORE_CA_CERT` 生效；缺失时错误可操作 | P3 |
| T10 | 快照：设置写入后下一次请求反映新值；服务侧不 import `runtime_settings` | P8 |
| T11 | 代理契约：转发路径、`X-Service-Token`、5xx→502 | P9 |
| T12 | 交接完整性：sha256 一致；篡改一个字节→失败并报文件名；缺 `artifacts.json` 仍可入库 | P11 |
| T13 | 状态机与对账：4xx 删除行；回调不复活已删行；重启重发；超时标记 | P9、P13 |
| T14 | 待入库列表：`staged_at` 为空不出现；迁移后旧行仍出现 | P13 |
| T15 | 任务路由：`sp_`/`in_`/`qa_` 分发；无前缀走本进程；`unavailable` 字段 | P9 |
| T16 | 旧线：lightrag 分支打到 `/v1/index/text` 与 `DELETE /v1/documents/{id}` | P12 |
| T17 | 两个自定义存储名通过 `verify_storage_implementation`；仅注册 `STORAGES` 时失败 | P16 |
| T18 | 适配器请求携带 `X-Rag-Doc-Id`/`X-Rag-Job-Id`/`X-Rag-Trace` | P16 |
| T19 | 入库前 `sha256(text)` 与 `artifacts.json` 一致；不一致时拒绝入库 | P16 |
| T20 | 入库后读回 chunks 与 `chunks.jsonl` 逐条相等；不符时记 `status=mismatch` | P16 |

### 13.2 保持不变

`tests/test_api_surface.py` 与 `tests/test_web_ui.py` 不作修改，作为「公开接口面
不变」的验收依据。

### 13.3 验证方式

单元与契约测试使用 fake / `MockTransport`，不依赖运行中的 Milvus / MinIO /
Neo4j / rag-store。真实环境验证按仓库惯例人工执行一次：三进程启动 + 一次增删查
+ 一次切分到入库全流程。

---

## 14. 风险

| 风险 | 影响 | 应对 |
|---|---|---|
| 问答/图谱改由入库服务提供 | 入库不可用时问答与图谱返回 503 | 页面明确提示；同期部署与重启；README 声明依赖 |
| 入库依赖切分服务在线 | 切分成功后 split 不可用则该文档无法入库 | 入库在任务开始时拉取并缓存交接包，任务内不再依赖；跨任务仍依赖 |
| 旧线改为 HTTP 调用 | 进度由逐片降为粗粒度；超时配置影响可用性 | 调用前后各记一次步骤；超时用 `SERVICE_CALL_TIMEOUT` |
| 模型选择进入策略实例键 | 更换模型产生新实例，首次调用变慢 | 正确性代价；原行为是设置页对入库不生效 |
| LightRAG 适配器 26 个方法 | 框架化中工作量最大项 | 独立排期（P16）；就绪前 `PORT_BACKENDS` 指向 `direct` |
| 两套运行时行为漂移 | 切换后端结果不一致 | 共同子集写入 `ports`，由 T4/T5 强制 |
| `ENGINE_*` 移除为破坏性重构 | 30 处分派点、7 个文件 | 先并存后删除；在单进程内完成（P0–P6） |
| 三份 SQLite | 无法跨域 JOIN | 域聚合经 HTTP；`unavailable` 显式暴露 |
| 回调丢失 | 行停留于 `splitting`/`ingesting` | 服务启动重发 + 中台启动对齐 + 超时标记 + 手动核对 |
| 设置仅影响新任务 | 运行中任务使用旧参数 | 设计如此；manifest 记录本次实际值 |
| 两棵代码树 / 两个 venv | 切分边界漂移 | 三进程同 `PROJECT_ROOT`；manifest 记录 `schema_version`；交接校验 sha256 |
| rag-store 修复未完成 | 图与 LightRAG 向量不可用 | 逐端口 `PORT_BACKENDS` 切换，其余部分不阻塞 |
| 账号改为 `member` | `presign.url` 被隐藏，大对象不可读 | 保持 `admin`，或调大 `RAG_STORE_MAX_INLINE_KB` |

---

## 15. 配置项汇总

新增项需同步写入 `.env.example`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `STORAGE_BACKEND` | `store` | `store` 或 `direct` |
| `PORT_BACKENDS` | 空（全部跟随 `STORAGE_BACKEND`） | 逐端口覆盖：`objects:store,vectors:store,graphs:direct,kv:local` |
| `RAG_STORE_CLIENT_ID` | `workbench` | OAuth 客户端 id |
| `RAG_STORE_CA_CERT` | 空 | 网关 CA 路径，传予 `httpx.verify` |
| `RAG_STORE_TOKEN_FILE` | `data/store-tokens.json` | token 持久化路径（0600） |
| `SERVICE_TOKEN` | 空 | 服务间调用凭据；空表示仅回环 |
| `SERVICE_CALL_TIMEOUT` | `1800` | 旧线同步入库超时（秒） |
| `STALE_TASK_SECONDS` | `1800` | 任务停留超时阈值 |
| `SPLIT_SERVICE_URL` | `http://127.0.0.1:8101` | 中台代理目标 |
| `INGEST_SERVICE_URL` | `http://127.0.0.1:8102` | 中台代理目标 |
| `LIGHTRAG_VECTOR_STORAGE` | `MilvusVectorDBStorage`（`RestVectorDBStorage` 待 rag-store 补齐，见 P16 状态） | LightRAG 向量存储类 |
| `LIGHTRAG_GRAPH_STORAGE` | `Neo4JStorage`（`RestGraphStorage` 待 rag-store 补齐） | LightRAG 图存储类 |

---

## 16. 决策记录

以下各项已确认，实施时按此执行。

| 编号 | 决策 |
|---|---|
| D1 | 部署形态：同机三进程，产物经 HTTP 交接 |
| D2 | 旧线 LightRAG 分支迁至 `rag-ingest`，中台不再构造引擎 |
| D3 | 设置以完整快照随任务下发，两个服务不读 `app_settings` |
| D4 | 设计文档位置：`docs/SPLIT-INGEST-SERVICES.md` |
| D5 | `文档转换`页归属「分析」 |
| D6 | 服务端口：`8101`（切分）、`8102`（入库） |
| D7 | 保留迁移期 `SPLIT_SERVICE_MODE` / `INGEST_SERVICE_MODE` 开关，P15 删除（已于 2026-12-22 删除） |
| D8 | 旧线 HTTP 调用超时使用 `SERVICE_CALL_TIMEOUT`（默认 1800 秒） |
| D9 | `documents.engine` 列改名为 `strategy`；API 响应保留 `engine` 别名一个版本 |
| D10 | LightRAG 适配层采用甲方案：`LightRAG/lightrag/kg/` 内自包含 `httpx` 客户端 |
| D11 | 删除 `scripts/slim_lightrag.sh`；重新同步上游改为手工保留清单 |
| D12 | LightRAG 路径审计由四个落点构成（§10.6），不做逐请求拦截 |
| D13 | `rag-store` 修复未完成前，图与 LightRAG 向量经 `PORT_BACKENDS` 指向 `direct` |
| D14 | P16 的自定义列/按条件删/批量读在 rag-store 补齐前不实施；workbench 不实现网关的能力（2026-12-21 实测，见 `docs/RAG-STORE-API-FEEDBACK.md`） |
| D15 | `/api/jobs` 的缺失服务名继续走 `X-Unavailable-Services` 响应头，不改响应体（计划三已发布并固定） |

仍待确认：

1. rag-store 修复完成后，`MILVUS_URI` / `NEO4J_URI` 是否从 `.env.example` 移除？
   保留则 `DirectRuntime` 可作回退，移除则部署更简洁但失去回退路径。
