# 对 rag-store 的接口需求（以 LightRAG 为准）

> 日期：2026-12-14
> 提出方：rag-workbench
> 前提：工作台只经 rag-store 访问 Milvus / MinIO / Neo4j（方案 B），且 **LightRAG
> 已生成的语义不能被 store 的接口改变** —— 遇到不一致时以 LightRAG 为准，由 store
> 调整接口。
> 对应问题记录：`docs/RAG-STORE-ISSUES.md`（G1↔I-12、G2↔I-4、G3↔I-5、V1/V2↔I-6）。

---

## 0. 总览

| 编号 | 接口 | 性质 | 规模 | 阻塞级别 |
|---|---|---|---|---|
| G1 | `POST /v1/graph/edges` 的边语义 | 修改 | 小 | **阻塞** |
| G2 | `DELETE /v1/graph/edges` | 新增 1 条 | 小 | **阻塞** |
| G3 | 节点/关系的按 id 批量读 | 新增 2 条 | 中 | 高（性能） |
| V1 | 向量集合的 schema 与主键由调用方决定 | 修改 + 新增 | **大** | **阻塞** |
| V2 | 按字段过滤删除向量行 | 新增 1 条 | 小～中 | **阻塞** |
| V3 | 向量检索的可选参数 | 扩展 | 小 | 中 |

对象接口（`/v1/objects/*`）与认证（dev / oauth）**无需改动**。

---

## 1. LightRAG 的契约来源

以下需求全部由 LightRAG 的抽象基类与 Neo4j/Milvus 实现推导，不是偏好：

| 事实 | 位置 |
|---|---|
| 图是无向图 | `lightrag/kg/networkx_impl.py:200`（`nx.Graph()`） |
| 关系对先排序再合并 | `lightrag/operate.py:4089`（`tuple(sorted(edge_key))`） |
| Neo4j 写边用无向 MERGE | `lightrag/kg/neo4j_impl.py:1390`（`MERGE (a)-[r:DIRECTED]-(b)`） |
| Neo4j 读边/删边/度数用 `-[r]-` | `neo4j_impl.py:883`、`:1933`、`:745` |
| 删文档时逐条删边 | `lightrag/lightrag.py:8252`（`remove_edges`） |
| 检索后批量取节点与度数 | `lightrag/operate.py:7240-7241` |
| 检索后批量取关系 | `lightrag/operate.py:7580` |
| 向量行的必需字段 | `lightrag/lightrag.py:2317-2333`（三个命名空间的 `meta_fields`） |
| 向量 id 是不透明串 | `lightrag/operate.py:2286`（`compute_mdhash_id(..., prefix="ent-")`） |
| 按实体删关系向量 | `lightrag/kg/milvus_impl.py:3323`（`src_id == x or tgt_id == x`） |
| 检索带相似度下限 | `lightrag/kg/milvus_impl.py:2973`（`radius`） |
| 检索读回自定义字段与 `distance` | `lightrag/kg/milvus_impl.py:2984-2992` |

---

## 2. 图接口

### G1（阻塞）边的语义必须是「无向」

**现状**：store 的有向 `MERGE (a)-[:DIRECTED]->(b)`，读/删/度数都是有向匹配。

**LightRAG 的行为**：把 `(a,b)` 与 `(b,a)` 视为同一条边；`get_edge(b, a)` 必须能命中
`get_edge(a, b)` 写入的那条；`node_degree` 按无向边计一次。

**需求（二选一）**

- **G1-A（推荐）**：`POST /v1/graph/edges` 改为无向 MERGE
  `MERGE (a)-[r:DIRECTED]-(b)`；`GET .../neighbors` 的 `direction` 只返回 `both`；
  `DELETE /v1/graph/nodes/{id}` 保持 DETACH。
- **G1-B**：保留有向存储，但所有图路由接受 `undirected=true`（缺省 false），
  该参数下匹配使用 `-[r]-`。工作台适配器会始终传 true。

**验收**：写入 `("B","A")` 后，`GET /v1/graph/nodes/A/neighbors` 与
`GET /v1/graph/nodes/B/neighbors` 都能看到对方，且 `node_degree` 两边都是 1。

**说明**：`src_id` / `tgt_id` 两个属性仍要原样保存（LightRAG 的向量记录里要用），
只是不参与匹配方向。

---

### G2（阻塞）新增删边路由

