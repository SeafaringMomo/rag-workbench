# 切分与入库：五包结构与微前端拆分

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-24 |
| 分支 | `feat/micro-frontend-split` |
| 状态 | 现行结构（本文件是这一拓扑的参考文档） |
| 适用范围 | `rag-workbench` 仓库；`rag-store` 网关仅作为外部依赖 |

这份文档描述仓库**现在**的样子：五个 Python 包、三个进程、三个前端。它替代了
旧版《切分与入库服务拆分及存储框架化技术方案》——那一版写的是"中台统一代理、中台
持有 `documents` 表"的时代，历史在 git 里，不再逐条保留。

---

## 1. 一句话概括

同仓库五个包（`rag_core`、`rag_storage`、`rag_split`、`rag_ingest`、
`rag_workbench`），三个进程（中台 `:1579`、切分 `:8101`、入库 `:8102`），三个
各自构建的前端（`webui/base`、`webui/split`、`webui/ingest`，共享库
`webui/shared`）。切分页与入库页由各自的服务托管，中台的基座用
`<micro-app iframe>` 把它们嵌进来。**中台停掉，直接打开 `:8101` / `:8102` 仍可
完整使用切分与入库。**

---

## 2. 五个包与依赖方向

```
rag_core/             契约与不碰存储的共用层
  config.py           .env 读取（相对路径按项目根解析）
  paths.py            PROJECT_ROOT / WEBUI_*_DIST / DATA_DIR / LOGS_DIR / ENV_FILE
  logging_config.py   configure_logging()
  ledger.py           三份账本共用的 schema（configure / connection / init_db）
  usage_store.py      usage / documents / app_settings / jobs / conversions 的读写
  usage_scope.py      Token 归域的 ContextVar（split / ingest / chat / other）
  runtime_settings.py 可调旋钮的解析顺序：app_settings > .env
  model_registry.py   模型列表、调用与记账
  engines.py          engine → 存储名映射（只有 lightrag）
  object_keys.py      对象键命名（用户文件名逐字保存，另有两条边界约束）
  lightrag_runtime.py 从 vendored `LightRAG/` 树加载 LightRAG
  shared/             settings.py（RunSettings 快照）、chunks.py、staging.py
  parsing/            document_parser、mineru_client、convert（格式路由）
  chunkers/           char.py、token.py、units.py、document.py
  proxy/client.py     ServiceClient + split_client / ingest_client
  zip_headers.py      RFC 5987 下载文件名头
  webui.py            SPA 托管：index.html 的 <head> 注入、/assets、CORS、SERVICE_TOKEN 校验
  vendor/tiktoken/    两套 tiktoken 词表（离线可用）

rag_storage/          存储端口层
  ports/              objects / vectors / graphs / kv 四个接口 + 数据类 + validate
  adapters/store/     rag-store `/v1` 适配器（client、token_store、objects、vectors、graphs）
  adapters/direct/    Milvus / MinIO / Neo4j SDK 直连 + 本地 JSON KV
  runtime/            唯一读取 STORAGE_BACKEND / PORT_BACKENDS 的地方
  audit/storage_ops.py 每次写操作一行审计
  object_store.py     带上 bucket 的字节写入/读取封装
  settings_store.py   Milvus / MinIO 端点的运行时覆盖与探测

rag_split/            切分与转换服务（:8101，两个页签）
  app.py __main__.py  FastAPI 装配 + `python -m rag_split`
  routes.py           `/v1` 的切分/暂存/问答对/设置/config 路由
  conversions_routes.py   `/v1/conversions*`（从旧中台的 `/api/conversions*` 搬来）
  conversions.py      转换任务执行与转换记录
  artifacts.py        转换产物的本地落盘，`SPLIT_MINIO_ENABLED` 时镜像到 MinIO
  split.py            解析 → 切分 → 写 staging → 写本服务 documents 行
  ai_chunking.py      锚点式语义切分
  qa.py               问答对生成
  chunking.py         切分侧入口：固定切分即 LightRAG token 切分，AI 切分叠在 chunkers 之上
  jobs.py             任务池与进度记录
  settings.py         chunking / ai-chunking / qa / mineru / split-model 五组
  http.py             zip 响应（复用 rag_core.zip_headers）

rag_ingest/           入库服务（:8102）
  app.py __main__.py  FastAPI 装配 + `python -m rag_ingest`
  routes.py           `/v1` 的 documents / jobs / targets / query / graph / settings / usage
  ingest.py           目标组合 → profile，派发到策略；写本服务 documents 行
  jobs.py             任务池与进度记录
  prefetch.py         交接包校验（契约实现与测试保留）
  settings.py         ingest / ingest-model 两组
  strategies/         base（协议 + IndexRequest）、注册表、lightrag_graph、engine_cache
  lightrag/           bridge、engine（一个事件循环线程）、ingest（预切片入库）

rag_workbench/        中台（保留原包名，内容缩小）
  api/app.py          装配：system / chat / graph / jobs / usage / services + 基座 SPA
  api/routes/         jobs、system、usage、services、chat、graph
  api/services.py     两个子进程的注册表（启动 / 停止 / 状态）
  api/runtime.py      健康缓存与日志单例
  api/model_guard.py  模型选择校验
  proxy/jobs.py       `/api/jobs` 扇出到两个服务并合并本进程
```

