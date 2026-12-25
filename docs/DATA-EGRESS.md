# 数据外发接口

工作台为单机服务，但会向多个外部端点发送数据。本文说明各端点在**哪一步接收何种数据、
由哪项配置控制**，以及哪些流量不经过工作台。

用途：部署前的数据合规评估、出站网络策略（白名单）设计，以及判断停用某项功能能否
避免对应的外发。

---

## 1. 总览

| # | 出口 | 接收内容 | 触发时机 | 关闭方式 |
|---|---|---|---|---|
| 1 | **模型端点**（OpenAI 兼容） | 原文片段（提示词与切片正文） | AI 切分、问答对、图谱抽取、问答 | 停用对应功能 |
| 2 | **模型端点**（embedding） | 切片正文 | 入库写入向量、直接 embedding | 不执行入库 |
| 3 | **MinerU** | **整份原始文件** | 解析 PDF / Office / 图片 | 文本类文件不触发；或停用 MinerU 回退 |
| 4 | **存储网关**（rag-store） | 切分产物、向量、图节点与边 | 入库、删除、查询 | `STORAGE_BACKEND=direct` |
| 5 | **Milvus / MinIO / Neo4j 直连** | 同出口 4 | 同上，后端为 direct 时 | 无法关闭；需保证网络可达或停用对应功能 |
| 6 | **MinIO 预签名直传** | 对象字节 | 读取超过内联上限的对象 | 提高 `RAG_STORE_MAX_INLINE_KB` |
| 7 | **LightRAG → Milvus / Neo4j** | 向量、图谱 | LightRAG 入库与查询 | **不经过网关**，直连数据库 |

各端点地址均取自 `.env`：`AI_BASE_URL`（1、2）、`MINERU_URL`（3）、
`RAG_STORE_PUBLIC_URL` 或 host/port（4、6）、`MILVUS_URI` / `NEO4J_URI`（5、7）。

---

## 2. 出口 1：对话模型（原文片段）

### 2.1 AI 辅助切分

每次调用发送一个原文窗口。

```
system: 文档结构分析器。任务是找出文本中语义上适合断开的位置。……
user:   文档：《<文件名>》
        窗口 <n>/<total>（这是全文的一部分，仅用于判断断点；不要改写它）：

        """
        <原文窗口，window_chars 个字符>
        """

        输出格式：
        {"boundaries":[{"anchor":"...","title":"...","confidence":"high"}]}
```

| 发送内容 | 是否包含 |
|---|---|
| 文件名 | 是 |
| 原文窗口（默认 `AI_CHUNK_WINDOW_CHARS` 个字符） | 是 |
| 全文 | **否**，仅发送当前窗口 |
| 已切出的切片、页码、来源路径 | 否 |
| 文档 id、用户身份 | 否 |

调用次数约为全文长度与窗口大小之比。各次调用相互独立，模型不获取其他窗口的内容。

### 2.2 问答对生成

每个切片一次调用。

```
system: 你是文档问答对生成器。只依据给定的文本切片生成问答对。……
user:   文本切片（第 <n> 片，章节：<section>）：

        """
        <切片正文>
        """

        请生成至多 <pairs> 个问答对，输出：
        {"pairs":[{"question":"...","answer":"..."}]}
```

发送内容：切片正文、序号、章节标题（如有）。不发送文件名、全文与其他切片。

### 2.3 图谱实体抽取（LightRAG）

LightRAG 自己的抽取提示词，每次处理一批切片。

| 发送内容 | 说明 |
|---|---|
| 切片正文 | 是 |
| 文档标识（`file_path`，通常是文件名） | 是 |
| 实体/关系抽取指令（LightRAG 内置英文提示词） | 是 |

**成本与外发规模**：勾选 Neo4j 时每个切片至少触发一次调用，是本系统中规模最大的一类
外发。无需图谱时采用 `vectors` profile 可完全避免。

### 2.4 问答

```
system: <问答系统提示词>
history: 最近 20 轮 user/assistant 消息，每条截断到 8000 字符
user:   <用户问题> + <命中的切片正文>
```

发送内容：用户问题、多轮历史与检索到的切片正文。历史仅保留角色为 `user` / `assistant`
且内容非空的消息。

---

## 3. 出口 2：embedding 模型

```
POST /v1/embeddings  {model, input: [<切片正文>, ...]}
```

| 发送内容 | 是否包含 |
|---|---|
| 切片正文（批量） | 是 |
| 查询文本 | 是（问答时） |
| 元数据（页码、doc_id、文件名） | 否 |

embedding 请求仅包含待向量化的纯文本，不携带文档结构信息。

---

## 4. 出口 3：MinerU（整份原始文件）

```
POST <MINERU_URL>/file_parse   （或 /tasks 异步）
multipart: files=<原始文件字节>, filename=<文件名>
form: backend, effort, parse_method, lang_list, formula_enable, table_enable, ...
```

| 发送内容 | 是否包含 |
|---|---|
| **整个原始文件** | 是 |
| 原始文件名 | 是 |
| 解析参数（语言、是否识别公式与表格等） | 是 |
| 文档 id、其他文档 | 否 |

**触发条件**（`rag_core/parsing/convert.py:parse_document`）：

1. `.txt` / `.md` / `.markdown` / `.csv`：直接读取文本，**默认不发送**；
2. 其他扩展名：使用 MinerU（若可用）；
3. 显式勾选 MinerU 且该格式受支持：使用 MinerU，文本类格式亦如此；
4. MinerU 不可达或失败：按 `fallback` 回退 MarkItDown（本地解析，不再外发）。

**注意**：这是唯一发送**整份文件**的出口。若文件含敏感内容且不可交由第三方解析服务，
应仅使用文本类格式，或将 `fallback` 设为允许，使 MinerU 不可达时自动改用本地解析。

