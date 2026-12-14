# 存储后端方案：只经 rag-store，dev / oauth 两档认证

> 状态：**待评审**。评审通过前不修改第 4 项相关代码。
> 日期：2026-12-14
> 决策：采用方案 B —— 工作台对 Milvus / MinIO / Neo4j 的**全部**访问都经过
> rag-store；不再保留直连数据库模式。两种模式是 store 的两种认证方式：
> `dev`（静态 token）与 `oauth`（授权码 + PKCE）。
> 不在范围：store 自身的改造（见 `docs/RAG-STORE-ISSUES.md`）。

---

## 1. 为什么不是「直连 / 网关」两种存储模式

旧方案（本文件上一版）保留 `RAG_STORE_STORAGE_MODE=gateway|direct`，让两种传输
并存。实查后放弃，理由是它已经产生了**两套并行的核心代码**，且直连那套更弱：

- `services/documents.py` 在两条路径上都直接调 `milvus_client()` 做 DDL，网关
  模式下仍要求本机能直连 Milvus，「网关保管凭据」不成立；
- `document_chunks()` / `has_collection()` 只有网关实现，直连下文档重切后引用页码丢失；
- 健康检查只在网关模式探测 MinIO，直连下永远显示可用。

只经 store 后，工作台不再需要 `pymilvus` / `minio` 的 SDK 客户端，也不再需要
`MILVUS_URI` / `MINIO_ENDPOINT` / `NEO4J_URI` / `NEO4J_PASSWORD` —— 端点和凭据
只在 store 自己的 `.env` 里。这正好消除了旧方案的根因。

代价是 LightRAG 必须改走 store（第 5 节），这是本方案唯一困难的部分。

---

## 2. 传输协议：用 REST `/v1`，不用 MCP

两条路都能到达同一批 store 方法，但实测差异是决定性的：

| | `/v1` REST | `/mcp/*` |
|---|---|---|
| 资源级授权（database / bucket 的 grants） | **有**，进 handler 前检查 | **无**，只查 scope |
| 每请求指定 `?database=` / `?bucket=` | 有 | 无，只能用 store 的默认库 |
| 展示层策略（字段隐藏、脱敏）、配额 | 有 | 无 |
| 默认是否可用 | 默认开启 | 需要 `RAG_STORE_MCP_ENABLED=true`，否则 404 |

实测证据：用仅带 `rag:write` 的 member token 调 `/v1/vector/collections` 得到
`403 insufficient_scope`（无授权），而同样 token 走 MCP 的 `collection_ensure`
没有被授权层拦下（请求到达了 Milvus）。因此 **B 必须建立在 `/v1` 上**。

工作台现有的 `clients/gateway.py`（MCP 客户端）随之被新的 REST 客户端取代。

---

## 3. 两种模式 dev / oauth

两种模式只决定「怎么拿到 bearer token」，之后的调用完全相同。

### 3.1 dev

- token 来自 `RAG_STORE_DEV_TOKEN`，所有请求带同一张。
- 无刷新、无过期，重启无需重新登录。
- **实测坑**：dev 模式下 `/v1` 仍然做角色与资源授权，token 的 `subject` 是
  `dev`，必须在 store 的 `users` 表里有一行 `role=admin`，否则所有资源路由
  403（`milvus_database 'default'` 无读权限）。首次部署需要一次：

  ```
  POST /v1/users  {"subject":"dev","role":"admin"}
  ```

  该路由只查 `rag:admin` scope，不查资源授权，所以 dev token 可以完成这一步。

### 3.2 oauth

授权码 + PKCE（S256），store 当授权服务器；客户端由部署方预置，动态注册关闭。

工作台作为**公开客户端**（`token_endpoint_auth_method=none`）：

1. 浏览器跳到 `<store>/authorize?response_type=code&client_id=<wb>&redirect_uri=<wb>/api/auth/callback&code_challenge=...&code_challenge_method=S256&scope=rag:read rag:write`
2. 用户在 store 的同意页登录（有用户时问用户名 + 密码；无用户时问管理员密码）
3. 回跳 `<wb>/api/auth/callback?code=...`，工作台用 PKCE verifier 调 `/token`
4. 保存 `access_token` / `refresh_token` / `expires_in`，之后每个请求带 bearer