依赖方向（`tests/control/test_layout.py` 用 AST 静态断言，不是约定）：

```
rag_workbench → rag_core, rag_storage
rag_split     → rag_core, rag_storage        （只有 artifacts.py 命名 rag_storage）
rag_ingest    → rag_core, rag_storage
rag_storage   → rag_core
rag_core      → 无内部依赖
```

几条必须成立的性质，断言名与 `tests/control/test_layout.py` 一致：

| 性质 | 断言 |
|---|---|
| 中台不 import 任何平面 | `test_the_control_plane_never_imports_a_plane` |
| 两个平面互不 import，也不 import 中台 | `test_split_does_not_import_ingest_or_the_control_plane`、`test_ingest_does_not_import_split_or_the_control_plane` |
| `rag_core` 不 import 其余四个 | `test_core_imports_none_of_the_other_four` |
| `rag_storage` 不 import 上层 | `test_storage_imports_only_core` |
| 切分包里只有 `artifacts.py` 能碰 `rag_storage` | `test_split_storage_access_is_confined_to_artifacts` |
| `split.py` / `qa.py` / `ai_chunking.py` 不碰存储、也不 import `conversions` | `test_split_splitter_and_qa_do_not_import_conversions_or_storage` |
| 策略层不 import 任何适配器 | `test_the_strategies_layer_imports_no_storage_adapter` |

**"切分不碰存储"的范围收窄为切分与问答模块。** 转换页搬进切分服务之后，
`rag_split` 整体不再是无存储依赖的包——转换本来就要写 MinIO 镜像。所以断言按
模块做：`artifacts.py` 是切分包唯一的存储之门（本地写在前，MinIO 只是镜像），
其余模块不得出现 `rag_storage`。

**策略层不 import 平面。** `rag_ingest/strategies/` 只认 `rag_storage.ports` 与
`rag_core`；适配器由 `rag_storage.runtime` 选，`engine_cache` 负责构造串行化。

---

## 3. 三个进程与端口

| 进程 | 入口 | 端口 | SPA 产物 | 归属 |
|---|---|---|---|---|
| 中台 `rag-workbench` | `python app.py` / `rag-workbench` / `uvicorn rag_workbench.api.app:app` | `PORT`（默认 1579） | `webui/base/dist` 挂在 `/` | 浏览器契约、`usage.sqlite3`、子进程管理、`/api/chat` 与 `/api/graph/*` 的 HTTP 转发 |
| 切分 `rag-split` | `python -m rag_split` / `rag-split` | 8101（`SPLIT_HOST` 可单独绑地址） | `webui/split/dist` 挂在 `/` | 解析、切分、问答对、转换、`split.sqlite3`、`data/staging/` 的写者 |
| 入库 `rag-ingest` | `python -m rag_ingest` / `rag-ingest` | 8102（`INGEST_HOST`） | `webui/ingest/dist` 挂在 `/` | 策略调度、LightRAG 引擎池、`ingest.sqlite3` |

三个进程同一代码树、同一 `.venv`、同一 `.env`；相对路径一律按项目根解析
（`rag_core/config.py`），所以从哪个目录启动、整目录搬走都指向同一份 `data/`。

