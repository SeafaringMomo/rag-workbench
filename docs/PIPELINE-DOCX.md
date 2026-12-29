# docx 数据链路：从原文到切片、问答对、向量与知识图谱

本文以 `.docx` 为例，逐段说明一个文档在这个工作台里经过的每一步：解析成文本、
切成片、生成问答对、向量化、写入 Milvus，以及 LightRAG 如何抽取实体关系并写入
Neo4j。文中所有路径都是仓库内的真实实现（五包结构：`rag_core` / `rag_storage` /
`rag_split` / `rag_ingest` / `rag_workbench`），行号以当前分支为准。

> 先说明一个容易误解的前提：**同一个文档只进一个引擎**。`engine`
> 设置（`ingest-model` 组）决定写哪一套：`native` 走工作台自己的字符切片 +
> `MILVUS_COLLECTION`，`lightrag` 走 LightRAG 的 token 切片 + 图谱索引。默认是
> `lightrag`，所以下文以它为主线；原生那条在 §5.1 单列，`engine=native` 时才走到。
> 切分页（`rag_split`，:8101 的 `/v1/*`）产出的切片是 LightRAG 的 **token**
> 切片，与 `lightrag` 这条入库路径对应。
> **原生引擎**（字符切片 + 工作台自己的 Milvus collection）的写入策略
> `char_chunk` 在 `rag_ingest/strategies/` 里注册。`ingest.strategy_for()` 按
> `ingest-model` 组的 `engine` 选择：`native` 时选 `char-chunk`（写
> `MILVUS_COLLECTION`），否则选 `lightrag-graph`。只在 LightRAG 入库的话，
> `MILVUS_COLLECTION` 不存在，原生检索会一直回「知识库中还没有可用的相关内容」。

```
                      ┌──────────────────────────────────────────────┐
 .docx ──upload──▶    │ POST /v1/jobs           (rag_split, :8101)    │
                      │   临时文件 → job 行 → split_pool             │
                      └───────────────┬──────────────────────────────┘
                                      ▼
                      ┌──────────────────────────────────────────────┐
                      │ rag_split/split.py  split_document           │
                      │  1 save_source        source.docx            │
                      │  2 parse_document     MinerU / MarkItDown    │
                      │  3 document_text()    markdown               │
                      │  4 chunk_document()   LightRAG token chunker │
                      │  5 save_chunkset      chunks.jsonl/.md/...    │
                      │  6 qa.generate         qa/qa.jsonl (可选)    │
                      └───────────────┬──────────────────────────────┘
                                      ▼   data/staging/<doc_id>/
                      ┌──────────────────────────────────────────────┐
                      │ POST /v1/jobs           (rag_ingest, :8102)   │
                      │  profile = full / vectors / graph / archive  │
                      └───────┬───────────────┬──────────────────────┘
                              ▼               ▼
                   MinIO                  LightRAG 引擎（引擎池）
                   documents/…            ├─ Milvus: chunks/entities/relationships
                   chunksets/…            └─ Neo4j : <workspace> 标签的节点与边
```

切分与入库分属两个进程：切分只写本地暂存与 `data/split.sqlite3`，不碰任何对象
存储；入库进程读暂存、写 MinIO / Milvus / Neo4j，并记 `data/ingest.sqlite3`。
中台（`rag_workbench`，:1579）不持有引擎，`/api/chat`、`/api/graph/*` 都是对
`rag_ingest` 的 `/v1` 转发。

---

## 1. 上传：一个文件变成一个 job

入口是 `rag_split` 的 `POST /v1/jobs`（`rag_split/routes.py`）：

1. 扩展名必须在 `ALLOWED_EXTENSIONS` 里，`.docx` 在其中。
2. 大小上限 `MAX_UPLOAD_MB=100`，超限直接 `413`。
3. 参数先校验，随后立刻写进本进程的账本 `data/split.sqlite3`：`jobs`
   （kind=`split`）、`job_items`（doc_id + 文件名）、`update_job(status="running")`。
4. 请求体落到 `settings.upload_dir` 下的临时文件，因为 `BackgroundTasks` 在响应
   返回后才执行，临时文件必须活到那时。
5. 响应只回 `{job_id, document_id, filename, chunker}`，前端据此轮询
   `GET /v1/jobs/{job_id}`。

`run_split_job`（`rag_split/jobs.py`）把实际工作提交到 `split_pool`
（`max_workers = CONVERSION_WORKERS`，默认 2）。选择线程池而不是直接
`BackgroundTasks`，是因为解析和模型调用都很慢，不该占住请求线程；池大小同时限制
了对 MinerU 和模型服务的并发。

**这一步不碰任何数据库和对象存储**——这是刻意的：切分页在 Milvus / Neo4j /
MinIO 全部宕机时仍然可用（`rag_split/split.py` 模块文档）。唯一的写是本进程的
`split.sqlite3`。

---

## 2. 解析：docx → 统一文档

`split_document`（`rag_split/split.py:60`）先调用
`staging.save_source(doc_id, filename, raw)`（`rag_core/shared/staging.py:100`），
把原件存成 `data/staging/<doc_id>/source.docx`。

然后 `parse_document`（`rag_core/parsing/convert.py:25`）按固定顺序路由：

