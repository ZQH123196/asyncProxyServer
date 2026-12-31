# 异步 TTS 代理

把同步的长耗时 TTS 请求拆成「提交 → 轮询 → 下载」三步，避免上游超时。

- 提交：`POST /v1/audio/async/speech?task_id=xxx`，立即返回 `pending`，任务进后台线程池。
- 轮询：`GET /v1/audio/async/status/{task_id}`，或批量 `POST /v1/audio/async/status/batch`。
- 下载：成功后 `result` 是 `/download/<task_id>.opus`。`/download` 仅放行 `.opus` 产物；`.wav` 源素材与 `.txt` 文本返回 404（WS `download` 同样拒绝）。
- 产物留存：质检通过并成功转出非空 `.opus` 后，中间 `.wav` 立即删除，只保留 `.opus` 与 `.txt`；转码或质检失败时保留 `.wav` 与 `.txt` 供排障。若 `.opus` 为 0 字节或删 `.wav` 失败，同样保留 `.wav` 并记录结构化警告日志。
- 删除：`DELETE /v1/audio/async/artifacts/{task_id}` 显式删除该任务的 `.opus` / `.wav` / `.txt` 产物（`.wav` 已被预先删掉时自动跳过）。删到文件返回 200 与 `{task_id, deleted}`；文件已不存在返回 404（重复删除同样 404，不产生副作用）；非法任务号（含路径穿越）返回 400；任务处于 `pending` / `running` 活跃状态返回 409 并保留文件。
- 完成响应：任务 `success` 且质检期测得过时长时，状态查询结果附带 `audio_duration_sec`（秒），调用方可零下载判定上限；旧任务或未测时长时不附带该字段。
- 指标：`GET /metrics` 以 Prometheus 文本格式只读暴露进程与业务指标，采集异常不影响任务主流程。

同一套操作另有 WebSocket 入口，见下文「WebSocket 入口」。

本服务只做异步代理与透传：所有请求都原样转发到 SGLang-Omni 的 OpenAI 兼容语音端点 `SGLANG_URL`，不读取 `model` 字段，不按模型名路由，也不转换请求体。产物经 ffmpeg 的 libopus 编码成 opus，采样率固定 48 kHz（`OPUS_SAMPLE_RATE`），目标码率 48 kbps（`OPUS_BITRATE`）。

### 上游透传

- 请求体按提交时的原始字节原样 `POST SGLANG_URL`；调用方负责模型名、语言与采样参数等请求内容。
- 单段文本，不切段、不改写 `references` 或 `language`；分段由调用方负责。
- 语音生成请求上游只认一个地址：`SGLANG_URL`；本地开发替代服务也需提供与该端点一致的协议与端口。

### 音色管理 HTTP 透传

除 `/v1/audio/speech` 生成任务外，本服务还以普通 HTTP 路由原样透传上游的持久化音色管理接口；
上游基址取 `SGLANG_BASE_URL`，未显式配置时自动从 `SGLANG_URL` 推导 origin（`scheme://netloc`，去掉路径与末尾斜杠）。
这三条路由不经过后台任务表，也不改动 `/ws` 长连接池与 `ws_operations.py`。

| 路由 | 透传行为 |
|---|---|
| `GET /v1/audio/voices` | 原样透传 query string（如 `?names_only=true`）与请求方法到 `<SGLANG_BASE_URL>/v1/audio/voices`，原样返回上游状态码、响应体与 `Content-Type` |
| `POST /v1/audio/voices` | 原样读取并转发原始请求体与 `Content-Type`（保留 `multipart/form-data; boundary=...` 与原始音频字节，不做二次编解码/压损，容许 ≥11 MiB 上传体），原样返回上游状态码（含 `200`/`400`/`413`/`422`）与响应体 |
| `DELETE /v1/audio/voices/{name}` | 对合法 `name` 按路径段安全编码（仅编码 `/`、空格、非 ASCII 等特殊字符，`v-abc.def` / `Narrator_01` 等合法名原样到达上游）后转发到 `<SGLANG_BASE_URL>/v1/audio/voices/{encoded}`，原样返回上游状态码（含 `200`/`404`）与响应体；`.`、`..` 或任何解码后等于 `.`/`..` 的路径段会在转发前拒绝并返回 `400` 结构化 JSON，不发起上游请求 |

