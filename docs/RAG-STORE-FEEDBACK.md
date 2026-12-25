# rag-store：需要网关侧修改或确认的问题

来源：rag-workbench 接入 `rag-store 0.2.0`（网关 `10.63.59.6:8765`，`auth_mode=oauth`，
`STORAGE_BACKEND=store`）。
记录日期：2026-12-25。核查方式：用 workbench 的 `/v1` 客户端与 `curl` 直接打网关，
数据来自网关后面的真实 Milvus / MinIO / Neo4j。

本文件只记录**网关侧**应修改或需确认的事项。workbench 侧不为自己绕过这些问题加
补偿层（见 `AGENTS.md`「rag-store's API problems are reported, never adapted
around」）。

**状态（2026-12-25 第二次复验）**：S1–S5 网关已全部修复，本文件逐条记录了现网
实测证据；文末三条「未验证」由网关侧用真实部署补验，一并记入。原提案保留在每条的
「原始问题」小节里，便于回看当时的症状与复现步骤。

**S6 为本轮复验中新发现、仍待网关处理的一项**：`?workspace=` 缺省或拼错时返回
`200` + 空结果，与“图确实是空的”无法区分（S2 的残留，见下文）。

已核实并已修复、无需再处理的旧条目见 `rag-store-document/RAG-WORKBENCH-API-FEEDBACK.md`
（本轮复核结果与本次新发现分开记录，见文末「复核：旧反馈文档的现网状态」）。

---

## S1. `/v1/graph/health` 的 `edge_count` 与边列举的总数不一致（缺陷）—— 已修复

### 复验（2026-12-25 现网）

```
GET /v1/graph/health            → node_count=2  edge_count=1   workspaces=["base","lightrag","lrprobe","verify_neo4j"]
GET /v1/graph/edges?limit=1000  → count=1  truncated=false
```

`edge_count` 与边列举一致，且不再跨 workspace 统计（修复前是全库 293）。

`workspaces` 字段一并返回，客户端可在启动时自检"我写的 namespace 网关看不看得见"。

### 原始问题：现象

同一 workspace、同一时刻：

```
GET /v1/graph/health
{"status":"connected","uri":"bolt://10.63.59.6:7687","database":"neo4j",
 "workspace":"base","node_count":2,"edge_count":293,"error":null}

GET /v1/graph/nodes?limit=1000
{"workspace":"base","count":2,"truncated":false,"next_cursor":null,"nodes":[...]}

GET /v1/graph/edges?limit=1000
{"workspace":"base","count":1,"truncated":false,"next_cursor":null,"edges":[...]}
```

`node_count` 与节点列举一致（2），`edge_count` 与边列举**差了近 300 倍**。

### 复现

```bash
curl -s --cacert rag-store-ca.crt -H "Authorization: Bearer $TOKEN" \
  $BASE/v1/graph/health | jq '{workspace,node_count,edge_count}'
curl -s --cacert rag-store-ca.crt -H "Authorization: Bearer $TOKEN" \
  "$BASE/v1/graph/edges?limit=1000" | jq '{workspace,count,truncated}'
```

直连 Neo4j 的对照（同一实例）：

```cypher
MATCH (a)-[r:DIRECTED]->(b) RETURN labels(a)[0] AS la, labels(b)[0] AS lb, count(*) AS c
-- lightrag/lightrag: 292, base/base: 1
```

所以 293 这个数字本身是**全库** `:DIRECTED` 关系数（292+1），而 `GET /v1/graph/edges`
只回了 workspace `base` 的 1 条。也就是说 `edge_count` 没有按 workspace 过滤，
`node_count` 过滤了。

### 当时的期望（已由网关实现）

两者口径一致：要么都按本 workspace 过滤（那么 `edge_count` 应为 1），要么都报全库并
在字段名上说明（例如 `edge_count_all_workspaces`）。`/v1/graph/health` 目前只返回
`workspace: "base"`，读起来就是"本 workspace 的计数"，因此**按 workspace 过滤**是
更符合现有文档的修法。

### 影响（修复前）

workbench 的图谱页首屏会用 `edge_count > 0` 判断"有没有图"。计数虚高 293 会让页面
在只有 1 条边时显示"293 条关系"，或者反过来让人以为图是满的。

---

## S2. workspace 只能由网关进程的 `NEO4J_WORKSPACE` 决定，客户端无法按请求指定（能力缺口）—— 已修复

### 复验（2026-12-25 现网）

采纳了建议 1（按请求指定）与建议 3（health 回报全部 workspace）：