| 顺序 | 条件 | 转换器 |
|---|---|---|
| 1 | 扩展名属于纯文本集合（`.txt/.md/.markdown/.csv/.json/.log`）且未强制 MinerU | 本地解码（`document_parser.parse_text_file`） |
| 2 | 配置了 `MINERU_URL` 且扩展名在 `MINERU_EXTENSIONS ∩ MINERU_NATIVE_EXTENSIONS` 里；或页面勾选了“使用 MinerU”且扩展名在 MinerU 支持范围内 | MinerU（`mineru_client.parse_with_mineru`） |
| 3 | MinerU 失败且 `MINERU_FALLBACK_TO_MARKITDOWN=true` | MarkItDown |
| 4 | MarkItDown 也失败、且是纯文本扩展名 | 本地解码兜底 |

`.docx` 不在纯文本集合里，但在 `MINERU_NATIVE_EXTENSIONS`
（`rag_core/parsing/mineru_client.py`）之中；本机 `.env` 已配置 `MINERU_URL` 且
`MINERU_EXTENSIONS` 含 `.docx`，所以默认路径就是 **MinerU**。MinerU 不可达时自动
降级为 MarkItDown，结果里的 `source.converter` 记录真正用了哪一个，界面据此显示
“已通过 mineru 解析”或“本地解析”。

MinerU 客户端（`rag_core/parsing/mineru_client.py`）在 `MINERU_ASYNC=true` 时走
`POST /tasks` + 轮询，而不是长期占住一个 HTTP 连接；轮询期间通过
`progress(...)` 把队列位置报给 `job_steps`。

### 统一文档 schema

所有转换器产出同一结构（`rag_core/parsing/document_parser.py` 模块文档）：

```json
{
  "schema": "rag.document",
  "schema_version": "1.0",
  "source":   {"filename", "ext", "sha256", "bytes", "converter", "converter_version", "parsed_at"},
  "metadata": {"page_count", "block_count", "char_count", "image_count"},
  "pages":    [{"page_idx": 0, "blocks": [{"type": "text|title|table|image|equation|list|code", "text": "...", "level": 1, "bbox": [...]}]}],
  "images":   [{"name", "object_key" | "data_uri"}],
  "markdown": "..."
}
```

- `markdown` 是**唯一**喂给切分器的文本（`document_parser.document_text:125`）。
- `pages/blocks` 保留版面，用于事后恢复页码和章节标题（引用要用）。
- MinerU 的原始产物：页面勾选“使用 MinerU”且实际由 MinerU 解析时，
  `_capture_mineru`（`rag_split/split.py`）把 MinerU 自己返回的材料存到
  `data/staging/<doc_id>/parse/`，可下载，但**从不作为索引输入**。产物是
  `markdown.md`、`content_list.json`、`middle.json`、`model_output.json`，以及
  `images/`。后两者是 MinerU 版面/模型 JSON，请求时由
  `return_middle_json` / `return_model_output` 索取，只为让下载件与该服务自带 UI
  的导出可比；某个 MinerU 版本不返回它们时，对应的文件不写入，下载仍正常。

解析成功后 `job_steps` 记一行 `parse=completed`，消息里带字符数。

---

## 3. 文本 → 切片

### 3.1 入口与归一化

`split_document` 取 `document_text(document)`，空文本直接失败
（`rag_split/split.py:60` 起）。

**固定切分前有一次归一化**：`chunk_document` 走 LightRAG 路径时先对文本调用
`chunking.lightrag_text(text)`（`rag_core/chunkers/token.py:63`），即 LightRAG
自己的 `strip_control_characters` 再加 `strip()`，然后才交给 token 切分器。

**为什么要归一化**：LightRAG 在入队前会做同样的清洗，如果工作台用未清洗的文本
切分，切片边界会和索引里的边界错位，用户下载的切片就不再是索引里的切片。

**AI 切分不做这层归一化**：`ai_chunking.split_semantic`（`rag_split/ai_chunking.py`）
直接在 `document_text(document)` 的原文上定位字符偏移，切片是原文子串。落盘的
`text.txt` 仍然写归一化后的文本（`stored_text = chunking.lightrag_text(text)`），
所以对含控制字符的文档，AI 切片的 offset 与 `text.txt` 可能差几个字符；`chunks.jsonl`
里的正文本身不受影响，入索引时也是整片注入的。

### 3.2 两种切分器

| 切分器 | 单位 | 实现 | 用于 |
|---|---|---|---|
| 固定切分 `fixed` | **token** | LightRAG `chunking_by_fixed_token` + `TiktokenTokenizer`（`rag_core/chunkers/token.py`） | 切分页默认 |
| AI 语义切分 `ai` | 字符（上限） | `rag_split/ai_chunking.py` | 切分页可选 |

切分页调用的是 `chunk_document("lightrag", document, size, overlap, method=...)`
（`rag_core/chunkers/document.py:22`），所以即使选“固定切分”，用的也是 LightRAG
的 token 切分器，而不是工作台的字符切分器（`rag_core/chunkers/char.py`，供
`engine=native` 的原生引擎使用）。默认 `size=1200`、`overlap=100`
（`LIGHTRAG_CHUNK_TOKEN_SIZE` / `LIGHTRAG_CHUNK_OVERLAP_SIZE`）。

`validate_limits`（`rag_split/split.py:40`）在读取文件前就拒绝非法值：token 切分
的下限是 LightRAG 硬性要求的 **64**，上限 20000，且 `overlap < size`。

