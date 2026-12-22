# rag-store 接入问题与需求：LightRAG 适配器所需能力

来源：rag-workbench 按 `docs/SPLIT-INGEST-SERVICES.md` §10.5 实现 LightRAG 的
`RestVectorDBStorage` / `RestGraphStorage` 时，对**运行中的网关**逐项实测的结果。

- 网关：`https://10.63.59.6:8765`，`version` 0.2.0，`auth_mode` oauth
- 凭据：`client_id=workbench`，scope `rag:read rag:write`（`/v1/me` 返回
  `role=admin`，但 token 不含 `rag:admin`）
- 时间：2026-12-21
- 方法：`GET /v1/openapi.json` 取得路由清单（20 条），再对每条能力发真实请求。
  下文每条都注明请求与网关的原始回复。没有一条是推测。
- 存储侧同期文档：`API.md`（2026-12-21 21:36）、`RAG-WORKBENCH-API-FEEDBACK.md`。
  本文件与它们一致：**网关实测与文档都没有下列能力**，所以问题不在文档滞后。
- **2026-12-22 复测**：网关重启后再次逐项实测，`version` 仍为 0.2.0、
  `/v1/openapi.json` 仍 20 条路由，下述能力与两个缺陷的状态**完全未变**
  （`fields`/`id_mode` 仍 422，`DELETE /v1/vector/chunks` 与
  `POST /v1/graph/nodes:batch-read` 仍 404，`/v1/graph/edges` 与
  `/v1/graph/nodes` 仍静默忽略筛选参数，REST 仍无法写入 Milvus 直建集合）。

---

## 结论速览

| LightRAG 需要 | 网关现状 | 影响 |
|---|---|---|
| 集合可带自定义列（`entity_name`/`src_id`/`tgt_id`/`created_at`） | `POST /v1/vector/collections` 拒绝 `fields`、`id_mode` | 阻塞：向量行无法表达实体/关系 |
| 按条件删除向量行（`{"filter": …}` 或 `{"ids": […]}`） | 没有该路由 | 阻塞：`delete_entity_relation` 退化为逐条读+删 |
| 读回向量（`get_vectors_by_ids`） | 读回与检索都不返回 `vector` | 阻塞：mix 模式的向量选片无法工作 |
| 按 id 批量读节点/边（各一次请求） | 没有该路由 | 阻塞：单次检索 80–120 次往返 |
| 审计按 `doc_id` 过滤 | `/v1/audit` 需 `rag:admin`，且无 `doc_id` 字段 | 阻塞：workbench 无法自验审计链 |
| 写入由 Milvus 直接创建的集合 | 422 `DataNotMatchException` | 缺陷：REST 写入只对网关自建 schema 有效 |
| `GET /v1/graph/edges` 的筛选参数 | `source`/`target`/未知参数都被静默忽略 | 缺陷：与「未知字段 422」的约定不一致 |

前五项是**能力缺口**（P16 的验收项依赖它们）；后两项是**缺陷**，已在运行中的
网关上复现，与是否有新能力无关，建议优先修。

---

## V1（阻塞）向量行不能携带 LightRAG 需要的字段

### 现象

LightRAG 的三个向量命名空间各有必需列（`docs/SPLIT-INGEST-SERVICES.md` §10.5
与本次实测一致）：

| 命名空间 | 必需字段 |
|---|---|
| entities | `id`、`vector`、`created_at`、`entity_name`、`source_id`、`content`、`file_path` |
| relationships | `id`、`vector`、`created_at`、`src_id`、`tgt_id`、`source_id`、`content`、`file_path` |
| chunks | `id`、`vector`、`created_at`、`full_doc_id`、`content`、`file_path` |

网关的集合固定为 10 列，且写入请求只接受 `API.md` §5.3 列出的字段。

### 复现

