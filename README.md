# 网关固件 A/B 分批传输 · 本地演练（FastAPI + SQLite + 独立看门狗）

慢链路场景的本地模拟：固件按页分批传（每页 **256B**、最多 **16 页 / 4096B**、A/B/目标镜像等长），
通过“备用区同页沿用 + 原页 / `XOR+zlib` 差分”压缩传输，受 **累计传输正文字节上限** 与
**设备基页读取次数上限** 两项预算约束；支持单步传写、断点续装、整区 SHA-256 校验门、
试启动确认与“未确认再重启即回退旧区”。

**独立看门狗**：试启动的网关卡住时，独立看门狗进程把服务切回旧区 ——
在 `/docs` 设置试启动无响应时限，可挂起实际提供 API 的进程做演练；看门狗探测该进程，
未确认的试启动连续无响应达到时限即自动回退：读取实际启动的已确认区镜像后在**原地址**恢复 API，
每次回退只记一条启动日志，并报告“判定超时 → 恢复服务”用时与演练期间网关服务进程峰值。

- API 文档（Swagger UI）：<http://127.0.0.1:8000/docs>
- 全部状态（分区字节、会话、逐页进度、启动事件、看门狗计时/回退状态）落 SQLite，**服务进程重启不丢进度**。
- 无外部服务，仅依赖 `fastapi` + `uvicorn`（看门狗/编排器只用标准库）。

---

## 1. 快速开始

### 方式 A：本地虚拟环境

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

# 默认 SQLite: data/gateway.db（可用 DB_PATH / GATEWAY_DB_PATH 覆盖）
# 方式 1：编排器一次拉起“网关服务进程 + 独立看门狗进程”
.venv/bin/python -m app.supervisor