**中台不持有引擎、不执行任何平面。** 没有"回到进程内"的开关：一个能回到进程内
的模式会让两处同时拥有同一个引擎的工作目录，也会让测试跑在一条部署里不存在的
路径上。`/api/chat`（检索分支）、`/api/lightrag/status`、`/api/graph/*` 都是对
`rag-ingest` `/v1` 的 HTTP 调用；`/api/embed` 例外，它只是一次模型调用，留在中台。

**中台能拉起两个服务，但不在服务里拥有任何东西。** `rag_workbench/api/services.py`
执行 `python -m rag_split.app` / `python -m rag_ingest.app`（新会话、分离启动），
把 PID 记进 `data/services.json`，并对 `data/services.lock` 取 `flock`，第二个中台
报冲突而不是抢同一个子进程。三种状态严格区分：

- `running`：本进程拉起的子进程；
- `external`：端口上有人在答，但不是本进程启动的（手动 `python -m rag_split`、
  systemd、上一个中台留下的子进程）——只观察，不接管，也不停止；
- `stopped`：端口上没有应答。

它只通过 `/v1/healthz` 与 `/v1/jobs` 与服务对话，从不读写服务的账本、任务行或
设置。带任务在跑的服务拒绝停止（409 带在跑任务数），除非显式 force——停止会取消
这些任务。中台退出时只停自己启动的、当前空闲的服务。

**`SERVICE_TOKEN` 现在两边都校验。** 中台的 `ServiceClient` 每次请求带
`X-Service-Token`；两个服务在启动时调用 `install_service_token()`
（`rag_core/webui.py`），token 非空时任何不带该头的请求得到 401，`/v1/healthz` 豁免
（否则探针无法区分"被拒绝"与"没在跑"）。**留空则服务不设防**，这正是回环部署的默认：
本地的访问边界由绑定地址与防火墙决定，而不是靠这个头。所以局域网部署必须同时设置
`SERVICE_TOKEN` 并开放 8101/8102。

`AUTO_START_SERVICES`（默认 true）让中台的 lifespan 把两个服务拉起来，所以日常
只需一条命令。测试在 `tests/conftest.py` 里、`rag_core.config` 被 import 之前就把它
钉成 false，所以没有测试会 spawn 子进程。

**公开地址跟随绑定地址。** `SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL` 未设置时由
`HOST` + 固定端口推导，`HOST` 为通配地址（`0.0.0.0` / `::`）时回落到 `127.0.0.1`
（`rag_core/config.py:_public_url`）；`WEBUI_BASE_ORIGIN` 同理推出中台自己的来源。
这三者都进浏览器，所以期望远程访问时必须显式写成可达地址，并把 `HOST` 改成实际
网卡地址——只绑回环、却告诉浏览器一个 LAN 地址，页面会是一个打不开的框。

---

## 4. `/v1` 接口清单

三个进程里，两个服务各自提供完整的 `/v1`；中台只保留它自己页面用的 `/api`。
所有 `/v1` 的未匹配路径返回 404，不会回落成 HTML。

### 4.1 rag-split（`:8101`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/healthz` | 存活探针（中台启停时轮询它） |
| GET | `/v1/config` | 切分页需要的部署信息：模型列表、`upload_max_mb`、MinerU 是否配置及支持的扩展名、本服务的默认对话模型 |
| GET | `/v1/jobs`、`/v1/jobs/{job_id}` | 任务列表 / 详情（`sp_` 切分、`qa_` 问答对） |
| POST | `/v1/jobs` | multipart 上传，立即返回 job id，切分在服务线程池里跑 |
| GET | `/v1/documents/{doc_id}/chunks` | 切片预览（分页） |
| GET | `/v1/documents/{doc_id}/chunks.zip` | 切片三种格式 + manifest + 原件 + 解析产物 |
| GET | `/v1/documents/{doc_id}/parse.zip` | 解析产物 |
| GET | `/v1/documents/{doc_id}/chunkset.zip` | 交接包（含 `artifacts.json` 逐件哈希） |
| DELETE | `/v1/documents/{doc_id}` | 删除暂存；**不再判断是否已入库**（索引的删除在入库页做） |
| POST | `/v1/documents/{doc_id}/qa` | 重新生成问答对 |
| GET | `/v1/documents/{doc_id}/qa`、`/qa.zip` | 问答对预览 / 下载 |
| POST | `/v1/estimate` | 切片数与成本预估 |
| GET | `/v1/staging` | 暂存区占用 |
| GET | `/v1/usage/summary` | 本服务账本的 Token 用量（`domains.split`） |
| GET | `/v1/settings/groups` | `chunking`、`ai-chunking`、`qa`、`mineru`、`split-model` 五组的当前值 |
| GET | `/v1/settings/effective/ai-chunking` | AI 切分的解析结果，含派生的锚点/token 上下限 |
| GET / PUT / DELETE | `/v1/settings/{group}` | 读、写、重置一组（写进 `split.sqlite3` 的 `app_settings`） |
| GET | `/v1/conversions` | 转换记录列表 |
| POST | `/v1/conversions` | 批量上传，开始转换 |
| GET | `/v1/conversions/{conversion_id}` | 单条详情 |
| GET | `/v1/conversions/{conversion_id}/preview` | 预览 |
| POST | `/v1/conversions/{conversion_id}/retry` | 重试 |
| GET | `/v1/conversions/{conversion_id}/download` | 下载单条 zip |
| POST | `/v1/conversions/download` | 批量下载 zip |
| DELETE | `/v1/conversions/{conversion_id}` | 删除转换与其产物 |