AI 切分的机制值得单独说，因为它决定了“模型永远进不了索引”：

1. 按段落对齐切出**窗口**（`ai_chunking.make_windows`，默认 3000 字符，
   窗口间重叠一个段落），窗口只是给模型看的上下文，不是切片。
2. 模型返回若干 **anchor**——prompt 要求给出新段落开头的连续 12–20 个字符，必须是
   原文逐字片段；服务端接受 8–80 字符（`MIN_ANCHOR_CHARS` / `MAX_ANCHOR_CHARS`），
   过短无法唯一定位，过长容易跨窗口。
3. 服务端用 `str.find` 在原文里定位 anchor，换算成绝对偏移；找不到的 anchor
   被丢弃并计入 `manifest.dropped_anchors`，**绝不猜位置**。
4. 切片体始终是原文的子串，因此模型幻觉不可能进入索引。
5. 整个窗口失败时，只有在 `AI_CHUNK_FALLBACK_FIXED=true` 时才回退固定切分，
   并在 `manifest.fallback` 里记录。
6. 切开后再做一次收尾：短于 `AI_CHUNK_MIN_CHARS`（默认 200 字符）的切片并入
   相邻切片，只要合并后不超过 `AI_CHUNK_MAX_CHARS`（默认 1500）——否则一个小标题
   会单独成为一片。

### 3.3 `Chunk` 结构

```python
@dataclass(frozen=True)
class Chunk:          # rag_core/shared/chunks.py:20
    index: int
    content: str
    tokens: int | None
    page: int | None
    section: str | None
    start: int | None
    end: int | None
```

`page` / `section` 由 `document_parser.chunk_provenance(document, contents)`
（`rag_core/parsing/document_parser.py`）恢复：把每个切片在扁平文本里定位，看它
起点落在哪个 page 的区间，并取它之前最近的 `title` block 作为章节。没有页码信息
的解析器给出 `None`，引用就只显示章节或纯文本。

### 3.4 暂存布局

`staging.save_chunkset`（`rag_core/shared/staging.py:146`）写四件套：

```
data/staging/<doc_id>/
    source.docx       原件（下载包会带上）
    chunks.jsonl      程序用：每行一个 Chunk.as_dict()
    chunks.md         人读用：每片前一行 HTML 注释标记边界
    text.txt          切分器实际消费的文本（归一化后）
    manifest.json     切分器、单位、上限、片数、token 总数、模型、解析器
    qa/               问答对（可选，见下一节）
    parse/            MinerU 原始产物（可选）
```

`chunks.jsonl` 每行的字段（`Chunk.as_dict()`，`rag_core/shared/chunks.py`）：

| 字段 | 含义 |
|---|---|
| `index` | 片序号，0 起 |
| `content` | 片正文 |
| `tokens` | token 数（字符切分下为 `null`） |
| `page` / `section` | 溯源：页码与章节标题 |
| `id` | `<full_doc_id>-chunk-<index，3 位>`，与 LightRAG 自己的切片命名同形 |
| `chunk_order_index` | 与 `index` 相同的顺序号，用 LightRAG 的字段名 |
| `file_path` | 原始文件名，引用时要显示的那个 |
| `full_doc_id` | 文档 id；图谱里的 `source_id` 指向它 |

后四个由 `staging.name_chunks()` 在**写入时**补上——切分器产片时还不知道文档 id
和文件名。与 LightRAG 导出对齐的意义在于：下载件能直接与该工具的输出对照，引用里
的切片 id 两边都解析得到。

`manifest.json` 的关键字段（`staging.build_manifest:119`）：

| 字段 | 含义 |
|---|---|
| `engine` | 固定为 `lightrag`（切分页只产 token 切片） |
| `chunker` | `fixed` 或 `llm_semantic`（写实际生产者，不是界面模式） |
| `chunk_unit` | `token` |
| `chunk_size` / `chunk_overlap` | token 数 |
| `chunk_count` / `chars` / `tokens` | 统计 |
| `embedding_model` | 生成向量时用的模型 |
| `parse_engine` | `mineru` 或 `local` |
| `llm_calls` / `dropped_anchors` / `fallback` | 仅 AI 切分 |

`chunks.md` 用 HTML 注释而不是标题分隔，这样切片正文里自带 Markdown 标题也不会
干扰解析（`rag_core/shared/chunks.py:46` `render_markdown`）。

最后更新本进程 `data/split.sqlite3` 的 `documents` 行：`status='chunked'`、
`chunks=片数`、`chunker`、`parse_engine`、`engine='lightrag'`、`qa_pairs`
（`rag_split/split.py` 内）。

---

## 4. 切片 → 问答对

问答对是**可选的独立产物**，由 `qa.generate_for_document`
（`rag_split/qa.py`）生成，写 `data/staging/<doc_id>/qa/qa.jsonl`。

### 4.1 一次模型调用换一片

每片一次 `registry.chat(..., task="qa", response_format={"type":"json_object"})`
调用，prompt 见 `rag_split/qa.py`：

- system：只依据给定切片、问题必须能仅凭该切片回答、答案要具体、问题不重复、
  只输出 JSON。
- user：`文本切片（第 N 片，章节）+ 原文 + 生成至多 K 对`，要求输出
  `{"pairs":[{"question":...,"answer":...}]}`。

