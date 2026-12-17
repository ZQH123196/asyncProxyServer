# 异步 TTS 代理

把同步的长耗时 TTS 请求拆成「提交 → 轮询 → 下载」三步，避免上游超时。

- 提交：`POST /v1/audio/async/speech?task_id=xxx`，立即返回 `pending`，任务进后台线程池。
- 轮询：`GET /v1/audio/async/status/{task_id}`，或批量 `POST /v1/audio/async/status/batch`。
- 下载：成功后 `result` 是 `/download/<task_id>.opus`。

同一套操作另有 WebSocket 入口，见下文「WebSocket 入口」。

本服务也是多后端适配层，按请求体的 `model` 路由上游。默认仍是 SGLang-Omni 的 OpenAI 兼容语音端点（MOSS 路径）。产物经 ffmpeg 的 libopus 编码成 opus，采样率固定 48 kHz（`OPUS_SAMPLE_RATE`）。

### 后端路由

| 请求 `model` | 后端 | 上游协议 |
|---|---|---|
| 未传 `model`，或除下述两个本地模型外的任意值（含 MOSS） | SGLang | 原始请求体原样 `POST SGLANG_URL`（既有 MOSS 路径） |
| `ZONOS3-Mini` | Win_AI_Server（ZONOS3-Mini） | `POST {WIN_AI_URL}/v1/jobs`（`type=tts`、`options.model="zonos3-mini"`、`language=zh-Hans`；含参考音时 multipart 上传 `reference_audio`，无 `reference_texts`）→ 轮询 `GET /v1/jobs/{id}` → 下载 `audio.wav` |
| `Ming-3.0-tts-0.5B` | Win_AI_Server（Ming） | `POST {WIN_AI_URL}/v1/jobs`（`type=tts`，`options.model` 省略用默认 `ming-tts`；含参考音时 multipart 上传 `reference_audio`）→ 轮询 `GET /v1/jobs/{id}` → 下载 `audio.wav` |

两个本地模型共享同一个 Win_AI_Server 单队列与单模型驻留，由服务自身串行排队；适配层仍为两个后端各设独立并发上限（默认 1）。

适配层只处理**单段**文本，不再切段；分段由调用方负责。参考音频从 `references[0].audio_path` 的 base64 data URL 解码；adapter 按容器魔数识别真实格式（trans_app 会把大参考音转 opus 但仍声明 `audio/wav`），按真实扩展名与 MIME 作为 `reference_audio` 上传（ZONOS3-Mini 最多 1 个参考音）。参考文本 `references[0].text` 非空时只作为 Ming 的 `reference_texts`；ZONOS3-Mini 不接受该字段，适配层不发送。ZONOS3-Mini 只接受中文：适配层把 trans_app 的 `zh-Hans`、旧配置的 `cmn` 等中文别名统一映射为 `zh-Hans`（Win_AI_Server 再映射到官方 `cmn`），其他语言在提交前拒绝。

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
| `submit` | `meta.task_id` + 二进制体（请求体） | `{taskId, status}` |
| `query` | `meta.task_id` | `{task_id, status, result, error}` |
| `queryBatch` | 二进制体 `{"task_ids": [...]}`（任务号在体里，不在帧头） | `{results: [...]}` |
| `download` | `meta.path`（URL 路径，如 `/download/xx.opus`；百分号编码由服务端解码） | 分块推送，最后一块 `end: true` |
| `ping` | — | `{op: "pong"}` |

请求头的形状：

```json
{"v": 1, "id": "<客户端编号>", "op": "submit", "meta": {"task_id": "t-1"}, "length": 18}
```