### 4.2 rag-ingest（`:8102`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/healthz` | 存活探针 |
| GET | `/v1/documents` | 待入库列表：扫描 `data/staging/*/manifest.json`，减去本服务已 `ready` 的、再减去正在跑任务的（防重入） |
| GET | `/v1/jobs`、`/v1/jobs/{job_id}` | 任务列表 / 详情（`in_`） |
| POST | `/v1/jobs` | `{doc_ids, targets}`；同一文档在途时返回 409 并列出 id |
| GET | `/v1/targets` | 目标解析 + 可用性（MinIO 可达、Milvus 数据库列表、集合名、profile 说明、当前生效的模型） |
| DELETE | `/v1/documents/{doc_id}` | 删除索引（按 `ingest_profile` 取同一引擎实例）与本地暂存；不删 MinIO 里的原件与切片包 |
| POST | `/v1/query` | 检索回答（只有 LightRAG 一条路径）；响应带 `model`，中台的 `/api/chat` 原样转发 |
| POST | `/v1/graph/labels/popular`、`/v1/graph/labels/search`、`/v1/graph/subgraph` | 图谱读取（经存储端口 `runtime().graphs()`） |
| GET | `/v1/graph/status` | LightRAG 引擎配置。**首次调用会构造并启动引擎**（实测 ~30s），中台因此给它两分钟的超时 |
| GET | `/v1/graph/workspaces` | 图谱页命名空间选择器的选项（本部署自己的 workspace 永远在首位；网关不可用返回 503，而不是空列表） |
| GET | `/v1/status` | 引擎缓存内容 |
| GET | `/v1/settings/groups` | `ingest`、`ingest-model` 两组 |
| GET / PUT / DELETE | `/v1/settings/{group}` | 读、写、重置一组（写进 `ingest.sqlite3`） |
| GET | `/v1/usage/summary` | 本服务账本（`domains.ingest`、`domains.chat`） |

### 4.3 中台（`PORT`，默认 `:1579`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/config` | 基座需要的部署信息，含 `microapps.{split,ingest}` 两个子应用的地址 |
| PUT | `/api/settings/models` | 中台自己的模型选择（问答 / 嵌入） |
| GET / PUT | `/api/storage`、`POST /api/storage/probe`、`/api/storage/reset` | 存储端点设置与探测 |
| GET | `/api/health`、`POST /api/health/check` | 模型与两个服务的健康状况（短超时探测） |
| POST | `/api/chat` | 纯对话，或转发到 `rag-ingest` `/v1/query` |
| POST | `/api/lightrag/status` | 转发 `rag-ingest` `/v1/graph/status` |
| POST | `/api/embed` | 进程内一次 embedding 调用 |
| POST | `/api/graph/labels/popular`、`/labels/search`、`/subgraph` | 转发 `rag-ingest` `/v1/graph/*` |
| GET | `/api/graph/workspaces` | 转发 `rag-ingest` `/v1/graph/workspaces`（图谱页选择器） |
| GET | `/api/jobs`、`/api/jobs/{job_id}` | 合并三份账本；未应答的服务写在 `X-Unavailable-Services` |
| GET | `/api/usage`、`/api/usage/jobs/{job_id}` | 三库合并的 Token 用量 / 单任务用量 |
| GET | `/api/logs/recent-errors` | 本进程日志里的错误行 |
| GET | `/api/services`、`POST /api/services/{name}/start`、`/stop` | 两个服务的状态与启停 |
| GET | `/` | 基座 SPA（未构建时 503 并给出构建命令） |