# 方式 2：分开跑（两个终端）
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
.venv/bin/python -m app.watchdog
```

打开 <http://127.0.0.1:8000/docs>：

1. `POST /api/admin/init`：直接用示例 body `{"pages": 8, "seed": 7}` 初始化 A/B，默认 **从 A 启动**；
   也可传 `image_a_hex` / `image_b_hex`（hex 或 `base64:` 前缀）自定义等长镜像。
2. `GET /demo/plan-request`：按当前分区生成一个同时包含 `same / raw / xor_zlib` 页的目标，
   返回可直接粘贴给 `POST /api/installs/plan` 的 `request_body`（默认上限取无约束最优组合代价，必然受理）。
3. `POST /api/installs/plan` → `POST /api/installs/current/step` 逐页传写。
4. `POST /api/boot/reboot` 模拟重启（每次启动发放**启动号**）；`POST /api/boot/confirm` 带启动号确认试启动。
5. 看门狗演练：`PUT /api/watchdog/config` 设置 `unresponsive_timeout_ms`（试启动无响应时限）与
   `cold_start_delay_ms`（旧区模拟冷启动延时）→ 试启动后 `POST /api/admin/hang` 挂起网关进程
   → 看门狗超时自动回退，`GET /api/watchdog/report` 查看“判定超时 → 恢复服务”用时与进程峰值。

### 方式 B：Docker Compose

```bash
docker compose up --build
# 打开 http://127.0.0.1:8000/docs
```

`docker-compose.yml` 把 SQLite 放在命名卷 `gateway-data:/data`（容器内 `DB_PATH=/data/gateway.db`），
重建/重启容器后安装进度仍在。容器默认命令为 `python -m app.supervisor`：
同一容器内拉起**两个独立进程**（uvicorn 网关服务 + 独立看门狗），看门狗崩溃会被单独重启，
计时与回退进度从 SQLite 恢复。

---

## 2. 端到端自动演练（断点续装 + 未确认回退 + 失败门）

`scripts/drill.py` 只用标准库，会自动：初始化 → 验证拒绝路径 → 受理组合 → 传 2 页 →
模拟设备重启（仍启 A）→ **`SIGKILL` 并重新拉起 uvicorn 进程** → 校验 SQLite 中的进度/累计值并续传
（旧页不重传）→ 末步自动 SHA-256 → 重启试启动 B → 不确认再重启回退 A →
全 `same` 零传输复装并 `confirm` 成功切换 B → 篡改分区验证 SHA 失败门。

```bash
.venv/bin/python scripts/drill.py
```

### 看门狗端到端演练（试启动卡死 → 自动回退旧区）

`scripts/watchdog_drill.py` 只用标准库，会自动拉起**真实 uvicorn 网关进程 + 独立看门狗进程**：

1. 试启动后 `SIGSTOP` 挂起实际提供 API 的进程 → 看门狗探测连续无响应达时限 →
   自动回退旧区、原地址恢复 API，校验**只记一条启动日志**、报告含恢复用时与进程峰值；
2. 回退已先提交后 `confirm` 返回 409（确认与超时回退**先提交者胜**）；
3. **单独重启看门狗**：从最近一次成功探测继续计时（实测 2.69s ≈ 时限 2.5s，而非从重启重计）；
4. 尚未探测成功时重启看门狗：从试启动时刻计时；
5. 回退途中**两次**杀掉看门狗（冷启动延时中 / 冷启动后）：回退接着完成，
   每次回退**最多冷启动旧区一次**（恢复服务的就是已记录的那个新进程 pid）；
6. 确认后挂起网关：已确认进程继续服务，看门狗不产生任何回退/日志；
7. 旧启动号的确认返回 409 且不影响后续试启动。

```bash
.venv/bin/python scripts/watchdog_drill.py
```

核心算法与看门狗计时纯函数单测（不依赖网络/服务）：

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### 实测结果（本仓库交付前实跑）

- 单元测试：**14/14 通过**（镜像边界、hex/base64、XOR 还原、组合最优性独立穷举复核、16 个选择页 `2^16` 枚举性能、看门狗计时起点/配置纯函数）。
- 端到端演练：**69 项断言全部通过**（`ALL DRILL CHECKS PASSED (69 assertions)`），其中实测到的一组逐页方案：

```text
page  0: raw      256B reads=0 (raw=256, xor=18)
page  1: xor_zlib  12B reads=1 (raw=256, xor=12)
page  2: same       0B reads=0
page  3: raw      256B reads=0 (raw=256, xor=12)
page  4: raw      256B reads=0 (raw=256, xor=12)
page  5: raw      256B reads=0 (raw=256, xor=267)   # 随机页不可压缩，自动选 raw
```

启动事件链（演练实跑输出，SHA 为摘要前缀）：

```text
init    slot=A role=confirmed  初始化 A/B，默认从 A 启动
boot    slot=A role=confirmed  安装尚未完成：重启后仍启动旧区，已写页保留可续传
boot    slot=B role=trial      整区 SHA-256 已通过：本次重启试启动新区
boot    slot=A role=rollback   试启动后未确认即再次重启，回退到已确认区 A
boot    slot=B role=trial      全 same 零传输复装后再次试启动
confirm slot=B role=confirmed  确认 B 为新的默认启动区
boot    slot=B role=confirmed  确认后重启正常进 B
boot    slot=B role=confirmed  SHA-256 校验失败：继续使用旧区，禁止试启动（另一版被篡改后）
```

> 说明：最后一条是“另一目标区被篡改、校验失败”的场景，此时旧确认区已经是 B，故继续启动 B。

- 看门狗演练：**66 项断言全部通过**（`ALL WATCHDOG DRILL CHECKS PASSED (66 assertions)`），
  实测事件链（4 次超时回退、每次只一条日志）：

```text
boot=2  slot=B role=trial      试启动新区
boot=3  slot=A role=rollback   连续无响应 3045.8ms ≥ 时限 2500ms，看门狗自动回退 A
boot=5  slot=A role=rollback   单独重启看门狗后从最近成功探测续时：2686.7ms ≥ 2500ms
boot=7  slot=A role=rollback   未探测成功时从试启动时刻计时：2719.2ms ≥ 2500ms
boot=9  slot=A role=rollback   回退途中看门狗被杀 2 次仍接着完成：2038.8ms ≥ 2000ms
boot=11 slot=A role=confirm    旧启动号确认 409 后，正确启动号确认成功
```

回退报告实测：`判定超时 -> 恢复服务 4575.0ms（含旧区冷启动延时 4000ms，看门狗重启 2 次），
演练期间网关服务进程峰值 54.8MB`。

---

## 3. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| `/docs` 初始化 A、B，从 A 启动 | `POST /api/admin/init`，写 `partitions(A/B)` 与 meta `confirmed_slot=A`，并落一条 init 事件 |
| 提交目标镜像与两项上限 | `POST /api/installs/plan`：字段 `target_image_hex`、`max_transfer_bytes`（传输正文字节上限）、`max_base_reads`（基页读取上限） |
| 一次只装一版 | 全局 `OPS_LOCK` + meta `active_session_id`；存在 `installing/verified/trial` 会话时再提交返回 `409 ACTIVE_INSTALL_EXISTS` |
| 等长 / ≤16 页 / 256B | `firmware.validate_image`：必须整页、1..16 页；目标长度必须等于分区长度，否则 `422` |
| 备用区相同页直接沿用 | 规划时逐页比较目标页与**非确认区（备用区）当前页**，相同即 `same`，0B/0 读、状态 `reused`，永不重传 |
| 原页 或 XOR+zlib 差分 | `raw`：256B/0 读；`xor_zlib`：`zlib.compress(T_i XOR Base_i, 9)`，正文长度计费，还原需 1 次基页读取 |
| 有组合满足两上限才受理，无解不改分区 | 对非 same 页枚举全部 raw/xor 组合（≤2^16），筛选同时满足两上限者；无解返回 `422 NO_FEASIBLE_COMBINATION` 与代价诊断，**此前无任何写库/写分区动作**（有测试比对分区 hex 前后一致） |
| 组合选择口径 | 可行组合中取“累计传输字节最少”（慢链路优先），并列取基页读取更少，再并列按确定性顺序；响应给出 `feasible_combinations` 数量与每页 raw/xor 备选代价 |
| 单步传写一页 | `POST /api/installs/{id}/step`（id 可为 `current`），按页序写最早 `pending` 页；响应含本步正文 `payload_base64`、本步/累计传输字节、本步/累计基页读取、还原页短 SHA |
| 设备读基页还原 | xor 步在服务内模拟设备：从 `base_slot`（已确认启动区）读同号基页 → `zlib.decompress` → XOR 还原 → 校验页长后写目标区，并令 `base_reads += 1` |
| 报告累计传输字节/基页读取 | 会话表持久化 `transferred_bytes`、`base_reads`，每次 step / GET 都返回 |
| 安装中重启仍启旧区 | `POST /api/boot/reboot` 见 `installing` 会话时选 `confirmed_slot`，原因“安装尚未完成” |
| 已写页无需重传（断点续装） | 每页状态 `pending/written/reused` 与累计计数都在 SQLite；演练 `SIGKILL` 进程后重启，已写 2 页与累计值不变，续传页号恰为剩余页 |
| 整区 SHA-256 过才允许试启动 | 最后一页写完自动整区校验，也可 `POST .../verify`；哈希存 `sessions.target_sha256`。`verified` 后下一次 reboot 才进 trial；`failed` 时 reboot 仍选旧确认区 |
| 试启动后确认才改默认区 | `POST /api/boot/confirm` 仅在 `boot_phase=trial` 时可用，唯一修改 `confirmed_slot` 的入口；否则 `409 NO_PENDING_TRIAL` |
| 未确认再重启即回旧区 | trial 状态下再调 reboot：选旧 `confirmed_slot`、角色 `rollback`，会话置 `rolled_back`，清 trial/active；再 confirm 返回 409 |
| 每次模拟启动读取所选分区并返回摘要 | reboot/confirm 都真实从 SQLite 读出整个分区，返回 `sha256/size_bytes/page_count/pages[].sha256_12`，并写 `boot_events`；`GET /api/boot/logs` 可查 |
| **试启动卡住时独立看门狗切回旧区** | `app/watchdog.py` 是**独立 OS 进程**（`python -m app.watchdog` 或编排器/compose 拉起），与网关服务进程互不影响 |
| `/docs` 设置试启动无响应时限 | `PUT /api/watchdog/config` 的 `unresponsive_timeout_ms`（另有探测周期/超时、旧区冷启动延时），落 SQLite，看门狗每周期重读即时生效 |
| 挂起实际提供 API 的进程做演练 | `POST /api/admin/hang`（`seconds` 可空）：先返回响应再 `SIGSTOP` 本进程；可选自动 `SIGCONT` 恢复 |
| 看门狗探测该进程 | 每周期 `GET /api/health`（带连接/读超时），响应含 `pid` 与 `boot_id`；同时采样 `/proc/<pid>` RSS 维护峰值 |
| 未确认试启动连续无响应达时限即回退 | 计时起点 = 最近一次**启动号匹配**的成功探测，否则试启动时刻；`now - base ≥ timeout` 即在 `BEGIN IMMEDIATE` 事务内提交回退 |
| 读已确认区镜像后在原地址恢复 API | 回退事务内读取 `confirmed_slot` 整区镜像算摘要；随后杀旧进程、按冷启动延时在原 `host:port` 拉起新 uvicorn，探活成功即恢复 |
| 每次回退只记一条启动日志 | 回退判定时插入唯一一条 `boot_events(role=rollback)`，恢复报告合并进同一行（UPDATE），看门狗重启不重复插入 |
| 单独重启看门狗后续时 | 成功探测（`wd_last_probe_ok_*`）与试启动时刻（`trial_started_ts`）都持久化：有匹配探测从探测续时，否则从试启动计时 |
| 已开始的回退接着完成 | 回退状态机（`decided/killed/cold_started/restored`）持久化在 `wd_rollback`，看门狗重启后按阶段幂等续做 |
| 确认须带启动号，先提交者胜 | `POST /api/boot/confirm` 必填 `boot_id`；confirm 与看门狗回退判定都在 `BEGIN IMMEDIATE` 事务内复查 `boot_phase='trial'`，先提交者生效，另一方 409/放弃 |
| 已确认进程继续服务 | 看门狗只在 `boot_phase='trial'` 时计时/回退；确认后挂起进程也不会触发回退（演练第 6 步实测） |
| 旧启动号不影响后续试启动 | 启动号单调递增；旧号 confirm 得 `409 STALE_BOOT_ID`；探测只认可当前试启动号，旧号成功探测不作计时起点 |
| 旧区模拟冷启动延时 | `cold_start_delay_ms`：杀旧进程后延迟该时长再拉起；以 `killed_ts` 持久化，看门狗重启只补剩余延时 |
| 每次回退最多冷启动旧区一次 | `cold_started_ts`/`new_gateway_pid` 落库后才算冷启动；看门狗在 Popen 与落库间崩溃也会认领已注册的新进程，绝不二次拉起 |
| 报告恢复用时与进程峰值 | `GET /api/watchdog/report` 与回退日志 `summary.report`：`recovery_ms`（判定超时→恢复服务）、`gateway_peak_rss_bytes`（VmHWM 采样峰值） |
| docker compose 启动 | `Dockerfile` CMD 改为 `python -m app.supervisor`（同容器拉起网关+看门狗两进程），`docker-compose.yml` 传 `GATEWAY_HOST/PORT` |

### 启动状态机

```text
init → normal(confirmed=A)
          │ plan 受理
          ▼
      installing ◄──── 进程被杀/重启后从 SQLite 恢复（期间 reboot 仍启 A）
          │ 全部页 written/reused + SHA-256 OK
          ▼
       verified
          │ 下一次 reboot（发放新启动号）
          ▼
         trial(B，未确认，看门狗计时中)
          ├── confirm(boot_id 匹配) ──────────► confirmed=B（normal）
          ├── 再次 reboot（未确认）───────────► rollback → normal，confirmed 仍为 A
          └── 看门狗探测连续无响应 ≥ 时限 ─────► rollback → normal，confirmed 仍为 A
                                                 （杀旧进程 → 冷启动延时 → 原地址恢复 API）