```
GET /v1/graph/health?workspace=lightrag → workspace="lightrag" node_count=268 edge_count=292
GET /v1/graph/health                    → workspace="base"      node_count=2   edge_count=1
                                            workspaces=["base","lightrag","lrprobe","verify_neo4j"]
```

返回值里的 `workspace` 是**本次实际使用的标签**，不是固定回显配置值。

另外确认了同一答复里提到的「`neighbors` / `subgraph` 原先只给起点加标签」也已修复——
这是一条比 S2 本身更严重的缺陷（遍历会跨 workspace）：

```
GET /v1/graph/node/subgraph?entity_id=Rag-Workbench&workspace=lightrag&depth=2&limit=500
  → 86 个节点，标签集合 {lightrag}，无一个 base 节点
GET /v1/graph/node/subgraph?entity_id=Second Paragraph&workspace=base&depth=3
  → 2 个节点，标签集合 {base}
```

两向都没有泄漏，隔离成立。

### 原始问题

workbench 的 LightRAG 引擎用 `LIGHTRAG_WORKSPACE=lightrag` 写入，节点标签是
`lightrag`；网关进程配置的是默认 `workspace=base`。结果：

- 网关能看到、能列举的只有 `base` 标签的 2 个节点、1 条边；
- 真实的 268 个实体、292 条关系（标签 `lightrag`）**通过网关完全不可见**；
- 这 268 个实体里的任何一个，`GET /v1/graph/nodes/{entity_id}` 都是 `404`：

```
GET /v1/graph/nodes/Ux%2FReturn-Summary.Md
404 {"error":"not_found","message":"no such route: GET /v1/graph/nodes/Ux/Return-Summary.Md"}
```

`GET /v1/graph/search?q=Ux%2FRetur` 返回 `{"workspace":"base","total":0,"hits":[]}`。

### 当时的期望（已由网关实现）

以下任一种（按推荐顺序）：

1. **按请求指定 workspace**：图接口接受 `?workspace=` 参数（或缺省沿用网关配置），
   与 `?database=` 在向量接口上的做法一致。这是最贴合现状的：一个网关可能同时服务
   多个应用的图命名空间。
2. **文档明确"一个网关只服务一个 workspace"**：如果是刻意设计，请在 `docs/API.md`
   第 5.7 节把这条提升为显著的限制，并给出一条可执行的排障步骤（"看到空图时先比对
   写入端与网关的 workspace"）。现在这条只写在「workspace 隔离」一小段里，容易被
   忽略。
3. **`/v1/graph/health` 回报全部可见 workspace 及其计数**，让客户端能在启动时发现
   自己写的 namespace 网关看不见。

### 影响（修复前）

这不是显示问题：客户端无法从网关的任何响应里判断"图是空的"还是"我的 workspace 网关
看不见"。本项目的图谱页当时因此只能继续读 `rag-ingest` 里的引擎（`Neo4JStorage`）。
修复后已可按 `?workspace=lightrag` 直接读网关，切换与否见文末「需要 workbench 侧配合」。

---

## S3. 含 `/` 的 `entity_id` 无法通过路径路由访问（缺陷）—— 已修复

### 复验（2026-12-25 现网）

采纳了建议 1（查询参数写法）。路径写法保留给不含 `/` 的 id：

| 路径形式（保留） | 查询参数形式（新增） |
| --- | --- |
| `GET /v1/graph/nodes/{entity_id}` | `GET /v1/graph/node?entity_id=` |
| `DELETE /v1/graph/nodes/{entity_id}` | `DELETE /v1/graph/node?entity_id=` |
| `GET /v1/graph/nodes/{entity_id}/neighbors` | `GET /v1/graph/node/neighbors?entity_id=` |
| `GET /v1/graph/nodes/{entity_id}/subgraph` | `GET /v1/graph/node/subgraph?entity_id=` |

实测（`lightrag` 库里 13 个含 `/` 的 id 之一，**必须带 `?workspace=lightrag`**，
否则默认落在 `base` 标签下查不到——这是 S2 的连带效果，不是新缺陷）：

```
GET /v1/graph/node?entity_id=Docs%2FData-Egress.Md&workspace=lightrag              → 200
GET /v1/graph/node/neighbors?entity_id=Docs%2FData-Egress.Md&workspace=lightrag    → 200, count=3
GET /v1/graph/node/subgraph?entity_id=Docs%2FData-Egress.Md&workspace=lightrag     → 200
GET /v1/graph/nodes/Docs%2FData-Egress.Md&workspace=lightrag                       → 404（路径形式按设计只接受不含 / 的 id）
GET /v1/graph/node                                                              → 400 entity_id is required as a query parameter
```