`/api/jobs` 按 id 前缀路由：`sp_` / `qa_` → split，`in_` → ingest，其余 → 本进程；
任何地方都找不到时 404，而不是猜。任一服务不答时返回其余部分，而不是空页面。

---

## 5. 三个前端与加载方式

```
webui/
  package.json          npm workspace：["shared", "base", "split", "ingest"]
  shared/               @rag-workbench/ui —— 三个应用共用
    src/client.ts       唯一 fetch 边界（ApiError、按 window.__API_BASE__ 拼 URL）
    src/ui.tsx          Card / Badge / Empty / formatTime …
    src/microapp.ts     window.microApp 的类型、useHostData、useTheme
    src/types.ts  src/store.ts  src/settings.tsx  src/usage.tsx  src/notices.tsx
    src/tokens.css  src/app.css
  base/                 中台前端，开发端口 5173，由中台挂在 `/`
  split/                切分控件（切分 / 转换两个页签），5181，由 rag-split 挂在 `/`
  ingest/               入库控件，5182，由 rag-ingest 挂在 `/`
```

- 三个应用各有自己的 `index.html`、`main.tsx`、`vite.config.ts`，各自 `npm run
  build` 产出自己的 `dist/`。共享库是**打包进去**的，运行时不互相加载。
- `base` 用 `BrowserRouter`（地址栏归它）；两个控件用 `MemoryRouter`——iframe
  沙箱里地址栏属于父页面，控件也通过宿主消息切换页签。
- 三个 `vite.config.ts` 都是 `base: '/'`：`/assets/*` 必须是绝对路径，在沙箱里
  由控件自己的源解析。

**基座如何加载控件**（`webui/base/src/microapps.tsx`）：

```tsx
<micro-app name="split" url={config.microapps.split} iframe router-mode="pure" />
```

- `iframe` 是 Vite 子应用的硬要求（micro-app 对 Vite 子应用只支持 iframe 沙箱）；
- `router-mode="pure"`：控件不参与浏览器路由，不写地址栏、不改历史；
- `/split` 与 `/conversions` 渲染**同一个** `<micro-app name="split">` 实例（同一
  树位置，React 只改 `tab` prop），切换时 iframe 不重建；当前页签经
  `microApp.setData('split', {tab})` 下发；
- 主题经同一通道下发（`{theme}`），控件在沙箱里设置自己的
  `document.documentElement.dataset.theme`；
- 控件只在服务可答（`running` 或 `external`）时才挂载；服务未启动、状态未知或
  `/api/config` 没给出地址时，显示提示与「直接打开」链接，而不是一个空白 iframe。

**控件如何找到自己的 API。** 沙箱里 `window.location.origin` 报告的是基座地址，
所以相对路径的 `/v1/...` 会打到中台。每个服务返回自己的 `index.html` 时，在
`<head>` 后注入一条内联脚本（`rag_core/webui.py:spa_index`）：

```html
<script>window.__API_BASE__ = "http://<本服务公开地址>";</script>
```

经典内联脚本先于 Vite 的 deferred module 脚本执行，所以 `client.ts` 第一次发请求
时值已就位。基座注入空串（`window.__API_BASE__ = ""`），即"同源"。直接打开
`:8101` / `:8102` 时注入的是服务自己的源，同源请求；被嵌入时注入的仍是它自己的
源，请求跨域，由服务的 CORS 放行。

**CORS。** 三个进程都装 `install_cors(app, settings.webui_base_origin_list)`；
允许的源来自 `WEBUI_BASE_ORIGIN`（逗号分隔，空则推出中台自己的来源）。没有
cookie，所以不启用 `allow_credentials`。**列表为空时不装中间件**——一个空的
`allow_origins` 匹配任何源都不放行，却看起来像配置好了。

**构建与开发。**

```bash
cd webui && npm install
npm run build              # 依次构建 base / split / ingest
npm run build -w split     # 只构建一个应用
npm test                   # vitest，全工作区
npm run dev                # 基座 5173；/api 代理到 127.0.0.1:8000（见下注）
```

