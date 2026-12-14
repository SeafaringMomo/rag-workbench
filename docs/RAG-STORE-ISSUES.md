# rag-store 问题记录（工作台视角）

> 日期：2026-12-14
> 记录人：rag-workbench 侧
> 说明：本文件只记录**实测**发现的问题与对应的 workaround，不包含修复方案，
> store 的代码不由本仓库修改。所有条目都在 `/tmp` 下的独立副本上复现，未改动
> store 的 `data/`。
> **注意**：写完本文件时，`/home/parakeet/code/RAG/rag-store` 目录已不在磁盘上，
> 因此下列行号未能在最终版回查，均以行为与路由描述为准。

---

## I-1（高）oauth 模式下 dev token 无法使用，文档给的首次建号路径跑不通

`docs/API.md`「自举顺序」写的是：oauth 模式下用 dev token（带 `rag:admin`）调
`POST /v1/users` 创建第一个管理员。

**实测**：

```
GET /v1/users        Authorization: Bearer <RAG_STORE_DEV_TOKEN>
→ 401 {"error":"invalid_token","message":"Authentication required"}
```

原因：`build_app` 只在非 oauth 分支创建 `StaticTokenVerifier`，oauth 模式下
`/v1` 的中间件只认 `ProviderTokenVerifier`，dev token 根本不被校验。

**可用替代**：`rag-store-seed-client --client-id <x> --scope rag:admin` 预置一个
admin 客户端，走管理员密码同意，再用它的 token 建号。已验证成功。

**影响**：按文档操作会卡在第一步；且文档描述的是一条不存在的路径。

---

## I-2（高）首个 oauth token 是「哑的」：subject=operator 被当作 member

无用户时同意页接受 `RAG_STORE_ADMIN_PASSWORD`，签发的 token `subject=operator`。
`_role_of` 对「users 表里查不到该 subject」返回 `ROLE_MEMBER`，于是：

```
GET /v1/vector/collections   Authorization: Bearer <operator token>
→ 403 insufficient_scope: this credential has no read access to milvus_database 'default'
```

此时也无法 `POST /v1/users`（需要 `rag:admin` scope，而该 token 只有请求时给的
scope；用 admin 客户端拿到的 token 则可以）。

**影响**：首次部署时，第一个 token 看上去合法、实际什么都做不了，报错信息
（「无读权限」）指向授权而不是「还没有管理员账号」。

**workaround**：必须先用 `seed-client --scope rag:admin` 的 token 建出 admin 用户，
之后同意页改用用户名登录。

---

## I-3（高）dev 模式同样需要 users 行，否则全部资源路由 403

dev 模式实测：

```
GET /v1/vector/collections   Authorization: Bearer dev-token
→ 403 insufficient_scope: this credential has no read access to milvus_database 'default'
POST /v1/users {"subject":"dev","role":"admin"}   ← 可用（只查 scope）
之后同一请求 → 200（Milvus 不可达时为 502 upstream_error）
```

即 dev token 有全部 scope，但它的 `subject=dev` 必须有一行 `role=admin`，否则
所有带 `resource=` 的路由（向量、对象、图的绝大部分）都被授权层拒绝。

**影响**：新部署的 dev 模式「看起来配好了但什么都调不通」，必须先建一行用户。
文档没有写这一步。

---

## I-4（高，阻塞方案 B）没有删除单条边的 REST 路由 → 需求 G2

- `GraphStore.delete_edge(source, target)` 存在；
- `/v1` 只暴露 `DELETE /v1/graph/nodes/{entity_id}`（DETACH，连带删边）；
- 没有 `DELETE /v1/graph/edges?source=&target=`。

LightRAG 删除文档时调用 `graph.remove_edges([(src, tgt), ...])`，逐条删边且**不删
节点**。缺这条路由时，删文档会在图里留下孤儿边，后续邻居遍历会引用不存在的文档。

**影响**：这是工作台改走 store 的硬阻塞之一。

**附带差异**：即使补了路由，语义也要对齐。LightRAG 的 Neo4j 实现删边用**无向**
匹配 `-[r]-`（`lightrag/kg/neo4j_impl.py:1933`），store 的 `delete_edge` 用**有向**
匹配 `-[r:DIRECTED]->`；而 LightRAG 写边本身也是无向 MERGE
（`neo4j_impl.py:1337`，`MERGE (source)-[r:DIRECTED]-(target)`）。即两边对「边的方向」
的理解不同，见 I-12。

---

## I-5（中）没有按 id 批量读节点/关系，检索会放大成大量往返 → 需求 G3

LightRAG 一次检索 `top_k=40`，随后 `get_nodes_batch(40)` 与
`node_degrees_batch(40)`。`/v1` 只有：

```
GET /v1/graph/nodes/{entity_id}
GET /v1/graph/nodes/{entity_id}/neighbors
```

没有 `?ids=` / `POST /v1/graph/nodes:batch`。单次查询约 80 次 HTTP 往返。

另外 `get_popular_labels`（按度数排序）没有对应视图，只能「节点分页 + 边分页」
自算，代价 O(E)。

---

## I-6（中）向量集合 schema 固定为 chunk 形态，检索参数受限 → 需求 V1 / V2 / V3

- `top_k` 校验为 1–50（`bounded_top_k`）。LightRAG 默认 `TOP_K=40` 可用，但
  `chunk_top_k` 或用户调大后即 422。