token 生命周期：

- access token 默认 3600 秒（`RAG_STORE_TOKEN_TTL`）；
- refresh token 默认 30 天，且**每次刷新轮换**，旧 refresh 立即失效（实测复用返回 400）；
- 工作台在过期前 60 秒主动刷新；收到 401 时先刷新一次再重试原请求，仍失败则
  标记「需要重新连接」并在 UI 上给出连接按钮。

**实测坑（与 store 文档不一致）**：`docs/API.md` 说 oauth 模式下可用 dev token
创建首个管理员，实测该 token 在 `/v1` 上是 401（oauth 模式不启用静态校验器）。
可用路径是：`rag-store-seed-client --scope rag:admin` 预置一个 admin 客户端 →
管理员密码同意 → 用它的 token 调 `POST /v1/users` 创建 `workbench` 账号。
详见 `docs/RAG-STORE-ISSUES.md` I-1、I-2。

### 3.3 TLS

真实 store 用 `RAG_STORE_TLS=auto` 自带 CA。实测：不信任 CA 时
`SSL certificate problem: unable to get local issuer certificate`；带 `--cacert`
成功。

- 工作台新增 `RAG_STORE_CA_CERT`，传给 `httpx` 的 `verify=`；
- 浏览器访问同意页也要信任同一 CA，这属于部署步骤，不由工作台代劳；
- `RAG_STORE_VERIFY_TLS=true|false` 只作为本机调试显式逃生口，默认 true。

---

## 4. 客户端与端口

### 4.1 REST 客户端

新增 `rag_workbench/clients/rest.py`，唯一出口，基于 `httpx.Client`：

```python
class StoreClient:
    def request(self, method, path, *, json=None, params=None, timeout=...) -> dict
    def health(self) -> dict          # GET /v1/health
    def liveness(self) -> dict        # GET /healthz（免 token）
```

职责，和今天的 MCP 客户端一一对应：

- bearer 注入、401→刷新→重试一次、403/422/413/429/502 映射为
  `StoreAuthError` / `StoreValidationError` / `StoreTooLarge` / `StoreRateLimited`
  / `StoreUpstreamError`；
- `x-request-id` 透传，出错时写进日志；
- 429 的 `Retry-After` 计入异常，UI 可显示等待时间；
- token 存取由 `clients/token_store.py` 负责，落在 `data/store-tokens.json`（0600，
  git-ignored），**不写入 `app_settings`**，不进设置页。

### 4.2 存储端口

`core/storage/` 只保留一个实现：

```
core/storage/
  __init__.py     # objects() / vectors() / graphs()，全部走 REST
  objects.py      # 对象：ensure_bucket / put / get / stat / list / remove / presign
  vectors.py      # 集合：ensure / describe / search / upsert / document_chunks / delete / drop
  graphs.py       # 图：upsert nodes/edges、读节点/邻居/子图、删除
```

业务层只调端口，不出现 `storage_mode()`，也不 import 任何 SDK。与今天相比，
`core/object_store.py` 的六处分支、`services/{embedding,chat,documents}.py` 里的
`milvus_client()` / `vector_store` 双路径全部消失。

### 4.3 调用形态对照

| 今天的调用 | 改成 |
|---|---|
| `vector_store.upsert_chunks(...)` / 直连 `client.insert` | `vectors.upsert(...)` → `PUT /v1/vector/collections/{c}/documents/{d}/chunks` |
| `vector_store.search` / 直连 `client.search` | `POST /v1/vector/chunks/search` |
| `vector_store.document_chunks` | `GET .../documents/{d}/chunks` |
| `vector_store.has_collection` | `GET /v1/vector/collections/{c}`，404→False |
| `ensure_collection` 的 DDL（含直连分支） | `POST /v1/vector/collections`，幂等，维度不符 422 |
| `object_store.put_bytes` 等 | `PUT /v1/objects/{key}?bucket=`，超内联上限自动改走 `/presign` |
| `settings_store.probe()` | `GET /v1/health`（store 会报每个后端状态） |