```

SHA-256 不通过时会话为 `failed`，任何 reboot 都不会试启动目标区。
确认与看门狗超时回退**先提交者胜**：两个事务都在 `BEGIN IMMEDIATE` 内复查 `boot_phase='trial'`。

---

## 4. 主要 HTTP 接口

| 方法/路径 | 作用 |
| --- | --- |
| `POST /api/admin/init` | 初始化/重置 A、B 与启动状态 |
| `POST /api/admin/hang` | 挂起实际提供 API 的本进程（SIGSTOP），可选自动恢复；演练看门狗回退 |
| `GET  /api/partitions[?include_hex=true]` / `GET /api/partitions/{A|B}` | 分区摘要/完整 hex |
| `POST /api/installs/plan` | 提交目标镜像 + 两项上限，规划并受理唯一安装 |
| `GET  /api/installs/current` / `GET /api/installs/{id}` | 会话与逐页进度 |
| `POST /api/installs/{id}/step` | 传写一页（`id=current` 可用；body 可空） |
| `POST /api/installs/{id}/verify` | 重新做整区 SHA-256 校验 |
| `POST /api/installs/{id}/cancel` | 取消占用；已写页保留（之后可作 same 页沿用） |
| `POST /api/boot/reboot` | 模拟重启（按状态机选分区并返回摘要与启动号） |
| `POST /api/boot/confirm` | 带启动号确认当前试启动区为默认区 |
| `GET  /api/boot/state` / `GET /api/boot/logs` | 启动状态 / 启动事件链 |
| `GET  /api/watchdog/config` / `PUT /api/watchdog/config` | 看门狗配置：试启动无响应时限、探测周期/超时、旧区冷启动延时 |
| `GET  /api/watchdog/status` | 看门狗心跳、当前计时、进行中的回退、网关进程 RSS/峰值 |
| `GET  /api/watchdog/report` | 最近一次回退报告：判定超时→恢复服务用时、演练期间网关进程峰值 |
| `GET  /demo/plan-request` | 生成贴 `/docs` 即可用的演示请求体 |

计量口径：传输字节只计固件正文（raw=256/页，xor=zlib 正文长度，same=0），
JSON/base64 封装与 HTTP 开销不计；基页读取每个 `xor_zlib` 页计 1 次。

---

## 5. 目录结构

```text
app/
  firmware.py   # 纯算法：校验/XOR/zlib/摘要、代价模型、2^16 组合枚举
  storage.py    # SQLite schema、连接与 meta 助手（BEGIN IMMEDIATE 事务）
  schemas.py    # Pydantic 请求模型（/docs 示例）
  main.py       # FastAPI 路由、安装/启动状态机、看门狗配置/报告端点、挂起演练
  watchdog.py   # 独立看门狗进程：探测/超时判定/回退执行/峰值采样（标准库）
  supervisor.py # 编排器：同容器拉起网关+看门狗，看门狗退出单独重启