3 条路由复用应用运行期内共享的 `requests.Session` 连接池，连接与读取超时分离（上传读取超时放宽），
转发时不跟随重定向（`allow_redirects=False`），上游 3xx 状态码与响应体原样返回。
上游超时返回 `504`、上游连接失败或其它请求异常返回 `502`、危险音色名返回 `400`，响应体为结构化 JSON：
`{"error": {"message": "...", "type": "...", "code": "..."}}`（对应 `code` 为 `upstream_timeout` / `upstream_unavailable` / `invalid_voice_name`），
不把未捕获堆栈暴露为裸 `500`，也不把上传音频写入磁盘或日志。

### 质量校验与可选时长上限

- 请求体可选字段 `quality_ceiling_sec`（正数，单位秒）只供本服务质量校验使用，不转发上游：带该字段时，本服务在调用上游前把它从 JSON 移除并重建请求体；未带该字段时仍按原始字节原样透传。
- 若音频时长 ≥ `quality_ceiling_sec` 的 95%，质检判定失败并归类为 `ceiling_reached`，诊断写“达到上限/未自然收尾”（附实测时长与上限值），不会报成“拉伸”。未到上限或未带该字段时，继续按挤碎/拉伸的每字（词）阈值判断。
- 时长校验分母计入所有可发音内容：汉字/假名/韩文与拉丁字母沿用原口径，阿拉伯数字串按口语读音单元估计（中文按数词读法音节，英文按读法词数），含大量数字的面板段不再因漏算被判拉伸。
- 重试耗尽后失败原因仍保留原诊断文本；若最后一次失败为质检结果，`error_code` 按原因分类为 `tts_audio_quality_ceiling_reached`、`tts_audio_quality_stretch` 或 `tts_audio_quality_crush`。上游异常自带的 `error_code` 仍优先保留。
- 上游 HTTP 4xx 确定性请求级错误（400/401/403/404/405/410/422）归为不可重试的 `tts_upstream_http_client_error` 立即失败；429、5xx、超时与连接中断仍按 `SGLANG_MAX_ATTEMPTS` 受控重试。
- `ceiling_reached` 使用独立总尝试上限 `SGLANG_CEILING_MAX_ATTEMPTS`（含首次，默认 2），不会耗尽普通重试次数空烧 GPU。

## 安装与启动（生产唯一入口）

**本项目只有两个脚本会被生产运行：`start_asyncProxyServer.sh` 与它内部调用的 `uv sync`。
人工手工装环境、手工启动进程，都不是受支持的部署方式。**

| 场景 | 唯一命令 | 说明 |
|---|---|---|
| 交付到生产 | `./start_asyncProxyServer.sh` | 安装依赖 + 拉起 pm2 托管进程，一次完成 |
| 生产重启 | `./start_asyncProxyServer.sh` | 幂等，可反复执行 |

`start_asyncProxyServer.sh` 按顺序做四件事：

1. `uv sync` —— 按 `pyproject.toml` 装依赖，必要时先把 `uv.lock` 对齐。这**就是**本项目的安装步骤，没有独立的安装脚本。
2. 装 `pm2` 与 `pm2-logrotate`（已存在则跳过）。
3. `pm2 delete asyncProxyServer`，再 `pm2 start`。重复执行不会起出两个进程。
4. 挂 `pm2 logs` 前台看日志。

### 生产环境禁止的做法

以下做法会绕开锁文件或绕开 pm2，产生的环境与生产实际运行的环境不一致：

- 禁止 `uv pip install <包名>`。它绕过 `uv.lock`，静默改版本；启动期依赖锁比对会拦住，但那时已经装脏了。
- 禁止 `python main.py` / `source .venv/bin/activate && python main.py`。没有 pm2 托管，进程退出不会拉起，
  日志也不进 `~/.pm2/logs/`。
- 禁止 `pm2 start` 其他入口或加多余的 python 参数。启动脚本里的那条命令是唯一写法的来源。

### WebSocket 入口

WS 入口挂在与 HTTP 同一个应用上，路径 `/ws`，共用同一个 host 与 port。
一帧 = JSON 头 + 可选二进制体，整条作为**一次二进制发送**。

| 操作 | 入参 | 出参 |
|---|---|---|
| `submit` | `meta.task_id` + 二进制体（请求体） | `{task_id, status}` |
| `query` | `meta.task_id` | `{task_id, status, result, error, error_code}`；成功且时长已知时附 `audio_duration_sec` |
| `queryBatch` | 二进制体 `{"task_ids": [...]}`（任务号在体里，不在帧头） | `{results: [...]}` |
| `download` | `meta.path`（URL 路径，如 `/download/xx.opus`；仅 `.opus` 可下载；百分号编码由服务端解码） | 分块推送，最后一块 `end: true` |
| `delete` | `meta.task_id` | `{task_id, deleted}`；活跃任务/不存在/非法任务号回错误帧（含 409 / 404 / 400 原因） |
| `ping` | — | `{op: "pong"}` |

