# 微前端拆分与后端包级隔离——设计

日期：2026-12-23
状态：待批准

## 1. 为什么做

切分与入库已经是两个独立进程（`:8101`、`:8102`），但它们仍住在
`rag_workbench` 这一个包里：两个平面各自 import `config`、`core`、`shared`、
`proxy`，中台也仍直接 import 两个平面（`settings`、`chat`、旧上传路径）。结果
是"进程分开了，代码没有分开"——改一个共用模块要同时考虑三处，删一个旧路径会
牵动另一个平面，而且中台进程挂了以后切分页和入库页连页面都打不开。

前端同样是一个 4400 行的单页应用：三个页面的代码在同一个构建、同一个部署单元
里。切分页本来只依赖切分服务，却和知识问答、图谱共用一次发布。

目标（用户原话）：**三个前端能各自独立构建、独立部署**。

## 2. 目标与非目标

**目标**

- 切分、入库两个后端从 `rag_workbench` 移出，成为同仓库的独立顶层包，各自有
  入口、`pyproject`、测试分组；依赖方向由静态断言固定。
- 三个前端各自构建、各自部署：中台托管基座，`rag-split` 与 `rag-ingest` 各自
  托管控件（微应用）。中台停止时，直接打开 `:8101` / `:8102` 仍可完整使用切分
  与入库。
- 页面所依赖的设置随页面归位：切分与转换设置由切分服务提供，入库设置与模型选择
  由入库服务提供；中台只保留它自己页面用的设置。
- 转换页（MinerU）搬进切分服务：解析与切分原本共用 `parse_document`，MinerU 的
  设置只有切分侧能读；留在中台会让转换页的 MinerU 旋钮变成只认 `.env` 的死配置。

**非目标**

- 不做跨主机部署：三个进程仍在同一台机器，共用 `data/staging/`。共享文件系统
  是当前协议的一部分，不在本次改变。
- 不拆成三个 git 仓库。rag-store 独立是因为它服务多个调用方；切分/入库只有一个
  调用方，同仓库多包已经能给出同样的边界。
- 不改变切分的产物格式、不改 LightRAG 的接入方式、不动存储端口层。
- 不做 UI 视觉改版。控件外观保持现状，只改变代码归属与加载方式。

**反目标**（做到了也视为失败）

- 中台的任何一个接口重新成为切分/入库页面的硬依赖（例如页面必须问中台要配置）。
- 两个平面再次 import 中台包，或切分/问答模块 import 存储端口层。
- 为了"能跑"在中台里保留一条在进程内执行切分/入库的回退路径。

## 3. 约束

- `AGENTS.md` 的既有规则继续有效：切分不碰任何存储（**范围收窄为切分与问答模块**，
  转换模块见 §6.1）；入库不重新切分；策略层不 import 平面；共用层不 import 平面
  与适配器；任务运行在设置快照上。
- Vite 构建的子应用在 micro-app 中**必须使用 iframe 沙箱**（官方文档：vite 作为
  子应用只需切换到 iframe 沙箱）。这决定了子应用的隔离模型，见 §7。
- `tests/control/test_web_ui.py` 现在会把 `endpoints.ts` 的每个 URL 与中台的
  OpenAPI 对账；拆开后这条对账要按应用分别进行。
- 工作区里四个包共用一个 `.venv`（`uv` workspace），不为每个进程建独立虚拟环境。

## 4. 已定决策