随后紧跟 `length` 字节的二进制体；无体请求 `length` 为 0。响应可乱序，靠 `id` 关联。
`length` 与实际载荷不符即拒收，响应 `status: "error"`、`error: "bad_frame"`，不进入业务。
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
| `SGLANG_URL` | `http://localhost:8000/v1/audio/speech` | SGLang/MOSS 上游端点，必须写完整 http(s) 地址 |
| `SGLANG_TIMEOUT_SECONDS` | `3600` | SGLang 单次 HTTP 超时（秒） |
| `SGLANG_MAX_ATTEMPTS` | `3` | SGLang 生成+质检最大尝试次数（含首次；保持原 MOSS 行为） |
| `WIN_AI_URL` | `http://127.0.0.1:8101` | Win_AI_Server 根地址（不带 `/v1/jobs`）；ZONOS3-Mini 与 Ming 共用。旧名 `MING_URL` 仍被接受，两者同时设置时必须一致；旧 `ZONOS3_URL` 已废弃并被忽略 |
| `ZONOS3_TIMEOUT_SECONDS` | `1800` | ZONOS3-Mini 单个 Job 总预算（秒；提交 + 轮询 + 下载）；生产长段建议不低于 300 |
| `ZONOS3_CONCURRENCY` | `1` | ZONOS3-Mini 在途 Job 上限（信号量；CPU 单并发） |
| `ZONOS3_MAX_ATTEMPTS` | `1` | ZONOS3-Mini 生成+质检最大尝试次数（含首次；默认不重复慢速合成） |
| `MING_TIMEOUT_SECONDS` | `600` | Ming 单个 Job 总预算（秒；提交 + 轮询 + 下载） |
| `MING_CONCURRENCY` | `1` | Ming 在途 Job 上限（信号量；Win_AI_Server 串行执行） |
| `MING_POLL_INTERVAL_SECONDS` | `1.0` | Win_AI_Server Job 轮询间隔（秒）；ZONOS3-Mini 与 Ming 共用 |
| `MING_MAX_ATTEMPTS` | `1` | Ming 生成+质检最大尝试次数（含首次） |
| `AUDIO_DIR` | `static_audio` | 产物目录，启动期校验存在且可写 |
| `DISK_USAGE_START` | `0.80` | 起压线：已用率不高于此值时，成功产物不按时间删 |
| `DISK_USAGE_LIMIT` | `0.90` | 保留时间降到下限的已用率 |
| `DISK_USAGE_CRITICAL` | `0.95` | 强制回收线：超过后删到回落到 `DISK_USAGE_LIMIT` |
| `RETENTION_FLOOR_SECONDS` | `300` | 保留时间下限（秒） |
| `RETENTION_MAX_SECONDS` | `1800` | 保留时间上限（秒），在 `DISK_USAGE_START` 处生效 |

已用率按小数写（`0.9`，不是 `90`）。五个值在启动期校验，非法即拒绝启动。两个上游地址（`SGLANG_URL` / `WIN_AI_URL`，或旧名 `MING_URL`）与三个后端的超时、并发、尝试次数、轮询间隔也在启动期校验（正整数 / 正数 / 完整 http(s) 地址），非法即拒绝启动。

`ZONOS3_MAX_ATTEMPTS` / `MING_MAX_ATTEMPTS` 默认 1：本地 CPU/NPU 单段慢，适配层内重试会重复合成并放大总耗时；失败由任务终态回报调用方，再由上层按自己的策略重试。SGLang 并发保持原行为（由全局 `MAX_CONCURRENT_TASKS` 与上游容量控制，不另设信号量）；ZONOS3 / Ming 的并发限制用后端级信号量实现，在途任务排队等待信号量；不改变同一 `task_id` 互斥重跑语义。ZONOS3 / Ming 共用 Win_AI_Server Job 客户端：单次提交/查询/下载的 HTTP 超时（上限 30 秒）或总预算耗尽都映射为 `tts_upstream_timeout`，不在适配层内隐式重试；Job 失败（`failed` / `cancelled` / `interrupted`）映射为 `tts_upstream_job_failed`。超时只结束本次轮询并回报失败，已提交到 Win_AI_Server 的 Job 可能继续执行（其 Job 不支持取消运行中任务）。

### 包源

`uv.lock` 里写死了包源（当前是**清华镜像**），同步时按它下载，所以启动脚本**没有** `PYPI_INDEX`
之类的开关——给了也不生效。境外部署需重新生成锁文件并提交：

```bash
uv lock --index-url https://pypi.org/simple
```

## 启动期检查

