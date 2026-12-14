# rag-workbench — 模型与 RAG 工作台

面向单用户的 FastAPI Web 原型：OpenAI 兼容模型连通检查与聊天、BGE 向量调用、MinerU/MarkItDown 文档解析与批量转换、**LightRAG 图谱增强检索**、Milvus 向量检索、MinIO 原件存储、SQLite Token 用量账本。存储读写经独立的 `rag-store` 存储网关，本仓库只保留客户端。

> 当前为测试阶段版本：`v0.1.0`。English documentation: [README.en.md](README.en.md)

## 功能概览

| 页面 | 说明 |
| --- | --- |
| 总览 | 流程入口与最近任务；本地暂存区占用；模型选择；服务连通状态；Token 用量 |
| 文档切分 | **独立页面**。上传 → 解析 → 切分，结果只写入本地暂存区，不建索引。迅速切分（固定 token）与 AI 辅助切分（模型识别语义断点）；可选生成问答对；可选 MinerU 解析并可下载解析产物；切片预览与 ZIP 下载 |
| 文档入库 | **独立页面**。三个互相独立的开关：MinIO（原件与切片包）、Milvus（向量）、Neo4j（图谱）。可设置 bucket、Milvus 数据库 / workspace；Milvus collection 名由 LightRAG 决定，页面只读展示 |
| 知识图谱 | 浏览 LightRAG 从文档中抽取的实体关系图：按连接度列出实体、模糊搜索、点选实体展开子图；Canvas 力导向布局（sigma + graphology），支持缩放、拖拽、查看实体属性 |
| 知识问答 | Markdown 渲染、多轮对话、来源与实体可折叠查看；LightRAG 的检索模式可切换 |
| 文档转换 | MinerU 批量转换，产出统一 JSON（`schema: rag.document`）+ Markdown；可下载 ZIP |
| Token 用量 | 按模型统计调用次数与 Token、最近调用明细 |
| 设置 | 切分 / AI 切分 / 问答对 / MinerU / 入库默认值五组；各页面的齿轮图标直接跳到对应分组 |
| 存储设置 | 在线修改 MinIO / Milvus 地址、测试连接、恢复 .env 默认；展示两套 bucket 与 collection |

## 服务拓扑：外部组件均为远程服务

**本机只运行工作台与 MCP 网关**，下列组件全部部署在远程主机，通过 `.env` 中的地址访问，本仓库不包含它们的安装或编排文件：

| 组件 | 用途 | 默认端口 | 配置项 |
| --- | --- | --- | --- |
| 大模型网关（OpenAI 兼容） | chat / embedding | 由服务商决定 | `AI_BASE_URL`、`AI_API_KEY`、`CHAT_MODEL`、`EMBEDDING_MODEL` |
| MinerU | 文档解析 | 30080 | `MINERU_URL` |
| Milvus | 向量存储 | 19530（gRPC） | `MILVUS_URI` |
| MinIO | 原件存储 | 9000（S3 API） | `MINIO_ENDPOINT` |
| Neo4j | LightRAG 图存储（可选） | 7687（bolt） | `NEO4J_URI` |

地址格式示例：`MILVUS_URI=http://10.63.59.6:19530`、`MINIO_ENDPOINT=10.63.59.6:9000`、`NEO4J_URI=bolt://10.63.59.6:7687`、`MINERU_URL=http://<host>:30080`。任一服务不可达时，相关功能报错但不影响其他功能；「总览」页的连通状态会逐个标出。

## 存储设置与自动建库

「存储设置」页可修改 Milvus（gRPC，默认 19530）与 MinIO（S3 API，默认 9000）的地址和端口，保存后立即生效并写入本地 SQLite（`app_settings` 表），**不会改写 `.env`**；点「恢复 .env 默认」可清除覆盖值。页面同时提供跳转按钮：

- Milvus 管理界面：`http://<host>:9091`
- MinIO 管理界面：`http://<host>:9001`

容错行为：