| # | 决策 | 理由 |
|---|---|---|
| D1 | 同仓库多包（uv workspace），不拆仓库 | 共用层改动三边同时生效，迁移量最小 |
| D2 | 切分/入库设置组搬进各自服务，写入各自账本 | 否则"中台不可用时仍可改设置"是假的；同时修掉服务读自己空表、设置页保存值不生效的现存缺陷 |
| D3 | 旧上传链路（`POST /api/documents`、`/documents/{id}/materialize`、`/documents/{id}/chunkset` 等）一并下线 | 前端已无页面调用；保留它意味着维护一条不在产品里的代理链 |
| D4 | 中台不再拥有 `documents` 表；`/internal` 回调与 `reconcile` 删除 | 切分页的上传、切分、下载全部在不依赖中台的前提下完成 |
| D5 | 转换页的"直接入库"（`POST /api/conversions/{id}/index`）下线 | UI 本就没有按钮；保留要新增一条跨服务链路 |
| D6 | `docs/RAG-STORE-API-FEEDBACK.md` 删除 | 历史内容在 git；store 侧另有一份反馈文档 |
| D7 | 微前端方案取 A：每个服务托管自己的 SPA，基座用 micro-app 加载 | 用户选定；唯一能同时做到"独立部署"和"统一导航"的选项 |
| D8 | 转换页（上传、预览、下载、重试、删除）搬进 `rag_split` | MinerU 设置只有切分侧能读；留在中台它的旋钮失效 |
| D9 | 模型选择与存储端点三处各维护一份：中台（问答/嵌入）、切分（默认对话模型）、入库（LightRAG 的对话与嵌入模型） | 用户选定。代价见 §9.1 |
| D10 | 切分页删除不再判断"是否已入库" | `documents` 表随 D4 消失；切分包不依赖入库 |
| D11 | `engine` 字段是 `rag_ingest` 自己的设置（`native` / `lightrag`），不再由中台传 | 中台不 import 策略层；入库的 `documents` 行自己记引擎 |
| D12 | `docs/SPLIT-INGEST-SERVICES.md` 按新拓扑重写 | 用户选定；旧文描述的是代理链与中台持 `documents` 的时代 |

## 5. 备选方案与取舍（已选 A）

**A. 每服务托管 SPA + micro-app 加载（选定）**
`:1579` 基座，`:8101` 切分控件，`:8102` 入库控件。三个前端各自 `npm run build`，
产物由各自服务托管。控件直接调自己同源的 `/v1`；嵌入时通过注入的 API 基址与
CORS 访问自己的服务。
代价：设置组要搬家（D2）；两个服务需要 CORS 与静态托管；iframe 沙箱下跨应用
跳转要走消息。

**B. 中台统一反代 + 统一打包**
产物集中到中台，URL 同源，改动最小。但中台不启动时两个页面都打不开，与目标矛盾，
放弃。

**C. 三个独立站点，整页跳转，不用 micro-app**
部署最彻底，但侧栏、主题、页面切换体验全部丢失，也违背用户点名的 micro-app，
只作对照。

## 6. 目标结构

### 6.1 后端：四个顶层包

```
rag_core/            契约与不碰存储的共用层
  rag_core/
    config.py paths.py logging_config.py
    ledger.py usage_store.py usage_scope.py runtime_settings.py
    shared/  (settings.py RunSettings, chunks.py, staging.py)
    chunkers/ (char.py = split_text + content_hash, lightrag.py = LightRAG 分词器与规范化,
               units.py = chunk_unit / MIN_LIGHTRAG_CHUNK_TOKENS)
    parsing/ (document_parser.py, mineru_client.py)
    model_registry.py engines.py object_keys.py
    proxy/client.py            (ServiceClient, split_client, ingest_client, control_client)
rag_storage/         存储端口层（切分包不得 import）
  rag_storage/
    ports/ adapters/ runtime/ audit/
    object_store.py settings_store.py
rag_split/           切分与转换服务（:8101，两个页签）
  rag_split/
    app.py __main__.py
    split.py jobs.py routes.py ai_chunking.py qa.py
    settings.py               (chunking / ai-chunking / qa / mineru / split-model 组)
    documents.py              (parse + 写 staging + 本服务 documents 行)
    conversions.py            (从 services/conversions.py 搬来：上传、解析、预览、下载、删除)
    conversion_objects.py     (原 documents.py 里的 object 辅助 + 原 routes/conversions 的 zip)
    web.py                    (托管 SPA、注入 API 基址、CORS)
rag_ingest/          入库服务
  rag_ingest/
    app.py __main__.py
    ingest.py jobs.py routes.py chat.py
    settings.py               (ingest 组 + ingest-model 组：chat/embedding/engine)
    strategies/               (base, registry, char_chunk, engine_cache, lightrag_graph)
    lightrag/                 (bridge, engine, ingest, runtime)
    embedding.py              (ensure_collection / insert_chunks / delete_document_vectors)
    web.py
rag_workbench/       中台（保留原包名，内容缩小）
  rag_workbench/
    api/ (app, routes, runtime, services)
    proxy/jobs.py             (/api/jobs 扇出)
```