`npm run dev -w split` / `-w ingest` 会起控件的开发服务器（5181 / 5182），但这两份
`vite.config.ts` 没有 `/v1` 代理，也没有 `__API_BASE__` 注入；日常验证控件请用
`npm run build` 后由对应服务托管。

> 注：基座的 `webui/base/vite.config.ts` 把 `/api` 代理到 `127.0.0.1:8000`，而中台
> 默认端口是 `PORT=1579`（`.env.example`）。两者默认不一致：`npm run dev` 前要么把
> 代理目标改成 1579，要么用 `PORT=8000` 起中台。构建后由服务托管时不受此影响。

未构建时，对应服务的 `/` 返回 503 并给出该应用的构建命令；SPA 的客户端路由拿到
同一份 `index.html`，但 `/api/*`（中台）与 `/v1/*`（两个服务）的未匹配路径始终
是 JSON 404。

---

## 6. 数据与设置归属

每份账本只有一个写者；三个文件用同一份 schema（`rag_core/ledger.py`）。

| 数据 | 归属 | 内容 |
|---|---|---|
| `data/usage.sqlite3` | 中台 | `usage`（问答与 `embed` 模型调用）、`app_settings`（`chat_model`、`embedding_model`、存储端点覆盖）；`documents` / `conversions` / `jobs` 里只有旧链路留下的历史行，不再被写入或读取 |
| `data/split.sqlite3` | rag-split | `jobs` / `job_items` / `job_steps`（`sp_`、`qa_`）、`usage`（split 域）、`documents`（已切分的记录）、`conversions`（转换记录）、`app_settings`（切分四组 + `split-model`） |
| `data/ingest.sqlite3` | rag-ingest | `jobs` / `job_items` / `job_steps`（`in_`）、`usage`（ingest 与 chat 域）、`documents`（已写入的记录：`engine`、`collection_name`、`embedding_model`、`profile`）、`app_settings`（`ingest` + `ingest-model`） |
| `data/staging/<doc_id>/` | 两服务共享 | 切分写、入库读；`{chunks.jsonl, chunks.md, text.txt, manifest.json}` + 原件；`artifacts.json` 带逐件哈希 |
| `data/conversions/<id>/` | rag-split | 转换产物（本地必写；`SPLIT_MINIO_ENABLED=true` 时另镜像到 MinIO） |
| `data/lightrag/` | rag-ingest | LightRAG 工作目录，唯一所有者 |
| `data/services.json`、`data/services.lock` | 中台 | 自己拉起的子进程 PID 与跨进程锁 |
| `data/uploads/` | rag-split | 上传与转换重试的临时文件（中台启动时也会确保该目录存在） |

**没有迁移。** 中台 `usage.sqlite3` 里旧的 `conversions` 与 `documents` 行留在原处，
转换页与待入库列表都不再读它们；转换记录从切分服务开始记，待入库列表以 staging
的 `manifest.json` 为准。这是明确选择的下线代价。

**设置随页面归位。** 谁托管页面，谁拥有该页的旋钮：

| 组 | 服务 | 键 |
|---|---|---|
| `chunking` | rag-split | `chunk_token_size`、`chunk_overlap_token_size` |
| `ai-chunking` | rag-split | `model`、`window_chars`、`max_chars`、`min_chars`、`workers`、`fallback_fixed` |
| `qa` | rag-split | `pairs_per_chunk`、`max_pairs_per_chunk`、`model`、`workers` |
| `mineru` | rag-split | `backend`、`parse_method`、`lang`、`formula_enable`、`table_enable`、`image_analysis`、`timeout`、`fallback` |
| `split-model` | rag-split | `chat_model`（AI 切分 / 问答对未指定模型时的兜底） |
| `ingest` | rag-ingest | `bucket`、`milvus_database`、`milvus_workspace`、`neo4j_database`、`neo4j_workspace` |
| `ingest-model` | rag-ingest | `chat_model`、`embedding_model`、`engine`（只有 `lightrag`；旧值 `native` 映射到它） |

写入落在服务自己的 `app_settings`，`.env` 只提供默认值；解析顺序仍是
`app_settings > .env`（`rag_core/runtime_settings.py`），删除该组即恢复默认。这样
中台不可用时两个页面的齿轮仍然可用。