**LightRAG**：`remove_edges([(a,b), ...])` 只删边、不删节点，无向匹配
（`neo4j_impl.py:1933`）。

**需求**

```
DELETE /v1/graph/edges?source=<a>&target=<b>        # rag:write，单条
```

或批量形式（更好，LightRAG 一次会传一批）：

```
DELETE /v1/graph/edges                              # rag:write
{"edges": [["a","b"], ["c","d"], ...]}
```

**语义**：无向；两端节点保留；边不存在视为成功（幂等），返回 `{"removed": n}`。

**实现提示**：store 内部已有 `GraphStore.delete_edge(source, target)`，只差暴露路由
与把匹配改成 `-[r]-`。

---

### G3（高）按 id 批量读

**LightRAG**：一次检索 `top_k=40`，随后 `get_nodes_batch(40)`、
`node_degrees_batch(40)`、`get_edges_batch(40)`。逐个 GET 意味着每次提问约
80–120 次 HTTP 往返。

**需求**

```
POST /v1/graph/nodes:batch-read        # rag:read
{"entity_ids": ["a", "b", ...]}        # ≤ 500
→ {"nodes": [{"entity_id","labels","entity_type","description","source_id",
              "file_path","extra"}],
   "degrees": {"a": 3, "b": 1},
   "missing": ["c"]}

POST /v1/graph/edges:batch-read        # rag:read
{"pairs": [["a","b"], ["c","d"], ...]} # ≤ 500，无向
→ {"edges": [{"source","target","description","keywords","weight",
              "source_id","extra"}],
   "missing": [["c","d"]]}
```

**要点**

- `degrees` 与 `nodes` 同一次返回：store 一条 Cypher 即可算，省掉
  `node_degrees_batch` 的另一次往返；
- `pairs` 无向匹配，返回的 `source`/`target` 以存储里的实际方向为准，调用方不依赖它；
- `missing` 显式列出未命中的 id，LightRAG 需要区分「不存在」与「读取失败」。

---

## 3. 向量接口

### V1（阻塞）集合的 schema 与主键由调用方决定

**现状**：集合 schema 固定为
`id/doc_id/doc_name/chunk_index/content/vector/title/url/page/metadata`，
`enable_dynamic_field=False`，`id` 强制写成 `<document_id>-<index>`。

**LightRAG 需要的三张表**

| 命名空间 | 必需字段 | 说明 |
|---|---|---|
| entities | `id`, `vector`, `created_at`, `entity_name`, `source_id`, `content`, `file_path` | `id` = `ent-<md5>` |
| relationships | `id`, `vector`, `created_at`, `src_id`, `tgt_id`, `source_id`, `content`, `file_path` | `id` = `rel-<md5>` |
| chunks | `id`, `vector`, `created_at`, `full_doc_id`, `content`, `file_path` | `id` = LightRAG 的 chunk id |

其中 `content` 是向量化的文本，`created_at` 是 INT64。

**需求（推荐 A）**

**A. 建集合时允许调用方给 schema 与主键策略**

```
POST /v1/vector/collections          # rag:write
{
  "collection": "wb_entities",
  "dimension": 1024,
  "id_mode": "caller",                       // 缺省 "auto"（现在的 <doc>-<index>）
  "fields": [
    {"name": "entity_name", "type": "varchar", "max_length": 512},
    {"name": "source_id",   "type": "varchar", "max_length": 65535},
    {"name": "file_path",   "type": "varchar", "max_length": 1024},
    {"name": "created_at",  "type": "int64"}
  ],
  "content_field": "content"                 // 向量化文本列，供 search 回传
}
```

配套写入路由——用 `rows` 形式，每行自带 `id` 与自定义列：

```
PUT /v1/vector/collections/{c}/rows   # rag:write
{"rows": [{"id": "ent-abc", "vector": "<base64 f32>",
           "content": "…", "entity_name": "杭州", "created_at": 1765…}]}
→ {"written": 1, "ids": ["ent-abc"]}
```

`chunks` 接口保留不变（工作台的 native 引擎继续用），两种写入形态并存，共用同一套
授权与审计。

**B. 独立的通用向量表接口**（不改动 chunk 接口）

