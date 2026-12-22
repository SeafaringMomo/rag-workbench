# rag-workbench — 文档切分与入库工作台

单用户的 RAG 工作台：把文档解析、切分、索引、问答拆成可单独操作的步骤，并让同一份
源文本可以落到两种互相排斥的检索引擎上——工作台自己的 **native** 向量库，或带知识
图谱的 **LightRAG**。

> 版本 `v0.2.0`。English documentation: [README.en.md](README.en.md)

---

## 1. 设计取舍

文档从原始文件到可检索，涉及解析、切分、索引三个环节，各环节的变更频率与运行成本不同：
切分参数需要反复调整，入库依赖外部存储的可用性，图谱抽取的成本显著高于向量写入。本项
目按这些差异划分步骤：

- **切分与入库分离。** 切分只写本地暂存区，不访问数据库与存储网关；入库阶段再选择目标
  存储。调整切分参数不会触发索引重建。
- **两种切分方式并存。** 固定 token 窗口切分与 AI 辅助切分（模型返回断点位置，不返回
  文本）。同一份文档可分别切分并比较结果，再决定入库版本。
- **三处存储独立控制。** MinIO（原件与切片包）、Milvus（向量）、Neo4j（图谱）三个开关
  相互独立，图谱抽取可按文档跳过，无需为该步骤承担成本。
- **两种引擎互斥。** 一份文档仅由一个引擎索引，切分方式与全部存储位置由该选择统一确定，
  不存在同一文档在两类索引中状态不一致的情况。
- **存储接入点唯一。** 业务代码不直接引用 Milvus / MinIO / Neo4j 的 SDK，也不判断当前
  的后端实现；切换后端只需一个环境变量。

## 2. 功能

| 页面 | 功能 |
| --- | --- |
| 总览 | 流程入口、最近任务、本地暂存区占用、模型选择、各服务连通状态、Token 用量摘要 |
| 文档切分 | 上传 → 解析 → 切分，产物只写 `data/staging/<doc_id>/`。切片预览、ZIP 下载（切片三种格式 + manifest + 原件 + 解析产物）；可选生成问答对；可单独用 MinerU 解析 |
| 文档入库 | 从暂存区挑文档，勾选 MinIO / Milvus / Neo4j 三个独立开关，选 bucket、Milvus 数据库、workspace；进度与失败原因逐文档显示 |
| 知识图谱 | 按连接度列出 LightRAG 抽取的实体、模糊搜索、点选展开子图；Canvas 力导向布局，可缩放拖拽 |
| 知识问答 | Markdown 渲染、多轮对话、来源与命中实体可折叠；检索模式可切换 |
| 文档转换 | MinerU 批量转换，产出统一 JSON（`schema: rag.document`）+ Markdown，可打包下载 |
| Token 用量 | 按模型统计调用次数与 Token，按域（切分 / 入库 / 问答）分别计数 |
| 设置 | 切分、AI 切分、问答对、MinerU、入库默认值五组，可在线修改、无需重启 |

**切分方式**

- **固定切分**：LightRAG 的 token 窗口切分，参数为目标长度与重叠，单位为 **token**。
- **AI 辅助切分**：模型读取一个原文窗口，返回「新段落开头的 12–20 个连续字符」作为锚点；
  服务端以 `str.find` 在原文中定位后切开。模型输出不进入索引，仅用于确定位置；无法定位
  的锚点被丢弃并计入 `manifest.dropped_anchors`，不做推断。

**入库组合**

| MinIO | Milvus | Neo4j | profile | 结果 |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | 原件 + 向量 + 图谱 |
| ✓ | ✓ | | `vectors` | 原件 + 向量，跳过实体抽取 |
| ✓ | | ✓ | `graph` | 原件 + 图谱，不可向量检索 |
| ✓ | | | `archive` | 只归档，不建索引 |
| | ✓ | ✓ | `full` | 同 `full`，但不复制原件 |
| | ✓ | | `vectors` | 同上 |
| | | ✓ | `graph` | 同上 |
| | | | — | 拒绝（422） |

勾选 Neo4j 时每个切片都要调用 LLM 做实体抽取，成本远高于只写向量，适合对图谱检索有
收益的文档，不适合批量灌数据。

