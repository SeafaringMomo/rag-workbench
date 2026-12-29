# rag-store：一项待处理的需求（workspace 不存在时静默返回空图）

来源：rag-workbench（`STORAGE_BACKEND=store`，`RAG_STORE_AUTH_MODE=oauth`，网关
`10.63.59.6:8765`）。记录日期：2026-12-28。

此前的 S1–S5 已在 0.2.0 上复验为已修复，记录随提交历史可查；本文件只保留当前仍需
网关处理的一项，便于直接转发给 rag-store 维护者。

---

## S6. `?workspace=` 传入不存在的名字时返回 `200` + 空图，客户端无法区分「空」与「错」

### 结论先行

`?workspace=` 参数**已经可用**，无需新增。问题在于**校验**：任何未知的 workspace
都等价于一个空图，且响应码是 `200`。

### 现象（现网实测）

```
GET /v1/graph/health?workspace=lightrag
200 {"workspace":"lightrag","node_count":268,"edge_count":292,...}

GET /v1/graph/health?workspace=does-not-exist-xyz
200 {"workspace":"does-not-exist-xyz","node_count":0,"edge_count":0,...}

GET /v1/graph/nodes?workspace=does-not-exist-xyz&limit=2
200 {"workspace":"does-not-exist-xyz","count":0,"nodes":[]}
```

`health` 已经返回 `workspaces` 列表：

```
GET /v1/graph/health
200 {..., "workspaces":["base","lightrag","lrprobe","verify_neo4j"]}
```

但**图数据接口**（`nodes` / `edges` / `node` / `search` / `subgraph` / `health`）
都不校验请求里的 workspace 是否存在于该列表。

### 复现步骤

```bash
BASE=https://10.63.59.6:8765
TOKEN=<access token>

# 1. 网关看得见的 workspace
curl -s --cacert rag-store-ca.crt -H "Authorization: Bearer $TOKEN" \
  "$BASE/v1/graph/health" | jq '{workspace, workspaces, node_count}'

# 2. 一个不存在的名字：仍然是 200，只是空
curl -s --cacert rag-store-ca.crt -H "Authorization: Bearer $TOKEN" \
  "$BASE/v1/graph/health?workspace=nope" | jq '{workspace, node_count}'
# -> {"workspace":"nope","node_count":0}

# 3. 缺省时落到网关自己的 NEO4J_WORKSPACE（通常是 base），而不是写入端用的那个
curl -s --cacert rag-store-ca.crt -H "Authorization: Bearer $TOKEN" \
  "$BASE/v1/graph/health" | jq '{workspace, node_count}'
# -> {"workspace":"base","node_count":2}     # 真实数据在 lightrag，有 268 个
```

### 为什么这会造成实际故障

workbench 的 LightRAG 引擎写入 `lightrag` 标签，网关进程的 `NEO4J_WORKSPACE` 是
`base`。切换图谱页数据源时，客户端只要漏传或拼错一次 `?workspace=`，页面就会得到
一张**合法的空图**：

- 前端只能显示「该范围内没有实体」；
- 运维无法从任何响应判断是自己写错了名字，还是图真的为空；
- 这正是本轮排障时把「图谱页显示空图」误判为「接口不支持 workspace」的原因。

### 期望行为（二选一即可）

**方案 A（推荐）：校验名字，未知即报错并列出可用值**

```
GET /v1/graph/nodes?workspace=nope
404 {"error":"not_found",
     "message":"workspace 'nope' does not exist; available: base, lightrag, lrprobe, verify_neo4j",
     "detail":{"workspace":"nope","available":["base","lightrag","lrprobe","verify_neo4j"]}}
```

- 与 `/v1/graph/nodes?nonsense=1` 已采用的 `422` + `detail.allowed` 风格一致；
- `health` 已经在算这个列表，实现成本低；
- 客户端可以把 `available` 直接展示给用户。

**方案 B：`?workspace=` 必填（至少对图数据接口）**

缺省时返回 `422 workspace is required`。选择显式化，老客户端立刻收到错误而不是安静
地读错库。代价是所有调用点都必须改，包括 MCP 工具。

任一方案都能消除「空」与「错」的歧义；A 对现有客户端更友好。

### 影响面

| 受影响 | 说明 |
| --- | --- |
| `GET /v1/graph/health` | `workspace` 回显请求值，不校验 |
| `GET /v1/graph/nodes`、`/edges` | 同上 |
| `GET /v1/graph/node`、`/node/neighbors`、`/node/subgraph` | 同上 |
| `GET /v1/graph/search` | 同上 |
| MCP `graph_nodes_list` 等 | 若支持 workspace，同样问题 |
| workbench 图谱页 | 已按「始终显式传 workspace」实现以规避；但拼错时仍只能显示空图 |

### workbench 侧现状

- `rag_storage/adapters/store/graphs.py` 的**每次读请求都带 `?workspace=`**，取自
  `LIGHTRAG_WORKSPACE`，不再依赖网关缺省值；
- 图谱页的 workspace 选择器从 `/v1/graph/health` 的 `workspaces` 取值，只能选到
  真实存在的名字，因此**正常操作路径不会触发本问题**；
- 只有在直接用 curl、或未来的自动化客户端拼错名字时才会遇到，所以仍需要网关侧
  的校验来兜底。