并发度 `QA_WORKERS`（默认 3）；单片失败只记录该片索引，不中断整批
（`run.failed_chunks`），因为问答对是附加物，不该毁掉一份可用的切片集。

### 4.2 数量与质量的约束

| 约束 | 值 | 原因 |
|---|---|---|
| 每片上限 | `QA_PAIRS_PER_CHUNK=3`，硬上限 `QA_MAX_PAIRS_PER_CHUNK=10` | 请求越界在路由层 `422` |
| 短切片降额 | 正文 < 200 字符只问 1 对 | 强行要 3 对只会逼模型编造 |
| 问题长度 | 4–300 字符 | 中文“第一个问题？”6 字即成立 |
| 答案长度 | ≥ 8 字符 | 过滤空壳答案 |
| 拒答前缀 | “无法回答/资料不足/未提及/…” | 这些是拒答，不是答案 |
| 去重 | `normalise_question` 去空白、标点、大小写后比较 | 相邻切片常生成同一问题 |

解析器会依次尝试 `json.loads` → 修复后的 JSON → 截取第一个 JSON 对象，全部失败
则返回空列表，而不是抛异常（`qa.parse_pairs`）。

### 4.3 落盘格式

```jsonl
{"id":"<doc_id>-<chunk_index>-<n>","doc_id":"…","filename":"…","chunk_index":0,
 "page":0,"section":"报销制度","question":"…","answer":"…","model":"…","created_at":"…"}
```

`<n>` 是该文档已生成问答对的流水号（`len(run.pairs)`），不是片内序号；同一片
生成两对时两行的 `id` 不同、`chunk_index` 相同（`rag_split/qa.py`）。

同目录 `qa/manifest.json` 记录模型、每片上限、对数、调用数、失败切片，以及
`status`（`ok` / `failed` / `empty`）。
下载走 `rag_split` 的 `GET /v1/documents/{doc_id}/qa.zip`：有问答对时包含
`qa.jsonl`（程序用）、`qa.csv`（人工复核）、`manifest.json`（溯源）；一对都没有时
只带 `manifest.json` 和一份说明原因的 `README.txt`。

**没有问答对时不写 `qa.jsonl`。** 一次调用都没成功、或模型把每一对都写成拒答，
结果是 0 对——此时既不创建 `qa.jsonl`，也删掉上一轮遗留的那份（否则 manifest 的
`pairs: 0` 会和它旁边有内容的文件自相矛盾）。这样的下载只带 `manifest.json` 和一份
`README.txt`，说明是"调用失败"还是"回答被拒"，免得用户拿到一个空文件以为导出坏了。

> **诚实说明**：问答对目前**不参与检索**。它们不会被写进 Milvus，也不会进
> LightRAG。它们是评估/微调用的导出物，检索用的是下面两节的切片与向量。

---

## 5. 向量化与写入 Milvus

两条引擎线的向量化完全不同，必须分开看。默认 `engine=lightrag`，所以
`lightrag` 那条是主线；把 `engine` 设为 `native` 才走到 §5.1 这条。

### 5.1 原生引擎（`engine=native`）

原生写入策略是 `rag_ingest/strategies/char_chunk.py` 里的 `char_chunk`，经
`rag_ingest/embedding.py:insert_chunks` 写工作台自己的 Milvus collection。它在
`strategies/` 注册表里可见，`ingest.strategy_for()`（`rag_ingest/ingest.py`）在
`engine=native` 时选中它；默认的 `engine=lightrag` 选 `lightrag-graph`。

它做的步骤（阅读代码时对照）：

1. **嵌入**：`registry.embed(chunks, embedding_model)` 一次批量调用 OpenAI 兼容
   的 embeddings 接口（`rag_core/model_registry.py`）。返回条数必须与输入一致；
   同一批向量的维度必须唯一，否则报错。
2. **维度校验**：若配置了 `EMBEDDING_DIMENSION` 且与模型返回不一致，报错而不是
   静默写入（`rag_ingest/embedding.py:47` 起）。
3. **写入**：`insert_chunks` 构造 `VectorRow`，经存储端口
   `runtime().vectors().upsert(collection_name, doc_id, rows, replace=...)` 写入——
   **不直连 SDK**，走 `rag_storage` 的端口层。
4. **行结构**（`VectorRow`，`rag_storage/ports/vectors.py`）：`content`（正文）、
   `vector`（float32）、`page`、`section`、`title`、`url`、`doc_name`、
   `embedding_model`。
5. **集合**：`settings.collection`（`MILVUS_COLLECTION`，默认 `tmp_documents`），
   由 `ensure_collection`（`rag_ingest/embedding.py:12`）先建表并建 `AUTOINDEX`
   （`COSINE`）再写入。
6. **替换语义**：`replace=True` 先 upsert 新行，再删除
   `doc_id == X and chunk_index >= len(new)` 的旧行，避免重切后残留尾巴。

> 注：旧版文档写的 `apptest_collection` 与 `clients/vector_store.py`、
> `documents.py:489` 等都是**旧单体**的名字；当前默认集合是 `tmp_documents`，
> 写入走端口层，上传/转换线本身已随 D 清单删除。

### 5.2 LightRAG 引擎（唯一可达的入库路径）

LightRAG 自己嵌入、自己写库，工作台只提供模型函数：

- `rag_ingest/lightrag/bridge.py:make_embedding_func`（`:85`）包装
  `registry.embed`，返回一个 `EmbeddingFunc`，声明 `embedding_dim`（未配置时启动
  时探测一次）和 `max_token_size=8192`。