`/api/storage/*` 页面从「编辑 Milvus/MinIO 地址」变成「store 连接状态」：
base URL、认证模式、token 状态、`/healthz` 与 `/v1/health` 两个探针。端点本身不再
由工作台配置。

---

## 5. LightRAG 走 store（方案 B 的核心）

LightRAG 的存储是它自己的接口：三种向量命名空间 + 一个图存储。做法是实现两个
自定义类并注册进 `lightrag.kg.STORAGES`（已验证：值写绝对模块路径可以加载），
再把 `LIGHTRAG_VECTOR_STORAGE` / `LIGHTRAG_GRAPH_STORAGE` 指过去。

```
rag_workbench/clients/lightrag_store/
  __init__.py
  vector.py    # RestVectorStorage(BaseVectorStorage)：命名空间 → store 集合
  graph.py     # RestGraphStorage(BaseGraphStorage)：节点/边 → /v1/graph/*
  registry.py  # 把两个类名注册进 lightrag.kg.STORAGES
```

### 5.1 图存储：路由能对上，边语义要以 LightRAG 为准

store 的图 schema 就是 LightRAG 的（`entity_id`、`:DIRECTED`、`description` /
`keywords` / `weight` / `source_id`，未知属性走 `extra`），路由也能对上：

| LightRAG | store |
|---|---|
| `upsert_node` | `POST /v1/graph/nodes`（批量 merge，适配器攒批） |
| `upsert_edge` | `POST /v1/graph/edges`（批量 merge） |
| `get_node` / `has_node` | `GET /v1/graph/nodes/{id}`，404 → False |
| `get_node_edges` / `node_degree` | `GET .../nodes/{id}/neighbors`（`direction=both`） |
| `delete_node` | `DELETE /v1/graph/nodes/{id}`（DETACH） |
| `get_knowledge_graph` | `GET .../nodes/{id}/subgraph` |
| `search_labels` | `GET /v1/graph/search?q=` |
| `get_all_labels` | `GET /v1/graph/nodes` 翻页（`limit≤1000` + cursor） |

**边是无向的，这是 LightRAG 的语义，store 必须对齐。** 依据：内存图是
`nx.Graph()`（`networkx_impl.py:200`），关系对在合并前先 `tuple(sorted(...))`
（`operate.py:4089`），Neo4j 侧写、读、删、度数全部用无向模式
（`neo4j_impl.py:1390`、`:883`、`:1933`、`:745`）。`src_id` / `tgt_id` 只是两个端点
的名字，不表示方向。

store 现在是有向 `MERGE (a)-[:DIRECTED]->(b)`。接上去的后果不是「边数翻倍」
（LightRAG 每对只写一次），而是：

- `get_edge(b, a)` 在无向实现下能命中 `(a, b)`，在有向 store 下落空；
- 反向邻居查不到；
- `node_degree` 的计数口径与 LightRAG 期望不同。

按「以 LightRAG 为准」，这属于 store 需要改的接口，不是适配器的责任：
需求见 `docs/RAG-STORE-REQUIREMENTS.md` **G1**（推荐 G1-A：改成无向 MERGE）。
适配器不做端点排序的绕过 —— 那会让 store 里存的边人为带一个字典序方向。

其余两处缺口同样记在需求文档：

1. **`remove_edges` 没有 REST 路由**（store 的 `delete_edge` 未暴露），删文档会在
   图里留下孤儿边 → 需求 **G2**。
2. **没有按 id 批量读节点/关系**：LightRAG 检索后要
   `get_nodes_batch(40)`、`node_degrees_batch(40)`、`get_edges_batch(40)`，
   逐个 GET 约 80–120 次往返 → 需求 **G3**。