- `MINIO_BUCKET` 指向的 bucket 不存在时自动创建；
- `MILVUS_DATABASE` 指向的数据库不存在时自动创建（Milvus 数据库名仅允许字母、数字、下划线，非法字符会被替换为 `_` 并记录告警）；
- collection 不存在时按实际 embedding 维度创建 schema、AUTOINDEX 索引并加载；
- 地址不可达时「测试连接」在数秒内返回错误，不会长时间挂起。

## 配置

```bash
cp .env.example .env      # 然后填写 AI_API_KEY 与各远程服务地址
```

**.env.example 与 .env 结构一一对应，按「模型服务 / Milvus·MinIO / MinerU / Neo4j / LightRAG / 存储网关 / 本机运行」分段；模板中所有密码与密钥均为空或占位值。`.env` 含密钥，**不要提交到任何仓库或外部服务**；仓库只保留 `.env.example`。网关（`rag-store` 仓库）有自己的一份 `.env`，两边共享的键（`RAG_STORE_AUTH_MODE`、`RAG_STORE_DEV_TOKEN`、端口）需要保持一致。

## 启动

需要 Python 3.12 与 [uv](https://docs.astral.sh/uv/)：

```bash
uv sync                      # 按 pyproject.toml 建 .venv 并装依赖
uv run python app.py         # 或 uv run rag-workbench
```

存储读写默认经存储网关，所以**先把网关跑起来**（它在 `rag-store` 仓库，是一个独立服务）：

```bash
cd ../rag-store && docker run --rm -p 127.0.0.1:8765:8765 rag-store
# 或从源码：cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

网关默认只提供 REST（`/v1`）。本仓库的客户端目前走网关的 MCP 挂载，因此网关需以
`RAG_STORE_MCP_ENABLED=true` 启动。

只想直连 Milvus / MinIO 时，可在 `.env` 设 `RAG_STORE_STORAGE_MODE=direct`，这样不必启动网关。

打开 `http://127.0.0.1:8000`（地址与端口由 `.env` 的 `HOST` / `PORT` 决定），API 文档在 `/docs`。

工作目录无关：`webui/`、`data/`、`logs/` 与 `.env` 都由 `rag_workbench/paths.py` 按包位置定位，从任意目录启动、或把整个项目目录搬走后都指向同一处。

### 两步流程：先切分，再入库

知识库拆成两个独立页面，切分与入库互不阻塞：**切分只写本地暂存区**（`data/staging/<doc_id>/`），
因此切分不需要数据库，也不需要存储网关；入库页再决定写哪些存储。

| 步骤 | 页面 | 接口 | 产物 |
|---|---|---|---|
| 切分 | 文档切分 | `POST /api/split/jobs`（multipart） | `data/staging/<doc_id>/` 下的 `chunks.jsonl`、`chunks.md`、`text.txt`、`manifest.json` 与原件 |
| 预览 | 文档切分 | `GET /api/split/documents/{id}/chunks` | 分页查看切片正文、页码与章节 |
| 下载切片 | 文档切分 | `GET /api/split/documents/{id}/chunks.zip` | ZIP：切片三种格式 + manifest + 原件 + 解析产物 |
| 问答对 | 文档切分 | `POST` / `GET /api/split/documents/{id}/qa`、`GET .../qa.zip` | `qa.jsonl` + `qa.csv` + `manifest.json` |
| 解析产物 | 文档切分 | `GET /api/split/documents/{id}/parse.zip` | MinerU 的 Markdown（`content_list.json` / 图片目前未写入，见 [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md)） |
| 入库 | 文档入库 | `POST /api/ingest/jobs`（JSON） | 按所选目标写入 MinIO / Milvus / Neo4j |
| 进度 | 两页共用 | `GET /api/jobs`、`GET /api/jobs/{job_id}` | `jobs` / `job_items` / `job_steps` |

**两种切分方式**：

- **迅速切分**：LightRAG 的固定 token 切分，参数是目标长度与重叠（都是 token，不是字符）。
- **AI 辅助切分**：模型只看一个原文窗口，返回「新段落开头的连续 12–20 个字符」作为锚点，
  服务端用 `str.find` 在原文中定位再切开。模型生成的内容**永远不会进入索引**——它只提供
  位置。定位不到（模型编造）的锚点会被丢弃并计入 `manifest.dropped_anchors`；模型整体
  失败时按 `AI_CHUNK_FALLBACK_FIXED` 决定回退到迅速切分还是让任务失败。

**问答对**：每个切片最多生成 X 对，允许少于 X；生成后写入暂存区 `qa/` 目录。模型调用失败
只让该切片跳过，不影响切分结果。

**入库目标组合**：三个开关互相独立，映射为四种存储配置：

| MinIO | Milvus | Neo4j | profile | 说明 |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | 向量 + 图谱 |
| ✓ | ✓ | | `vectors` | 只写向量（`process_options=F!`，跳过实体抽取） |
| ✓ | | ✓ | `graph` | 只写图谱（`NoopVectorDBStorage`），不可向量检索 |
| ✓ | | | `archive` | 仅归档原件与切片，不建索引 |
| | ✓ | ✓ | `full` | 不复制原件的向量 + 图谱 |
| | ✓ | | `vectors` | 同上 |
| | | ✓ | `graph` | 同上 |
| | | | — | 拒绝（422） |

引擎按 `(profile, Milvus 库, Neo4j 库, workspace)` 复用，上限 `LIGHTRAG_ENGINE_POOL_SIZE`，
超出后关闭最久未用的实例（每个实例占用自己的事件循环线程与连接）。LightRAG 在构造存储时
读取 `MILVUS_DB_NAME` / `NEO4J_DATABASE` / `MILVUS_WORKSPACE` / `NEO4J_WORKSPACE`，
所以构造是串行的：一把全局锁内设置环境变量 → 构造 → 恢复。

**AI 切分文档的入库**走 LightRAG 的 `C` 策略：切片按所属文本的内容哈希登记，`chunking_func`
在本次调用内返回这些切片，因此索引里的切片与下载到的完全一致，且不会与并发文档串号。

### 旧接口（仍可用）

旧的「上传即入库」路径保留，接口未删：`POST /api/documents`、`POST /api/documents/{id}/materialize`、
`GET /api/documents/{id}/chunkset` 等。新页面不调用它们。

### 可迁移的虚拟环境

uv 默认的 `.venv` 内含绝对路径，整包拷贝后会失效。需要连 venv 一起迁移时，用可重定位模式重建：

```bash
uv venv --relocatable --python 3.12
uv sync
```

之后整个目录可以直接 tar/rsync 到别处继续用。注意 `bin/python` 仍指向系统解释器（需目标机有 Python 3.12）；换机器或换架构时重建更稳妥。

## 目录结构

```
app.py                 薄启动器，re-export app，保留 `uvicorn app:app`
rag_workbench/        应用包
  config.py            环境配置
  paths.py             项目根 / webui / data / logs 定位
  logging_config.py    日志
  core/                usage_store（SQLite 账本）、model_registry、settings_store、object_store
  parsing/             document_parser（统一文档 schema）、mineru_client
  services/            split（切分编排）、ai_chunking（语义锚点切分）、qa（问答对）、
                       staging（本地暂存区）、ingest（入库与引擎池）、
                       chunking、documents、conversions、chat、engines、
                       lightrag_runtime（直接 import LightRAG 检出）、
                       lightrag_bridge / lightrag_engine / lightrag_ingest
  clients/             出站适配层：MCP gateway 客户端 + 直连 SDK 回退
  api/                 app.py + routes/ 按域拆分（split、ingest、settings 为新页面）
webui/                 React 19 + TypeScript 前端（有构建步骤）
  src/api/             唯一的请求边界：client.ts、endpoints.ts、types.ts
  src/components/      壳层与共享组件；split/、ingest/ 为两页专用
  src/pages/           总览、切分、入库、图谱、问答、转换、用量、设置、存储
  src/styles/          设计令牌与全局样式
  dist/                构建产物，由 FastAPI 挂到 /
scripts/               运维 notebook
tests/
LightRAG/              裁剪版 LightRAG 源码（MIT，随仓库提供；运行时由 sys.path 直接 import）
```

## 检索引擎：原生 / LightRAG

一份文档只由一个引擎索引，**切分方式和三处存储位置都由这个选择决定**：

| engine | 切分 | MinIO | Milvus | 图 |
| --- | --- | --- | --- | --- |
| `native`（默认） | 工作台字符切分（`CHUNK_SIZE` / `CHUNK_OVERLAP`） | `MINIO_BUCKET` | `MILVUS_COLLECTION` | 无 |
| `lightrag` | LightRAG token 切分（`LIGHTRAG_CHUNK_TOKEN_SIZE` / `LIGHTRAG_CHUNK_OVERLAP_SIZE`） | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` 等三个 collection | Neo4j 节点标签 `<workspace>` |

```bash
# 上传时选择引擎
curl -X POST localhost:8000/api/documents \
  -F file=@a.pdf -F engine=lightrag -F chunk_size=900 -F chunk_overlap=120
# 转换结果入库时选择引擎
curl -X POST localhost:8000/api/conversions/<id>/index \
  -H 'content-type: application/json' -d '{"chunk_size":900,"chunk_overlap":120,"engine":"lightrag"}'
# 查询（LightRAG 支持多轮上下文，返回 answer / sources / entities）
curl -X POST localhost:8000/api/chat -H 'content-type: application/json' \
  -d '{"message":"...","engine":"lightrag","lightrag_mode":"mix",
       "conversation_history":[{"role":"user","content":"上一轮问题"},
                               {"role":"assistant","content":"上一轮回答"}]}'