请求头的形状：

```json
{"v": 1, "id": "<客户端编号>", "op": "submit", "meta": {"task_id": "t-1"}, "length": 18}
```

随后紧跟 `length` 字节的二进制体；无体请求 `length` 为 0。响应可乱序，靠 `id` 关联。
`length` 与实际载荷不符即拒收，响应 `status: "error"`、`error: "bad_frame"`，不进入业务。
JSON 帧头长度硬上限为 64 KiB（`MAX_HEADER_BYTES`），超限同样按 `bad_frame` 拒收。
处理函数抛异常时同样回错误帧：`status: "error"`，`error` 是可读原因 ——
请求级拒绝（`ValueError`）用异常原文，其余只报 `internal_error`，堆栈与本机路径只进服务端日志。
错误帧带被拒请求的 `id`，客户端据此立刻失败，不必等到超时。

服务端不主动发心跳，心跳由客户端发 `ping`。

`ws_endpoint.py` 是纯网络层，与另一台服务上的同名文件逐字相同；
对侧 `alignServer/test/test_ws_endpoint_parity.py` 断言两份文件逐字节相同。
本服务特有的操作集在 `ws_operations.py`。

### 依赖与运行期前置

装环境之外，服务自己还会在启动期校验下面这些项，任一不通过即拒绝启动并一次性报完：

- `ffmpeg` 存在且编译了 `libopus` 编码器（不在 PyPI 依赖范畴，需系统包管理器安装）。
- Python ≥ 3.11。
- `AUDIO_DIR` 可创建且可写。
- 已装包版本与 `uv.lock` 一致。

上游 TTS 服务需另行部署，本服务只是它的异步代理层。脚本全流程无交互，可在 CI 或容器里重跑。

## 配置

复制 `.env.example` 为 `.env` 后修改。字段说明见该文件内的注释。

| 变量 | 默认 | 说明 |
|---|---|---|
| `HOST` / `PORT` | `0.0.0.0` / `6006` | 监听地址 |
| `SGLANG_URL` | `http://localhost:8000/v1/audio/speech` | 上游 SGLang-Omni 语音端点，必须写完整 http(s) 地址 |
| `SGLANG_BASE_URL` | 从 `SGLANG_URL` 自动推导 origin | 可选：音色管理接口透传上游基址（如 `http://localhost:8000`），必须为完整 http(s) 地址且不能带 query/fragment；末尾斜杠自动归一化 |
| `SGLANG_TIMEOUT_SECONDS` | `3600` | 上游单次 HTTP 超时（秒） |
| `SGLANG_MAX_ATTEMPTS` | `3` | 上游生成+质检最大尝试次数（含首次） |
| `SGLANG_CEILING_MAX_ATTEMPTS` | `2` | `ceiling_reached` 质检失败的独立总尝试上限（含首次） |
| `AUDIO_DIR` | `static_audio` | 产物目录，启动期校验存在且可写 |
| `DISK_USAGE_START` | `0.80` | 起压线：已用率不高于此值时按固定 TTL 兜底清理，不按压力缩短 |
| `DISK_USAGE_LIMIT` | `0.90` | 保留时间降到下限的已用率 |
| `DISK_USAGE_CRITICAL` | `0.95` | 强制回收线：超过后删到回落到 `DISK_USAGE_LIMIT` |
| `RETENTION_FLOOR_SECONDS` | `300` | 保留时间下限（秒） |
| `RETENTION_MAX_SECONDS` | `1800` | 保留时间上限（秒），在 `DISK_USAGE_START` 处生效 |
| `SUCCESS_TTL_SECONDS` | `3600` | 成功产物固定时间 TTL 兜底（秒）：超过即清理，不依赖磁盘压力 |

已用率按小数写（`0.9`，不是 `90`）。六个值在启动期校验，非法即拒绝启动。`SGLANG_URL` 形态、`SGLANG_BASE_URL` 形态（显式设置时须为带 host 且不含 query/fragment 的 http(s) 地址；未设置时 `SGLANG_URL` 必须能推导出 origin）、`SGLANG_TIMEOUT_SECONDS`、`SGLANG_MAX_ATTEMPTS`、`SGLANG_CEILING_MAX_ATTEMPTS`、`MAX_CONCURRENT_TASKS` 与 `PORT` 同样在启动期校验，非法即拒绝启动。旧版遗留的 `WIN_AI_URL` / `MING_*` / `ZONOS3_*` 环境变量不再读取也不校验。

