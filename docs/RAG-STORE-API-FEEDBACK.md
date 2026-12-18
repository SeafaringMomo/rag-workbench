# rag-store 接入问题与需求

来源：rag-workbench 接入 rag-store 0.2.0（网关 10.63.59.6:8765，oauth 模式），
全部条目在真实网关上复现，不是推测。

环境：客户端为 Python `httpx`，`Authorization: Bearer <token>`，CA 校验通过；
client_id `workbench`，redirect `http://127.0.0.1:1579/oauth/callback`。

---

## A1. `HEAD /v1/objects/{key}` 不返回对象元数据（缺陷）

### 现象

文档 §4.2 声明该路由返回「大小 / ETag / 类型（无响应体）」；`/v1/openapi.json`
也把 200 响应声明为 `ObjectStat`（`bucket`、`key`、`size`、`etag`、
`content_type`、`last_modified`）。实际响应只有 HTTP 层的 `content-length` 与
`content-type`，且两者都不是对象的：

```
HTTP/1.1 200 OK
content-length: 146
content-type: application/json
x-request-id:
```

### 证据：`content-length` 是响应信封的长度，不是对象大小

同一 bucket 下写三个对象，都是 **3 字节**，只有 key 长度不同：

| key | key 长度 | 对象大小 | HEAD `content-length` |
|---|---|---|---|
| `documents/probe/a.md` | 20 | 3 | 146 |
| `documents/probe/aaaaaaaaaaaaaaaaaaaa.md` | 39 | 3 | 165 |

长度随 **key 长度**线性变化（+19 字节 key → +19 字节），与对象内容无关。
对象 12 字节时 HEAD 报 169；GET 同一 key 报 `size: 12`。

### 证据：大对象直接 413，拿不到任何元数据

写入 2 MiB 对象（`RAG_STORE_MAX_INLINE_KB=1024` 上限之上）：

```
HEAD /v1/objects/documents/probe/big.bin?bucket=probe-bucket
-> 413
   content-length: 341
   content-type: application/json
```

也就是说，**唯一无法用 GET 读取的大对象，恰好也是 HEAD 失效的对象**。
`client/object_store.py` 的 `stat()` 因此只能退化为「用 GET 读全文」，
对超限对象则完全无法取大小。

### 根因推测

路由似乎构造了完整的 inline 载荷（`ObjectPayload`，含 `data`）再交由框架
序列化，HEAD 语义丢弃 body 但保留了「假如有 body」的 `content-length`；
构造载荷时先做了 inline 上限检查，所以超限即 413。

### 修法一：让 HEAD 返回真实的元数据头

在 HEAD 分支返回空 body，并把对象元数据放进响应的 HTTP 头：

```http
HTTP/1.1 200 OK
Content-Length: 12
Content-Type: text/markdown
ETag: "3f8a..."
Last-Modified: Thu, 17 Dec 2026 08:40:00 GMT
X-Object-Bucket: probe-bucket
X-Ray-Doc-Id: (若审计需要)
```

要求：

1. `Content-Length` = 对象字节数，不是信封长度；
2. `Content-Type` = 对象类型；
3. `ETag` = 对象 ETag（MinIO 的即可）；
4. **不得构造 inline 载荷**，因此**不得因超过 inline 上限返回 413**；
   大对象必须同样返回 200 与真实大小；
5. 对象不存在仍是 404，错误体沿用现有 `{"error","message","detail"}`。

同步修正 `/v1/openapi.json`：HEAD 的 200 响应改为 `headers` 声明，不声明 body
（符合 HTTP 规范，也让生成的客户端不再以为能解析 JSON）。

工作量：网关侧一个路由分支，不需要改存储层。风险最低。

### 修法二：接受 HEAD 只保证存在性，大小改由 GET 元数据提供（次选）

若不愿改 HEAD 语义，则明确「HEAD 只用于存在性判断」并把它的返回值收窄为
真实头：

- `Content-Length: 0`、无 `Content-Type: application/json`——不许再出现
  「信封长度伪装成对象长度」；
- 超限对象返回 200（而不是 413），因为存在性判断不需要读内容；
- 文档 §4.2 与 `/v1/openapi.json` 同步改为「存在性检查，不提供大小」。

同时新增一个**只读元数据**路由，避免客户端为了 size 去读全文：

```
GET /v1/objects/{key}/meta?bucket=
-> 200 {"bucket":"...","key":"...","size":2048,"etag":"...",
        "content_type":"...","last_modified":"..."}
```

该路由**不受 inline 上限约束**（它不返回 `data`），大对象同样返回 200。

工作量：一个路由 + 一份 schema；语义比修法一多一个端点，但 HEAD 完全符合
HTTP 规范，且客户端不需要解析响应头。

### 两种修法对比

| | 修法一（HEAD 返回真头） | 修法二（HEAD 只管存在 + /meta） |
|---|---|---|
| 是否符合 HTTP 语义 | 符合 | 符合 |
| 大对象能否取 size | 能 | 能 |
| 客户端改动 | 解析响应头 | 多调一个端点 |
| 网关改动量 | 一个分支 | 一个分支 + 一个路由 |
| 与既有 `object_stat` MCP 工具 | 一致（同为 stat） | 需说明 MCP 走哪个 |
| 浏览器/curl 调试 | `curl -I` 直接可读 | 需第二次请求 |

workbench 侧两种都能接：修法一我改一行解析响应头；修法二我改 `stat()` 的
路径。**倾向修法一**，因为它让 `HEAD` 名副其实，也修复了「信封长度冒充对象
长度」这个会误导任何客户端的问题。

---

## A2. `GET /v1/graph/search` 的响应结构未写进文档（文档缺口）