```
POST   /v1/vector/tables              {"table","dimension","fields":[...],"id_mode":"caller"}
PUT    /v1/vector/tables/{t}/rows     {"rows":[{...}]}
POST   /v1/vector/tables/{t}/search   {"query_vector","top_k","output_fields":[...]}
DELETE /v1/vector/tables/{t}/rows     {"ids":[...]} 或 {"where":{...}}
```

更干净，但新增一整套路由与授权；如果 store 希望保持 chunk 接口不动，选 B。

**无论 A/B**：`max_length` 请允许到 Milvus 的 65535；`source_id` 会很长
（LightRAG 用 `GRAPH_FIELD_SEP` 拼接多个 chunk id）。

---

### V2（阻塞）按字段过滤删除

**LightRAG** 需要：删 `src_id == x or tgt_id == x` 的全部关系向量
（`milvus_impl.py:3323`）。

**需求**

```
DELETE /v1/vector/tables/{t}/rows        # 或 /collections/{c}/rows
{"where": {"any_of": [{"src_id": "杭州"}, {"tgt_id": "杭州"}]}}
→ {"removed": 12}
```

或直接收 Milvus 表达式（`{"filter": "src_id == \"杭州\" or tgt_id == \"杭州\""}`）。
**结构化形式更好**：不必把 Milvus 语法暴露给调用方，也便于校验，避免变成注入面。

按 id 删除同样需要：`{"ids": ["ent-abc", ...]}`（对应 `delete_entity`）。

---

### V3（中）检索的可选参数

**LightRAG** 的 `query` 需要：

| 参数/字段 | 用途 |
|---|---|
| `top_k` = 40（`chunk_top_k` 20） | 现在上限 50，够用；请勿下调 |
| `radius` = 0.2 | 余弦相似度下限（`cosine_better_than_threshold`） |
| 返回 `distance` | LightRAG 用它做排序与去重 |
| 返回 `output_fields` 指定的列 | `entity_name` / `src_id` / `tgt_id` / `content` / `file_path` / `created_at` |

**需求**

```
POST /v1/vector/tables/{t}/search     # 或沿用 /v1/vector/chunks/search
{"query_vector": "<base64 f32>", "top_k": 40, "radius": 0.2,
 "output_fields": ["entity_name","source_id","content","file_path","created_at"]}
→ {"chunks": [{"id","distance", …请求的字段…}]}
```

`radius` 与 `output_fields` 都可选，缺省行为与现在一致。

---

## 4. 明确不需要改的

- **对象接口**：`/v1/objects/*` 的增删查、presign、bucket_ensure 已满足（工作台用量
  远低于内联上限，超限走 presign）。
- **认证**：dev 静态 token 与 oauth 授权码 + PKCE 都可用。仅文档与自举路径有问题
  （I-1～I-3），不影响接口形状。
- **workspace**：图沿用 `NEO4J_WORKSPACE` 单一 workspace 即可，工作台接受
  「换 B 后只剩一个图 workspace」。

---

## 5. 验收

| 编号 | 验收方式 |
|---|---|
| G1 | 写 `("B","A")` → 两侧邻居都能看到；`node_degree` 各为 1；`get_edge(A,B)` 与 `get_edge(B,A)` 都命中 |
| G2 | 建 A-B，删 `(B,A)`，A、B 节点仍在，边消失；重复删除返回 `removed: 0` |
| G3 | 500 个 id 一次返回，`missing` 准确；往返次数从约 100 降到 3 |
| V1 | 建带自定义字段的集合，写入 `id="ent-abc"` 的行，按 id 读回时 `entity_name` 等字段原样返回，且不依赖 chunk 的 `doc_id`/`chunk_index` 语义 |
| V2 | 写 3 条关系（2 条含「杭州」），`where any_of src_id/tgt_id` 删除后剩 1 条 |
| V3 | `top_k=40`、`radius=0.2` 生效；返回包含 `distance` 与请求的字段 |

这些验收会在工作台侧写成契约测试（fake store），store 侧按自己的测试规范实现。

---

## 6. 若只做最小组

如果一次不能全做，**最小可上线集合**是：

1. **V1**（没有它，LightRAG 的向量根本没地方放）
2. **G1 + G2**（没有它，图的读写会错，删文档会留下孤儿边）
3. **V2**（没有它，删实体时旧关系向量残留）

G3、V3 是性能与精度优化，可以后补；补齐前工作台用逐个读 + 默认检索参数，
功能正确但检索更慢。
