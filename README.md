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

- **切分与入库分离，且是两个进程。** 切分只写本地暂存区（转换以外不访问数据库与存储
  网关），入库阶段再选择目标存储。调整切分参数不会触发索引重建，存储全挂时切分页仍可
  用。
- **两种切分方式并存。** 固定 token 窗口切分与 AI 辅助切分（模型返回断点位置，不返回
  文本）。同一份文档可分别切分并比较结果，再决定入库版本。
- **三处存储独立控制。** MinIO（原件与切片包）、Milvus（向量）、Neo4j（图谱）三个开关
  相互独立，图谱抽取可按文档跳过，无需为该步骤承担成本。
- **两种引擎互斥。** 一份文档仅由一个引擎索引，切分方式与全部存储位置由该选择统一确定，
  不存在同一文档在两类索引中状态不一致的情况。
- **存储接入点唯一。** 业务代码不直接引用 Milvus / MinIO / Neo4j 的 SDK，也不判断当前
  的后端实现；切换后端只需一个环境变量。
- **三个前端各自构建、各自部署。** 中台托管基座，切分与入库页面由各自的服务托管；中台
  停止时，直接打开这两个服务的地址仍可完整使用。

## 2. 功能

| 页面 | 功能 |
| --- | --- |
| 总览 | 流程入口、最近任务、本地暂存区占用、模型选择、各服务连通状态、Token 用量摘要 |
| 文档切分 | 上传 → 解析 → 切分，产物只写 `data/staging/<doc_id>/`。切片预览、ZIP 下载（切片三种格式 + manifest + 原件 + 解析产物）。
切片行使用 LightRAG 的字段名（`id` / `chunk_order_index` / `file_path` /
`full_doc_id`）；解析产物含 `markdown.md`、`content_list.json`、`middle.json`、
`model_output.json` 与图片（后两者仅在 MinerU 返回时存在）。可选生成问答对（0 对时
不写 `qa.jsonl`，改附一份说明原因的 `README.txt`）；可单独用 MinerU 解析。与文档转换同属 `rag-split` 服务的两个页签 |
| 文档入库 | 从暂存区挑文档，勾选 MinIO / Milvus / Neo4j 三个独立开关，选 bucket、Milvus 数据库、workspace；进度与失败原因逐文档显示。由 `rag-ingest` 服务托管 |
| 知识图谱 | 按连接度列出 LightRAG 抽取的实体、模糊搜索、点选展开子图；Canvas 力导向布局，可缩放拖拽 |
| 知识问答 | Markdown 渲染、多轮对话、来源与命中实体可折叠；检索模式可切换 |
| 文档转换 | MinerU 批量转换，产出统一 JSON（`schema: rag.document`）+ Markdown，可打包下载；产物本地优先，可选镜像 MinIO |
| Token 用量 | 按模型统计调用次数与 Token，按域（切分 / 入库 / 问答）分别计数 |
| 设置 | 切分侧五组（切分、AI 切分、问答对、MinerU、切分模型）在切分页内修改；入库页只展示模型组（对话模型、嵌入模型），入库默认值暂不展示；引擎值经 `ingest-model` 生效但页面暂无控件（见 §3）；中台只保留模型选择与存储端点 |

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
  浏览器
   ├── :1579 ──►  ┌──────────────────────────────────────────┐
   │              │ rag-workbench  中台（webui/base）         │
   │              │ usage.sqlite3 / 浏览器契约 / 服务启停      │
   │              │ <micro-app> 嵌入另外两个前端              │
   │              └────────────┬──────────────────┬──────────┘
   │                           │ /api/chat        │ /api/graph/*
   │                           │ （HTTP 转发）    │ （HTTP 转发）
   │  :8101 ──►  ┌─────────────▼──────┐   ┌───────▼──────────────────┐
   └── :8102 ──►│ rag-split           │   │ rag-ingest               │
                │ webui/split          │   │ webui/ingest             │
                │ 解析 / 切分 / 问答对 │   │ 策略调度 / LightRAG 引擎池│
                │ / 转换               │   │ data/ingest.sqlite3      │
                │ data/split.sqlite3   │   │ data/lightrag/           │
                │ data/staging/<id>/   │   │                          │
                │ 转换外不碰存储        │   │                          │
                └──────────────────────┘   └───────────┬──────────────┘
                                                       ▼
                                       ┌──────────────────────────────┐
                                       │ rag_storage/ports/            │  objects / vectors / graphs / kv
                                       └───────────────┬──────────────┘
                                                       ▼
                                       ┌──────────────────────────────┐
                                       │ rag_storage/runtime/          │  唯一读取 STORAGE_BACKEND 的地方
                                       └───────────────┬──────────────┘
                                  ┌────────────────────┴────────────────────┐
                                  ▼                                         ▼
                       rag_storage/adapters/store/              rag_storage/adapters/direct/
                       （rag-store HTTP）                       （Milvus / MinIO / Neo4j SDK）
```

三个服务各自托管一个前端：中台的基座挂在 `/`，切分与入库的控件由各自的服务挂在
`/`，基座用 `<micro-app iframe>` 把它们嵌进来。中台停掉时，直接打开 `:8101` /
`:8102` 仍可完整使用切分与入库。

**五个包与依赖方向**（`tests/control/test_layout.py` 用 AST 断言）：

```
rag_workbench → rag_core, rag_storage        （中台不 import 两个平面）
rag_split     → rag_core（+ rag_storage 只在 artifacts.py）
rag_ingest    → rag_core, rag_storage
rag_storage   → rag_core
rag_core      → 无内部依赖
```

**分层约定**（`tests/storage/test_storage_runtime.py` 会断言）：

- 业务代码只看到 `rag_storage/ports/` 里的四个接口，**不判断**后端是 store 还是 direct；
- `rag_storage/runtime/` 是唯一读取 `STORAGE_BACKEND` / `PORT_BACKENDS` 的模块；
- 输入校验在 `rag_storage/ports/validate.py`，坏参数在两个后端之前就被拒绝；
- 每次写操作都落一行 `rag_storage/audit/storage_ops`，直连路径因此仍可与网关自己的审计对照。

**两个引擎的存储映射**（`rag_core/engines.py` 是唯一定义处）

| engine | 切分 | MinIO | Milvus | 图 |
| --- | --- | --- | --- | --- |
| `native` | 工作台字符切分（`CHUNK_SIZE` / `CHUNK_OVERLAP`；见下方注） | `MINIO_BUCKET` | `MILVUS_COLLECTION` | 无 |
| `lightrag` | LightRAG token 切分（`LIGHTRAG_CHUNK_TOKEN_SIZE`） | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` 等 | Neo4j，标签 `<workspace>` |

字符数与 token 数不可互换，两套参数相互独立。

> **注**：`native` 那行的「工作台字符切分」是**设计映射**。经切分服务入库时，切片
> 一律由 LightRAG 的 token 切分器产出（`rag_split/split.py` 固定传 `"lightrag"`），
> `char-chunk` 只负责把这些切片嵌入并写入，不会重新切分；`CHUNK_SIZE` /
> `CHUNK_OVERLAP` 因此在切分服务这条路径上不生效。

> **现状**：入库服务的 `engine` 设置（`ingest-model` 组）决定写入哪个存储族——
> `rag_ingest.ingest.strategy_for()` 在 `engine=native` 时选 `char-chunk`（写
> `MILVUS_COLLECTION`），否则选 `lightrag-graph`。页面暂未提供该控件，需经
> `/v1/settings/ingest-model` 或 `.env` 的 `DEFAULT_ENGINE` 设定。
>
> **`native` 不看三个存储开关。** `char-chunk` 只写 `MILVUS_COLLECTION`，既不会写
> Neo4j（不勾选也有、勾选了也没有），也不理会是否勾选了 Milvus（未勾选时同样写向量）。
> 也就是说上表的 profile 组合只在 `engine=lightrag` 下成立。原生检索因此依赖一篇以上
> 以 `native` 入库的文档；只看 LightRAG 入库的话，`MILVUS_COLLECTION` 不存在，原生
> 检索会一直回「知识库中还没有可用的相关内容」。

**单一 LightRAG 实例，只在 `rag-ingest` 里。** 该实例的工作目录保存文档与实体的 KV
分片，其存储也绑定在解析后的 Milvus 数据库与 workspace 上，因此写入与查询必须使用同一
实例，而这个实例只存在于 `rag-ingest`：中台的 `/api/chat`、`/api/graph/*`、
`/api/lightrag/status` 都经 `/v1` 转发过去，不在这里构造引擎。`rag_ingest.strategies.
engine_cache` 持有实例池，构造过程串行执行（LightRAG 在构造时读取环境变量），
`LightRAGEngine` 独立持有一个事件循环线程。

## 4. 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.12、FastAPI、Pydantic v2、uvicorn；uv workspace 五个包 |
| 前端 | React 19、TypeScript、Vite；npm workspace（base / split / ingest / shared）；[micro-app](https://micro-zoe.github.io/micro-app/) 加载控件；react-query、zustand；sigma + graphology；react-markdown + rehype-sanitize |
| 模型 | 任意 OpenAI 兼容端点（`AI_BASE_URL`），chat 与 embedding 都经 `rag_core.model_registry` 统一选型与记账 |
| 解析 | MinerU（远程服务，可选）；不可达时回退 MarkItDown |
| 存储 | Milvus（向量）、MinIO（对象）、Neo4j（图，可选） |
| 检索引擎 | 工作台 native；[LightRAG](https://github.com/HKUDS/LightRAG)（裁剪版随仓库提供，MIT） |
| 存储网关 | [rag-store](https://github.com/)（独立仓库，通过 HTTP `/v1` 调用，本仓库不 import） |
| 本地状态 | SQLite（Token 账本、任务进度、设置覆盖、存储审计，每进程一份） |
| 测试 | pytest（后端）、vitest（前端） |

运行依赖以各包 `pyproject.toml` 的声明为准；LightRAG 与 tiktoken 词表随仓库提供，无需额外下载。

## 5. 快速开始

**前置**：Python 3.12、[uv](https://docs.astral.sh/uv/)、Node 20+（仅前端构建）。

```bash
uv sync --all-packages --all-extras --inexact   # 建 .venv 并安装五个包与 dev 依赖
cp .env.example .env                            # 然后填 AI_API_KEY 与各服务地址
```

`uv sync --all-packages --all-extras --inexact` 是要求的同步命令：裸 `uv sync` 会
卸掉 workspace 成员和锁外的 `pytest` / `tiktoken` / `lightrag-hku`，下一次测试就跑
不起来。

切分与入库各自是一个进程，中台只做浏览器契约与 HTTP 转发。**中台启动时会自动把它们
拉起来**（`AUTO_START_SERVICES=true`，默认），所以日常只需一条命令：

```bash
.venv/bin/python app.py                             # 中台（端口见 HOST / PORT）
```

总览页的「服务」卡片显示两个服务的状态，并提供**启动 / 停止**按钮——它只负责进程的
启停，不改变服务内部的任何状态。停止一个还有任务在跑的服务会先询问，因为停止会取消
这些任务。

也可以仍按老办法各开一个终端（同一代码树、同一 `.venv`、同一 `.env`）；中台会把这种
「外部启动」的进程识别出来，只观察、不提供停止按钮：

```bash
.venv/bin/python -m rag_split    # 切分 :8101
.venv/bin/python -m rag_ingest   # 入库 :8102
.venv/bin/python app.py          # 中台
```

打开中台地址（`HOST` / `PORT`，`.env.example` 里是 `http://192.168.137.96:1579`），
API 文档在 `/docs`；切分页与入库页也可以直接打开 `http://<host>:8101` / `:8102`，
不依赖中台。

三个进程互相调用的地址来自 `.env`：`SPLIT_SERVICE_URL`、`INGEST_SERVICE_URL`
是中台访问两个服务的地址。`SERVICE_TOKEN` 由中台在请求头里带上，供服务端区分来源；
当前两个服务**不校验**它，留空也不限制只接受本机调用——暴露面由监听地址与防火墙决定
（所以下面关于 `HOST` / `SPLIT_HOST` 的说明才重要）。
两个服务各自写自己的账本，不会回调中台。

`SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL` 是控件在浏览器里调用的地址（注入的
`window.__API_BASE__`），`WEBUI_BASE_ORIGIN` 是基座页面的来源（两个服务的 CORS 据此
放行）。三者留空都按 `HOST` 推导；只有当服务或中台通过别的地址访问时才需要显式填写。

`SPLIT_HOST` / `INGEST_HOST` 是两个服务**监听**的地址，留空为 `127.0.0.1`，**不跟随
`HOST`**。两个服务的页面由浏览器直接加载（基座以微应用嵌入，子应用调用服务自己），
所以远程访问时浏览器所在机器必须能连到 8101/8102：设成 `0.0.0.0` 并放行这两个端口。
它们没有鉴权，只在可信局域网这么做。若只开放 1579，远程页面会显示「服务未连接」、
微应用空白——进程其实在跑，只是绑定在局域网地址而中台仍按 `SPLIT_SERVICE_URL` /
`INGEST_SERVICE_URL`（回环）去调。

**存储接入**：默认为 rag-store（`STORAGE_BACKEND=store`），需先启动该服务：

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

不启用网关时，在 `.env` 设 `STORAGE_BACKEND=direct` 以直连 SDK；也可仅切换单个端口，
例如 `PORT_BACKENDS=graphs:direct` 使图谱直连 Neo4j、其余端口仍经网关。

**rag-store 的 CA 证书（`oauth` 模式必需）。** 网关默认用自带 CA 签发 TLS 证书，所以
本仓库必须持有那张根证书才能校验它。证书**逐部署不同**，因此**不进仓库**：它放在
`data/certs/`，而 `data/` 整体被 `.gitignore` 排除（另见 `.gitignore` 里的说明）。
`.env` 通过相对路径引用它：

```dotenv
RAG_STORE_CA_CERT=data/certs/rag-store-ca.crt
```

**放置或替换证书的步骤：**

1. 在网关所在机器导出根证书（默认写在网关自己的 `data/pki/ca.crt`）：

   ```bash
   # 网关机
   rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
   #   或者直接取网关数据目录里的 data/pki/ca.crt
   ```

2. 复制到本仓库的 `data/certs/rag-store-ca.crt`（文件名可自定，`RAG_STORE_CA_CERT`
   指到哪就用哪个）：

   ```bash
   mkdir -p data/certs
   cp /tmp/rag-store-ca.crt data/certs/rag-store-ca.crt
   ```

3. 确认 `.env` 的 `RAG_STORE_CA_CERT` 指向该文件。**相对路径按项目根解析**（与启动
   目录无关），因为配置层对每个路径设置都做这个解析。

4. 重启中台与入库服务（`rag_split` 不连存储，无需重启），然后验证：

   ```bash
   .venv/bin/python -m pytest tests -q          # 不应出现证书相关失败
   curl --cacert data/certs/rag-store-ca.crt https://<网关地址>:8765/healthz
   ```

   页面上的「存储设置 → 测试连接」或总览页的健康行也应恢复为正常。

> **授权脚本用的是同一套路径解析。** `rag-store-authorize` 在 `rag_core.config.settings`
> 之上取网关地址、CA 与 token 路径，所以 `.env` 里写相对路径（`data/certs/...`）
> 它会按项目根正确解析，从任何目录运行都一样。无需再手工传绝对路径。

**常见症状与原因：**

| 症状 | 原因 |
| --- | --- |
| `FileNotFoundError: [Errno 2] No such file or directory`（探活显示 MinIO 不可用） | `RAG_STORE_CA_CERT` 指向的路径不存在。存储客户端在**构造**时就加载证书，所以看起来像 MinIO 故障 |
| `CERTIFICATE_VERIFY_FAILED` | 证书不是这台网关的根证书（换过网关或网关重新生成了 CA），按上面步骤重新导出 |
| `SSLError: WRONG_VERSION_NUMBER` | 该端口其实是明文 HTTP。这是 `MINIO_SECURE` 之类的协议配置问题，与 CA 无关 |

**证书轮换后**已有的 access/refresh token 一般仍然有效；若网关同时重置了 OAuth 数据，
需重新执行下面的授权步骤。

**为什么分成三个进程。** 切分在存储全部下线时仍可用（转换以外的模块不访问任何存储），
而 LightRAG 引擎只有一个所有者（`rag-ingest`），中台不再持有引擎，也不 import 任何平面。
三个进程必须使用同一份 LightRAG 与 tiktoken，否则下载的切片与索引中的切片边界不一致。

`/api/jobs` 合并两个服务的账本与本进程自己的记录；任一服务下线时返回其余部分，
页面据此显示一行非阻塞提示（`切分服务未连接` 等），响应头 `X-Unavailable-Services`
标明缺失的服务；`/api/health` 为两个服务各列一行，并用独立的短超时探测（不沿用
入库调用的 30 分钟超时）。

**LightRAG 的向量与图谱目前仍直连 Milvus / Neo4j**（`LIGHTRAG_VECTOR_STORAGE` /
`LIGHTRAG_GRAPH_STORAGE`）。改由 rag-store `/v1` 承载所需的能力（集合自定义列、
按条件删向量、读回向量、批量读节点/边）网关尚未提供，实测记录见 rag-store 仓库的
RAG-WORKBENCH-API-FEEDBACK.md。

**rag-store 使用 oauth 模式时**，需先完成一次授权（设备码流程，在浏览器中批准，无需运行
回调服务）。授权由本仓库的 `rag-store-authorize` 完成 —— 它写在
`rag_storage/adapters/store/authorize.py`，紧挨着读取该 token 文件的 `token_store.py`：

```bash
.venv/bin/rag-store-authorize            # 装好之后；也可 python -m rag_storage.adapters.store.authorize
```

它会打印一个 `user_code` 与批准地址，在浏览器中批准后把凭据写入 `RAG_STORE_TOKEN_FILE`
（默认 `data/store-tokens.json`，权限 0600），此后 `TokenStore` 自动刷新，不必重复执行。
网关地址、CA、client id 全部取自 `.env`，只是需要时可用同名参数覆盖：

```bash
.venv/bin/rag-store-authorize --scope rag:read --scope rag:write
```

只有这些情况下才需要重跑：网关重置了 OAuth 数据、客户端重新登记过、或 token 文件被删除
（表现为 store 调用返回 `401`，日志里是 `invalid_grant: refresh token does not exist`）。

**前端**（npm workspace：`shared` 共享库 + 三个应用）：

```bash
cd webui
npm install
npm run dev              # 基座 5173，/api 代理到 127.0.0.1:8000
npm run build            # 依次构建 base / split / ingest，各自产出 dist/
npm run build -w split   # 只构建一个应用（-w ingest 同理）
npm test                 # vitest，覆盖整个工作区
```

各应用构建到自己的 `webui/<app>/dist/`，由其服务挂在 `/`。未构建时 `/` 返回 503 并
给出该应用的构建命令；未知的 `/api/*`（中台）与 `/v1/*`（两个服务）始终返回 404，
不由前端路由接管。

**离线部署**：LightRAG 源码与 tiktoken 词表均在仓库内，整个目录打包迁移后即可运行
（`.venv` 需以 `uv venv --relocatable` 重建，见 §8）。

## 6. 配置

`.env`（不提交）是运行配置的来源，`.env.example` 是模板。主要分组：

| 组 | 键 |
| --- | --- |
| 服务 | `HOST`、`PORT`、`WEBUI_BASE_ORIGIN` |
| 模型 | `AI_BASE_URL`、`AI_API_KEY`、`CHAT_MODEL`、`EMBEDDING_MODEL`、`MODELS` |
| 切分 | `CHUNK_SIZE`、`CHUNK_OVERLAP`、`LIGHTRAG_CHUNK_TOKEN_SIZE`、`AI_CHUNK_*`、`QA_*` |
| 存储 | `MILVUS_URI`、`MINIO_ENDPOINT`、`NEO4J_URI`、各 bucket 与 collection |
| 存储接入 | `STORAGE_BACKEND`、`PORT_BACKENDS`、`RAG_STORE_*` |
| 服务拆分 | `SPLIT_SERVICE_URL`、`INGEST_SERVICE_URL`、`SPLIT_PUBLIC_URL`、`INGEST_PUBLIC_URL`、`SPLIT_HOST`、`INGEST_HOST`、`AUTO_START_SERVICES`、`SERVICE_START_TIMEOUT`、`SERVICE_STOP_TIMEOUT`、`SERVICE_TOKEN`、`SERVICE_CALL_TIMEOUT`、`SPLIT_LEDGER`、`INGEST_LEDGER`、`SPLIT_MINIO_ENABLED` |
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`、`LIGHTRAG_GRAPH_STORAGE`、`LIGHTRAG_WORKSPACE`、`DEFAULT_ENGINE` |
| 管道 | `STAGING_DIR`、`MINERU_URL` |

设置随页面归位：切分页的五组（切分、AI 切分、问答对、MinerU、切分模型）写入切分服务
的 `/v1/settings/<group>`，入库页的模型组（`ingest-model`：对话模型与嵌入模型）写入
入库服务的同名接口；入库默认值与 `engine` 仍保留在后端路由上，只是页面不展示。
注意 `engine` 是实际生效的值（见 §3 的现状说明），单次任务的目标输入只在
`engine=lightrag` 时才决定写哪些存储。写入后立即生效、不改写 `.env`，删除该组即恢复默认值。中台的设置页只剩模型
选择与存储端点。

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
app.py                  薄启动器，保留 `uvicorn app:app`
rag_core/               契约与不碰存储的共用层（不 import 任何兄弟包）
  config.py             环境配置（相对路径按项目根解析）
  paths.py              项目根 / webui / data / logs / tiktoken 词表定位
  ledger.py             三份账本共用的 schema
  usage_store.py        SQLite 账本读写（usage / jobs / 设置 / 文档行）
  usage_scope.py        Token 归域的 ContextVar
  runtime_settings.py   旋钮解析：app_settings > .env
  model_registry.py     模型列表、调用与记账
  engines.py            engine → 存储名映射
  object_keys.py        对象键命名
  lightrag_runtime.py   vendored LightRAG 的加载
  shared/               settings（RunSettings 快照）、chunks、staging（暂存区）
  parsing/              document_parser（统一文档 schema）、mineru_client、convert
  chunkers/             char、token、units、document（两个切分器）
  proxy/client.py       服务间客户端（split / ingest）
  zip_headers.py        下载文件名头
  webui.py              SPA 托管：注入 window.__API_BASE__、/assets、CORS
  vendor/tiktoken/      tiktoken 词表（离线可用，见该目录 README）
rag_storage/            存储端口层
  ports/                四个存储接口、数据类、共享校验
  adapters/store/       rag-store `/v1` 适配器
  adapters/direct/      SDK 直连适配器 + 本地 JSON KV
  runtime/              唯一决定每个端口用哪个适配器的地方
  audit/                storage_ops，两条路径同构的操作记录
  object_store.py       bucket 先建立再写入的字节读写
  settings_store.py     Milvus / MinIO 端点的运行时覆盖与探测
rag_split/              切分与转换服务（:8101，两个页签）
  app.py __main__.py    FastAPI 装配 + `python -m rag_split`
  routes.py             /v1 切分、暂存、问答对、设置、config
  conversions_routes.py /v1/conversions*
  conversions.py  artifacts.py   转换执行与产物（本地优先，可选镜像 MinIO）
  split.py  ai_chunking.py  qa.py  chunking.py   解析 / 切分 / 问答对
  jobs.py  settings.py  http.py  任务池、五组设置、zip 响应
rag_ingest/             入库服务（:8102）
  app.py __main__.py    FastAPI 装配 + `python -m rag_ingest`
  routes.py             /v1 documents、jobs、targets、query、graph、settings、usage
  ingest.py  jobs.py  chat.py  prefetch.py  embedding.py  settings.py
  strategies/           协议与注册表、char_chunk、lightrag_graph、engine_cache
  lightrag/             bridge、engine、ingest
rag_workbench/          中台（原包名，内容缩小）
  api/app.py            装配 + 基座 SPA
  api/routes/           jobs、system、usage、services、chat、graph
  api/services.py       两个子进程的注册表（启停 / 状态）
  api/runtime.py  api/model_guard.py
  proxy/jobs.py         /api/jobs 扇出与合并
webui/                  npm workspace：shared / base / split / ingest
  shared/               @rag-workbench/ui：client.ts（唯一 fetch 边界）、ui、microapp
  base/                 中台前端（5173），由中台挂在 /
  split/                切分控件（5181），由 rag-split 挂在 /
  ingest/               入库控件（5182），由 rag-ingest 挂在 /
tests/
LightRAG/               裁剪版 LightRAG（MIT，见 LightRAG/VENDOR.md）
```

与工作目录无关：`webui/`、`data/`、`logs/`、`.env` 均由包位置解析，从任意目录启动或
整体迁移后指向同一位置。

**可迁移的虚拟环境**：`uv` 默认的 `.venv` 含绝对路径，整包拷贝后失效。需连同环境迁移时：

```bash
uv venv --relocatable --python 3.12
uv sync --all-packages --all-extras --inexact
```

## 9. 开发与测试

```bash
.venv/bin/python -m pytest tests -q       # 全量，约 3 分钟
.venv/bin/python -m pytest tests/split -q # 一个分组（control / split / ingest / storage）
.venv/bin/python -m pytest tests/test_x.py
```

- 测试使用假实现，无需 Milvus / MinIO / Neo4j 或网关即可运行。
- 测试按平面分组（`tests/README.md`）：`rag_split` → `split/`，`rag_ingest` →
  `ingest/`，中台 → `control/`；`rag_core` 与 `rag_storage` 的改动跑 `storage/`
  以及所有用到它的分组，`shared/` 或 `config.py` 的改动跑全量。
- `tests/control/test_layout.py` 是包边界的自动校验：AST 扫描 import，断言五个包的
  依赖方向（中台不 import 平面、两个平面互不 import、切分包只有 `artifacts.py` 碰
  `rag_storage`）。
- 修改存储客户端、模型桥接或网关后，需**连接真实服务手动验证一次**；测试固定的是契约，
  而非 provider 的行为。
- `tests/conftest.py` 在收集阶段校验 tiktoken 词表；缺失时立即中止并给出恢复方法，
  以免全部切分测试阻塞于 DNS 查询。
- 新增接口需提供契约测试，并登记至对应服务的固定清单：
  `tests/control/test_api_surface.py`（中台）、`tests/split/test_split_surface.py`、
  `tests/ingest/test_ingest_surface.py`（两个服务）。
- 前端测试与代码同目录（`webui/**/*.test.ts(x)`），一次 vitest 跑完整个工作区。

代码风格：Python 3.12、类型注解、按包绝对导入（`from rag_core...`、
`from rag_workbench...`）、使用 `logging` 而非 `print`；注释与提交信息使用英文，
面向用户的文案可为中文。

## 10. 边界与已知限制

- Token 数以 API 返回的 usage 为准；无 usage 时标记为估算。
- PDF 与图片经 MinerU 解析；未配置或不可达时回退 MarkItDown（PDF 提取质量较低）。
- 查询拒绝使用与索引不匹配的 embedding 模型；更换模型需重建索引。
- 转换任务在进程内线程池执行；重启时未完成的任务标记为失败且可重试。转换产物默认
  只写本地 `data/conversions/<id>/`；`SPLIT_MINIO_ENABLED=true` 时另镜像到 MinIO。
- 切分与入库各自是独立进程，各自托管自己的前端。中台停掉时，直接打开 `:8101` /
  `:8102` 仍可完整使用；中台只转发 `/api/chat` 与 `/api/graph/*`。中台默认自动拉起
  它们；若关闭 `AUTO_START_SERVICES` 且没有手动启动，中台里的切分 / 入库页面会显示
  「服务未运行」与「直接打开」链接，而直接访问 `:8101` / `:8102` 的失败只影响该服务
  自己。
- 中台退出时会停掉**自己启动的、当前空闲的**服务；正在跑任务的服务会被留下继续完成
  （下次启动时识别为外部启动）。外部启动的进程不受影响。按钮不跨主机，也不能暂停
  服务内部的队列。
- LightRAG 的向量与图谱仍直连 Milvus / Neo4j：rag-store 尚未提供自定义列、按条件
  删向量、读回向量与批量读节点/边（见 rag-store 仓库的 RAG-WORKBENCH-API-FEEDBACK.md）。
- 请求日志仅记录路径、状态码与耗时，不记录密钥、提示词正文或文档内容。
- `lightrag` 下 `graph` 与 `archive` 两种 profile 的文档不可向量检索；`graph` 的切片
  仍可经图谱访问。`engine=native` 时例外：`char-chunk` 只写 `MILVUS_COLLECTION`，
  `graph` 反而可向量检索、且不经图谱访问。

## 11. 相关文档

- [`docs/FEATURES.md`](docs/FEATURES.md) — 功能说明书：每个页面的操作、参数含义与边界
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — 数据外发接口：各端点接收的数据内容与控制方式
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — 以 docx 为例的完整数据链路
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — 五包结构、三个进程、三个前端与 `/v1` 接口的参考文档
- [`AGENTS.md`](AGENTS.md) — 架构约定与仓库规则
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — 裁剪版 LightRAG 的保留清单