不含 `/` 的 id 走查询参数同样可用（`?entity_id=Milvus` → `200`），因此客户端可以
统一只用一种写法。

### 原始问题

LightRAG 的 `entity_id` 来自文档名或标题，**可以包含 `/`**。本库 268 个实体里有
**13 个**含 `/`（例如 `Docs/Features.Md`、`Ux/Return-Summary.Md`）。

对这些 id：

```
GET /v1/graph/nodes/Ux%2FReturn-Summary.Md
404 {"error":"not_found","message":"no such route: GET /v1/graph/nodes/Ux/Return-Summary.Md"}
```

注意错误里的路径是**解码后**的 `Ux/Return-Summary.Md`——网关把 `%2F` 展开成了路径
分隔符，于是 `/v1/graph/nodes/{id}` 变成三段，匹配不到任何路由。

只对 `%2F` 双重编码才能到达处理器，但那时 id 已经是 `Ux%2FReturn-Summary.Md`：

```
GET /v1/graph/nodes/Ux%252FReturn-Summary.Md
404 {"error":"not_found","message":"no node with entity_id 'Ux%2FReturn-Summary.Md'"}
```

含空格的 id 正常（`Test%20Document%20Paragraph%201` → `200`），所以只有 `/` 有问题。

### 当时的期望（已由网关实现）

三选一：

1. **路由改为查询参数**：`GET /v1/graph/node?entity_id=...`、`.../neighbors?entity_id=...`、
   `.../subgraph?entity_id=...`。`DELETE /v1/graph/edges?source=&target=` 已经是这个
   做法，理由也正是"`entity_id` 可能包含 `/`"（见 `docs/API.md` 5.7 删除关系一节），
   节点路由应当一致。
2. **保留路径形式但使用 `{entity_id:path}` 并把尾部固定段放到查询参数**
   （例如 `/v1/graph/nodes/{entity_id:path}?view=neighbors`）。能工作，但
   `subgraph`/`neighbors` 会变得别扭。
3. **文档声明 id 不得含 `/`**，并在写入时 `422` 拒绝。这会把问题推回客户端，而
   LightRAG 的 id 由上游文档名决定，客户端无法保证——因此不推荐。

### 影响（修复前）

13/268 个实体（约 5%）无法打开详情、邻居或子图。图谱页点中它们时只能显示"该实体
不存在"。

---

## S4. 图列举没有按度数排序，也没有"整图"入口（能力缺口）—— 已修复（`order=degree`）

### 复验（2026-12-25 现网）

```
GET /v1/graph/nodes?workspace=lightrag&limit=1000&order=degree
→ count=268 truncated=false next_cursor=null
   首 8 个：Rag-Workbench, Rag Workbench, High-Pressure Cylinder, LightRAG,
            Figure 1 High-Pressure Cylinder Pre-Warming Program, Milvus, Neo4j, MinIO
```

排序确实生效，并且用边表独立复算过（不只看"看起来像热门"）：把
`/v1/graph/edges?workspace=lightrag` 全量拉回来自己数度数，前 20 个实体的度数依次
`45, 18, 17, 14, 10, 10, 10, 9, …` 单调非增，榜首与我自算的 `Rag-Workbench = 45`
一致。

**节点对象里没有 `degree` 字段**，所以客户端拿不到每个点的连接数——画布要按度数调
半径就只能自己数边。这条不影响首屏榜单，记下来备用。

「整图」按网关的答复不做无起点 `subgraph`，定义为"翻页列举 nodes + edges 后由客户端
组装"。`order=degree` 返回 `next_cursor: null`：度数不在 `entity_id` 索引里，用
`entity_id > $after` 翻页会**静默漏行**，所以网关宁可只给一页并以 `truncated` 告知。
需要更深的榜单就收窄 `entity_type` 或提高 `limit`（上限 1000）。这个取舍是对的：
漏数据比少给一页更糟。

### 原始问题

图谱页首屏需要"最常出现的实体"。网关只能：

```
GET /v1/graph/nodes?entity_type=&cursor=&limit=   # 按 entity_id 排序
```

传 `order=degree` / `sort=degree` / `by=degree` 都被**静默忽略**（返回同样的
`entity_id` 序，`200`，不报未知参数）——这与网关对其它接口"未定义字段一律 `422`
点名"的做法不一致，见 S5。

"整图"也没有入口：只有 `GET /v1/graph/nodes/{id}/subgraph`，`label=*` 不存在。

### 当时的期望（已由网关实现）