# 两个引擎的存储位置
curl localhost:8000/api/engines
# 知识图谱（LightRAG 引擎的实体关系）
curl -X POST 'localhost:8000/api/graph/labels/popular?limit=20'
curl -X POST 'localhost:8000/api/graph/subgraph?label=*&max_depth=2&max_nodes=200'
```

`chunk_size` / `chunk_overlap` 是**字符**数，只对原生切分生效；LightRAG 的切分按 token 计，
所以它有自己的两个键，两者不会互相误用。以上是旧接口；新页面走 `/api/split/jobs` 与
`/api/ingest/jobs`，不使用这两个参数。

文档表记录 `engine` 与 `bucket`：重建按原引擎重跑，删除按原引擎清理（原生删 Milvus 分片，
LightRAG 走 `adelete_by_doc_id` 删分片与图谱贡献），原件从各自的 bucket 删除。同一文件用不同
引擎上传不算重复，会各自建索引。

LLM 与 embedding 都走工作台的 `model_registry`，因此模型选择与 Token 记账对两套引擎统一。
LightRAG 的 collection 名为 `<workspace>_<namespace>_<model>_<dim>d`，永远不等于工作台自己的
collection。

LightRAG 不再是 pip 依赖，而是**直接在项目根的同级检出里 import**：

```bash
git clone https://github.com/HKUDS/LightRAG.git   # 放到项目根，目录名必须是 LightRAG
scripts/slim_lightrag.sh --dry-run                 # 可选：先看会删掉什么
scripts/slim_lightrag.sh                           # 可选：删掉 server 前端、测试、示例
```

`rag_workbench/services/lightrag_runtime.py` 在运行时解析：先看是否已安装 `lightrag`
包，没有就把 `LightRAG/` 插进 `sys.path` 再 import；两者都没有时报错并指出期望路径。
因此本仓库不需要 `lightrag-hku` 依赖，也不用 `lightrag-server`。`LightRAG/` 是
**随仓库一起提供**的裁剪版源码（MIT，见 `LightRAG/VENDOR.md`），已删掉 server、
前端与测试；升级方式见该文件。

配置项（`.env`）：

| 变量 | 说明 |
| --- | --- |
| `DEFAULT_ENGINE` | 请求未指定引擎时用哪个；`native`（默认）/ `lightrag` |
| `MINIO_BUCKET` | 原生引擎原件桶 |
| `MINIO_BUCKET_LIGHTRAG` | LightRAG 引擎原件桶；留空为 `<MINIO_BUCKET>-lightrag` |
| `LIGHTRAG_VECTOR_STORAGE` | 留空用 LightRAG 默认（nano-vectordb，文件在 `data/lightrag`）；设为 `MilvusVectorDBStorage` 复用现有 Milvus |
| `LIGHTRAG_GRAPH_STORAGE` | 留空用 NetworkX（文件在 `data/lightrag`）；设为 `Neo4JStorage` 把知识图谱写进 Neo4j |
| `LIGHTRAG_WORKSPACE` | 数据隔离命名空间，同时是 Milvus collection 与 Neo4j 标签的前缀 |
| `LIGHTRAG_CHUNK_TOKEN_SIZE` / `LIGHTRAG_CHUNK_OVERLAP_SIZE` | LightRAG 的 token 切分参数 |
| `LIGHTRAG_AUTO_INDEX` | 旧开关；仅在 `DEFAULT_ENGINE` 未设置时作为默认引擎的依据 |

LightRAG 自己读取的键（`config.py` 不读）另有一组，键名与本项目不同：
`NEO4J_USERNAME`（不是 `NEO4J_USER`）、`MILVUS_DB_NAME`（不是 `MILVUS_DATABASE`）、
`MAX_ASYNC_LLM`（LLM 并发）、`EMBEDDING_FUNC_MAX_ASYNC`（embedding 并发）。
完整清单见 `.env.example` 的 LightRAG 段。

Neo4j 驱动已作为运行时依赖写在 `pyproject.toml`（`neo4j>=5,<7`），`uv sync` 会一并安装；
图谱入库（勾选 Neo4j）依赖它。

**接入流程（新流程）**：切分页先把文件解析一次，切片与原件写入本地暂存区；入库页再按所选
目标写入 MinIO / Milvus / Neo4j。LightRAG 的实体抽取只发生在勾选 Neo4j 时。失败只影响当前
文档的入库项，暂存区里的切片保留，可直接重试。

注意 LightRAG 入库成本远高于只写向量：勾选 Neo4j 时每个 chunk 都要调用 LLM 做抽取，适合对
图谱检索有收益的文档，不适合批量灌数据；只写 Milvus（`vectors`）没有这个成本。

## WebUI

前端是 **React 19 + TypeScript + Vite**，源码在 `webui/`，构建产物 `webui/dist/` 由
FastAPI 挂在 `/`；没有构建产物时 `/` 返回 503 并提示构建命令，不再有第二套界面。

```bash
cd webui
npm install          # 首次
npm run dev          # http://127.0.0.1:5173，/api 代理到 8000
npm run build        # 产出 dist/，FastAPI 下次启动即挂载
npm test             # vitest
```

没有构建产物时 `/` 回退到旧前端并在启动日志里提示；`/api/*` 的未知路径始终是 404，
不会被前端回退路由吞掉。

**结构约定**：`src/api/client.ts` 是唯一的 fetch 边界（统一错误与下载），
`endpoints.ts` 一个函数对应一个接口，组件不自己拼 URL；服务端数据用 react-query，
只有主题与提示是全局状态（zustand）。模型输出经 `react-markdown` + `rehype-sanitize`
渲染，绝不 `innerHTML`。

**图谱数据来自 LightRAG 引擎**：只入库 Neo4j 的文档才有实体关系图。

## 存储网关（独立仓库）

Milvus 与 MinIO 的读写由 **独立的 `rag-store` 仓库**提供：那是数据库与 RAG 应用
之间的网关，对外主接口是 REST（`/v1`），另有 MCP 挂载供 MCP 原生客户端使用。
工作台通过 HTTP 调用它，自身不持有 MinIO 凭据，也不 import 它。

启动顺序（网关必须先起）：

```bash
# 1. 网关（在 rag-store 仓库里），MCP 挂载需显式开启
cd ../rag-store
RAG_STORE_MCP_ENABLED=true .venv/bin/python -m rag_store.gateway.main

# 2. 工作台
.venv/bin/python app.py
```

网关默认 `127.0.0.1:8765`，提供 `/v1`、`/healthz`、`/metrics`；开启 MCP 后另有
`/mcp/vector`、`/mcp/object`、`/mcp/graph`。**MCP 挂载默认关闭**（
`RAG_STORE_MCP_ENABLED=false`），关闭时 `/mcp/*` 返回 404——工作台只走 MCP，所以
网关必须以 `RAG_STORE_MCP_ENABLED=true` 启动。工作台的端口、token、内联上限必须与
网关的 `.env` 一致；不一致时表现为“MCP 会话打不开”，与网关没启动相同。

工作台只读 `.env` 里「存储网关」段的连接值（`RAG_STORE_PUBLIC_URL` 或
`RAG_STORE_GATEWAY_HOST`/`RAG_STORE_GATEWAY_PORT`、`RAG_STORE_AUTH_MODE`、
`RAG_STORE_DEV_TOKEN`、`RAG_STORE_MAX_INLINE_KB`），**这些值必须与网关的 `.env`
一致**。`RAG_STORE_STORAGE_MODE=gateway`（默认）经网关读写存储，`direct` 回退为
直连 Milvus / MinIO SDK。

应用侧实现在 `rag_workbench/clients/`：`gateway.py` 负责会话、鉴权与错误分类，
`vector_store.py` / `object_store.py` 提供与直连时等价的动词。向量以 base64
float32 传输；对象超过内联上限时自动改为预签名直传/直取。

注意两点边界：工作台对网关**只使用 MCP**（`/mcp/vector`、`/mcp/object`），
`/v1` 仅供联调与工具使用；而 LightRAG 的向量与图谱**不经网关**，它直连
`MILVUS_URI` / `NEO4J_URI`。鉴权、校验、审计与指标的完整说明见
[`docs/GATEWAY-INTEGRATION.md`](docs/GATEWAY-INTEGRATION.md)。

接口契约见 `rag-store` 仓库的 `README.md` 与 `docs/API.md`。

## 数据链路文档

- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md)：以 docx 为例，从解析、切片、
  问答对、向量化、Milvus 写入，到 LightRAG 抽取实体关系并写入 Neo4j 的完整链路。
- [`docs/GATEWAY-INTEGRATION.md`](docs/GATEWAY-INTEGRATION.md)：与存储网关的交互
  方式、鉴权与 scope、数据校验与隔离、数据管理、两侧日志与已知缺口。
- [`docs/STORAGE-MODES.md`](docs/STORAGE-MODES.md)：存储后端的**规划**方案——只经
  rag-store、dev / oauth 两档认证、LightRAG 如何接入。**尚未实现**，现状仍按上面的
  两处边界工作。
- [`docs/RAG-STORE-REQUIREMENTS.md`](docs/RAG-STORE-REQUIREMENTS.md)：按 LightRAG 的
  存储契约向 rag-store 提出的接口需求（G1–G3、V1–V3）。
- [`docs/RAG-STORE-ISSUES.md`](docs/RAG-STORE-ISSUES.md)：实测发现的 rag-store 问题，
  含 oauth 自举路径、边语义、MCP 与 REST 的授权差异。

## 开发说明

导入统一用包内绝对路径（如 `from rag_workbench.config import settings`），不用相对导入，也不依赖 `sys.path` 或软链。工作台不 import `rag_store`，只通过 gateway 的 HTTP 接口访问存储服务。

```bash
uv run python app.py            # 或
uv run uvicorn app:app
```

在自己写的脚本或测试里复用这些模块时，从仓库根目录运行即可；`uv run` 会把安装好的包放进 `sys.path`。

## 边界

- Token 以 API 返回的 usage 为准；没有 usage 时标记估算/缺失。
- PDF/图片走 MinerU，未配置或不可达时回退 MarkItDown（PDF 提取质量较弱）。
- RAG 会拒绝用与已有向量不匹配的 embedding 模型查询；换模型需重建索引。
- 转换任务在进程内线程池执行，重启时未完成的任务会被标记为失败/可重试。
- 请求日志只记录路径、状态码与耗时；不记录密钥、提示词正文或文档内容。
