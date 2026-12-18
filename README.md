# rag-workbench — 文档切分与入库工作台

单用户的 RAG 工作台：把文档解析、切分、索引、问答拆成可单独操作的步骤，并让同一份
源文本可以落到两种互相排斥的检索引擎上——工作台自己的 **native** 向量库，或带知识
图谱的 **LightRAG**。

> 版本 `v0.2.0`。English documentation: [README.en.md](README.en.md)

---

## 1. 它解决什么问题

原始文档到「能被检索」，中间有好几步容易互相牵制：切分要反复调参、入库失败要重跑、
图谱抽取很贵不该每次都做。这个工作台把这几步拆开：

- **切分与入库是两个独立步骤**。切分只写本地暂存区，不需要数据库、不需要存储网关；
  入库再决定写哪些存储。切分调参不触发任何索引重建。
- **两种切分方式**。迅速切分（固定 token 窗口）与 AI 辅助切分（模型只给断点位置，
  不给文本）。同一份文档可以切两遍、比较结果，再决定入库哪一版。
- **三处存储各由开关控制**。MinIO（原件与切片包）、Milvus（向量）、Neo4j（图谱）
  互不绑定，四种组合各有语义，不需要图谱时可以完全跳过（跳过的是最贵的那一步）。
- **两种引擎互斥，不是叠加**。一份文档只由一个引擎索引，切分方式和存储位置由这个
  选择一次决定，避免「同一份文档在两套索引里各说各话」。
- **存储接入点只有一处**。业务代码不直接碰 Milvus / MinIO / Neo4j 的 SDK，也不判断
  自己走的是哪种接法；换后端只改一个环境变量。

## 2. 功能

| 页面 | 做什么 |
| --- | --- |
| 总览 | 流程入口、最近任务、本地暂存区占用、模型选择、各服务连通状态、Token 用量摘要 |
| 文档切分 | 上传 → 解析 → 切分，产物只写 `data/staging/<doc_id>/`。切片预览、ZIP 下载（切片三种格式 + manifest + 原件 + 解析产物）；可选生成问答对；可单独用 MinerU 解析 |
| 文档入库 | 从暂存区挑文档，勾选 MinIO / Milvus / Neo4j 三个独立开关，选 bucket、Milvus 数据库、workspace；进度与失败原因逐文档显示 |
| 知识图谱 | 按连接度列出 LightRAG 抽取的实体、模糊搜索、点选展开子图；Canvas 力导向布局，可缩放拖拽 |
| 知识问答 | Markdown 渲染、多轮对话、来源与命中实体可折叠；检索模式可切换 |
| 文档转换 | MinerU 批量转换，产出统一 JSON（`schema: rag.document`）+ Markdown，可打包下载 |
| Token 用量 | 按模型统计调用次数与 Token，按域（切分 / 入库 / 问答）分别计数 |
| 设置 | 切分、AI 切分、问答对、MinerU、入库默认值五组，可在线修改、无需重启 |

**切分方式的差别**

- **迅速切分**：LightRAG 的固定 token 切分，参数是目标长度与重叠，单位是 **token**。
- **AI 辅助切分**：模型看一个原文窗口，返回「新段落开头的 12–20 个连续字符」作为锚点；
  服务端用 `str.find` 在原文里定位后切开。**模型生成的内容永远不会进入索引**，它只提供
  位置。定位不到的锚点被丢弃并计入 `manifest.dropped_anchors`，不猜。

**入库组合**