依赖规则（由 `tests/control/test_layout.py` 静态断言）：

```
rag_split   → rag_core, rag_storage      （转换模块用 rag_storage；切分/QA 模块不用）
rag_ingest  → rag_core, rag_storage
rag_workbench → rag_core, rag_storage
rag_core    → 无内部依赖
rag_storage → rag_core
```

**切分与问答模块不 import `rag_storage`。** 转换搬进切分服务后，`rag_split` 整个
包不再无存储依赖，所以断言按模块而不是按包：

- `rag_split` 下除 `conversions.py` / `conversion_objects.py` / `web.py` 之外的所有
  模块，不得出现 `rag_storage`；
- `rag_split.split` / `qa` / `ai_chunking` 不得 import `rag_split.conversions`。

这样"切分不碰存储"（`AGENTS.md` 的规则）仍是可执行的断言，而转换是切分页面里另
一个功能，它本来就需要 MinIO。`split_plane/chunksets.py`（旧上传链路里让切分模块
接触 MinIO 的文件）随 D3 删除。

### 6.2 前端：一个 npm workspace，三个应用，一个共享库

```
webui/
  package.json           workspaces: ["shared", "base", "split", "ingest"]
  shared/                @rag-workbench/ui
    src/tokens.css app.css
    src/ui.tsx           (Card / Badge / Empty / formatTime …)
    src/client.ts        (唯一 fetch 边界、ApiError、按 window.__API_BASE__ 拼 URL)
    src/microapp.ts      (window.microApp 的类型、主题订阅、navigate 消息)
    src/types.ts
  base/                  中台前端（Vite，5173）
  split/                 切分控件（Vite，5181）
  ingest/                入库控件（Vite，5182）
```

- 三个应用各自 `index.html`、`main.tsx`、`vite.config.ts`，各自 `npm run build`
  输出自己的 `dist/`。共享库被各应用**打包进去**，运行时不互相加载。
- 现有 `webui/src/pages/{SplitPage,IngestPage}.tsx` 与 `components/{split,ingest}/`
  移到对应应用；`ConversionsPage.tsx` 移进 `split/`，作为 `:8101` 的第二个页签。
  `DomainUsageCard`、`ServiceNotice` 中只被某一应用用到的部分随应用移动，通用的
  留在 `shared`。
- 中台基座保留：总览、知识问答、知识图谱、Token 用量、存储设置、设置（模型与
  存储端点）。侧栏的「文档转换」入口改为跳转基座的 `/conversions` 路由，该路由
  加载切分控件并深链到转换页签（`microApp.setData('split', {tab: 'conversions'})`）。

### 6.3 端口、路径与静态托管

| 进程 | 端口 | SPA 产物 | 挂载 |
|---|---|---|---|
| 中台 | `PORT`（默认 1579） | `webui/base/dist` | `/` + `/assets` |
| rag-split | 8101 | `webui/split/dist` | `/` + `/assets` |
| rag-ingest | 8102 | `webui/ingest/dist` | `/` + `/assets` |

`paths.py` 增加 `WEBUI_BASE_DIST` / `WEBUI_SPLIT_DIST` / `WEBUI_INGEST_DIST`。
三个服务都保留现有约定：没有构建产物时 `/` 返回 503 并给出构建命令；`/v1/*` 的
未匹配路径必须 404，不能回落到 HTML。

## 7. 微前端运行时

**加载。** 基座路由 `/split`、`/ingest`、`/conversions` 渲染：

```tsx
<micro-app name="split" url={config.microapps.split} iframe
           router-mode="pure" />
```

`router-mode="pure"`：控件是单页应用，不需要参与浏览器路由；pure 模式不写地址
栏、不改历史堆栈，避免基座与控件争路由。`iframe` 是 Vite 子应用的硬要求。