```
POST /v1/vector/collections
{"collection":"wb_probe_x","dimension":8,
 "fields":[{"name":"entity_name","type":"varchar"}]}
→ 422 invalid_request: unknown field(s): fields.

POST /v1/vector/collections
{"collection":"wb_probe_x","dimension":8,"id_mode":"caller"}
→ 422 invalid_request: unknown field(s): id_mode.

PUT /v1/vector/collections/wb_probe_x/documents/p1/chunks
{"collection":"wb_probe_x","chunks":["x"],"vectors":["<f32>"],"entity_name":"E1"}
→ 422 invalid_request: unknown field(s): entity_name.

PUT 同上，把最后一项换成 "metadata":{"a":1}
→ 422 invalid_request: unknown field(s): metadata.
```

集合建立后 `GET /v1/vector/collections/wb_probe_x` 的 `fields` 恒为
`id/doc_id/doc_name/chunk_index/content/vector/title/url/page/metadata`。

### 期望

LightRAG 的检索路径直接读这些列：`operate.py` 的实体检索取
`r["entity_name"]`，关系检索取 `r["src_id"]`/`r["tgt_id"]`，两者都把
`created_at` 透传给排序与去重。没有这些列，适配器只能把它们塞进
`title`/`doc_name` 之类的文档级字段，或把 JSON 编码进 `content` —— 两种都是
workbench 侧对网关 schema 的补偿，会把「哪一列是什么」变成私有约定，且长度
上限（`title` 512、`url` 1024）不足以容纳 `source_id`（LightRAG 用
`GRAPH_FIELD_SEP` 拼接多个 chunk id）。按仓库规则，这不应由 workbench 承担。

### 选项

**A. 集合允许调用方给列（原反馈 V1 的方案 A）。** 建集合时传 `fields` 与
`id_mode: "caller"`，写入走每行自带 `id` 的 `rows` 形态，`chunks` 接口保持不变。
- 优点：一张集合服务一个语义；检索返回真实列，无需转码。
- 代价：schema 由调用方决定，网关要多做校验（列类型、主键唯一、维度）。
  需要同时决定 `fields` 与既有 10 列的关系（追加还是替换）。

**B. 独立的通用向量表接口（原反馈 V1 的方案 B）。** `POST /v1/vector/tables`、
`PUT …/tables/{t}/rows`、`POST …/tables/{t}/search`、`DELETE …/tables/{t}/rows`。
- 优点：chunk 接口完全不动，通用表与片段表互不影响。
- 代价：新增一整套路由、授权与审计；两套写入形态并存。

**C. 维持现状，LightRAG 向量继续走直连 Milvus（`PORT_BACKENDS=vectors:direct`）。**
- 优点：零网关改动。
- 代价：LightRAG 的写入不经网关，失去网关的鉴权与审计；与
  `docs/SPLIT-INGEST-SERVICES.md` 的目标（两套运行时、可切换）相悖。

---

## V2（阻塞）没有按条件删除向量行的路由

### 现象

LightRAG 需要三类删除：

| LightRAG 方法 | 语义 | 网关现状 |
|---|---|---|
| `delete(ids)` | 按向量 id 删 | 只能按 `document_id` 删整文档 |
| `delete_entity(name)` | 按实体删 | 只能按 `document_id` 删 |
| `delete_entity_relation(name)` | 删 `src_id == x or tgt_id == x` 的全部关系向量 | 无 |

### 复现

```
DELETE /v1/vector/chunks?collection=wb_probe_x&filter=doc_id == "x"
→ 404 not_found: no such route: DELETE /v1/vector/chunks

PUT /v1/vector/collections/wb_probe_x/rows  {"rows": []}
→ 404 not_found: no such route

POST /v1/vector/tables  {"table": "t", "dimension": 8}
→ 404 not_found: no such route
```

OpenAPI 中向量侧只有 7 条路由；删除只有 `DELETE /v1/vector/collections/{c}`
（整集合）与 `DELETE …/documents/{document_id}`（整文档）。

### 期望

`delete_entity_relation` 是 LightRAG 删除实体的必经步骤（`utils_graph.py`
的 `adelete_by_entity`）。若没有按字段删除，适配器只能：先检索出候选行，再逐条
按 `document_id` 删；而「检索出全部匹配」本身就不成立——检索需要查询向量，
且 `top_k` 有上限。这是一个正确性问题，不是性能问题：漏删会在图与向量之间留下
孤儿关系行。

### 选项

**A. 收结构化条件（原反馈 V2）。**