**模型选择三处各一份（D9）。** 中台的 `/api/settings/models` 只管问答页发出的
检索请求；切分服务的默认对话模型在 `split-model`；入库服务的模型与引擎在
`ingest-model`。

- `embedding_model` 与集合名以**入库服务**那份为准：它是实际调用嵌入、并拼出
  LightRAG 集合名 `<workspace>_chunks_<model>_<dim>d` 的进程。`/v1/targets` 与
  `/v1/settings/ingest-model` 都返回当前生效的模型与解析后的集合名，入库页把它们
  显示在写入目标旁边；
- `engine` 是入库服务自己的设置（D11），中台不再传——中台不 import 策略层。它会被
  校验（`engines.ENGINES`）并记录到任务与文档行，但不选存储：LightRAG 是唯一引擎，
  写哪些存储由三个目标开关决定的 profile 决定；
- `documents` 行仍记录 `embedding_model`，供排查与对账用；检索侧没有单独的
  "模型与索引不一致"校验了——集合名 `<workspace>_chunks_<model>_<dim>d` 自带模型与
  维度，换模型即读写另一个集合。

**任务运行在快照上。** `rag_core.shared.settings.RunSettings.snapshot()` 在提交时
读一次每个可调旋钮，任务带着这个对象跑到底；边界上 `None` 表示"现在拍一张"。
部署值（端点、凭据、端口）不在快照里——它们不从 UI 编辑，三个进程读同一份
`.env`。

**任务结果如何回到文档行。** 三个进程各写自己的 `jobs` / `documents` 行：
`rag_split/split.py` 写切分记录与 `status='chunked'`，`rag_ingest/ingest.py` 以
upsert 写写入记录与 `status='ready'`（或仅归档时的 `'chunked'`）。旧版中台的
`documents` 表随 `/internal` 回调一起下线；服务不再回调中台，任务结果只落在各自
的账本里。

---

## 7. 已下线清单

代码与接口（spec §10，D3–D6、D8、D10）：

```
POST   /api/documents                              POST   /api/documents/{id}/materialize
GET    /api/documents                              GET    /api/documents/{id}/chunkset
DELETE /api/documents/{id}                         GET    /api/documents/{id}/chunkset/download
POST   /api/documents/{id}/reindex
POST   /internal/documents/{id}/state
GET/PUT/DELETE /api/settings/{group}               GET    /api/settings/groups
GET    /api/settings/effective/ai-chunking
GET    /api/split/*                                GET/POST /api/ingest/*（含 /api/ingest/targets）
POST   /api/conversions/{id}/index                 其余 /api/conversions*（搬到 /v1/conversions*）
GET    /api/engines                                GET    /api/ingest-tasks、/api/ingest-tasks/{id}
```

- 旧上传链路（`POST /api/documents` 及其 materialize / chunkset / reindex）：前端已
  无页面调用，保留它等于维护一条不在产品里的代理链；
- 中台 `documents` 表、`/internal` 回调与旧的对账模块（`reconcile`）：切分页的上传、
  切分、下载全部在不依赖中台的前提下完成；
- 转换页的"直接入库"`/api/conversions/{id}/index`：UI 本就没有按钮，保留要新增一条
  跨服务链路；
- 旧上传链路的 MinIO 分片包模块（`chunksets`）：随旧链一起删除，
  `rag_core/shared/staging.py` 是唯一的切片包布局；
- `rag_ingest` 的 `/v1/index/text`：旧线同步入库，随旧链一起删除；
- 旧中台包里的两个服务模块（`documents.py` 与 `conversions.py`）：前者的解析与对象
  辅助移入 `rag_split`，后者的处理函数移到 `rag_split/conversions.py`，两者都不再
  作为中台模块存在；
- 旧的仓库内 store 反馈文档（`RAG-STORE-API-FEEDBACK.md`）：历史在 git；反馈写在
  rag-store 仓库的 `RAG-WORKBENCH-API-FEEDBACK.md` 与它的 `docs/API.md`，并告知维护者。

保留但语义改变：

- 中台 `/api/chat` 与 `/api/graph/*`：从"进程内调用"改为 HTTP 转发到 `rag-ingest`
  `/v1`（引擎只有一个所有者）；