---

## 5. 出口 4：存储网关（rag-store）

网关接收的是**切分之后**的数据，不含原始文件（归档原件时除外）。

| 操作 | 发送内容 |
|---|---|
| 归档 | 原件字节（base64）+ 四个切分产物 + 文件名（object key） |
| 写向量 | 切片正文、向量（base64 float32）、页码、章节、标题、URL、doc_name、embedding 模型 |
| 读向量 | 查询向量、`top_k`、过滤条件 |
| 写图 | 实体 id、类型、描述、来源切片 id、文件路径；边的两端与描述 |
| 删除 | 文档 / 集合 / 节点 / 边的标识 |
| 健康检查 | 无业务数据 |

**不发送**：模型 API key、`.env` 的其他内容、其他文档的内容（每次请求仅针对一份文档或一次
查询）。

**审计**：网关自行记录每次请求；工作台另记一行 `storage_ops`（后端、操作、目标、字节数、
耗时、状态），两条路径均可查。

---

## 6. 出口 5：直连数据库（`STORAGE_BACKEND=direct`）

沿用同一端口层，适配器改为 SDK：Milvus（gRPC）、MinIO（S3）、Neo4j（Bolt）。发送内容与
出口 4 相同，但不经过网关，因此**不经网关的审计与权限检查**。凭证来自 `.env`
（`MILVUS_TOKEN`、`MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY`、`NEO4J_USERNAME` /
`NEO4J_PASSWORD`；Neo4j 的键名为 `NEO4J_USERNAME`，由 LightRAG 读取，并非 `NEO4J_USER`）。

也可仅将单个端口切回直连：

```bash
STORAGE_BACKEND=store
PORT_BACKENDS=graphs:direct      # 仅图谱直连，其余仍经网关
```

---

## 7. 出口 6：预签名直传（不经过网关）

读取超过 `RAG_STORE_MAX_INLINE_KB` 的对象时，网关返回 413 并给出预签名 URL；工作台随后
**直接向 MinIO 获取字节**。

```
工作台 ──413+presign──► 网关
工作台 ──GET 预签名 URL──► MinIO（字节不经过网关）
```

| 影响 | 说明 |
|---|---|
| 网关审计 | **不包含此次读取** |
| 网络策略 | 工作台须能访问 MinIO 的 9000 端口 |
| 工作台记录 | 自行写入一行 `storage_ops`（`operation=objects.get`，含实际字节数） |
| 避免方式 | 提高 `RAG_STORE_MAX_INLINE_KB`，使对象经内联读取 |

写入方向同理：超过内联上限的上传亦经预签名 PUT。

---

## 8. 出口 7：LightRAG 直连数据库

**LightRAG 的向量与图谱不经过存储网关**，而是按 `MILVUS_URI` / `NEO4J_URI` 直连。因此：

- 网关的权限与审计**不覆盖** LightRAG 的入库与查询；
- 同一份数据可经两条路径到达数据库（工作台 native 路径经网关，LightRAG 路径直连）；
- 网络策略上，工作台主机须能直连 Milvus 与 Neo4j。

工作台对 LightRAG 的审计采用事后核对（切片哈希、入库前后计数），而非逐请求审计。

---

## 9. 按场景汇总

### 9.1 只切分，不入库

```
外发：模型端点（使用 AI 切分或问答对时）；MinerU（解析 PDF 等时）
不外发：任何存储
```

切分不访问数据库与网关，因此可在存储完全不可用时执行。

### 9.2 只写向量（`vectors`）

```
外发：模型端点（embedding）；存储网关或 Milvus 直连
不外发：图谱抽取相关的 LLM 调用（由 skip_kg 跳过）
```

### 9.3 全量（`full`）

```
外发：embedding + 图谱抽取 LLM + 存储
```

### 9.4 只归档（`archive`）

```
外发：存储网关（对象写入）
不外发：模型端点（不向量化、不抽取）
```

### 9.5 问答

```
外发：embedding（查询向量）+ 对话模型（问题、历史、命中切片）
```

---

## 10. 外发相关的网络访问不可用时的行为

| 断开的端点 | 结果 |
|---|---|
| 模型端点 | AI 切分、问答对、入库（需向量或图谱）、问答均不可用；固定切分与本地解析仍可用 |
| MinerU | PDF / Office / 图片解析失败，或回退 MarkItDown；文本类文件不受影响 |
| 存储网关（`STORAGE_BACKEND=store`） | 入库、删除、向量查询不可用；切分不受影响 |
| 网关不可用但 `direct` 可用 | 入库继续，改经 SDK |
| Milvus / Neo4j | 对应的读写与图谱功能不可用 |

---

## 11. 可核对的事实

本文各表格的结论均可对照代码核对：

| 结论 | 位置 |
|---|---|
| AI 切分提示词仅含文件名与窗口 | `rag_split/ai_chunking.py` `SYSTEM_PROMPT` / `USER_TEMPLATE` |
| 问答对提示词仅含切片 | `rag_split/qa.py` `SYSTEM_PROMPT` / `USER_TEMPLATE` |
| embedding 仅发送文本 | `rag_core/model_registry.py` `embed` |
| MinerU 发送整份文件 | `rag_core/parsing/mineru_client.py` `_files` |
| MinerU 的触发规则 | `rag_core/parsing/convert.py` `parse_document` |
| 存储请求的字段 | `rag_storage/adapters/store/{objects,vectors,graphs}.py` |
| 预签名路径 | `rag_storage/adapters/store/objects.py` `_get_presigned` |
| LightRAG 直连 | `rag_ingest/lightrag/engine.py` 构造参数 |
| 审计记录 | `rag_storage/audit/storage_ops.py` |