- 维度不一致时桥接层直接抛错，而不是让 Milvus 报偏移错误。

LightRAG 在 Milvus 里维护**三个向量集合**（外加本地 JSON 的 doc_status）：

| 集合 | 存什么 |
|---|---|
| `<ws>_chunks_<model>_<dim>d` | 切片正文向量 |
| `<ws>_entities_<model>_<dim>d` | 实体名 + 描述向量 |
| `<ws>_relationships_<model>_<dim>d` | 关系描述向量 |

集合名由 `rag_core/engines.py:lightrag_collection` 拼：`<workspace>_<namespace>_<model>_<dim>d`。
本机实际值（`LIGHTRAG_WORKSPACE=lightrag`、`bge-m3`、1024 维）：
`lightrag_chunks_bge_m3_1024d`、`lightrag_entities_bge_m3_1024d`、
`lightrag_relationships_bge_m3_1024d`。

LightRAG 为不同命名空间建不同 schema（`LightRAG/lightrag/kg/milvus_impl.py`）：

- 公共：`id`(VARCHAR 主键)、`vector`(FLOAT_VECTOR)、`created_at`(INT64)
- chunks：`full_doc_id`、`content`、`file_path`
- entities：`entity_name`、`content`、`source_id`、`file_path`
- relationships：`src_id`、`tgt_id`、`content`、`source_id`、`file_path`

**预切分如何保证一致**：两条路不同，容易混淆。

- **固定切分**：入库时不注入切片。LightRAG 用**同一个** token 切分器、同一份
  归一化文本（`staging.load_text`）、同一组 `size/overlap`（来自 manifest 的
  `chunk_size`/`chunk_overlap`）再切一次，结果是确定性的同一套边界。这条路径走
  LightRAG 的默认 `"F"` 策略。
- **AI 切分**：模型给的边界无法复现，所以必须注入。工作台用 LightRAG 的 `C` 策略：

  1. `rag_ingest/lightrag/engine.py:_insert_prechunked`（`:237`）把切片按“原文
     归一化文本的 sha256”注册进 `_prechunked`。
  2. `chunking_func` 闭包查到这个 key 就返回注册的切片；查不到就退回 LightRAG
     自己的 token 切分，因此对并发文档透明（`_make_chunking_func`，`:266`）。
  3. 入队 `process_options="C"`（跳过图谱时 `"C!"`），处理完立即注销。

`ingest._write_targets`（`rag_ingest/ingest.py`）的 `prechunked=` 只在
`manifest["chunker"] == "llm_semantic"` 时非空，就是这个道理。

`chunking_func` 必须是闭包而不是绑定方法：LightRAG 构造时会
`asdict(self)` 深拷贝字段，绑定方法会把引擎的 `threading.Lock` 一起拷进去，
报 `cannot pickle '_thread.lock' object`。

### 5.3 两条线的对照

| | 原生（`char_chunk`） | LightRAG（唯一可达） |
|---|---|---|
| 切分单位 | 字符（`CHUNK_SIZE=900`/`CHUNK_OVERLAP=120`） | token（`1200`/`100`） |
| 嵌入调用方 | 工作台 `registry.embed` | LightRAG 经桥接调用 `registry.embed` |
| 写入调用方 | 工作台 `insert_chunks` → 存储端口层 | LightRAG 的 `MilvusVectorDBStorage`（直连 SDK） |
| 集合 | `MILVUS_COLLECTION`（默认 `tmp_documents`） | `<ws>_<namespace>_<model>_<dim>d` |
| 图谱 | 无 | 有 |
| HTTP 可达 | 是（`engine=native` 时） | 是 |

> **为什么界面上还没有 `engine` 选择器**：`engine` 已经真正决定写哪套存储——
> `strategy_for()` 在 `native` 时选 `char-chunk`，否则选 `lightrag-graph`。目前
> 入库页的 `ingest-model` 组只展示对话模型与嵌入模型，把 `engine` 暴露到界面上是
> 待做的 UI 工作，不再是"开关不生效"的问题。

---

## 6. LightRAG：切片 → 知识图谱 → Neo4j

### 6.1 抽取：逐片一次或多轮 LLM 调用

切片进入 LightRAG 的文档处理流水线后，对**每个切片**调用一次实体抽取
（`MAX_GLEANING` 默认 1，即最多一轮补充抽取）。抽取用的是工作台的聊天模型，
经 `rag_ingest/lightrag/bridge.py:make_llm_func`（`:57`）包装，`task="lightrag"`，
会计入用量账本。

模型被要求输出 JSON（`LightRAG/lightrag/prompt.py`）：

```json
{
  "entities": [
    {"name": "住宿费", "type": "费用科目", "description": "出差住宿可报销的费用"}
  ],
  "relationships": [
    {"source": "住宿费", "target": "一线城市", "keywords": "上限,标准",
     "description": "一线城市住宿费每晚不超过 600 元"}
  ]
}
```

限制：单次响应最多 100 条记录、40 个实体（`DEFAULT_MAX_EXTRACTION_RECORDS` /
`DEFAULT_MAX_EXTRACTION_ENTITIES`），超出会被截断；`skip_kg=True`（入库时只勾
Milvus）会跳过整个抽取阶段。