```
DELETE /v1/vector/collections/{c}/rows
{"where": {"any_of": [{"src_id": "杭州"}, {"tgt_id": "杭州"}]}}
→ {"removed": 12}
```
- 优点：不把 Milvus 语法暴露给调用方，便于校验，避免注入面。
- 代价：需要定义可过滤字段的集合；与 V1 的自定义列绑定（否则没有 `src_id` 可过滤）。

**B. 收 `ids` 列表。** `DELETE …/rows {"ids": [...]}`，对应 `delete_entity`
与 `delete(ids)`；`delete_entity_relation` 仍需先取得 id（依赖检索）。
- 优点：实现简单，与现有 `document_id` 删除同一层。
- 代价：解决不了 `delete_entity_relation` 的「找出匹配行」。

**C. 二者都提供。** B 用于按 id，A 用于按字段。
- 优点：LightRAG 的三类删除都有对应路由。
- 代价：路由与校验工作量最大。

---

## V3（阻塞）读回与检索都不返回向量

### 现象

`get_vectors_by_ids` 需要按 id 取得原始向量。读回接口返回的字段里没有 `vector`：

```
GET /v1/vector/collections/wb_probe_x/documents/p1/chunks
→ {"chunks":[{"chunk_id":"p1-0","document_id":"p1","content":"body",
   "title":"t","url":null,"page":null,"chunk_index":0,
   "score":0.0,"distance":null,
   "metadata":{"doc_name":"d","section":null,"chunk_index":0,
               "embedding_model":"","collection":"wb_probe_x","extra":{}}}]}
```

检索同样不返回 `vector`，且 `output_fields` 被拒绝：

```
POST /v1/vector/chunks/search
{"collection":"wb_probe_x","query_vector":"<f32>","top_k":1,
 "output_fields":["content"]}
→ 422 invalid_request: unknown field(s): output_fields.
```

### 期望

LightRAG 的 `pick_by_vector_similarity`（`utils.py`）在 mix 模式下按已存向量与
查询向量的余弦相似度选片；`vector_space_gate.py` 也用 `get_vectors_by_ids` 探测
既有向量与当前嵌入模型是否同一空间。两者都拿到空结果时会**降级**（前者回退到
权重选片，后者放弃探测）——不会报错，但会静默改变检索质量与启动检查。

### 选项

**A. 读回增加 `vector` 字段（base64 float32），可选开关。**
`GET …/documents/{document_id}/chunks?include_vectors=true`
或 `POST …/rows:read {"ids":[…],"include_vectors":true}`。
- 优点：一条路由解决两个调用点；数据量可控（调用方显式要求）。
- 代价：响应体变大；需要明确权限与审计（向量是可重建的派生数据，不是密文）。

**B. 检索接受 `output_fields`（原反馈 V3），含 `vector`。**
- 优点：与 Milvus 的语义一致，一次检索即可拿到候选向量。
- 代价：把列名暴露给调用方；与 V1 的自定义列耦合。

**C. 明确不支持，由适配器抛 `StorageCapabilityError`。**
- 优点：零网关改动，LightRAG 有现成的「做不到」信号。
- 代价：mix 模式静默降级为权重选片；启动时的嵌入空间探测被跳过。对正确性
  有影响，需要在使用文档里写明。

---

## G3（阻塞）没有按 id 批量读节点与边

### 现象

一次 LightRAG 检索在拿到 `top_k` 个实体后，调用 `get_nodes_batch`、
`node_degrees_batch`、`get_edges_batch`（各一次，`top_k=40` 时合计约 40 条
节点、40 条边）。网关只有单条读取：

```
POST /v1/graph/nodes:batch-read  {"entity_ids": ["a"]}
→ 404 not_found: no such route

POST /v1/graph/edges:batch-read  {"pairs": [["a","b"]]}
→ 404 not_found: no such route
```

`GET /v1/graph/nodes` 的 `limit` 上限是 1000，且不接受按 id 过滤
（见 D2）；`GET /v1/graph/nodes/{id}/neighbors` 的 `limit` 同样上限 1000。

### 期望