上游并发由全局 `MAX_CONCURRENT_TASKS` 与上游容量控制，不另设信号量；不改变同一 `task_id` 互斥重跑语义。上游 HTTP 超时映射为 `tts_upstream_timeout`；429/5xx 与请求异常映射为可重试的 `tts_upstream_http_error`；400/401/403/404/405/410/422 映射为不可重试的 `tts_upstream_http_client_error`。

### 包源

`uv.lock` 里写死了包源（当前是**华为云镜像** `https://repo.huaweicloud.com/repository/pypi/simple`）。
`start_asyncProxyServer.sh` 同步时默认走华为云镜像，可用环境变量 `UV_DEFAULT_INDEX` 覆盖（例如境外环境）：

```bash
UV_DEFAULT_INDEX=https://pypi.org/simple ./start_asyncProxyServer.sh
```

若需固化新包源，请重新生成锁文件并提交：

```bash
uv lock --index-url https://pypi.org/simple
```

## 启动期检查

配置不合法或运行前置缺失时，**一次性报完所有问题**并拒绝启动，不会拖到某个 TTS 任务中途才炸：

- `PORT` 范围、`SGLANG_URL` 形态、`SGLANG_BASE_URL` 形态（显式设置时不含 query/fragment；未设置时从 `SGLANG_URL` 推导 origin），以及上游超时、尝试次数与并发上限
- `AUDIO_DIR` 所在目录可创建且可写
- ffmpeg 存在**且编译了 libopus 编码器**——否则首个任务才会失败
- Python 版本下限
- 已装包的版本与 `uv.lock` 一致（绕开锁装过包会在这里被抓住）

依赖锁检查是**单向**比对：只查已装包的版本是否与锁一致，不查「锁里有但没装」。后者是安装问题，`uv sync` 保证它；真漏了会在 import 时报出明确的 `ModuleNotFoundError`。

## 依赖版本纪律

**直接依赖一律写死 `==`，整棵依赖树由 `uv.lock` 钉死。**

启动脚本用 `uv sync`（不带 `--locked` / `--frozen`）。它会先把锁对齐到 `pyproject.toml`
再同步，所以装出来的版本永远等于 `pyproject.toml` 的声明。

| 写法 | 锁与 pyproject 不一致时 | 生产装到的版本 |
|---|---|---|
| `uv sync` | 把锁对齐后照常装 | 等于 pyproject 声明 ← 启动脚本用这个 |
| `uv sync --frozen` | 按旧锁装，退出码 0，不报错 | **与 pyproject 声明不符** |
| `uv sync --locked` | 直接失败 | 装不上，服务起不来 |

`--locked` 不可取：它把「改过 `pyproject.toml` 但没跑 `uv lock`」这种仓库内疏忽
罚在生产部署上，服务直接起不来。生产该做的是把服务装对、跑起来。

`--frozen` 不可取：实测 `pyproject.toml` 写 `requests==2.34.1`、锁里是 `2.34.2` 时，
它装出 `2.34.2` 且退出码 0，正好是「跑错版本还不吭声」。

裸跑 `uv pip install <包名>` 会绕过锁、静默改版本。

升级依赖在**开发机**上做（不要在生产机上改依赖）：

```bash
# 1. 改 pyproject.toml 的版本号
uv lock --index-url https://repo.huaweicloud.com/repository/pypi/simple
# 2. 装到本地并跑测试
uv sync --frozen
uv run pytest -q
# 3. 提交 pyproject.toml 与 uv.lock 两个文件
```

第 3 步不能省。虽然生产 `uv sync` 会自己把锁对齐，但那样跑出的版本对不上仓库里的锁，
下次谁也说不清生产到底装了什么。锁与 `pyproject.toml` 一起提交，仓库才是唯一事实源。

### Python 下限是 3.11 而非 3.10

启动期要解析 `uv.lock`，而读 TOML 的标准库 `tomllib` 自 3.11 才有。声明 3.10 会出现「声明支持、实际起不来」。

## 任务状态与清理

