# 服务启停开关：设计

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-22 |
| 状态 | 已批准 |
| 相关 | `docs/SPLIT-INGEST-SERVICES.md`（三进程部署） |

## 目的

三进程部署要求同时开三个终端，日常使用麻烦。中台增加一个「服务」区块，用按钮启动和
停止 `rag-split` / `rag-ingest` 两个进程；中台自己启动时也自动拉起它们。**按钮只负责
进程的启停，不管理服务内部的任何状态**（不暂停队列、不改任务表、不改设置）。

## 为什么不是 local/remote 开关

被删除的 `SPLIT_SERVICE_MODE` / `INGEST_SERVICE_MODE` 是让中台在**自己的进程内**运行
平面。本功能不改变调用方式：中台仍然经 HTTP 调用两个服务，只是多了一条「谁把进程拉
起来」的路。两者的区别是前者会让两个进程同时拥有同一个 LightRAG 引擎的工作目录，后者
不会。

## 组成

### 进程管理（`rag_workbench/api/services.py`）

- 启动：`subprocess.Popen([sys.executable, "-m", "rag_workbench.apps.<plane>_app"],
  cwd=PROJECT_ROOT, env=os.environ, stdout/stderr=<log file>)`。
  日志写入 `logs/services-<plane>.log`，`start_new_session=True` 让中台退出时不连带
  杀掉服务（服务需要在中台重启期间继续完成手上的任务）。
- 停止：先发 `SIGTERM`（服务自己的 lifespan 会取消进行中的任务），等待最多
  `SERVICE_STOP_TIMEOUT` 秒；超时再 `SIGKILL` 并记录一条警告。
- 孤儿回收：`data/services.json` 记录本进程启动的两个 PID 与启动时间。中台启动时读
  它，对「PID 还在、但不是本进程的子进程」的条目按外部启动处理（不杀、不改），仅在
  日志里说明。
- 锁：`data/services.lock` 用 `fcntl.flock` 排他锁，保证只有一个中台实例管理子进程。
  第二个中台实例拿到锁失败时，按钮返回 409「另一个中台实例正在管理服务」，健康检查
  仍可读。
- 状态判定：`managed`（本进程的 `Popen` 且 `poll() is None`）→ 运行中；否则探
  `GET <url>/v1/healthz` → 运行中（外部）；都否 → 未运行。

### 接口

| 方法 | 路径 | 语义 |
|---|---|---|
| `GET` | `/api/services` | `[{name, label, status: running\|external\|stopped\|unreachable, managed, pid, url, busy}]` |
| `POST` | `/api/services/{name}/start` | 已在运行（自己或外部）→ 200 + 现状；否则拉起并返回 running |
| `POST` | `/api/services/{name}/stop?force=false` | 外部启动 → 409；有运行中任务且未 `force` → 409，body 带任务数；否则停止 |

`busy` 来自服务账本（`GET <url>/v1/jobs?limit=200`，统计 `running`/`queued`）；
服务不可达时为 0。`name` 只接受 `split` / `ingest`，其它返回 404。

### 启动时自动拉起

`api/app.py` 的 lifespan 在 `runtime.startup()` 之后调用 `services.autostart()`：
并发启动两个服务，每个最多等 `SERVICE_START_TIMEOUT` 秒直到 `/v1/healthz` 通过；
失败只记日志，中台照常启动。开关 `AUTO_START_SERVICES`（默认 `true`）。

**测试**：`TestClient(app)` 会执行 lifespan，所以 `tests/conftest.py` 在套件开始时把
`AUTO_START_SERVICES=false` 写进环境（在 `config` 导入前），避免 20 多个测试各自拉起
子进程。

### 界面（总览页）

「服务连通状态」卡片里，`切分服务` / `入库服务` 两行改为带按钮的行：

```
切分服务   ● 运行中（本进程管理）    [停止]
入库服务   ● 未运行                  [启动]
```

- 状态来自 `/api/services`，与 `/api/health` 分开：health 探存储与模型（贵，缓存 60s），
  services 只探两个 loopback 端口（便宜，轮询 3s）。
- 有任务时停止按钮文案改为「停止（取消 N 个任务）」，点击先 `window.confirm`，确认后
  带 `force=true`。
- 外部启动的服务只有状态没有停止按钮，悬停说明「由外部进程启动，中台只能观察」。

## 非目标

- 不跨主机：只管理 `SPLIT_SERVICE_URL` / `INGEST_SERVICE_URL` 指向本机的进程。
- 不管理状态：不读也不写服务的队列、任务或设置。
- 不替代运维：Linux 上仍可用 systemd 管理，此功能只是省掉开终端。

## 风险与取舍

| 风险 | 处理 |
|---|---|
| 开发服务器 `--reload` 会让中台的 lifespan 反复重跑，可能重复拉起 | 启动前先探端口；已在运行则不重复启动。日志说明 reload 模式下建议关闭自动拉起 |
| 中台崩溃留下孤儿进程 | `data/services.json` 记录 PID，下次启动按外部启动处理；不自动杀 |
| 同时开两个中台 | 文件锁；第二个实例的按钮返回 409 |
| 停止时正在跑的任务被取消 | `busy > 0` 时默认 409，必须显式 `force=true`；中台退出时同样跳过忙的服务，只停空闲的 |
| 服务启动慢（LightRAG 初始化） | `SERVICE_START_TIMEOUT`（默认 90 秒）轮询 `/v1/healthz`，超时报告失败但不影响中台 |

## 配置（`.env.example` 同步）

| 变量 | 默认 | 说明 |
|---|---|---|
| `AUTO_START_SERVICES` | `true` | 中台启动时拉起两个服务 |
| `SERVICE_START_TIMEOUT` | `90` | 启动后等待 `/v1/healthz` 的秒数 |
| `SERVICE_STOP_TIMEOUT` | `15` | SIGTERM 后等待退出的秒数 |