1. `GET /v1/graph/nodes?order=degree`（或新增 `GET /v1/graph/nodes/popular?limit=`），
   按度数倒序。`subgraph` 已经能算度数，实现代价应该不高。
2. `GET /v1/graph/subgraph?depth=&limit=`（不指定起点）表示整图，或明确文档说
   "整图 = 翻页列举 nodes + edges 后由客户端组装"。
3. 未识别的查询参数按其它接口的既有约定返回 `422`，而不是静默忽略。

### 影响（修复前）

图谱页首屏暂时只能先拉一页节点再用边数自己排序——268 个节点时可行，节点上万时不可行。
这不是阻塞项，但会在数据量上来后变成性能问题。

---

## S5. 同一网关内"未知参数"的处理不一致（次要）—— 已修复

### 复验（2026-12-25 现网）

```
GET /v1/graph/nodes?nonsense=1
422 {"error":"invalid_request",
     "message":"unknown query parameter(s): nonsense. GET /v1/graph/nodes accepts
                cursor, database, entity_type, limit, order, workspace.",
     "detail":{"unknown":["nonsense"],"allowed":[...]}}
GET /v1/graph/nodes?order=alphabetical
422 order must be 'entity_id' or 'degree', not 'alphabetical'
```

图接口现在与请求体一致，拒绝未定义参数且**列出允许的集合**（`detail.allowed`）。
客户端不必再猜哪些参数有效。

### 原始问题

`POST /v1/vector/collections` 带 `metric`：

```
422 {"error":"invalid_request","message":"unknown field(s): metric. The API rejects
fields it does not define instead of silently ignoring them.", ...}
```

而 `GET /v1/graph/nodes?order=degree` 静默忽略。两种风格并存会让客户端误以为参数
生效了。

### 当时的期望（已由网关实现）

图接口同样拒绝未定义参数，或在文档里写明"图列举只接受 `entity_type`/`cursor`/`limit`，
其余参数被忽略"。前者更好，与已有的明确态度一致。

---

## S6. `?workspace=` 支持了，但缺省会静默落到 `base`（S2 的残留，新发现）

### 现象

网关答复说"所有图接口接受 `?workspace=`，缺省沿用网关配置"。实测缺省确实沿用配置，
但**配置是 `base`**，而 workbench 的数据在 `lightrag`，于是不带 workspace 的调用
静默地在空图里查，返回**成功但空**的响应，而不是任何提示：

```
GET /v1/graph/search?q=Milvus                          → 200 {"workspace":"base","total":0,"hits":[]}
GET /v1/graph/search?q=Milvus&workspace=lightrag       → 200 {"workspace":"lightrag","total":5,"truncated":true,...}
GET /v1/graph/search?q=Milvus&workspace=bogus           → 200 {"workspace":"bogus","total":0,"hits":[]}
```

注意第三条：**不存在的 workspace 也返回 `200` + 空**，与"图确实是空的"无法区分。

`rag_storage/adapters/store/graphs.py` 现在全部调用都不带 `?workspace=`，所以
workbench 一旦改走 store 图接口，会得到全空的图；这也解释了本轮 S2 里"客户端无法
从任何响应判断自己是空图还是 namespace 错了"为什么仍然成立。

### 期望（待网关处理）

1. **`?workspace=` 缺省时校验该标签存在**，不存在则 `404`/`422` 并列出 `workspaces`
   （health 已经在返回这个列表），而不是 `200` + 空。这样"空图"和"错 namespace"
   可区分。
2. 或者 **`?workspace=` 变成必填**（至少对写/查图数据的接口），把选择显式化——现有
   客户端会立刻收到参数错误，而不是安静地读错库。

任一即可；核心是**不要让一个拼错或遗漏的 workspace 表现为"图是空的"**。

### 影响

首屏"图谱不可用/无实体"与"namespace 配错"目前对用户完全同形。workbench 侧若要
可靠使用，只能在客户端把 `LIGHTRAG_WORKSPACE` 抄一份进每个图请求——这本身就是
S2 想消除的耦合，现在只是把它从"网关配置"搬到了"客户端必须记得传"。

---

## 复核：旧反馈文档的现网状态（2026-12-25）

对 `rag-store-document/RAG-WORKBENCH-API-FEEDBACK.md` 的每一条在现网重新验证。
**没有一条复现**，均在 `0.2.0` 上已修复。