| MinIO | Milvus | Neo4j | profile | 结果 |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | 原件 + 向量 + 图谱 |
| ✓ | ✓ | | `vectors` | 原件 + 向量，跳过实体抽取（最省） |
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
                    ┌──────────────────────────────┐
  浏览器 ──────────► │ FastAPI (api/routes/*)       │
                    │   split / ingest / chat / …   │
                    └──────────────┬───────────────┘
                                   │ 服务层（services/）
              ┌────────────────────┼─────────────────────┐
              ▼                    ▼                     ▼
        split + staging      ingest + 引擎池        问答 / 图谱
        （只写本地）          （唯一构造引擎的地方）    （读）
              │                    │
              │                    ▼
              │            ┌───────────────┐
              │            │  ports/       │  四个接口：objects / vectors / graphs / kv
              │            └───────┬───────┘
              │                    ▼
              │            ┌───────────────┐
              │            │  runtime/     │  唯一读取 STORAGE_BACKEND 的地方
              │            └───────┬───────┘
              │          ┌─────────┴─────────┐
              │          ▼                   ▼
              │   adapters/store/       adapters/direct/
              │   （rag-store HTTP）    （Milvus / MinIO / Neo4j SDK）
              │
              ▼
        data/staging/<doc_id>/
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

字符数与 token 数**不能互相套用**，所以两套参数各自独立。

**一个 LightRAG 引擎，两处调用。** 它的工作目录存着文档/实体的 KV 分片，存储也绑定在
解析后的 Milvus 库与 workspace 上，因此写入与查询必须命中同一个实例。`ingest.EnginePool`
持有实例池，`lightrag_engine.get_engine()` 委托给它；构造过程串行（LightRAG 在构造时读
环境变量），`LightRAGEngine` 自己拥有一个事件循环线程。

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

依赖只有 `pyproject.toml` 里声明的那些；LightRAG 与 tiktoken 词表都是**随仓库提供**的，
不额外拉取。

## 5. 快速开始

**前置**：Python 3.12、[uv](https://docs.astral.sh/uv/)、Node 20+（仅前端构建）。

```bash
uv sync                          # 建 .venv 并安装依赖
cp .env.example .env             # 然后填 AI_API_KEY 与各服务地址
uv run python app.py             # 或 uv run rag-workbench
```

打开 `http://127.0.0.1:8000`（端口见 `.env` 的 `HOST` / `PORT`），API 文档在 `/docs`。

**存储怎么接**：默认经 rag-store（`STORAGE_BACKEND=store`），先把它跑起来：

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

不想起网关时，在 `.env` 设 `STORAGE_BACKEND=direct` 直连 SDK；也可以只把某个端口切回去，
例如 `PORT_BACKENDS=graphs:direct` 让图谱直连 Neo4j、其余仍走网关。

**rag-store 使用 oauth 模式时**，先授权一次（设备码，浏览器批准即可，不需要跑回调服务）：

```bash
.venv/bin/python scripts/store_authorize.py
```

token 写到 `RAG_STORE_TOKEN_FILE`（默认 `data/store-tokens.json`，权限 0600），之后自动刷新。

**前端**：

```bash
cd webui
npm install
npm run dev      # 5173，/api 代理到 8000
npm run build    # 产出 dist/，FastAPI 下次启动即挂载
npm test         # vitest
```

没有构建产物时 `/` 返回 503 并提示构建命令；未知的 `/api/*` 始终 404，不会被前端路由吞掉。

**离线部署**：LightRAG 源码、tiktoken 词表都在仓库内，整个目录打包搬到别处即可运行
（`.venv` 需用 `uv venv --relocatable` 重建，见 §8）。

## 6. 配置

`.env`（不提交）是运行配置的来源，`.env.example` 是模板。主要分组：

| 组 | 键 |
| --- | --- |
| 服务 | `HOST`、`PORT`、`CORS_ORIGINS` |
| 模型 | `AI_BASE_URL`、`AI_API_KEY`、`CHAT_MODEL`、`EMBEDDING_MODEL`、`MODELS` |
| 切分 | `CHUNK_SIZE`、`CHUNK_OVERLAP`、`LIGHTRAG_CHUNK_TOKEN_SIZE`、`AI_CHUNK_*`、`QA_*` |
| 存储 | `MILVUS_URI`、`MINIO_ENDPOINT`、`NEO4J_URI`、各 bucket 与 collection |
| 存储接入 | `STORAGE_BACKEND`、`PORT_BACKENDS`、`RAG_STORE_*` |
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`、`LIGHTRAG_GRAPH_STORAGE`、`LIGHTRAG_WORKSPACE`、`DEFAULT_ENGINE` |
| 管道 | `STAGING_DIR`、`MINERU_URL` |

切分、AI 切分、问答对、MinerU、入库默认值五组也可在「设置」页在线改，
写入 `/api/settings/<group>`：立即生效、不改 `.env`，删除该组即恢复默认。

## 7. 数据外发

工作台会把数据发到四类外部服务：模型端点、MinerU、存储网关（或直连的数据库）、
以及 LightRAG 在抽取实体时调用的同一个模型端点。每一处发什么、受什么开关控制、
不经过工作台的是哪一段，见 **[`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md)**。

要点：

- 模型端点收到的是**原文片段**（AI 切分的窗口、问答对的切片、图谱抽取的切片）；
- MinerU 收到的是**整份原始文件**；
- 存储网关收到切分产物与向量；**LightRAG 的向量与图谱不经网关**，直连数据库；
- 超过内联上限的对象读走预签名 URL，字节在工作台与 MinIO 之间直接传输，**不经网关**，
  因此不在网关审计内——工作台自己记一行 `storage_ops`。

## 8. 目录结构

```
app.py                 薄启动器，保留 `uvicorn app:app`
rag_workbench/
  config.py            环境配置（相对路径按项目根解析）
  paths.py             项目根 / webui / data / logs / tiktoken 词表定位
  core/                model_registry、usage_store（SQLite 账本）、settings_store、object_keys
  parsing/             document_parser（统一文档 schema）、mineru_client
  services/            split、ai_chunking、qa、staging、ingest、engines、chunking、
                       documents、conversions、chat、
                       lightrag_runtime / bridge / engine / ingest
  ports/               四个存储接口、数据类、共享校验
  runtime/             唯一决定每个端口用哪个适配器的地方
  adapters/store/      rag-store `/v1` 适配器（client、token_store、objects、vectors、graphs）
  adapters/direct/     SDK 直连适配器 + 本地 JSON KV
  audit/               storage_ops，两条路径同构的操作记录
  api/                 app.py 装配 + routes/ 按域拆分
  vendor/tiktoken/     tiktoken 词表（离线可用，见该目录 README）
webui/                 React 19 + TypeScript，构建到 dist/，FastAPI 挂到 /
scripts/               运维脚本（store_authorize.py 等）
tests/
LightRAG/              裁剪版 LightRAG（MIT，见 LightRAG/VENDOR.md）
```

行号无关：`webui/`、`data/`、`logs/`、`.env` 都由包位置解析，从任意目录启动或整目录
搬走都指向同一处。

**可迁移的虚拟环境**：`uv` 默认的 `.venv` 含绝对路径，整包拷贝会失效。需要连环境一起
迁移时：

```bash
uv venv --relocatable --python 3.12
uv sync
```

## 9. 开发与测试

```bash
.venv/bin/python -m pytest tests -q       # 全量，约 30 秒
.venv/bin/python -m pytest tests/test_x.py
```

- 测试用假实现而非真实服务，跑测试不需要 Milvus / MinIO / Neo4j / 网关。
- 改动存储客户端、模型桥接或网关后，**手动连一次真实服务**验证；测试固定的是契约，
  不是 provider 的行为。
- `tests/conftest.py` 在收集阶段检查 tiktoken 词表；缺失时直接中止并给出恢复方法，
  否则所有切分测试会挂在 DNS 查询上。
- 新增接口要有契约测试（`tests/test_split_ingest_routes.py`）并登记到
  `tests/test_api_surface.py` 的固定清单。
- 前端测试与代码同目录（`webui/src/**/*.test.ts`）。

代码风格：Python 3.12、类型注解、`from rag_workbench...` 绝对导入、用 `logging` 不用
`print`；注释与提交信息用英文，面向用户的文案可以是中文。

## 10. 边界与已知限制

- Token 数以 API 返回的 usage 为准；没有 usage 时标记为估算。
- PDF / 图片走 MinerU；未配置或不可达时回退 MarkItDown（PDF 提取质量较弱）。
- 查询会拒绝用与索引不匹配的 embedding 模型；换模型需重建索引。
- 转换任务在进程内线程池执行，重启时未完成的任务标记为失败可重试。
- 请求日志只记路径、状态码与耗时，不记密钥、提示词正文或文档内容。
- `graph` 与 `archive` 两种 profile 的文档不可向量检索；`graph` 的切片仍可通过图谱访问。

## 11. 相关文档

- [`docs/FEATURES.md`](docs/FEATURES.md) — 功能说明书：每个页面的操作、参数含义与边界
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — 数据外发接口：谁收到什么、怎么关掉
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — 以 docx 为例的完整数据链路
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — 切分/入库拆分与存储框架的技术方案
- [`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md) — 给存储网关的问题与需求记录
- [`AGENTS.md`](AGENTS.md) — 架构约定与仓库规则
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — 裁剪版 LightRAG 的保留清单