- `DELETE /v1/documents/{doc_id}`（切分服务）：不再判断"是否已入库"，只删本地暂存；
- `/api/usage`：从单库改为合并三份账本，未应答的服务进 `X-Unavailable-Services`；
- `/api/config`：`engines` 字段删除（它读的是策略层）；`microapps` 字段是基座加载
  两个控件的地址。

---

## 8. 相关配置键

```dotenv
# 三个服务 / 两个控件
SPLIT_SERVICE_URL=http://127.0.0.1:8101      # 中台调用切分服务
INGEST_SERVICE_URL=http://127.0.0.1:8102     # 中台调用入库服务
SPLIT_PUBLIC_URL=                            # 空 = http://{HOST}:8101，HOST 通配时回落 127.0.0.1
INGEST_PUBLIC_URL=                           # 同上，端口 8102
WEBUI_BASE_ORIGIN=                           # 空 = 由 HOST/PORT 推出中台来源；逗号分隔多个
AUTO_START_SERVICES=true                     # 中台是否拉起两个服务
SERVICE_START_TIMEOUT=90
SERVICE_STOP_TIMEOUT=15
SERVICE_TOKEN=                               # 留空则服务不校验；非空则要求 X-Service-Token（/v1/healthz 豁免）
SERVICE_CALL_TIMEOUT=1800
SPLIT_LEDGER=data/split.sqlite3
INGEST_LEDGER=data/ingest.sqlite3
SPLIT_MINIO_ENABLED=false                    # 转换产物是否镜像到 MinIO（本地总先写）
STAGING_DIR=data/staging
```

`SERVICES` 注册表里的两个地址（`rag_workbench/api/services.py`）来自
`SPLIT_SERVICE_URL` / `INGEST_SERVICE_URL`；`/api/config` 给浏览器的
`microapps.*` 来自 `SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL`。两对值分开是有意的：
一个是服务间调用地址，一个是浏览器地址，在反向代理部署下它们可以不同。

---

## 9. 测试与边界断言

测试按平面分组（`tests/README.md`）：`control/`、`split/`、`ingest/`、
`storage/`。与本拓扑直接相关的：

| 断言 | 位置 |
|---|---|
| 包依赖方向、切分包只有 `artifacts.py` 能碰存储、策略层不碰适配器 | `tests/control/test_layout.py` |
| 中台保留/下线的接口面 | `tests/control/test_api_surface.py` |
| `/api/jobs` 与 `/api/usage` 的三库合并、未应答服务 | `tests/control/test_jobs_fanout.py`、`tests/control/test_usage_domain.py` |
| 子进程注册表（running / external / stopped、flock、忙碌拒绝停止） | `tests/control/test_service_lifecycle.py`、`tests/control/test_service_processes.py` |
| 每个前端的 URL 对各自服务的 OpenAPI 对账 | `tests/control/test_web_ui.py` |
| 中台的 SPA / 空 `__API_BASE__` / `/api/*` 404 | `tests/control/test_web_ui.py` |
| 切分服务注入自己的 `__API_BASE__`、`/v1/*` 404、CORS | `tests/split/test_split_web.py` |
| 入库服务同上 | `tests/ingest/test_ingest_web.py` |
| 两个服务各自的 `/v1` 固定清单 | `tests/split/test_split_surface.py`、`tests/ingest/test_ingest_surface.py` |
| 设置随服务归位（保存后同进程下一次快照可见） | `tests/split/test_split_settings.py`、`tests/ingest/test_ingest_settings.py` |
| 防重入（列表隐藏、提交 409） | `tests/ingest/test_ingest_documents.py` |
| 删暂存清目录与本服务记录 | `tests/split/test_split_service.py` |
| 前端基址注入、微应用桥（主题 / 页签） | `webui/shared/src/client.test.ts`、`webui/base/src/microapps.test.tsx` |

前端测试与代码同目录（`webui/**/*.test.ts(x)`），`webui/vitest.config.ts` 一次跑完
整个工作区。

---

## 10. 相关文档

- `AGENTS.md` — 架构约定与仓库规则（本文件的浓缩版）
- `README.md` / `README.en.md` — 使用说明与快速开始
- `docs/FEATURES.md` — 每个页面的操作、参数与边界
- `docs/DATA-EGRESS.md` — 数据外发接口
- `docs/PIPELINE-DOCX.md` — 以 docx 为例的完整数据链路
- `LightRAG/VENDOR.md` — 裁剪版 LightRAG 的保留清单