**控件内的页签与基座菜单的关系。** 切分控件有两个页签（切分 / 转换）。基座的
侧栏「文档切分」「文档转换」都进入同一个控件，只切换它内部的页签。两个基座路由
渲染同一个 `<micro-app name="split">` 实例（放在基座布局层，按路由决定可见性，
而不是路由切换时卸载重建），并用 `microApp.setData('split', {tab})` 下发当前
页签，保证切换不重载服务端状态。

**控件如何找到自己的 API。** iframe 沙箱里子应用的文档源是基座，相对路径的
`/v1/...` 会打到基座。因此每个服务在返回自己的 `index.html` 时注入：

```html
<script>window.__API_BASE__ = JSON.stringify(<本服务的对外基址>);</script>
```

`shared/client.ts` 以 `window.__API_BASE__ ?? ''` 作为前缀。直接打开 `:8101` 时
注入的是它自己的源，同源请求；被嵌入时注入的仍是它自己的源，请求跨域，由服务的
CORS 放行。

对外基址来自 `SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL`，**必须可显式指定**，不
从 `HOST` 推断：中台可能绑在 LAN 地址（当前 `.env` 就是 `192.168.137.96`），而
服务若只绑回环，从别的浏览器看这个地址是死的。默认值是
`http://{HOST}:{port}`，`HOST` 为通配地址时回落到 `127.0.0.1`，与
`config._control_url()` 的现有规则一致；期望远程访问时由运维显式写成可达地址，
并把 `HOST` 改成实际网卡地址。

**CORS。** 两个服务加 `CORSMiddleware`，允许的源来自 `WEBUI_BASE_ORIGIN`
（逗号分隔，默认由 `HOST`/`PORT` 推出中台地址）。基座拉取控件的 `index.html` 与
静态资源同样需要它。没有 cookie，所以不需要 `allow_credentials`。

**通信。**

- 基座 → 控件：主题（`{theme}`）、当前用户可见的模型列表摘要（仅控件需要时）。
- 控件 → 基座：`{navigate: '/settings'}` 这类请求由基座处理；控件自身设置改为
  页内抽屉，不再跳中台。
- 控件卸载：`<micro-app>` 移除即销毁沙箱；轮询随组件卸载停止，无需额外清理。

**主题。** 基座解析主题后经 `microApp.setData('split', {theme})` 下发；共享库的
`microapp.ts` 提供 `useTheme()`，控件在沙箱内设置
`document.documentElement.dataset.theme`。样式令牌来自 `shared/tokens.css`，随
控件一起打包。

**未连接时。** 控件自身不可用（服务没起）时，基座对应路由显示现有
`ServiceNotice` 语义的提示与「直接打开」链接，而不是空白页。直接打开 `:8101`
不受影响。

**控件内的页面导航。** 切分控件有两个页签（切分 / 转换），用控件自己的
`react-router`（`MemoryRouter`，因为 iframe 沙箱下不能改地址栏）。基座侧栏的
「文档转换」进入基座 `/conversions` 路由，该路由加载切分控件并下发
`{tab: 'conversions'}`；控件监听该消息切换页签。控件内部的页签切换只影响自身，
不回写基座路由。

**已知风险与退路（builder 必须先验证）。** micro-app 对 Vite 绝对资源路径
（`/assets/*.js`）的补全行为需要实测：先做一个最小验证（一个 base + 一个
Vite 控件，iframe 沙箱，检查控件资源是否从 `:8101` 加载而不是基座）。若资源
被错误地指向基座域名，退路是控件改用 `base: './'` 并在自己的 `index.html` 里
以相对路径加载入口，或在服务端重写 `index.html` 中的 `src`/`href` 为绝对地址。
这个验证在任何应用代码搬迁之前完成。

**验证结果（2026-12-24，已实测）。** 用最小 spike 在真实浏览器里跑通：base
（Vite+React，`:5180`）渲染
`<micro-app name="child" url="http://127.0.0.1:5181/" iframe router-mode="pure">`，
控件（Vite+React，`base: '/'`，`:5181`）执行 `vite build` 后由 `vite preview`
提供服务。Playwright 驱动缓存的 Chromium 打开 `:5180`，等 iframe 加载完成后读控件
沙箱内的值：