文档只给了 `curl ... | jq` 的一行示例，未写字段名。实际返回是 `hits[]`，
不是 `entities[]`：

```json
{"workspace": "base", "query": "Probe", "total": 2,
 "hits": [{"entity_id": "ProbeB", "score": 1.0,
           "entity_type": "t", "description": "d"},
          {"entity_id": "ProbeA", "score": 1.0,
           "entity_type": "t", "description": "d"}]}
```

按文档猜 `entities` 的客户端会**静默得到空列表**，不报错。这是最难发现的
一类不一致。

需求：

1. API.md 补上完整响应结构与字段语义（`score` 的含义、`total` 与 `limit` 的关系、
   是否支持 `entity_type` 过滤）；
2. `/v1/openapi.json` 中该路由声明响应 schema（当前若同样缺失，一并补）。

---

## A3. 无浏览器客户端无法获得长期凭据（能力缺口）

`/.well-known/oauth-authorization-server` 的 `grant_types_supported` 只有
`authorization_code`、`refresh_token`，**没有 device code**。因此无 GUI 的
客户端（CI、服务器上的服务）只能：

1. 自己 `GET /authorize` 拿到 302；
2. 自己解析同意页 HTML，取出隐藏字段 `request_id`；
3. 自己 `POST /authorize/consent`，提交 `username`/`password`/`decision=approve`；
4. 从 303 的 `Location` 里取出 `code`；
5. `POST /token` 换取 token。

我已按这条路实现（`scripts/store_authorize.py`），但它是**对 HTML 表单的
隐式契约**——网关改一次表单结构就会坏，且没有版本保证。

另外，文档 §3.1 的 `store_token.py` **只打印 access token，不输出
refresh_token**，用它无法长期运行（access token 1 小时过期）。

需求（任选其一，推荐第一项）：

1. **增加 device code grant（RFC 8628）**：`device_authorization_endpoint` +
   `urn:ietf:params:oauth:grant-type:device_code`。这是无浏览器场景的标准答案，
   也是 `grant_types_supported` 里当前唯一缺的常见 grant；
2. 或让 `store_token.py` 支持 `--json`，输出
   `{"access_token","refresh_token","expires_in","scope"}`，并写进文档；
3. 或在文档里**明确声明**「同意页表单的字段名是稳定契约」，并给一个官方示例。

---

## A4. `/authorize` 的错误码无法区分原因（次要）

不同原因返回同一个 `error`：

| 情况 | 当前响应 |
|---|---|
| `client_id` 不存在 | `400 invalid_request`：Client ID `x` not found |
| `redirect_uri` 未登记 | `400 invalid_request`：Redirect URI `...` not registered |

需求：按 RFC 6749 §4.1.2.1 区分：

- 客户端不存在 → `unauthorized_client`（或 `invalid_client`）；
- 回调未登记 → `invalid_request`。

自动化配置脚本可以据此直接告诉运维「改哪一边」，而不是让人读英文描述。

---

## 已确认正常的行为（无需处理，供回归参考）

- `PUT/GET` 中文、空格、括号的 key 原样往返，字节一致；
- `PUT` 到不存在的 bucket 返回 404，`POST /v1/objects/buckets` 先建后写成立；
- 向量写入/检索/读回：`distance` 与 `radius` 生效，`top_k` 上限 200；
- 图边无向：反向写同一对节点不新增边；`DELETE /v1/graph/edges` 幂等，
  删边后节点存活；
- token 刷新轮换：旧 refresh token 立即失效，新 token 可用；
- `/v1/me` 返回角色与 scopes。

---

## 处理结论（2026-12-18 复核）

store 侧修复记录：`rag-store-document/RAG-WORKBENCH-DOCUMENT.md`（基线 `eb2d189`，
`283 passed`）。四项全部在线上网关复测通过。

| 项 | 修复方式 | workbench 复测 |
|---|---|---|
| A1 | 采用修法一。根因是 Starlette 为含 GET 的路由自动追加 HEAD 且按声明顺序匹配，`GET /objects/{key}` 声明在前，HEAD 从不进入 `stat_object`；改为 HEAD 在前 + 重写为只读元数据、返回真实头 | 3 字节对象两种 key 长度均 `cl=3`；2 MiB 对象 `200 cl=2097152`；`etag`/`last-modified`/`x-object-bucket` 齐全 |
| A2 | 补文档与 OpenAPI；同时修正 `total`（改为返回条数）并新增 `truncated`，补 `ORDER BY entity_id` | `total=1, truncated=true, hits[]`；重复调用顺序稳定 |
| A3 | 实现 RFC 8628 设备码授权；`store_token.py` 增加 `--json` | 完整流程通过：申请 → 待批准 `authorization_pending` → 批准 → 签发含 refresh 的 token → 轮换成功 |
| A4 | `/authorize` 由网关接管，未登记 client → `unauthorized_client` | 三种情况分别为 `unauthorized_client` / `invalid_request` / `302` |

workbench 侧随之改动：`stat()` 改读响应头（大对象可测）、`GraphPort.search_page`
携带 `truncated`、`scripts/store_authorize.py` 设备码优先。旧的同意页表单流程保留为
**仅针对未升级网关的回退**，并已在脚本内标注；设备码可用时不会走它。

### 复核时发现但未上报的新问题

本轮验证没有发现需要 store 修复的新缺陷。以下两点属于**实现选择**而非缺陷，
记录在此仅备查，不作为需求：

- `slow_down` 只依据上次轮询时间判断、不递增间隔（RFC 8628 允许）；
- `/device_authorization` 不校验 RFC 8707 的 `resource`，仅记录并回传。