`BaseGraphStorage` 的三个批量方法默认逐项调用，一次检索因此变成 80–120 次
HTTP 往返；这是 P16 的验收项（「单次检索往返 ≤ 5」）无法成立的直接原因。

### 选项

**A. 批量读路由（原反馈 G3）。**

```
POST /v1/graph/nodes:batch-read  {"entity_ids": [...]}   # ≤ 500
→ {"nodes":[…], "degrees": {"a": 3}, "missing":["c"]}

POST /v1/graph/edges:batch-read  {"pairs": [[…]]}         # ≤ 500，无向
→ {"edges":[…], "missing":[[…]]}
```
- 优点：一条 Cypher 同时给出节点与度数，省掉 `node_degrees_batch` 的另一次往返；
  `missing` 让调用方区分「不存在」与「读取失败」。
- 代价：新增两条读取路由与参数校验；`degrees` 的语义需要定义（无向边计一次）。

**B. 只加 `get_edges_batch`，节点与度数走 `node_degree` 逐条。**
- 优点：工作量小。
- 代价：往返数仍与 `top_k` 成正比，验收不成立。

**C. 明确不支持，适配器继承默认的逐项实现。**
- 优点：零网关改动。
- 代价：接受 80–120 次往返；本地部署可忍，远程网关不可忍。

---

## D1（缺陷）`GET /v1/graph/edges` 静默忽略筛选与未知参数

### 现象

`API.md` 只声明 `cursor`/`limit` 两个参数；OpenAPI 同样如此。但实际请求里带
`source`、`target` 或任意未知参数，网关**返回 200 且忽略它们**，不报 422：

```
GET /v1/graph/edges?source=no-such-node
→ 200 {"count":1,"edges":[{"source":"Second Paragraph", …}]}

GET /v1/graph/edges?bogus=x
→ 200 {"count":1,"edges":[…]}      # 与不带参数完全相同
```

（当前 workspace 只有一条边，所以「被忽略」表现为「无论条件如何都返回它」。）

### 为什么是缺陷

同一份 `API.md` 对写入体明确采用 `extra="forbid"`（未知字段 422 并点名），
检索接口也拒绝 `output_fields`。读取参数却静默忽略，调用方会误以为筛选生效。
本仓库的 `AGENTS.md` 把「静默忽略」列为必须上报的问题类型。

### 期望

二选一，且与写入侧的约定一致：

- 未声明参数 → `422 invalid_request` 并点名（与 `fields`、`output_fields` 一致）；
- 或实现 `source`/`target` 筛选并写进 `API.md` 与 OpenAPI。

对 LightRAG 而言，`source`/`target` 筛选是 `get_node_edges` 的替代路径之一，
所以「实现」比「拒绝」更有价值；但无论选哪个，**不要静默忽略**。

---

## D2（缺陷）`GET /v1/graph/nodes` 静默忽略 `entity_id`

### 现象

```
GET /v1/graph/nodes?entity_id=Second Paragraph
→ 200 {"count":2,"nodes":[{"entity_id":"Second Paragraph",…},
                          {"entity_id":"Test Document Paragraph 1",…}]}
```

`count` 与不带参数时相同，说明参数被忽略。OpenAPI 声明的是
`entity_type`/`cursor`/`limit`，`entity_id` 不在其中。

### 期望

同 D1：未声明参数返回 422，或实现按 id 过滤。若实现，`nodes:batch-read`
（G3）的优先级可下降——但单条 GET 已存在，`entity_id` 筛选解决的是「一次取多个」。

---

## D3（缺陷）REST 写入无法写入由 Milvus 直接创建的集合

### 现象

网关自建的集合（10 列）写入正常；但 LightRAG 的 Milvus 存储直接创建的集合
（多出 `created_at`、`entity_name`、`source_id`、`file_path` 等非空列）
经 REST 写入失败：