LightRAG 还会把实体和关系的描述做成向量写进上面两个 `entities` /
`relationships` 集合，这是“局部/全局”检索能工作的基础。

### 6.2 合并与写入 Neo4j

节点（`LightRAG/lightrag/operate.py`）：

```python
node_data = dict(entity_id=…, entity_type=…, description=…,
                 source_id=…,          # 取自哪些切片
                 file_path=…,          # 原始文件名，引用要用
                 created_at=…)
```

写入（`LightRAG/lightrag/kg/neo4j_impl.py`）：

```cypher
MERGE (n:`<workspace>` {entity_id: $entity_id})
SET n += $properties
```

- 标签就是工作区名（`LIGHTRAG_WORKSPACE=lightrag`；空则 `base`），因此图谱索引
  与其它系统隔离。
- 同一实体在多个切片出现时，描述会被合并/摘要
  （`_handle_entity_relation_summary`），`source_id` 累积为该实体的切片列表。
- 实体标签名做了反引号转义（`` ` `` 双写），防止工作区名注入 Cypher；其余值
  一律走参数绑定。

关系：

```cypher
MATCH (source:`<workspace>` {entity_id: $src})
MATCH (target:`<workspace>` {entity_id: $tgt})
MERGE (source)-[r:DIRECTED]-(target)
SET r += $properties
```

边属性：`weight`（默认 1.0，等于为该关系提供证据的**不同切片数**——同一对实体
被新切片再次提到时加 1，重复处理同一片不会重复累加）、`description`、
`keywords`、`source_id`、`file_path`、`timestamp`。注意 `MERGE` 是**无向**写法，
即 A→B 与 B→A 是同一条边，避免重复边。

Neo4j 数据库由 `NEO4J_DATABASE` 决定（本机 `neo4j`）；LightRAG 在连接时若数据库
不存在会尝试创建，Community 版无法创建则回退到默认库并在日志里说明。

### 6.3 另外两个“存储”

- **doc_status**：默认 `JsonDocStatusStorage`，落在引擎工作目录下再按 LightRAG 的
  workspace 分一层：
  `data/lightrag/<profile>/<milvus_db>/<neo4j_db>/<pool_workspace>/<lightrag_workspace>/kv_store_doc_status.json`。
  前者来自池键（`ingest._dir_name`，空值写 `default`/`base`），后者来自
  `LIGHTRAG_WORKSPACE`（本机即 `lightrag`），所以实机路径形如
  `data/lightrag/full/apptest_database/neo4j/lightrag/lightrag/kv_store_doc_status.json`。
  它记录每个文档处理到了哪一步（`pending/processing/processed/failed`），不是
  Milvus 也不是 Neo4j，而是本地 JSON；同目录遗留的 `base/` 是早期未设 workspace
  时留下的。
- **KV 文件**：全文、切片、实体、关系、LLM 缓存同样落在该目录
  （`kv_store_*.json`、`kv_store_llm_response_cache.json`）。工作目录按
  `(profile, milvus_database, neo4j_database, workspace)` 分目录（`_dir_name`
  `/`→`_`），保证不同配置的引擎互不污染；这也是查询与写入必须共用同一个引擎实例
  的原因。

### 6.4 读回图谱

图谱页三个接口都走**同一个池化引擎**：中台的 `/api/graph/*` 是 HTTP 转发，落到
`rag_ingest` 的 `/v1/graph/*`（`rag_ingest/routes.py`），后者经
`lightrag_engine.get_engine()` → `ingest.query_engine()` 拿到同一实例：

| 中台转发（`/api/graph/…`） | `rag_ingest` 的 `/v1/graph/…` | 底层 | 用途 |
|---|---|---|---|
| `POST /api/graph/labels/popular` | `/v1/graph/labels/popular` | `graph_storage.get_popular_labels` | 按度排序的实体名 |
| `POST /api/graph/labels/search` | `/v1/graph/labels/search` | `graph_storage.search_labels` | 模糊找实体 |
| `POST /api/graph/subgraph` | `/v1/graph/subgraph` | `rag.get_knowledge_graph(node_label, max_depth, max_nodes)` | 子图，`*` 表示全图 |

返回前统一归一化成 `{nodes:[{id,label,type,properties}], edges:[{id,source,target,
description,keywords,weight}], truncated}`，前端不依赖 LightRAG 的内部对象。

> 图谱读取**不经过任何存储客户端**：LightRAG 直接用 `NEO4J_URI` 连接。

---

## 7. 入库编排：三个开关变成四种 profile

`rag_ingest/ingest.py` 把 MinIO / Milvus / Neo4j 三个勾选映射成 profile：

| 勾选 | profile | 向量库 | 图库 | 可检索 |
|---|---|---|---|---|
| Milvus + Neo4j（MinIO 可选） | `full` | Milvus | Neo4j | 是 |
| Milvus | `vectors` | Milvus | 不抽取（`skip_kg`，图存储配成 NetworkX 但从不写入） | 是 |
| Neo4j（无 Milvus） | `graph` | Noop（不存向量） | Neo4j | 否 |
| 只选 MinIO | `archive` | — | — | 否 |

`plan()`（`rag_ingest/ingest.py`）只看 `milvus` / `neo4j` 两个开关决定 profile；
MinIO 只决定原件与切片包是否归档。

`_write_targets`（`rag_ingest/ingest.py`）的顺序：

1. `_archive`：原件 → `documents/<doc_id>/<原文件名>`；四件套 →
   `chunksets/<doc_id>/…`，全部写入**该引擎的 bucket**（LightRAG 是
   `apptest-bucket-lightrag`，见 `rag_core/engines.py:lightrag_bucket`；写前会
   确保 bucket 存在）。
2. 标记 `milvus` / `neo4j` 两个步骤为 `processing`。
3. 从引擎池取引擎，`rag_ingest/lightrag/ingest.py:index_document_lightrag`（`:39`）：
   AI 切片按 `C` 策略注入，固定切片按 `F` 策略重切 → 抽取 → 写 Milvus + Neo4j。
4. 成功：`milvus` / `neo4j` / `lightrag` 三步置 `completed`；
   `_mark_ready`（`rag_ingest/ingest.py`）**upsert** 一行到本进程
   `data/ingest.sqlite3` 的 `documents` 表（`status='ready'`、profile、数据库名、
   集合名、`embedding_model`）。这一行既是去重依据（`/v1/documents` 据此把已写
   文档从待入库列表里剔除），也是删除时定位引擎的依据。
5. 失败：失败记在**正在执行的那一步**（`lightrag`），文档行与 job item 都置
   `failed`，作业汇总按失败条数给出 `failed`/`partial`。

引擎是按 `(milvus_database, neo4j_database, workspace, model_pair)` 缓存的 LRU
（`LIGHTRAG_ENGINE_POOL_SIZE=6`，`rag_ingest/strategies/engine_cache.EngineCache`）。
构造 LightRAG 时它会读 `MILVUS_DB_NAME`/`NEO4J_DATABASE`/`*_WORKSPACE` 环境变量，
因此构造过程由全局锁串行化，构造前后保存/恢复环境。
`MILVUS_DATABASE=apptest-database` 这种含连字符的名字会先被清洗成
`apptest_database`（`rag_ingest/ingest.py` 里 `Targets.resolved_*`），与原生路径的
清洗保持一致——否则同一个目标会产生两个引擎。

---

## 8. 存储对照总表

| 产物 | 位置 | 键 / 集合名 | 读它的代码 |
|---|---|---|---|
| 原件 | MinIO（引擎 bucket） | `documents/<doc_id>/<原文件名>` | `_archive` |
| 切片四件套 | MinIO（引擎 bucket） | `chunksets/<doc_id>/{chunks.jsonl,chunks.md,text.txt,manifest.json}` | `_archive` |
| 本地暂存 | `data/staging/<doc_id>/` | 同上 + `source.docx`、`qa/`、`parse/` | `rag_core/shared/staging.py` |
| 原生向量（`engine=native`） | Milvus `MILVUS_COLLECTION`（默认 `tmp_documents`） | `id=<doc_id>-<i>` | `rag_ingest/embedding.py:insert_chunks` |
| LightRAG 切片向量 | Milvus `<ws>_chunks_<model>_<dim>d` | LightRAG 生成 | LightRAG 检索 |
| 实体 / 关系向量 | Milvus `<ws>_entities_*` / `<ws>_relationships_*` | 同上 | LightRAG 检索 |
| 图谱 | Neo4j `(:lightrag)` 节点、`DIRECTED` 边 | `entity_id` | `rag_ingest` 的 `/v1/graph/*` |
| 文档处理状态 | `data/lightrag/<profile>/<milvus_db>/<neo4j_db>/<pool_ws>/<lightrag_ws>/kv_store_doc_status.json` | 本地 JSON | `engine.document_status` |
| 切分文档行 | `data/split.sqlite3` 的 `documents` | — | `rag_split` |
| 入库文档行 | `data/ingest.sqlite3` 的 `documents` | — | `rag_ingest` |
| 问答对 | `data/staging/<doc_id>/qa/qa.jsonl` | — | `rag_split` 的 `/v1/documents/{id}/qa` |
| 作业进度 | 各进程自己的账本（`split.sqlite3`/`ingest.sqlite3`，中台作业在 `usage.sqlite3`）的 `jobs/job_items/job_steps` | — | 中台 `/api/jobs` 合并三处 |
| 模型用量 | `data/usage.sqlite3` 的 `usage` | — | `/api/usage`（合并三处） |

整个仓库只有一个共享目录：`data/staging/<doc_id>/`。三个进程各写各的账本，
`/api/jobs` 与 `/api/usage` 在中台把三处合并；某个服务没应答时归到
`X-Unavailable-Services` 头，页面显示非阻断提示而不是空页。

---

## 9. 幂等、重复与删除

- **重复上传**：LightRAG 在入队时做两道判重——同一 `file_path`（NFC 归一化后的
  文件名）与同一 `content_hash` 都算重复，命中后记 `duplicate_kind` 并跳过抽取
  （日志 “Duplicate document detected”，`LightRAG/lightrag/pipeline.py`）。
  所以同名不同内容、或不同名同内容都不会重复建立索引；工作台自己不额外去重，
  split 文档行仍是每次上传一条。
- **重复入库**：`rag_ingest` 用两重机制挡住重复——(a) `_in_flight()` 查本进程
  `ingest.sqlite3` 里 `running`/`queued` 的 job item，命中则 `POST /v1/jobs` 返回
  `409`；(b) 写完的文档在 `documents` 里是 `status='ready'`，`/v1/documents` 的待
  入库列表据此把它剔除，所以它不会再出现在可提交清单里。原生策略 `char_chunk`
  用 `replace=False`（重复写会翻倍），这正是不靠单层去重的原因。
- **重新切分**：切分页删除后重传最干净。**没有** `POST /api/documents/{id}/reindex`
  之类的接口——旧的 reindex 随 D 清单一起删除了。
- **删除顺序**（`rag_ingest` 的 `DELETE /v1/documents/{id}` → `ingest.delete_document`）：
  先从 `ingest.sqlite3` 的 `documents` 行读出 `ingest_profile` / 数据库名，据此让
  引擎 `adelete_by_doc_id` 移除该文档的切片、实体贡献与图谱边，再删本地暂存，最后
  删 `documents` 行。没有文档行（只暂存、从未写入）时仍清暂存。引擎删除失败只记
  日志、不阻塞——原件与暂存仍然可删，索引残留可以靠再次删除或重建清理。
- **`graph` profile 的文档不可检索**：它刻意不写向量（`NoopVectorDBStorage`），
  只写图谱。`/v1/targets` 对每个 profile 返回 `retrievable`，`graph` 为 `false`；
  入库页在选择该组合时会显示“只写图谱，不支持向量检索（可后续补建向量）”。

---

## 10. 一条 docx 的实机验证序列

前提：切分服务 `:8101`、入库服务 `:8102` 都在跑（`AUTO_START_SERVICES=true` 时
由中台拉起），Milvus / MinIO / Neo4j 可达。

```bash
# 1) 切分（打到切分服务 :8101；替换为真实文件名）
curl -s -X POST http://127.0.0.1:8101/v1/jobs \
  -F "file=@报告.docx;type=application/vnd.openxmlformats-officedocument.wordprocessingml.document" \
  -F "chunker=fixed" -F "chunk_size=1200" -F "chunk_overlap=100" -F "qa_pairs=3"

# 2) 轮询作业（切分服务的账本）
curl -s http://127.0.0.1:8101/v1/jobs/<job_id>

# 3) 查看切片与清单（切分服务）
curl -s "http://127.0.0.1:8101/v1/documents/<doc_id>/chunks?limit=5"

# 4) 入库（打到入库服务 :8102；三目标全开 = full）
curl -s -X POST http://127.0.0.1:8102/v1/jobs \
  -H "Content-Type: application/json" \
  -d '{"doc_ids":["<doc_id>"],"targets":{"minio":{"enabled":true},"milvus":{"enabled":true},"neo4j":{"enabled":true}}}'

# 5) 检索（可走中台的 /api/chat，它转发到入库服务；也可直接打 :8102/v1/query）
curl -s -X POST http://127.0.0.1:1579/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"……","engine":"lightrag"}'

# 6) 看图谱（中台转发到入库服务的 /v1/graph/subgraph）
curl -s -X POST "http://127.0.0.1:1579/api/graph/subgraph?label=*&max_depth=2&max_nodes=50"
```

> 端口：中台默认 `1579`（`PORT`），切分 `8101`，入库 `8102`。旧文档里的 `:8000`
> 与 `/api/split/*`、`/api/ingest/*` 都是旧单体的入口，已删除。

判断成功的标志：

- 切分作业的 `job_steps` 全部 `completed`；入库作业的 `staging/minio/milvus/
  neo4j/lightrag` 步骤全为 `completed`，不再有停在 `processing` 的步骤。
- MinIO 的 LightRAG bucket 里出现 `documents/<id>/<原文件名>` 与
  `chunksets/<id>/` 四件套，且对象名就是中文原名。
- Milvus 的 `lightrag_chunks_bge_m3_1024d` 行数增加。
- Neo4j 出现 `(:lightrag)` 节点与 `DIRECTED` 边。
- `/api/chat` 的 `sources` 里 `doc_name` 是原始文件名。
- `GET :8102/v1/documents` 里该文档消失（它已是 `ready`）。

---

## 11. 常见误解澄清

1. **“切分页的固定切分 = 字符切分”**：不是。切分页只有 token 切分；字符切分只在
   原生引擎 `char_chunk` 里，而它要 `engine=native` 才会被选中。
2. **“有两种引擎可以选”**：`engine` 决定调用库写哪套存储——`native` 选
   `char-chunk`（写 `MILVUS_COLLECTION`），否则选 `lightrag-graph`。界面上暂未
   展示 `engine` 选择器，需要经 `/v1/settings/ingest-model` 设置。
3. **“问答对会被检索”**：不会。它们是导出物，不写任何索引。
4. **“LightRAG 的向量与图谱也经过工作台的存储客户端”**：不。LightRAG 直连
   Milvus 与 Neo4j（SDK 存储）；工作台的存储端口层服务原生引擎写入与图谱页读取
   这两条路径。
5. **“切片下载和索引内容可能不一致”**：固定切分与 AI 切分都刻意保证一致——
   同一份归一化文本、同一套切分器、预切分通过内容哈希注入。
6. **“模型生成的文本可能进索引”**：AI 切分只接受模型给出的、能在原文里找到的
   锚点，切片体永远是原文子串。
7. **“入库会回写中台的文档表”**：不会。各进程各写各的账本，入库行在
   `data/ingest.sqlite3`，切分行在 `data/split.sqlite3`；旧的 best-effort
   `/internal/.../state` 回调已删除。