| 旧条目 | 现网结果 | 证据 |
| --- | --- | --- |
| A1 `HEAD /v1/objects/{key}` 元数据 | 已修复 | 短 key（31 字符）与 60 字符 key：`content-length` 都等于对象字节数（16），body 0 字节；有 `content-type`/`etag`/`last-modified`/`x-object-bucket`/`x-object-key`；不存在 → `404`；1.2 MB 对象 HEAD `200`，同 key GET `413` |
| A2 `graph/search` 响应结构 | 已修复 | 键为 `hits/query/total/truncated/workspace`；`limit=2` → `total=2,len=2,truncated=false`；`limit=1` → `total=1,len=1,truncated=true`；`hits[].score` 为 1.0/0.5 等级 |
| A3 设备码授权（RFC 8628） | 已实现 | metadata 含 device grant 与 `device_authorization_endpoint`；未登记 client → `401 invalid_client`；scope 越界 → `400 invalid_scope`；批准后签发成功；已消费 device_code 重放 → `400 invalid_grant`；`user_code` 小写 / 带空格都能命中批准页 |
| A4 `/authorize` 错误码 | 已修复 | 未登记 client → `400 unauthorized_client`（`Client ID '…' is not registered`）；已登记 client + 未登记 redirect → `400 invalid_request` 并回显 `state` |
| `/revoke` 要求 `client_secret` | 已修复 | `token=<未知>&client_id=workbench`（无 secret）→ `200`；完全缺 `client_id` → `401 unauthorized_client` |
| 对象列举 `limit` 无校验 | 已修复 | `0`/`-1`/`1001` → `422`（"limit must be between 1 and 1000"），`1`/`1000` → `200` |
| 集合列举 `database` 恒为默认库 | 已修复 | `?database=apptest_database` → `{"names":[…],"database":"apptest_database"}`；不存在的库 → `200` + `"names":[]`，不再 502 |
| 向量维度不符返回 502 | 已修复 | 1024 维集合再以 8 维创建或写入 8 维向量 → `422`，消息写明 "dimension 1024; the supplied vectors are 8-dimensional" |
| 预签名 `url` 对 member 隐藏 | 已修复（网关侧验证） | 网关用 member 账号实测：`POST /v1/objects/fb/x.txt/presign` → `200` 且响应**无** `url`；admin 同调用有 `url`。本机 token 是 admin，无法复现 member 视角，结论采用网关侧证据 |
| 停用账号旧 token 即时失效 | 已修复（网关侧验证） | 网关实测：停用前签发的 token，`/v1/me` → `200` 且 `enabled:false`，其余路由 → `403`（`detail.enabled:false`）。本机无成员账号管理权限，结论采用网关侧证据 |
| seed / `/v1/oauth/clients` 写当前后端 | 已修复（网关侧验证） | 网关在配置 `RAG_STORE_DATABASE_URL` 的部署上实测：`OAuthStore` 为 `PostgresDatabase`，登记的 `store-api-test` 客户端在库中可读。本机无源码 checkout |

后三条由网关侧在其真实部署（含 member 账号与 PostgreSQL）上验证并给出证据；
workbench 这边**仍标记为「本机未独立复验」**，因为本机 token 是 admin 且没有源码。
不把网关的自我报告写成 workbench 的实测结论。

---

## 需要 workbench 侧配合的

| 问题 | workbench 状态 |
| --- | --- |
| A1 HEAD | 已处理：`rag_storage/adapters/store/objects.py:stat()` 读响应头，不再 GET 全文 |
| A2 search | 已处理：`rag_storage/adapters/store/graphs.py:search_page()` 读 `hits` + `truncated`，不把 `total` 当匹配总数 |
| A3 设备码 | 已处理：用仓库外的 `create-oauth/store_authorize.py`（RFC 8628）授权，写 `data/store-tokens.json`（0600） |
| S2 workspace | **可选，尚未切换**：网关已支持 `?workspace=lightrag`，图谱页现在读 `rag-ingest` 的引擎。切换需要改 `rag_workbench/api/routes/graph.py` 与 `/v1/graph/*` 的对应转发，并处理 token 失效时图谱页的降级；本轮未做，保持现状 |
| S3 含 `/` 的 id | 尚未使用：workbench 目前不调用 store 的图接口（见 S2），因此没有调用点需要改 |
| S4 `order=degree` | 尚未使用：同上。`degree` 不在节点对象里，将来切到 store 时画布半径要自己按边数算 |
| S5 未知参数 | 无需动作；注意以后拼错的图参数会得到 `422` 而不是被忽略 |
| S6 workspace 缺省 | **阻塞切换**：`rag_storage/adapters/store/graphs.py` 目前不带 `?workspace=`，切到 store 图接口会读成空图。网关改成"缺省校验标签存在"后，这里只需把 `LIGHTRAG_WORKSPACE` 传进每个图请求；若网关改必填，则是显式参数 |