配置不合法或运行前置缺失时，**一次性报完所有问题**并拒绝启动，不会拖到某个 TTS 任务中途才炸：

- `PORT` 范围、`SGLANG_URL` / `WIN_AI_URL`（或旧名 `MING_URL`）形态，以及各后端超时、并发、尝试次数与轮询间隔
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
uv lock --index-url https://pypi.tuna.tsinghua.edu.cn/simple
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
| `processing` | 正在生成 |
| `success` | 完成，`result` 是 opus 下载路径 |
| `failed` | 失败，`result` 是原因 |

任务状态只存在进程内存的字典里，进程重启即丢。没有落盘，也没有重启恢复：
本项目只缓存可复用产物，不承担「可恢复的产物生产」。
重启后查询任何任务号都返回 `failed`（`result=Task not found`），不会按旧请求体重派。
同 `task_id` 重复提交把任务重置为 `pending` 并重新派发，旧结果被清掉。

清理策略由磁盘用量驱动，每 60 秒巡检一次。用量取 `AUDIO_DIR` 所在文件系统的**整体**已用率。

| 已用率 | 成功产物保留 | 失败产物保留 |
|---|---|---|
| ≤ 80% | 不按时间删，一直留着 | 3 天 |
| 80%–90% | 从 30 分钟线性降到 5 分钟 | 3 天 |
| > 90% | 5 分钟 | 3 天 |
| > 95% | 强制回收，删到回落到 90% | 同样被强制回收，且先于成功产物被删 |

两条硬约束：

1. `pending` / `processing` 任务的文件永不删。TTS 单次超时按后端配置（默认最长 3600 秒），这些文件可能正在写。
2. 强制回收无视保留时间，按「失败优先、同类最旧优先」删。删不够目标量时记 `shortfall_bytes`，不假装成功。

80% 是硬起点：越过它，超过 30 分钟的产物立即进入删除候选。否则用量会停在 80% 上方不回落。

## 同一 task_id 的执行互斥

同一 `task_id` 同时只允许一个执行体。重复提交会派发新的执行体，两个执行体都在写
`<task_id>.wav` / `.opus`，并发重入会让产物互相覆盖。

执行中再次提交同一 `task_id` 时，最新请求体被记为待重跑，由当前执行体跑完后接着跑一轮
（日志 `task_queued_after_running` / `task_rerun`）。不丢弃后到者：提交接口已把任务重置为
`pending`，丢弃会让它永远停在 `pending`。

接着跑的轮数上限 `MAX_RERUN_ROUNDS`（3 轮）。超出后释放并记 `task_rerun_capped`，
调用方再提交即重新排队——避免调用方持续重试时长期占住线程与编码信号量。

执行体抛异常时无条件释放占位并清掉待重跑意图（日志由任务自身记 `task_failed`）。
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

## 目录结构

```
asyncProxyServer/
├── main.py                    FastAPI 入口与启动期检查
├── env_config.py              配置与依赖锁检查
├── log_sink.py                日志折行渲染 + 有界队列批量落盘
├── retention.py               磁盘用量 → 保留时间映射（纯函数）
├── tts_quality.py             时长挤碎 / 拉伸检测
├── tts_backends.py            按 model 路由 SGLang / Win_AI_Server（ZONOS3、Ming）的适配层
├── conftest.py                让 test/ 下的测试能导入项目根模块
├── start_asyncProxyServer.sh  生产唯一入口：装依赖 + pm2 启动
├── pyproject.toml             依赖声明（钉版本）
├── uv.lock                    整棵依赖树的精确版本
├── .env.example               配置模板
└── test/
    ├── test_env_config.py     单测
    ├── test_log_format.py
    ├── test_log_sink.py
    ├── test_no_persistence.py
    ├── test_retention.py      单测
    ├── test_stuck_pending.py
    ├── test_task_mutex.py
    ├── test_task_store.py     任务字典：提交幂等、查询、并发安全
    ├── test_tts_quality.py
    ├── test_tts_backends.py   多后端请求/轮询/错误映射单测（全 mock）
    ├── test_backend_routing.py 按 model 路由与重试次数单测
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