```
GET /v1/vector/collections/lightrag_entities_bge_m3_1024d
→ {"fields":["id","vector","created_at","entity_name","content",
             "source_id","file_path","title","url","page","metadata"], …}

PUT /v1/vector/collections/lightrag_entities_bge_m3_1024d/documents/wbprobe-1/chunks
{"collection":"lightrag_entities_bge_m3_1024d","chunks":["x"],"vectors":["<f32>"]}
→ 422 invalid_request: Milvus write failed: <DataNotMatchException:
   (code=1, message:Insert missed an field `created_at` to collection
   without set nullable==true or set default_value)>

PUT 同上并补 "created_at": 123
→ 422 invalid_request: unknown field(s): created_at.
```

即：不传 `created_at` 被 Milvus 拒绝，传了被网关拒绝。同一集合不存在可通过
REST 写入的请求体。

### 期望

- 若保留「写入只服务网关自建 schema」的边界，应在 `API.md` §5.3 写明，
  并在 `GET /v1/vector/collections/{c}` 的 `fields` 与网关自建 schema 不一致时
  给出可操作的错误（例如「该集合由其它客户端创建，REST 写入不支持其列」），
  而不是把 Milvus 的 `DataNotMatchException` 原样塞进 422 的 `message`；
- 或者让写入按集合的实际列构造行（缺失的非空列需要默认值或在创建时声明）。

对 LightRAG 的影响：`lightrag_*` 三个集合是既有数据。若 V1 采用方案 A，新建集合
由网关建，这个问题自然消失；若采用方案 C（继续直连 Milvus），这组集合不会经
REST 访问。

---

## D4（限制）审计不能按 `doc_id` 过滤，workbench 也读不到自己的审计

### 现象

```
GET /v1/audit?limit=1
→ 403 insufficient_scope: this credential has rag:read rag:write;
   rag:admin is required
```

OpenAPI 的 `/v1/audit` 只有 `limit`/`status`/`tool`/`server`/`since`，没有
`doc_id`，条目字段也没有文档标识。

### 影响

`docs/SPLIT-INGEST-SERVICES.md` §10.6 的审计链要求「rag-store 审计表可按
`doc_id` 过滤到某次入库的全部请求」。实测两方面都不成立：

1. 自包含客户端（`LightRAG/lightrag/kg/rest_store_client.py`）支持把
   `X-Rag-Doc-Id` / `X-Rag-Job-Id` / `X-Rag-Trace` 附在请求上，但适配器本身
   尚未实施（上文「workbench 侧的处理」）；即便实施，网关也不回显、不按它索引。
   核验方式：`GET /v1/openapi.json` 的审计条目字段与 `/v1/audit` 的参数列表
   都不含文档标识；按 `doc_id` 过滤在网关侧没有承载点。
2. 读取审计需要 `rag:admin`，而 workbench 的凭据只有 `rag:read rag:write`。

workbench 不会为此申请 `rag:admin`（那是跨调用方读取审计的能力，超出单用户
工作台的需要）。

### 期望

- 审计条目记录请求头里的文档标识（如 `doc_id` 列），并提供**只读自己请求**的
  过滤接口（`GET /v1/audit?doc_id=…`）。范围限于调用方自己的条目，不扩大暴露面；
- 或者在响应中回显 `X-Rag-Doc-Id`（例如 `request_id` 旁增加 `doc_id` 字段），
  让 workbench 用自己发出的 `request_id` 对账，不必读审计表。

---

## workbench 侧的处理（按仓库规则，不做补偿）

`AGENTS.md` 的「rag-store's API problems are reported, never adapted around」：
workbench 不实现网关缺失的能力，也不为它的 schema 建立私有编码。

因此 P16（`RestVectorDBStorage` / `RestGraphStorage` / 注册 / 审计对账）在
V1、V2、V3、G3 落地前**不实施**。已完成的只有自包含客户端
（`LightRAG/lightrag/kg/rest_store_client.py`：TLS、401 刷新重试、错误映射、
审计头），它不依赖上述任何缺失能力，且已由 `tests/test_rest_store_client.py`
固定。`LIGHTRAG_VECTOR_STORAGE` / `LIGHTRAG_GRAPH_STORAGE` 保持现状
（`MilvusVectorDBStorage` / `Neo4JStorage`），直到适配器可用。

D1、D2、D3 是既有接口的缺陷，与是否新增能力无关，建议优先处理：
它们会在任何 REST 客户端上复现，不是 LightRAG 专属。