## 3. 框架

```
  浏览器 ──► ┌──────────────────────────────┐
             │ rag-workbench  中台            │
             │  api/routes/*  /  documents 表 │
             │  只代理，不切分、不构造引擎     │
             └───────┬──────────────┬────────┘
                     │ /api/split/* │ /api/ingest/*  /api/chat  /api/graph/*
                     ▼              ▼
        ┌────────────────────┐  ┌──────────────────────────────┐
        │ rag-split :8101    │  │ rag-ingest :8102             │
        │ 解析 / 切分 / 问答对│  │ 策略调度 / LightRAG 引擎池    │
        │ data/split.sqlite3 │  │ data/ingest.sqlite3          │
        │ data/staging/<id>/ │  │                              │
        │ 不访问任何存储      │  │      │                       │
        └────────────────────┘  └──────┼───────────────────────┘
                                       ▼
                               ┌───────────────┐
                               │  ports/       │  objects / vectors / graphs / kv
                               └───────┬───────┘
                                       ▼
                               ┌───────────────┐
                               │  runtime/     │  唯一读取 STORAGE_BACKEND 的地方
                               └───────┬───────┘
                         ┌─────────┴─────────┐
                         ▼                   ▼
                  adapters/store/       adapters/direct/
                  （rag-store HTTP）    （Milvus / MinIO / Neo4j SDK）
```

**分层约定**（`tests/test_storage_runtime.py` 会断言）：

- 业务代码只看到 `ports/` 里的四个接口，**不判断**后端是 store 还是 direct；
- `runtime/` 是唯一读取 `STORAGE_BACKEND` / `PORT_BACKENDS` 的模块；
- 输入校验在 `ports/validate.py`，坏参数在两个后端之前就被拒绝；
- 每次写操作都落一行 `audit/storage_ops`，直连路径因此仍可与网关自己的审计对照。

**两个引擎的存储映射**（`services/engines.py` 是唯一定义处）