`get_popular_labels` 没有按度数排序的视图，适配器用「节点分页 + 边分页」自算
（O(E)）并缓存；这一条不阻塞，未列入 store 需求。

另外，store 的 workspace 由它自己的 `NEO4J_WORKSPACE` 决定，**不是每请求参数**。
工作台现在按 `Targets.neo4j_workspace` 区分引擎；改成走 store 后所有引擎写同一张
图，`EnginePool` key 里的 workspace 维度随之失去意义。工作台接受这一点。

### 5.2 向量存储：等 store 支持 LightRAG 的行结构

LightRAG 的三个向量命名空间各自需要一组固定字段
（`lightrag.py:2317-2333`）：

| 命名空间 | 必需字段 | id 形态 |
|---|---|---|
| entities | `id`, `vector`, `created_at`, `entity_name`, `source_id`, `content`, `file_path` | `ent-<md5>` |
| relationships | `id`, `vector`, `created_at`, `src_id`, `tgt_id`, `source_id`, `content`, `file_path` | `rel-<md5>` |
| chunks | `id`, `vector`, `created_at`, `full_doc_id`, `content`, `file_path` | LightRAG chunk id |

store 现在的集合 schema 写死为
`id/doc_id/doc_name/chunk_index/content/vector/title/url/page/metadata`，
`enable_dynamic_field=False`，`metadata` 由 store 自己填，且 `id` 被强制写成
`<document_id>-<index>`。

**以 LightRAG 为准，这里不做「借列」映射。** 把 `entity_name` 塞进 `title`、
把 `created_at` 塞进 `page` 之类的做法会让 LightRAG 的语义依赖 store 某天可能收紧
的列含义（`page` 是页码、`title` 是标题），属于把上游行为绑定在巧合上。适配器也
无法在有损映射上保证 `get_by_id` / `get_vectors_by_ids` 的正确性。

因此向量侧是 **store 的前置依赖**，需求见
`docs/RAG-STORE-REQUIREMENTS.md` **V1 / V2 / V3**：

- **V1**：建集合时允许调用方给 `fields` 与 `id_mode: "caller"`，并提供按行写入
  （`PUT .../rows`，每行自带 `id`）；chunk 接口保持不变，两种形态并存。
- **V2**：按字段过滤删除（`where: {any_of: [{src_id}, {tgt_id}]}`），对应
  `delete_entity_relation`；按 id 删除对应 `delete_entity`。
- **V3**：检索接受 `radius` 与 `output_fields`，返回 `distance`。

在这三项就绪前，工作台的 LightRAG 引擎**不能**接 store，继续直连 Milvus —— 这是
迁移顺序里唯一允许的例外，见第 6 节第 5 步的前置条件。

换到 B 后**已有 LightRAG 向量必须重建**（旧集合是 LightRAG 自己的 schema），
图数据可以保留（schema 相同），但需要按 G1/G2 的语义重新校验一遍。

### 5.3 保留在本地的部分

- LightRAG 的 KV 存储与 doc-status（默认 `JsonKVStorage` / `JsonDocStatusStorage`）
  仍在 `data/lightrag/<workspace>/` 下，是 LightRAG 自己的工作目录，不经 store；
- 嵌入仍由工作台的 `model_registry` 完成，store 只收向量。

这两点写进文档是为了避免「只经 store」被误解成「连 LLM 也经 store」。

---

## 6. 迁移顺序（每步可独立提交、可回滚）

1. 新增 `clients/rest.py` + `clients/token_store.py` + 单元测试（`httpx.MockTransport`），业务不动。
2. 新增 `core/storage/{objects,vectors,graphs}.py`，业务仍走旧路径；契约测试跑通。
3. 切换 `services/{embedding,chat,documents}.py` 到端口；删除 `core/object_store.py` 的分支。
4. 切换 `/api/storage/*` 与 ingest 的目标探测到 `/v1/health`。
5. 实现 `lightrag_store/` 的两个类 + 注册，`ingest` 改用它们；做一次真机重建验证。
   **前置条件**：store 的 G1 / G2 / V1 / V2 已上线（`docs/RAG-STORE-REQUIREMENTS.md`）。
   在此之前，LightRAG 引擎继续直连 Milvus / Neo4j，其余部分已可走 store。