scripts/
  drill.py          # 标准库端到端演练（断点续装+未确认回退+失败门，69 项断言）
  watchdog_drill.py # 看门狗端到端演练（挂起回退/重启续时/接着完成，66 项断言）
tests/
  test_firmware.py  # unittest 核心算法测试
  test_watchdog.py  # unittest 看门狗计时/配置纯函数测试
Dockerfile
docker-compose.yml
requirements.txt
```

---

## 6. 待完成项 / 已知限制（如实说明）

1. **Docker 未在本交付环境实跑**：该沙箱内没有 `docker`/`podman` CLI 也没有 daemon/socket，
   因此只完成了 `docker-compose.yml` 的 YAML 解析校验，并用同一 `requirements.txt` 在本地
   `.venv` 实跑了 uvicorn 全流程。`docker compose up --build` 的镜像构建/卷持久化需在有
   Docker 的环境做最终确认（Dockerfile 本身为标准 python:3.11-slim + uvicorn 启动）。
2. **设备端是服务内模拟器**：XOR 还原、基页读取计数、写页都在同一个 FastAPI 进程内完成，
   没有独立的真实网关客户端 / 串口或 OTA 传输协议；HTTP 只传 JSON（可选返回 `payload_base64`），
   未模拟真实字节链路时延。
3. **并发模型面向本地演练**：网关进程内 `RLock` + 全部 `BEGIN IMMEDIATE` 事务，
   网关与看门狗两个进程通过 SQLite 写锁互斥；多 uvicorn worker/多副本部署需要
   改成事务级互斥或外部锁（当前看门狗也只认单网关进程）。
4. **无鉴权 / 无 HTTPS / 无多租户**：`/api/admin/init`、`/api/admin/hang` 可重置/挂起服务，
   仅限本地演练，勿直接暴露。
5. **镜像模型按题设封顶 16×256B**：目标镜像整体经 JSON/hex 提交（≤4KB 原始字节），
   没有实现更大固件的分片上传/断点对象存储；页序当前要求按 index 顺序传写
   （已写页天然跳过，指定乱序会返回 `PAGE_ORDER_MISMATCH`）。
6. **失败修复策略较简单**：`failed` 会话允许重新 `verify`，但没有“只重传坏页”的专用修复流程；
   `cancel` 不回滚已写字节（这是特性：这些页可在下一版规划时作为备用区 same 页沿用）。
7. **看门狗只处理“未确认试启动”**：已确认/常规启动的网关进程挂起或退出时，看门狗不干预
   （编排器会在非试启动/非回退期间重新拉起异常退出的网关）；看门狗自身不探测除
   `/api/health` 外的业务接口。