- 集合 schema 固定为 `id/doc_id/doc_name/chunk_index/content/vector/title/url/page/metadata`，
  `enable_dynamic_field=False`；`metadata` 由 store 自己填，调用方无法写入自定义键。
  LightRAG 需要 `entity_name/src_id/tgt_id/source_id/file_path` 这些独立列。
- `id` 被强制写成 `<document_id>-<index>`，而 LightRAG 的 id 是 `ent-<md5>` 这类
  不透明串，且必须由调用方指定。
- 没有按 `src_id/tgt_id` 过滤删除的路由（LightRAG 的 `delete_entity_relation`）。

**处理原则**：以 LightRAG 的契约为准，不做「借列」映射（把 `entity_name` 塞进
`title` 会把上游语义绑在 store 将来可能收紧的列含义上）。这属于 store 需要扩展的
接口，见 `docs/RAG-STORE-REQUIREMENTS.md` V1 / V2；在它们就绪前，工作台的 LightRAG
引擎继续直连 Milvus。

---

## I-7（中）MCP 与 REST 的授权能力不一致

同一张 member token：

- `GET /v1/vector/collections` → 403（无 grants，正确）；
- MCP `collection_ensure` → 到达 Milvus（未被授权层拦截），因为 MCP 只查 scope，
  `ScopeGuardMiddleware` 不检查资源 grants，也没有 `database` 参数。

**影响**：MCP 表面比 REST 宽，且两份能力表容易让人误以为它们等价。工作台因此只
使用 `/v1`。

---

## I-8（低）oauth 与 MCP 同时开启时，400/401 报文结构不一致

- `/v1` 的 401：`{"error","message","detail"}`（统一 `ErrorBody`）；
- `/mcp/*` 的 401：`{"error","error_description"}`。

客户端需要两个解析分支。工作台只走 `/v1`，因此不受影响。

---

## I-9（低）`RAG_STORE_MCP_ENABLED=false` 时仍发布 MCP 的 protected-resource 元数据

```
GET /.well-known/oauth-protected-resource/mcp/vector   → 200
POST /mcp/vector                                       → 404
```

元数据宣称的资源实际不存在，按它发现的客户端会走到 404。`build_app` 里有一个
`elif oauth_mode: pass` 分支，注释说要改指向 REST，但实际什么也没做。

---

## I-10（低）`GET /metrics` 无鉴权

`/metrics` 与 `/healthz` 一样免 token。指标里有客户端 id、失败原因等。回环部署
可接受，一旦按文档绑到 `0.0.0.0`（`ALLOW_PUBLIC_BIND=true`），它对整个网络开放。

---

## I-11（低）配额是软限流，文档已声明

固定窗口，边界处最多放过约 `2 × max_calls`。文档已写明，不属缺陷，列在这里是为了
在「工作台用 member 账号」时提醒：200 次/小时的配额会被一次入库轻易打满
（一次入库的分块请求数远大于 200）。

---

## I-12（高，阻塞方案 B）图边的「方向」语义不一致

**更正**：本条早先写成「LightRAG 对 (a,b) 与 (b,a) 各写一次，经 store 会变成两条
有向边、边数与度数翻倍」。那是错的 —— LightRAG 在合并阶段就把关系对排序
（`operate.py:4089` `tuple(sorted(edge_key))`），主流程每对实体只写一次。真实差异
如下。

两边对「一条边」的定义不同：

| | LightRAG（Neo4j 后端） | store |
|---|---|---|
| 内存模型 | `nx.Graph()`，无向（`networkx_impl.py:200`） | — |
| 写边 | 无向 `MERGE (a)-[r:DIRECTED]-(b)`（`neo4j_impl.py:1390`） | 有向 `MERGE (a)-[:DIRECTED]->(b)` |
| 读边 | 无向 `-[r]-`（`neo4j_impl.py:883`） | 有向 `-[:DIRECTED]->` |
| 删边 | 无向 `-[r]-`（`neo4j_impl.py:1933`） | 有向（且无路由） |
| 度数 | `OPTIONAL MATCH (n)-[r]-()`（`neo4j_impl.py:745`） | — |

按排序后的 key 只写一次时，store 里留下的是 `a→b` 这条单向边，后果是：

1. `get_edge(b, a)` 在无向实现下命中，在有向 store 下返回 404/None；
2. 反向邻居查询落空；
3. `node_degree` 的计数口径与 LightRAG 不一致。

另有一处 LightRAG 自身的内部不一致（不是 store 的问题，记录备查）：
`insert_custom_kg` 的批量导入写图时用的是**未排序**的 `(src_id, tgt_id)`
（`lightrag.py:6118`），而同一段的向量 id 用了 `sorted`（`lightrag.py:6107`）。
直连 Neo4j 时无向 MERGE 掩盖了它；工作台目前不调用 `insert_custom_kg`，暂不触发。

**需求**：`docs/RAG-STORE-REQUIREMENTS.md` **G1**（推荐改无向 MERGE）。

---

## 复现环境

- store：`RAG_STORE_AUTH_MODE=oauth|dev`、`RAG_STORE_TLS=off`、`RAG_STORE_MCP_ENABLED=false|true`，
  数据目录指向 `/tmp` 独立副本；
- 工作台侧只用 `curl` 与 `httpx`，未启动工作台服务；
- 真实 store（8765，oauth + `TLS=auto`）只做了只读探测：`/healthz`、`/.well-known/*`、
  `/v1` 无 token 的 401，以及 CA 信任验证。