6. 删除 MCP 客户端 `clients/gateway.py`、直连 SDK 客户端、`RAG_STORE_STORAGE_MODE`；
   更新 `.env.example`、两份 README、AGENTS.md。
7. 设置页新增「store 连接」组（mode / base URL / CA / 连接状态），`app_settings`
   只存非敏感项。

第 1–2 步之间应用仍走旧代码，风险最低；第 5 步需要一次性重建向量，单独发布。

---

## 7. 测试

- **REST 客户端**：`httpx.MockTransport` 覆盖 401→刷新→重试、403、413、429
  （含 `Retry-After`）、502、超时；token 轮换后旧 refresh 被拒。
- **端口契约**：对象/向量/图三组动词用 fake store，断言请求路径、查询参数
  （`?bucket=` / `?database=`）、返回映射。
- **LightRAG 适配器**：用 fake store 跑 entities/relationships/chunks 三个命名空间的
  upsert→query→delete 往返，断言行字段原样往返、`id` 由调用方决定；断言
  `delete_entity_relation` 发出的是 `src_id/tgt_id` 过滤删除而不是逐条读。
- **模式**：dev 模式下缺 `users` 行时给出可操作的错误；oauth 模式下无 token 时
  返回「需要连接」而不是 401 循环。
- 不引入对真实 store 的依赖；live 验证按仓库惯例人工做一次。

---

## 8. 风险

| 风险 | 影响 | 应对 |
|---|---|---|
| **store 未提供 V1（自定义字段 + 自定 id）** | LightRAG 的向量无处存放 | **阻塞**：V1 就绪前 LightRAG 引擎继续直连 Milvus |
| **store 边语义仍为有向（G1）** | `get_edge(b,a)` 落空、反向邻居缺失、度数口径不同 | **阻塞**：store 改无向（G1-A）或加 `undirected`（G1-B） |
| **无删边路由（G2）** | 删文档留下孤儿边 | **阻塞**：store 补 `DELETE /v1/graph/edges` |
| 无过滤删除（V2） | 删实体时旧关系向量残留 | **阻塞**：store 补 `where` 过滤删除 |
| 无批量读（G3） | 每次检索约 80–120 次往返 | 可后补：适配器缓存 + 受限并发；补齐前功能正确但慢 |
| `radius` / `output_fields` 未支持（V3） | 相似度阈值不生效、返回字段不全 | 可后补：适配器在客户端过滤、缺字段时退化为默认 |
| workspace 固定 | 多 workspace 隔离丢失 | 文档写明；工作台接受单 workspace |
| 换 B 需重建向量 | 一次性成本 | 单独发布，保留旧集合直到重建完成 |
| oauth 首次配置复杂 | 部署门槛 | 在设置页给出分步提示与 `seed-client` 命令 |

---

## 9. 需要确认

1. **store 需求的优先级**：`docs/RAG-STORE-REQUIREMENTS.md` 第 6 节给了「最小可上线
   集合」= V1 + G1 + G2 + V2。是否按这个顺序推进？
2. **G1 的形式**：改 store 为无向 MERGE（G1-A），还是保留有向 + `undirected` 参数
   （G1-B）？（我建议 G1-A，少一个容易忘传的参数。）
3. **V1 的形式**：扩展 chunk 集合接口（方案 A），还是另开一套通用向量表接口
   （方案 B）？（我建议 A，避免两套路由与两套授权。）
4. **过渡期**：store 的需求落地前，工作台先做「非 LightRAG 部分走 store、LightRAG
   继续直连」，还是整体等 store？
5. **workspace 只剩一个**：接受吗？
6. **oauth 的工作台账号**：建议 `role=admin`（member 无法预签名、有 200 次/小时的
   配额、且每次必须显式指定 database）。确认用 admin？