- 控件 `document.scripts[0].src` = `http://127.0.0.1:5181/assets/index-DvPLPhos.js`
  ——以 `:5181`（控件自己的源）开头，**不是** `:5180`；
- 对该资源的网络请求返回 200（`access-control-allow-origin: http://127.0.0.1:5180`
  由 preview 服务器加，属正常跨源读取），控件的 React 根已挂载（`#root` 非空）。

结论：**控件的 `base: '/'` 原样可用**，micro-app 的 iframe 沙箱让控件从自己的
源加载 `/assets/*`，无需 `base: './'`，也无需服务端重写。注意：控件沙箱内
`window.location.origin` 仍报告基座地址（`:5180`，因为 `srcdoc` 沙箱继承基座
的 origin），但这不影响 `document.scripts[0].src` 与资源加载路径——它已经解析到
控件的绝对地址。因此搬迁时控件保持 `base: '/'` 即可，退路（`base: './'` /
服务端重写）本次未启用。spike 验证后即删除，未进入提交。

## 8. 服务边界与接口

### 8.1 rag-split（`/v1`）新增

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/config` | 控件需要的部署信息：可控模型列表、`upload_max_mb`、MinerU 是否配置及支持的扩展名 |
| GET | `/v1/settings/groups` | `chunking`、`ai-chunking`、`qa`、`mineru`、`split-model` 五组的当前值 |
| GET/PUT/DELETE | `/v1/settings/{group}` | 读、写、重置一组（写入 `split.sqlite3` 的 `app_settings`） |
| GET | `/v1/settings/effective/ai-chunking` | 含派生边界（锚点上下限、token 下限） |

`split-model` 组只有一项 `chat_model`：AI 切分与问答对生成在未指定模型时用它，
未设置时回落 `.env` 的 `CHAT_MODEL`。它不决定任何存储名，所以与入库服务的模型
选择互不影响。

**转换接口从 `/api/conversions/*` 原样搬到 `/v1/conversions/*`**（同一组处理函数，
只换前缀与认证头）。搬的是：列表、批量上传、详情、预览、重试、下载、批量下载、
删除。`/api/conversions/{id}/index` 不搬（D5）。

已有的 `/v1/jobs*`、`/v1/documents/{id}/chunks|chunks.zip|parse.zip|qa*`、
`/v1/estimate`、`/v1/staging`、`/v1/usage/summary` 保持不变。`/v1/healthz` 不变。

`DELETE /v1/documents/{id}` 的语义简化为"删除本地暂存"，不再判断是否已入库（D10）：
保护去掉后，切分布式删除不影响已建的索引，索引的删除在入库页做。响应保持
`{document_id, status}` 形状。

设置校验（范围、类型、`_serialise`）随组一起搬过去；中台的 `_validate` 整段随组
删除。

### 8.2 rag-ingest（`/v1`）新增

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/documents` | 待入库列表：扫描 `data/staging/*/manifest.json`，减去本服务账本里已 `ready` 的文档，**再减去本服务 `jobs` 里 `running`/`queued` 且未结束的文档**（防重入，见下） |
| GET | `/v1/settings/groups`、`/v1/settings/{group}` | `ingest` 组与 `ingest-model` 组的读写（`ingest.sqlite3`） |
| GET | `/v1/usage/summary` | 本服务的 Token 用量（入库域） |

`ingest-model` 组包含 `chat_model`、`embedding_model`、`engine`（`native` /
`lightrag`）。它们是入库服务自己的设置：

- `embedding_model` 直接决定 LightRAG 集合名
  `<workspace>_chunks_<model>_<dim>d`，所以只能由建索引的进程决定；
- `engine` 决定入库写哪套存储，中台不再传（D11）；
- 每次入库把实际使用的 `embedding_model`、`collection_name`、`engine`、`profile`
  记进本服务 `documents` 行——`chat.retrieve` 的模型一致性检查读的就是这张表，
  不记这个检查会静默失效。

**防重入。** 中台 `documents.status='ingesting'` 随 D4 消失后，同一份文档可能被
连续提交两次（native 的 `insert_chunks(replace=False)` 会重复写）。因此：

- `/v1/documents` 不列出本服务账本里已有 `running`/`queued` 任务的文档；
- `POST /v1/jobs` 对已在途的文档返回 409 并在 `detail` 里列出 id，而不是静默排队。

`/v1/targets` 需要补齐现有中台 `/api/ingest/targets` 里的可用性探测（MinIO 可达、
Milvus 数据库列表、集合名、profile 说明），因为这些信息只有它能查到。已有的
`/v1/jobs*`、`/v1/graph/*`、`/v1/status` 保持不变。

`/v1/query` 的 `QueryRequest` 增加可选 `temperature`、`max_tokens`（native 分支
原样透传），其余不变；响应增加 `model` 与 `usage` 字段，使中台的 `/api/chat`
不必自己补齐。

`/v1/index/text`（同步写一条已暂存文档）随旧链路一起删除。

### 8.3 中台删除的接口

```
POST   /api/documents            POST   /api/documents/{id}/materialize
GET    /api/documents            GET    /api/documents/{id}/chunkset
DELETE /api/documents/{id}       GET    /api/documents/{id}/chunkset/download
POST   /api/documents/{id}/reindex
GET    /api/engines              GET    /api/ingest-tasks
GET    /api/ingest-tasks/{id}
POST   /internal/documents/{id}/state
GET/PUT/DELETE /api/settings/{group}, /api/settings/groups,
                               /api/settings/effective/ai-chunking
POST   /api/conversions/{id}/index
```

转换的其余 8 条 `/api/conversions*` 路由随 D8 搬到 `/v1/conversions*`。

`/api/split/*`、`/api/ingest/*` 的中台代理一并删除：控件直接调服务。

`PUT /api/settings/models` 与 `/api/storage/*` **保留在中台**，但它们现在只影响
中台自己的页面（问答与嵌入、以及存储设置页展示的端点）。切分服务的默认对话模型
在 `/v1/settings/split-model`，入库服务的模型与引擎在
`/v1/settings/ingest-model`。中台 `GET /api/config` 的 `engines` 字段随之删除
（它读的是策略层）；`/api/health` 仍探测两个服务与 Milvus/MinIO。

中台保留 `/api/jobs`（总览需要合并三个账本）、`/api/chat`、`/api/graph/*`、
`/api/usage`、`/api/config`、`/api/health`、`/api/services/*`、`/api/storage/*`。

`/api/usage` 改为合并：中台自己的账本 + 两个服务的 `/v1/usage/summary`，某个服务
不答时沿用 `X-Unavailable-Services` 的措辞而不是让整个页面失败。

### 8.4 中台保留的代理

`/api/chat` 的 native 分支与 `/api/graph/*` 仍由中台转发到入库服务——对话与图谱
页在中台，引擎在入库进程，这是既有的正确分工。native 分支今天在进程内调用
`ingest_plane.chat.answer`，改造后改为 HTTP（§8.2 的 `/v1/query` 扩字段）。

## 9. 数据与配置归属

| 数据 | 归属 | 说明 |
|---|---|---|
| `usage.sqlite3` | 中台 | `usage`（问答域）、`app_settings`（模型选择、存储端点）、`conversions`（**搬走后不复存在**）、问答相关状态 |
| `split.sqlite3` | rag-split | `jobs`、`usage`、`documents`、`app_settings`（切分四组 + `split-model`）、`conversions`（搬来） |
| `ingest.sqlite3` | rag-ingest | `jobs`、`usage`、`documents`（已写入的记录）、`app_settings`（`ingest` + `ingest-model`） |
| `data/staging/<doc_id>/` | 两服务共享 | 切分写、入库读；列表以 `manifest.json` 为准 |

- 三份账本沿用同一份 schema（`rag_core/ledger.py`），不新增表。`conversions` 表
  已存在于 schema 中，切分服务只是开始写它。
- **转换记录不迁移**：中台 `usage.sqlite3` 里既有的 `conversions` 行留在原处，
  转换页搬走后不再显示它们。这是用户明确选择的下线代价（D8），文档在此写明，不
  做数据搬运。
- 中台 `documents` 表的既有行同理：待入库列表改以 staging 为准之后，它们不再被
  读取；已入库的文档由入库账本自己的 `documents` 行记录。
- `.env.example` 新增：`SPLIT_PUBLIC_URL`、`INGEST_PUBLIC_URL`（默认
  `http://{HOST}:8101|8102`，`HOST` 为通配地址时回落 `127.0.0.1`，可显式指定）、
  `WEBUI_BASE_ORIGIN`（默认由 `HOST`/`PORT` 推出）。既有
  `SPLIT_SERVICE_URL`/`INGEST_SERVICE_URL` 继续作为中台的调用地址。

### 9.1 三份模型设置的后果（用户已选，D9）

同一个 embedding 模型现在要在中台的设置页和入库服务的设置页各选一次。选得不
一致时，**集合名按入库服务那份**（它是实际调用嵌入并写 LightRAG 的进程）；中台
选的模型只影响问答页发出的检索请求。为了不让这种不一致变成谜题：

- 入库服务的 `/v1/targets` 与 `/v1/settings/ingest-model` 都返回它当前生效的
  `embedding_model` 与解析后的集合名，入库页把它们显示在写入目标卡片旁边；
- `chat.retrieve` 的模型一致性检查保留，它读入库账本里的 `documents.embedding_model`
  来判断查询模型是否与建索引时一致（§8.2 已要求记录该列）。

## 10. 删除清单

代码：

- `rag_workbench/api/routes/{documents,internal,conversions}.py` 整文件
  （`conversions.py` 的处理函数搬进 `rag_split`，不是删除实现）
- `rag_workbench/core/reconcile.py`
- `rag_workbench/services/documents.py`（`parse_document` 与 object 辅助分别移入
  `rag_split/documents.py`、`rag_split/conversion_objects.py`）
- `rag_workbench/services/conversions.py`（移入 `rag_split/conversions.py`；
  `index_conversion`、`mirror_conversion_artifacts` 不搬）
- `rag_workbench/ingest_plane/prefetch.py` **不删除**：搬进 `rag_ingest/prefetch.py`
  并保留 `tests/ingest/test_handoff_package.py`。它在生产代码里没有调用方，但它是
  "校验收到的交接包"这份契约的实现与测试，删掉等于丢掉一条已经写好的约束。
- `rag_workbench/split_plane/chunksets.py`（不搬，旧上传链路专用）

文档：

- `docs/RAG-STORE-API-FEEDBACK.md`
- `docs/plans/`、`docs/superpowers/` 两个目录

文档引用修复（同批）：
`AGENTS.md`（2 处）、`README.md`（3 处）、`README.en.md`（3 处）、
`docs/SPLIT-INGEST-SERVICES.md`（9 处）。删除后的措辞：

- 反馈渠道改为 `rag-store` 仓库自带的 `RAG-WORKBENCH-API-FEEDBACK.md` 与
  `docs/API.md`；`AGENTS.md` 中"写进 `docs/RAG-STORE-API-FEEDBACK.md`"改为
  "写进 rag-store 仓库的反馈文档并告知维护者"。
- `docs/SPLIT-INGEST-SERVICES.md` **按新拓扑重写**（D12），不是只修链接。改写后的
  文档必须覆盖：四个包与依赖方向、三个进程与端口、三个前端与加载方式、数据与
  设置归属、`/v1` 接口清单、以及已经下线的东西（旧上传链路、中台 `documents`、
  转换入库、`/internal` 回调）。旧文描述的 P 阶段历史不再逐条保留——git 历史里有。

`AGENTS.md` 的 Layout、Commands、Architecture notes、Configuration、Testing 五节
都要按新结构改：目录树、三条启动命令（`rag-split`/`rag-ingest` 的模块路径变了）、
"三个进程"一节、`.env` 键组、测试分组说明。`README.md` / `README.en.md` 同步。

## 11. 测试

- **静态边界**：`tests/control/test_layout.py` 增加断言——`rag_split` 不 import
  `rag_ingest`/`rag_workbench`；`rag_split` 中除转换模块外不出现 `rag_storage`；
  `rag_ingest` 不 import `rag_split`/`rag_workbench`；`rag_workbench` 不 import
  两个平面；`rag_core` 不 import 其余三者。
- **三套表面**：`tests/control/test_api_surface.py` 只钉中台；新增
  `tests/split/test_split_surface.py`、`tests/ingest/test_ingest_surface.py`
  钉各自 `/v1`（含搬来的 `/v1/conversions*`）。
- **前端对账**：`tests/control/test_web_ui.py` 改为扫描 `webui/base/src/api/`
  对中台 OpenAPI；新增按应用的同类检查（split 对 split 服务、ingest 对 ingest
  服务）。三个应用各自的 `/` 503/SPA 回落行为各有一个测试。
- **设置归属**：切分服务的设置写入后，同进程的下一次 `RunSettings.snapshot()`
  读到新值；中台不再有任何切分组与 `/api/conversions*`（404）。
- **防重入**：同一文档在途时 `/v1/documents` 不列出它，`POST /v1/jobs` 返回 409。
- **删除保护取消**：切分服务删除一个已入库文档的暂存目录成功返回，索引不受影响。
- **不存在回退路径**：断言中台包中不出现 `split_plane`/`ingest_plane` 字样。
- 前端：每个应用的 API 基址注入（`__API_BASE__`）在 `shared` 的
  `client.test.ts` 中钉住；微应用桥（主题、navigate、转换页签）在
  `shared/microapp.test.ts` 中钉住。

## 12. 迁移与部署

1. 先在**本地**跑通：`uv sync` 后三进程照旧一条命令起，三个前端各自 `npm run build`。
2. `npm run build` 在 `webui/` 根执行时构建全部三个应用；各自目录内也可单独构建。
3. `data/` 下的三个账本文件名不变；旧 `usage.sqlite3` 的 `documents` 行自然失效
   （不再被读取），无需迁移脚本。
4. 部署形态不变：一个仓库、一个 `.venv`、三个进程、三个端口。区别只在于每个端口
   现在都能独立打开一个完整可用的页面。

## 13. 实施阶段（供 plan 展开）

1. **文档清理**（独立、小）：删 §10 文档、修引用。
2. **抽 `rag_core`**：机械搬运 + 全仓 import 改写 + 测试分组跑绿。
3. **抽 `rag_storage`**：同上。
4. **建 `rag_split` / `rag_ingest` 包**：入口、`pyproject`、workspace、中台删除项。
5. **转换搬进 `rag_split`**：`/v1/conversions*`、`split.sqlite3` 的 `conversions`
   表、转发设置。
6. **设置与服务端接口归位**：§8 的 `/v1` 新增（含 `split-model`、`ingest-model`、
   `engine` 归属），中台 §8.3 删除。
7. **前端验证 spike**：§7 的 iframe + Vite 资源路径最小验证（先于代码搬迁）。
8. **前端工作区**：`shared`、`base`、`split`、`ingest` 四个包，页面迁移（含转换页）。
9. **微前端接入**：基座路由、注入 API 基址、CORS、主题与 navigate/页签消息。
10. **测试与文档收尾**：§11 的断言、`AGENTS.md`/README/.env.example、
    `docs/SPLIT-INGEST-SERVICES.md` 重写。

每一阶段结束都要能跑绿对应分组；4 之后全量跑。

## 14. 留给 builder 的决定

- `rag_core/chunkers/` 与 `rag_split` 的具体文件切分（`chunk_document` 放哪一侧），
  只要满足"两个平面都不重新实现分词器"即可。
- `shared` 包里哪些组件下沉（`DomainUsageCard` 三页都用，`ServiceNotice` 只有
  基座用），按实际 import 决定。
- §7 风险验证的退路选哪一条（相对 base 或服务端重写）。
- 阶段 2–4 的搬运顺序与是否合并为一次提交，只要每个提交可运行、可通过对应分组。
- 转换页在切分控件里的组织方式（两个页签的共用布局、上传区是否共用组件）。