| 状态 | 含义 |
|---|---|
| `pending` | 已入队，等线程 |
| `running` | 正在生成 |
| `success` | 完成，`result` 是 opus 下载路径 |
| `failed` | 失败，`result` 是原因 |

进行中状态以 `running` 为准；历史客户端若仍判断 `processing`，按兼容口径视为 `running`，
服务端不再返回 `processing`。

任务状态只存在进程内存的字典里，进程重启即丢。没有落盘，也没有重启恢复：
本项目只缓存可复用产物，不承担「可恢复的产物生产」。
重启后查询任何任务号都返回 `failed`（`result=Task not found`），不会按旧请求体重派。
同 `task_id` 重复提交把任务重置为 `pending` 并重新派发，旧结果被清掉。
终态（`success` / `failed`）记录按 TTL 与容量上限淘汰，活跃的 `pending` / `running` 永不淘汰；
每次提交分配单调递增内部 generation，旧执行体迟到的终态写入自动忽略。

清理策略由磁盘用量与固定 TTL 共同驱动，每 60 秒巡检一次。用量取 `AUDIO_DIR` 所在文件系统的**整体**已用率。

| 已用率 | 成功产物保留 | 失败产物保留 |
|---|---|---|
| ≤ 80% | 固定 TTL（默认 1 小时） | 3 天 |
| 80%–90% | min（固定 TTL，从 30 分钟线性降到 5 分钟） | 3 天 |
| > 90% | min（固定 TTL，5 分钟） | 3 天 |
| > 95% | 强制回收，删到回落到 90% | 同样被强制回收，且先于成功产物被删 |

两条硬约束：

1. `pending` / `running` 任务的文件永不删。TTS 单次超时按后端配置（默认最长 3600 秒），这些文件可能正在写。
2. 强制回收无视保留时间，按「失败优先、同类最旧优先」删。删不够目标量时记 `shortfall_bytes`，不假装成功。

80% 是硬起点：越过它，超过 30 分钟的产物立即进入删除候选。否则用量会停在 80% 上方不回落。
成功产物另有固定时间 TTL 兜底（`SUCCESS_TTL_SECONDS`，默认 3600 秒）：磁盘有余量时到期同样清理。

## 同一 task_id 的执行互斥

同一 `task_id` 同时只允许一个执行体。重复提交会派发新的执行体，两个执行体都在写
`<task_id>.wav` / `.opus`，并发重入会让产物互相覆盖。

执行中再次提交同一 `task_id` 时，最新请求体被记为待重跑，由当前执行体跑完后接着跑一轮
（日志 `task_queued_after_running` / `task_rerun`）。不丢弃后到者：提交接口已把任务重置为
`pending`，丢弃会让它永远停在 `pending`。

接着跑的轮数上限 `MAX_RERUN_ROUNDS`（3 轮）。超出后释放并记 `task_rerun_capped`，
调用方再提交即重新排队——避免调用方持续重试时长期占住线程与编码信号量。

执行体抛异常时无条件释放占位并清掉待重跑意图（执行器统一记一条 `task_failed` 与 `task_failed_trace`）。
不释放会让该 `task_id` 此后永远被当作「已在跑」，再也没人执行。

## 日志

日志经有界队列交给单个后台线程批量写 stdout（pm2 落到 `~/.pm2/logs/asyncProxyServer-out.log`）。

判据：

1. 业务线程永不阻塞在写日志上。下游写得慢只让队列积压。
2. 队列上限 10000 行。满了丢弃并计数，恢复后补一行 `[log-sink] 队列满，丢弃 N 行日志`。
3. 多值字段（`task_ids` 等）折成一行用逗号拼接，不再每项一行。一次批量查询带 146 个 id 时，
   行数从 444 行降到 2 行，id 一个不丢。
4. 退出时排空队列再关流，尾部日志不丢。

颜色输出已移除：进程由 pm2 托管、无 TTY，着色分支从来不会生效。

## 可观测性

`GET /metrics` 只读导出 Prometheus 文本格式指标，不调用上游、不写产物，也不依赖外部观测组件。

- 基础指标：`process_resident_memory_bytes`、`process_uptime_seconds`、`service_requests_total{op,status}`。HTTP 请求与 WS 操作都按 `op` 累计；HTTP 状态码小于 400 记 `success`，其余记 `error`。`/metrics` 抓取本身不计数。
- 业务指标：`async_proxy_tasks_inflight`（`pending` 与 `running` 总数）、`async_proxy_tasks_total{status}`（`success` 与 `failed` 终态累计）、`async_proxy_quality_check_failed_total`（质检结果失败与质检异常尝试累计）、`async_proxy_artifact_disk_bytes`（`AUDIO_DIR` 下 `.wav` / `.opus` / `.txt` 总字节数）。