| engine | 切分 | MinIO | Milvus | 图 |
| --- | --- | --- | --- | --- |
| `native` | 工作台字符切分（`CHUNK_SIZE` / `CHUNK_OVERLAP`） | `MINIO_BUCKET` | `MILVUS_COLLECTION` | 无 |
| `lightrag` | LightRAG token 切分（`LIGHTRAG_CHUNK_TOKEN_SIZE`） | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` 等 | Neo4j，标签 `<workspace>` |

字符数与 token 数不可互换，两套参数相互独立。

**单一 LightRAG 实例，只在 `rag-ingest` 里。** 该实例的工作目录保存文档与实体的 KV
分片，其存储也绑定在解析后的 Milvus 数据库与 workspace 上，因此写入与查询必须使用同一
实例，而这个实例只存在于 `rag-ingest`：中台的 `/api/chat`、`/api/graph/*`、
`/api/lightrag/status` 都经 `/v1` 转发过去，不在这里构造引擎。`ingest.EnginePool`
持有实例池，构造过程串行执行（LightRAG 在构造时读取环境变量），`LightRAGEngine`
独立持有一个事件循环线程。

## 4. 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.12、FastAPI、Pydantic v2、uvicorn |
| 前端 | React 19、TypeScript、Vite；react-query（服务端数据）、zustand（主题与提示）；sigma + graphology（图谱）；react-markdown + rehype-sanitize |
| 模型 | 任意 OpenAI 兼容端点（`AI_BASE_URL`），chat 与 embedding 都经 `core/model_registry` 统一选型与记账 |
| 解析 | MinerU（远程服务，可选）；不可达时回退 MarkItDown |
| 存储 | Milvus（向量）、MinIO（对象）、Neo4j（图，可选） |
| 检索引擎 | 工作台 native；[LightRAG](https://github.com/HKUDS/LightRAG)（裁剪版随仓库提供，MIT） |
| 存储网关 | [rag-store](https://github.com/)（独立仓库，通过 HTTP `/v1` 调用，本仓库不 import） |
| 本地状态 | SQLite（Token 账本、任务进度、设置覆盖、存储审计） |
| 测试 | pytest（后端）、vitest（前端） |

运行依赖以 `pyproject.toml` 的声明为准；LightRAG 与 tiktoken 词表随仓库提供，无需额外下载。

## 5. 快速开始

**前置**：Python 3.12、[uv](https://docs.astral.sh/uv/)、Node 20+（仅前端构建）。

```bash
uv sync                          # 建 .venv 并安装依赖
cp .env.example .env             # 然后填 AI_API_KEY 与各服务地址
```

切分与入库各自是一个进程，中台只代理。**中台启动时会自动把它们拉起来**
（`AUTO_START_SERVICES=true`，默认），所以日常只需一条命令：

```bash
.venv/bin/python app.py                             # 中台（端口见 HOST / PORT）
```

总览页的「服务」卡片显示两个服务的状态，并提供**启动 / 停止**按钮——它只负责进程的
启停，不改变服务内部的任何状态。停止一个还有任务在跑的服务会先询问，因为停止会取消
这些任务。

也可以仍按老办法各开一个终端（同一代码树、同一 `.venv`、同一 `.env`）；中台会把这种
「外部启动」的进程识别出来，只观察、不提供停止按钮：

```bash
.venv/bin/python -m rag_workbench.apps.split_app    # 切分 :8101
.venv/bin/python -m rag_workbench.apps.ingest_app   # 入库 :8102
.venv/bin/python app.py                             # 中台
```

打开 `http://127.0.0.1:8000`（端口见 `.env` 的 `HOST` / `PORT`），API 文档在 `/docs`。

三个进程互相调用的地址来自 `.env`：`SPLIT_SERVICE_URL`、`INGEST_SERVICE_URL`，
以及两个服务回调中台用的 `CONTROL_SERVICE_URL`。它的默认值跟随 `HOST` / `PORT`
（绑定 `0.0.0.0` 时取回环地址），所以通常无需设置；若显式配置，必须与中台实际监听的
地址一致，否则切分/入库完成后文档状态不会回写。
`SERVICE_TOKEN` 是可选的回环护栏，留空表示只接受本机调用。

**存储接入**：默认为 rag-store（`STORAGE_BACKEND=store`），需先启动该服务：

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

不启用网关时，在 `.env` 设 `STORAGE_BACKEND=direct` 以直连 SDK；也可仅切换单个端口，
例如 `PORT_BACKENDS=graphs:direct` 使图谱直连 Neo4j、其余端口仍经网关。

**为什么分成三个进程。** 切分在存储全部下线时仍可用（它不访问任何存储），而
LightRAG 引擎只有一个所有者（`rag-ingest`），中台不再持有引擎。中台只代理，
没有回到进程内的开关——一个能回到进程内的模式会让两处同时拥有同一个引擎的工作目录。
三个进程必须使用同一份 LightRAG 与 tiktoken，否则下载的切片与索引中的切片边界
不一致。

`/api/jobs` 合并两个服务的账本与本进程自己的记录；任一服务下线时返回其余部分，
页面据此显示一行非阻塞提示（`切分服务未连接` 等），响应头 `X-Unavailable-Services`
标明缺失的服务；`/api/health` 为两个服务各列一行，并用独立的短超时探测（不沿用
入库调用的 30 分钟超时）。

**LightRAG 的向量与图谱目前仍直连 Milvus / Neo4j**（`LIGHTRAG_VECTOR_STORAGE` /
`LIGHTRAG_GRAPH_STORAGE`）。改由 rag-store `/v1` 承载所需的能力（集合自定义列、
按条件删向量、读回向量、批量读节点/边）网关尚未提供，实测记录见
[`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md)。

**rag-store 使用 oauth 模式时**，需先完成一次授权（设备码流程，在浏览器中批准，无需运行
回调服务）。该脚本不属于本仓库：授权是对网关自身的操作，放在同级的 `create-oauth/` 目录：

```bash
cd ../create-oauth && python3 store_authorize.py
```

脚本会读本仓库的 `.env` 取得网关地址与 CA。凭据写入 `RAG_STORE_TOKEN_FILE`
（默认 `data/store-tokens.json`，权限 0600），此后自动刷新。

**前端**：

```bash
cd webui
npm install
npm run dev      # 5173，/api 代理到 8000
npm run build    # 产出 dist/，FastAPI 下次启动即挂载
npm test         # vitest
```

未构建时 `/` 返回 503 并给出构建命令；未知的 `/api/*` 始终返回 404，不由前端路由接管。

**离线部署**：LightRAG 源码与 tiktoken 词表均在仓库内，整个目录打包迁移后即可运行
（`.venv` 需以 `uv venv --relocatable` 重建，见 §8）。

## 6. 配置

`.env`（不提交）是运行配置的来源，`.env.example` 是模板。主要分组：

| 组 | 键 |
| --- | --- |
| 服务 | `HOST`、`PORT`、`CORS_ORIGINS` |
| 模型 | `AI_BASE_URL`、`AI_API_KEY`、`CHAT_MODEL`、`EMBEDDING_MODEL`、`MODELS` |
| 切分 | `CHUNK_SIZE`、`CHUNK_OVERLAP`、`LIGHTRAG_CHUNK_TOKEN_SIZE`、`AI_CHUNK_*`、`QA_*` |
| 存储 | `MILVUS_URI`、`MINIO_ENDPOINT`、`NEO4J_URI`、各 bucket 与 collection |
| 存储接入 | `STORAGE_BACKEND`、`PORT_BACKENDS`、`RAG_STORE_*` |
| 服务拆分 | `SPLIT_SERVICE_URL`、`INGEST_SERVICE_URL`、`CONTROL_SERVICE_URL`、`AUTO_START_SERVICES`、`SERVICE_START_TIMEOUT`、`SERVICE_STOP_TIMEOUT`、`SERVICE_TOKEN`、`SERVICE_CALL_TIMEOUT`、`STALE_TASK_SECONDS`、`SPLIT_LEDGER`、`INGEST_LEDGER` |
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`、`LIGHTRAG_GRAPH_STORAGE`、`LIGHTRAG_WORKSPACE`、`DEFAULT_ENGINE` |
| 管道 | `STAGING_DIR`、`MINERU_URL` |

切分、AI 切分、问答对、MinerU、入库默认值五组亦可在「设置」页修改，写入
`/api/settings/<group>`：立即生效、不改写 `.env`，删除该组即恢复默认值。

## 7. 数据外发

工作台向四类外部服务发送数据：模型端点、MinerU、存储网关（或直连的数据库），以及
LightRAG 在实体抽取时调用的同一个模型端点。各端点的数据内容、控制开关，以及不经过
工作台的流量，见 **[`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md)**。

要点：

- 模型端点接收**原文片段**（AI 切分窗口、问答对切片、图谱抽取切片）；
- MinerU 接收**整份原始文件**；
- 存储网关接收切分产物与向量；**LightRAG 的向量与图谱不经过网关**，直连数据库；
- 超过内联上限的对象经预签名 URL 读取，字节在工作台与 MinIO 之间直接传输，**不经过
  网关**，因此不在网关审计范围内；工作台另记一行 `storage_ops`。

## 8. 目录结构

```
app.py                 薄启动器，保留 `uvicorn app:app`
rag_workbench/
  config.py            环境配置（相对路径按项目根解析）
  paths.py             项目根 / webui / data / logs / tiktoken 词表定位
  core/                model_registry、usage_store（SQLite 账本）、settings_store、object_keys
  parsing/             document_parser（统一文档 schema）、mineru_client
  shared/              两个 plane 的契约：settings（RunSettings 快照）、chunks
                       （Chunk 与两个渲染器）、staging（暂存区）
  split_plane/         文档 → 切片：split、ai_chunking、qa、chunking、chunksets、
                       jobs（rag-split 的任务执行）、routes（/v1）
  ingest_plane/        切片 → 索引 → 回答：ingest（策略调度）、chat、
                       jobs（rag-ingest 的任务执行）、routes（/v1）
  strategies/          索引目标：协议与注册表、char_chunk、lightrag_graph、engine_cache
  services/            转换与引擎：documents、conversions、embedding、engines、
                       lightrag_runtime / bridge / engine / ingest
  apps/                两个服务入口：split_app（:8101）、ingest_app（:8102）
  ports/               四个存储接口、数据类、共享校验
  runtime/             唯一决定每个端口用哪个适配器的地方
  adapters/store/      rag-store `/v1` 适配器（client、token_store、objects、vectors、graphs）
  adapters/direct/     SDK 直连适配器 + 本地 JSON KV
  audit/               storage_ops，两条路径同构的操作记录
  api/                 app.py 装配 + routes/ 按域拆分（只代理，不执行两个平面）
  proxy/               中台对两个服务的客户端与 /api/jobs 合并
  vendor/tiktoken/     tiktoken 词表（离线可用，见该目录 README）
webui/                 React 19 + TypeScript，构建到 dist/，FastAPI 挂到 /
scripts/               运维笔记本（Milvus / MinIO 管理）
tests/
LightRAG/              裁剪版 LightRAG（MIT，见 LightRAG/VENDOR.md）
```

与工作目录无关：`webui/`、`data/`、`logs/`、`.env` 均由包位置解析，从任意目录启动或
整体迁移后指向同一位置。

**可迁移的虚拟环境**：`uv` 默认的 `.venv` 含绝对路径，整包拷贝后失效。需连同环境迁移时：

```bash
uv venv --relocatable --python 3.12
uv sync
```

## 9. 开发与测试

```bash
.venv/bin/python -m pytest tests -q       # 全量，约 30 秒
.venv/bin/python -m pytest tests/test_x.py
```

- 测试使用假实现，无需 Milvus / MinIO / Neo4j 或网关即可运行。
- 修改存储客户端、模型桥接或网关后，需**连接真实服务手动验证一次**；测试固定的是契约，
  而非 provider 的行为。
- `tests/conftest.py` 在收集阶段校验 tiktoken 词表；缺失时立即中止并给出恢复方法，
  以免全部切分测试阻塞于 DNS 查询。
- 新增接口需提供契约测试（`tests/test_split_ingest_routes.py`）并登记至
  `tests/test_api_surface.py` 的固定清单。
- 前端测试与代码同目录（`webui/src/**/*.test.ts`）。

代码风格：Python 3.12、类型注解、`from rag_workbench...` 绝对导入、使用 `logging`
而非 `print`；注释与提交信息使用英文，面向用户的文案可为中文。

## 10. 边界与已知限制

- Token 数以 API 返回的 usage 为准；无 usage 时标记为估算。
- PDF 与图片经 MinerU 解析；未配置或不可达时回退 MarkItDown（PDF 提取质量较低）。
- 查询拒绝使用与索引不匹配的 embedding 模型；更换模型需重建索引。
- 转换任务在进程内线程池执行；重启时未完成的任务标记为失败且可重试。
- 切分与入库各自是独立进程。中台默认自动拉起它们；若关闭 `AUTO_START_SERVICES` 且
  没有手动启动，这两类请求返回 502，页面会显示「切分服务未连接 / 入库服务未连接」。
- 中台退出时会停掉**自己启动的、当前空闲的**服务；正在跑任务的服务会被留下继续完成
  （下次启动时识别为外部启动）。外部启动的进程不受影响。按钮不跨主机，也不能暂停
  服务内部的队列。
- LightRAG 的向量与图谱仍直连 Milvus / Neo4j：rag-store 尚未提供自定义列、按条件
  删向量、读回向量与批量读节点/边（见 `docs/RAG-STORE-API-FEEDBACK.md`）。
- 请求日志仅记录路径、状态码与耗时，不记录密钥、提示词正文或文档内容。
- `graph` 与 `archive` 两种 profile 的文档不可向量检索；`graph` 的切片仍可经图谱访问。

## 11. 相关文档

- [`docs/FEATURES.md`](docs/FEATURES.md) — 功能说明书：每个页面的操作、参数含义与边界
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — 数据外发接口：各端点接收的数据内容与控制方式
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — 以 docx 为例的完整数据链路
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — 切分/入库拆分与存储框架的技术方案
- [`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md) — 给存储网关的问题与需求记录
- [`AGENTS.md`](AGENTS.md) — 架构约定与仓库规则
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — 裁剪版 LightRAG 的保留清单