日志继续由 pm2 落盘到 `~/.pm2/logs/asyncProxyServer-out.log` 与 `~/.pm2/logs/asyncProxyServer-error.log`；仓库根 `observability.yaml` 声明抓取地址、日志路径、核心指标与告警红线，停止外部观测组件不影响本服务运行。

## 目录结构

```
asyncProxyServer/
├── main.py                    FastAPI 薄装配层、AppRuntime/create_app() 工厂与启动入口
├── task_mutex.py              TaskMutexRunner：同 task_id 互斥、接力重跑与轮数封顶
├── tts_pipeline.py            TtsPipeline：请求清洗 → 落盘 → 质检重试 → Opus 编码 → 删中间 wav
├── artifact_store.py          ArtifactStore：产物路径校验、读写删除与磁盘清理
├── env_config.py              配置与依赖锁检查
├── log_sink.py                日志折行渲染 + 有界队列批量落盘
├── metrics.py                 轻量指标计数与 Prometheus 文本格式化
├── observability.yaml         可观测性清单：抓取、日志路径、核心指标与告警
├── retention.py               磁盘用量 → 保留时间映射（纯函数）
├── tts_quality.py             请求字段剥离、WAV 时长质检、挤碎/拉伸检测与上限分类
├── tts_backends.py            原始请求体透传 SGLANG_URL 的适配层
├── voices_proxy.py            音色管理 /v1/audio/voices HTTP 透传层（GET/POST/DELETE）
├── task_store.py              应用层任务表（与 alignServer 逐字节同源）
├── task_duration.py           服务侧时长视图：成功状态附加 audio_duration_sec
├── executor.py                应用层执行器（与 alignServer 逐字节同源）
├── ws_endpoint.py             WS 网络层帧协议（与 alignServer 逐字节同源）
├── ws_operations.py           WS 操作集（与 alignServer 逐字节同源）
├── conftest.py                测试隔离夹具与项目根路径
├── start_asyncProxyServer.sh  生产唯一入口：装依赖 + pm2 启动
├── pyproject.toml             依赖声明（钉版本）
├── uv.lock                    整棵依赖树的精确版本
├── .env.example               配置模板
└── test/
    ├── test_env_config.py     单测
    ├── test_log_format.py
    ├── test_log_sink.py
    ├── test_metrics.py        /metrics 端点、业务指标与采集异常隔离
    ├── test_no_persistence.py
    ├── test_retention.py      单测
    ├── test_stuck_pending.py
    ├── test_task_mutex.py
    ├── test_task_store.py     任务字典：提交幂等、查询、并发安全
    ├── test_tts_quality.py
    ├── test_tts_quality_fixtures.py 真实样本口径与上限分类回归
    ├── test_tts_pipeline.py   TtsPipeline 与质检新入口
    ├── test_tts_backends.py   透传请求与错误映射单测（全 mock）
    ├── test_voices_http.py    音色管理 HTTP 透传、大上传体与 502/504 错误单测（全 mock）
    ├── test_backend_routing.py 不按 model 路由、重试次数与错误码单测
    ├── test_artifact_store.py 产物路径安全、删除与清理循环
    ├── test_artifacts_api.py  产物 HTTP 接口与清理策略
    ├── test_app_runtime.py    create_runtime/create_app 进程内隔离与 lifespan
    ├── test_ws_main_integration.py WS 入口进程内集成
    ├── __init__.py
    ├── testAsync.sh           端到端冒烟（需服务与上游均已起）
    └── testAsync6k.sh
```

源码平铺是 Python 惯例：模块间是平铺 import（`from tts_quality import ...`），建 `src/` 会破坏它。测试则收进 `test/`，靠根目录的 `conftest.py` 把项目根补回 `sys.path`——否则直接跑 `pytest` 会 `ModuleNotFoundError`，只有 `python -m pytest` 能通（它顺手把 cwd 塞进了 `sys.path`，属于掩盖问题）。

## 测试

```bash
uv run pytest -q
python -m unittest discover -s test -t . -p "test_*.py"
```

`test/test_env_config.py` 里的 `ShippedLockfileTests` 真读一次 `uv.lock` 与 `pyproject.toml`，守住「锁文件本身自洽」和「直接依赖都钉了版本」。
