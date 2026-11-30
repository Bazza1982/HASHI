# 运维配置清理清单与回滚方案 — 2026-12-01

白板卡：`5e714de5-e9d6-444c-8ee5-3bea1ee19c4c`（Hashi / 运维配置清理）
作者：yun@HASHI4｜取证时间：2026-12-01T09:45–09:56+11:00（AEDT）

## 范围与纪律

- 本文只是**可执行清单**，不含任何已执行的生产变更。所有写操作由人工运维窗口执行。
- 四项均按保守口径定死，**不再留选项**：
  1. rika 旧 anatta：只归档，不删除。
  2. BGE：保留告警、只降噪，不改判定阈值、不改回退行为。
  3. 三条死连接：禁用，并写清恢复方法。
  4. Exchange：维持现状，只记录探活结论与下次复测时机。
- 通用纪律：每一项执行前先备份；执行后回读确认；任何一步失败立即按该项回滚步骤恢复，不继续下一项。

### 修订记录

- v1（2026-12-01T10:05+11:00）：初版清单，四项各给证据、影响面、执行与回滚。
- v2（2026-12-01T10:35+11:00）：按第 1/5 轮复审整改三项 P1——
  1. 第 2 项 BGE 去掉「合并后重启 Core」：该文件不在 `CORE_SOURCE_PATHS`，改按 Layer 2 热更新（定向 `/reboot` 或 `/reboot max`），并把「进程已加载目标版本」列入验收。
  2. 第 3 项 Workbench 验收改为「变更前游标 + 变更后只数新增」，两份实例分别回读，不再用尾部窗口；并写明日志无连接身份字段的归因边界。
  3. 第 4 项 Exchange 拆成「Origin 监听与公网就绪 / HASHI4 客户端 ready / 已授权路由」三段正向取证，明确禁用态下「无 CONNECTION_FAILED」不构成证据。

---

## 第 1 项｜rika 工作区旧 anatta 配置：归档

### 现状证据（2026-12-01 09:45 取证）

| 检查 | 结果 |
| --- | --- |
| `C:\Users\thene\projects\HASHI4\workspaces\rika\anatta_config.json` | 存在，1311 B，mtime 2026-08-19 22:45，`"mode": "off"` |
| 同目录 `post_turn_observers.json` | 只注册 `orchestrator.memory_plus_mode:build_memory_plus_observer` |
| 同目录 `_retired\` | 不存在（归档时新建） |
| `worker-*.log` 中 `was retired` | 最后一条 2026-11-30 10:02:43；此后 24 小时 0 条 |
| 代码读取方 | 主代码已无 anatta 模块；全仓无代码读取该文件（仅 CHANGELOG 与迁移文档提及） |

告警本身已自行消失（rika 的 observer 文件在 2026-11-30 20:59:21 被重写），本次只处理遗留文件。

### 影响面

- 无读取方，归档后功能、记忆观察器、人格参数均不受影响。
- 文件内容是旧 affect-drive 配置（`drive_registry` 七项 + `mode: off`），保留价值仅在留档。

### 执行步骤

```powershell
$base = "C:\Users\thene\projects\HASHI4\workspaces\rika"
New-Item -ItemType Directory -Path "$base\_retired" -Force | Out-Null
Move-Item "$base\anatta_config.json" "$base\_retired\anatta_config.json"
```

### 回滚步骤

```powershell
Move-Item "C:\Users\thene\projects\HASHI4\workspaces\rika\_retired\anatta_config.json" "C:\Users\thene\projects\HASHI4\workspaces\rika\anatta_config.json"
```

### 验收

```powershell
Test-Path "C:\Users\thene\projects\HASHI4\workspaces\rika\anatta_config.json"   # 期望 False
Test-Path "C:\Users\thene\projects\HASHI4\workspaces\rika\_retired\anatta_config.json"  # 期望 True
```

---

## 第 2 项｜BGE 回退告警：只降噪，不改判定

### 现状证据（2026-12-01 09:52 取证）

| 检查 | 结果 |
| --- | --- |
| 模型目录 `C:\Users\thene\hashi_models\bge-m3-int8` | 存在，35 个文件，2,205 MB |
| 近 24h `Semantic vector memory encoder unavailable` | 3,713 条（其中 `core_restart_20261127_203000896.stdout.log` 3,609 条，其余散落各 `worker-*.log`） |
| 告警文本位置 | `orchestrator/bridge_memory.py:112-117`（`hashi.bridge_memory` logger，WARNING） |
| 现有抑制 | `orchestrator/bridge_memory.py:103-111`，按 (workspace, 调用栈前 7 帧, 异常类型, 缺失模块) 去重，窗口 **60 秒** |
| 触发原因 | Functions 运行时缺 `numpy`/`onnxruntime`，`ModuleNotFoundError` → 回退 local-hash |

### 口径（本次定死）

- **保留** WARNING 级别与原文案，保留 local-hash 回退决策，**不改**触发条件与阈值。
- 只做降噪：把同一 key 的抑制窗口从 60 秒放宽为**每进程一次**（或等价的长窗口，例如 6 小时），并在每次抑制时累计计数，下一次实际输出时带上 `suppressed=N` 摘要。
- 这是一处**代码改动**，按纪律另开代码卡（不在本卡、不在本 PR），改动面仅限 `orchestrator/bridge_memory.py` 的去重窗口与计数，不动回退逻辑。

### 影响面

- 仅影响日志条数，不影响检索结果：缺依赖时仍然回退 local-hash，行为与当前完全一致。
- 若后续真正启用 BGE（另立卡：为 Functions 运行时安装 vector extra），需要重新评估该窗口，避免真正的首次错误被过度抑制。

### 生效方式（不得冷重启 Core）

`orchestrator/bridge_memory.py` **不在** `orchestrator/runtime_contract.py:50-61` 的 `CORE_SOURCE_PATHS` 之内，属 Layer 2 Functions 行为，不是 Core 代码。按 `AGENTS.md:31-33`（“Normal Function changes adopt through hot `/reboot`, never a Core cold restart”）与 `docs/HASHI_LAYERED_RUNTIME_BOUNDARIES.md:193-195`（Agent 行为用定向 Worker `/reboot`，共享服务用 `/reboot max`），本项的生效与回滚一律走热更新。

层级判定证据（供 BGE 代码卡确认，不在本 PR 下结论）：

- 告警实际落在各 Agent 的 `logs\worker-*.log`，按工作区分别计数；
- `orchestrator/bridge_memory.py` 由 `orchestrator/flexible_agent_runtime.py:117` 与 `adapters/ollama_context.py:71` 导入，即 Agent 运行时链路。

因此 BGE 代码卡**必须先用运行态证据确认受影响的是 Agent Worker 还是共享 Functions**：

- 若为 Agent Worker → 对该 Agent 执行定向 `/reboot`；
- 若为共享 Functions → 执行 `/reboot max`。

无论哪一种，都**不得**冷重启 Core。

### 执行步骤（代码卡落地后）

1. 代码卡专项改动 → PR → 代码审核 → 合并。
2. 按上一节判定的层级执行对应热更新（定向 `/reboot` 或 `/reboot max`）。
3. 确认目标进程**确实已加载目标版本**（见验收第 1、2 条），这一步不通过就视为未生效。
4. 观察 24h：`Semantic vector memory encoder unavailable` 条数应从千级降到「每进程数次」。

### 回滚步骤

1. 回退该 PR 的合并提交。
2. 用**同一层级**的热更新把进程切回回退版本（定向 `/reboot` 或 `/reboot max`，与生效时一致）。
3. 再次用验收第 1、2 条确认进程已加载回退版本。

不得以“重启 Core”作为回滚手段。本条不涉及配置或数据，无状态残留。

### 验收（三条必须同时成立）

**第 1 条｜目标进程已加载目标版本**：取受影响进程自身的版本回执（`orchestrator/version_info.py` 输出的 `commit`／`build_time`／`generation_id`／`build_id`），与**后续 BGE 代码卡的合并提交**逐项比对一致。

目标版本一律取那张代码卡的合并提交，**不是**本清单 PR 的提交：本 PR 只增删文档，不产生任何进程版本；拿它当目标版本，等于要求进程报告一个不存在的版本。

**第 2 条｜该进程确实被换过，且新进程的启动／采用晚于本次热更新的**发起**时刻**：

**这一条必须按热更新路径分开判。** 共享路径（`/reboot max`）与定向路径（针对单个 Agent 的 `/reboot`）写进回执的字段不同，混用会把一次成功的定向更新判成未生效。

**（2a）共享 Functions 路径——`/reboot max`**

1. **身份变化**：`pid` 变了（`old_pid` → `new_pid`），Worker nonce 由旧值换成新值（`old_worker_nonce` → `expected_worker_nonce`），且 `generation_id`／`observed_generation_id` 等于**公开回执里的 `shared_generation_id`**。
2. **时间关系**：Worker 自报的 `worker_started_at`／`worker_adopted_at` 晚于**回执里的 `created_at`（操作发起时刻）**。

**（2b）定向 Agent 路径——针对单个 Agent 的 `/reboot`**

定向路径**不写 `shared_replacement`**，所以**公开回执里的 `shared_generation_id` 恒为 `null`**：`orchestrator/reboot_manager.py` 的投影函数 `_operation_projection()`（本机检出 c89ab923：:1215-1287，字段在 :1265）只从 `record["shared_replacement"]` 取该字段，而该对象只在共享路径由 `_stage_shared_replacement()`／`_publish_shared_replacement()` 写入。定向路径写的是**逐目标**字段（`_perform_restart()` 的 `committed` 块，:2888-2911）：

- `generations.<agent>`：该 Agent 的新代际；
- `workers.<agent>.old_pid` / `.new_pid` / `.generation_id` / `.source_commit`。

所以定向路径**不得**拿 `shared_generation_id` 判生效，改用这三条：

1. **身份变化**：该 Agent 的 `workers.<agent>.old_pid` ≠ `.new_pid`，且 `.generation_id` 非空。
2. **版本**：该 Agent 的 `workers.<agent>.source_commit` 等于**后续 BGE 代码卡的合并提交**；运行态另用该 Agent 自己的 `GET /api/version?agent=<agent>` 交叉核对 `workers[]` 行里的 `pid`／`generation_id`／`source_commit`（`orchestrator/version_info.py` 的 `_worker_row()`／`_live_worker_rows()`，本机检出 :179-238）。
3. **时间关系**：定向路径**不把** `worker_started_at`／`worker_adopted_at` 投影进公开回执（公开视图只有 `created_at`、`finished_at`、`status`、`outcome`、`lifecycle_state`、`targets`、`shared_generation_id`）。改用**采样顺序**代替时间戳比较：发起热更新**之前**先采一次 `GET /api/version?agent=<agent>`，回执进入终态**之后**再采一次，要求两次之间 `pid` 变了、且 `generation_id`／`source_commit` 变成目标值。

**（2c）每个字段从哪来（按来源取，不要臆造字段）**

| 字段 | 实际来源 |
| --- | --- |
| `created_at`、`finished_at`、`status`、`outcome`、`lifecycle_state`、`targets`、`shared_generation_id` | Core `GET /api/runtime/reboot/operations/{operation_id}`（`orchestrator/workbench_api.py:1443`；视图由 `reboot_manager.py` 的 `_operation_projection()` 构造） |
| `shared_replacement.*`、`workers.<agent>.*`、`generations.<agent>` | Core 的操作记录文件 `state\instance\reboot-receipts.json`（`orchestrator/reboot_receipts.py:456`），按 `records[].id` 取本次 `operation_id` |
| 进程自身的 `commit`／`build_id`／`generation_id`／`workers[].pid`／`workers[].source_commit` | 该实例的 `GET /api/version`（可用 `?agent=` 过滤；`orchestrator/workbench_api.py:16580` → `version_info.collect_version_payload`） |

**不得用 `finished_at` 作比较基准**。`orchestrator/reboot_manager.py` 的 `_finish()`（本机检出 c89ab923：:2104，`finished_at` 在 :2105 写入）是在**运行证据采集全部完成之后**才落盘；共享路径的证据来自 `_online_evidence()`（同文件名 `_replacement_worker_evidence()`，新版检出已改名）→ `client.call("worker.metadata")`，其中含 `worker_started_at`／`worker_adopted_at`。也就是说，一次**成功**的切换必然「新进程先启动、回执后完成」；用 `finished_at` 当基准，会把每一次成功发布和每一次成功回滚都判成未生效。

行号以本机检出 `C:\Users\thene\projects\HASHI4`（c89ab923）为准；新版检出里函数 `_online_evidence` 已改名 `_replacement_worker_evidence`，判据不变。

**第 3 条｜告警条数下降**：按进程统计，不要按全局扫。

```powershell
# 第 3 条：按工作区统计近 24h 条数（降噪前后对比用同一条命令）
Get-ChildItem "C:\Users\thene\projects\HASHI4\logs" -Recurse -Include *.log,*.jsonl |
  Where-Object { $_.LastWriteTime -gt (Get-Date).AddHours(-24) } |
  Select-String "Semantic vector memory encoder unavailable" -SimpleMatch |
  Measure-Object | Select-Object -ExpandProperty Count
```

第 3 条单独成立**不算**验收通过：条数下降也可能只是因为该进程这段时间没被调用。必须第 1、2 条同时成立。

---

## 第 3 项｜Workbench 长期离线探活连接：禁用

### 现状证据（2026-12-01 09:54 取证）

TCP 直连探测（1.5s 超时），配置文件为 `connections.json`：

| 连接 | remote_url | 生产 V2 | NP（5185） | TCP |
| --- | --- | --- | --- | --- |
| hashi1 | `http://172.27.254.1:8766` | 启用 | 启用 | **CLOSED** |
| hashi2 | `http://172.27.254.1:8767` | 启用 | 启用 | **CLOSED** |
| hashi7 | `http://192.0.2.1:8774` | 启用 | 不存在 | **CLOSED** |
| hashi3 | `http://127.0.0.1:8769` | 启用 | 启用 | OPEN |
| hashi4 | `http://127.0.0.1:8771` | 启用 | 启用 | OPEN |
| hashi5 | `http://192.168.0.211:8772` | 启用 | 启用 | OPEN |
| hashi6 | `http://127.0.0.1:8773` | 启用 | 启用 | OPEN |
| hashi8 | `http://192.168.0.211:8775` | 启用 | 启用 | OPEN |
| msi | `http://192.168.0.41:8767` | 启用 | 启用 | OPEN |

配置文件路径：

- 生产 V2（5176）：`C:\ProgramData\HASHIWorkbenchV2\state\connections.json`（9 条）
- NP（5185）：`C:\ProgramData\HASHIWorkbenchNP\state\connections.json`（8 条，**无 hashi7**）

日志侧：`C:\ProgramData\HASHIWorkbenchV2\state\logs\workbench-server-observability.jsonl` 中当前文件累计 86 条 `ECONNREFUSED`（`/health` 48 + `/workbench/v1/status` 38），均属这三条连接。探活只遍历启用连接，禁用即止噪。

`hashi7` 的 `192.0.2.1` 属 RFC 5737 文档保留网段，不可路由，禁用无任何业务影响。
`hashi1`/`hashi2` 指向 WSL 宿主地址，WSL 发行版在运行但其中实例未启动；禁用只是让它们从探活与连接列表中消失，随时可恢复。

### 影响面

- 这三条连接不再出现在 Workbench 探活与上游状态里，相应 `ECONNREFUSED` 告警停止。
- 不删除任何数据，不影响其余六条连接与已建立的会话。
- 如果之后要在 WSL 里启用 HASHI1/HASHI2，需重新启用对应条目（见回滚）。

### 执行步骤

1. 备份（时间戳后缀，勿覆盖）：

```powershell
$ts = Get-Date -Format "yyyyMMdd-HHmmss"
Copy-Item "C:\ProgramData\HASHIWorkbenchV2\state\connections.json" "C:\ProgramData\HASHIWorkbenchV2\state\connections.json.bak-$ts"
Copy-Item "C:\ProgramData\HASHIWorkbenchNP\state\connections.json" "C:\ProgramData\HASHIWorkbenchNP\state\connections.json.bak-$ts"
```

2. 优先用各自 Workbench 的**连接管理界面**把三条改为禁用并保存（UI 会正确落盘并刷新内存状态）。
3. 若直接改 json：把对应条目的 `"enabled": true` 改为 `false`（只改这一字段，保持条目与 `id` 不变），保存后重启对应 Workbench 服务并回读确认生效。**该版本对 connections.json 的外部改动是否热加载未经验证**，因此以 UI 保存为准，直接改文件则必须重启。

生产 V2 改后应为：`hashi1=false`、`hashi2=false`、`hashi7=false`，其余六条不变。
NP 改后应为：`hashi1=false`、`hashi2=false`，其余六条不变。

### 回滚步骤

```powershell
Copy-Item "C:\ProgramData\HASHIWorkbenchV2\state\connections.json.bak-<时间戳>" "C:\ProgramData\HASHIWorkbenchV2\state\connections.json" -Force
Copy-Item "C:\ProgramData\HASHIWorkbenchNP\state\connections.json.bak-<时间戳>" "C:\ProgramData\HASHIWorkbenchNP\state\connections.json" -Force
```

改回后重启对应服务。或在 UI 里把这三条重新启用。

### 验收

验收分两层，缺任一层即判未通过：

两个来源都必须**逐目标显式确认**：该目标条目**存在**，且 `enabled` **明确等于 `false`**（布尔）。条目缺失、字段缺失、出现重复条目，一律记「证据未取得」，**不等于已禁用**——只筛「仍为真」的条目，会在目标整个不见时也判通过，而那份要求保留的配置其实已经缺了。

- **A 层｜配置**：两份 `connections.json` 各自回读，每个目标都必须**存在且显式 `enabled: false`**；
- **B 层｜运行态**：各实例的进程也已采纳（不是只改了文件）。`server/index.js:2051` 的探活只遍历 `enabled` 连接，所以「进程真的采纳了」才是噪声停止的起点，也是本项验收计时的起点。B 层同样要求每个目标**存在且显式 `enabled: false`**。

```powershell
# A 层：两份配置分别回读（生产 V2 与 NP，目标条目不同）
# 每个目标必须被判定为 Disabled（存在、唯一、且 enabled 是布尔 false）。
# Missing / Duplicate / NoFlag 都算「证据未取得」，不能当作已禁用。
function Get-TargetState([object[]]$rows, [string]$name) {
  $hit = @($rows | Where-Object { $_.id -eq $name })
  if ($hit.Count -eq 0) { return 'Missing' }
  if ($hit.Count -gt 1) { return 'Duplicate' }
  if (-not ($hit[0].enabled -is [bool])) { return 'NoFlag' }
  if ($hit[0].enabled -eq $false) { return 'Disabled' }
  return 'Enabled'
}
$instances = @{
  V2 = @{ cfg = "C:\ProgramData\HASHIWorkbenchV2\state\connections.json"; targets = @('hashi1','hashi2','hashi7') }
  NP = @{ cfg = "C:\ProgramData\HASHIWorkbenchNP\state\connections.json";   targets = @('hashi1','hashi2') }
}
foreach ($k in $instances.Keys) {
  $cfg = @((Get-Content $instances[$k].cfg -Raw | ConvertFrom-Json).connections)
  "{0}: {1}" -f $k, (@(foreach ($n in $instances[$k].targets) { "{0}={1}" -f $n, (Get-TargetState $cfg $n) }) -join '  ')
  $bad = @($instances[$k].targets | Where-Object { (Get-TargetState $cfg $_) -ne 'Disabled' })
  if ($bad.Count) { "{0}: A 层未通过（未显式确认禁用：{1}）" -f $k, ($bad -join ',') } else { "{0}: A 层通过" -f $k }
}
```

```powershell
# B 层：各实例进程的实际连接状态（不带 probe 参数 → 只读，不触发探活）
# 本机直连客户端（Host 为 127.0.0.1/localhost/::1、无 Origin/Referer）即满足
# server/local_workbench_request.js:41-42 的本机判定，无需额外构造请求头。
# 判据与 A 层相同：每个目标必须存在且显式 enabled=false；
# 读不到 = 证据未取得（不等于已禁用），不记生效起点。
function Get-TargetState([object[]]$rows, [string]$name) {
  $hit = @($rows | Where-Object { $_.id -eq $name })
  if ($hit.Count -eq 0) { return 'Missing' }
  if ($hit.Count -gt 1) { return 'Duplicate' }
  if (-not ($hit[0].enabled -is [bool])) { return 'NoFlag' }
  if ($hit[0].enabled -eq $false) { return 'Disabled' }
  return 'Enabled'
}
$liveTargets = @{
  "http://127.0.0.1:5176" = @('hashi1','hashi2','hashi7')
  "http://127.0.0.1:5185" = @('hashi1','hashi2')
}
foreach ($u in $liveTargets.Keys) {
  try {
    $live = @((Invoke-RestMethod -Uri "$u/api/hashi/connections" -TimeoutSec 10).connections)
  } catch {
    "{0}: B 层读取失败（{1}）→ 证据未取得，不记生效起点；重启后须整套重新回读" -f $u, $_.Exception.Message; continue
  }
  "{0}: {1}" -f $u, (@(foreach ($n in $liveTargets[$u]) { "{0}={1}" -f $n, (Get-TargetState $live $n) }) -join '  ')
  $bad = @($liveTargets[$u] | Where-Object { (Get-TargetState $live $_) -ne 'Disabled' })
  if ($bad.Count) { "{0}: B 层未通过（未显式确认禁用：{1}）" -f $u, ($bad -join ',') } else { "{0}: B 层通过" -f $u }
}
```

只有该实例的**每一个**目标在 A 层与 B 层都被判为 `Disabled`（存在、唯一、显式布尔 `false`），才算「变更已生效」，才为它记生效起点。

若 B 层读不到（守卫拒绝、进程未起、接口异常），或任一目标被判 `Missing`／`Duplicate`／`NoFlag`／`Enabled`，一律记「证据未取得」：**不记生效起点**。**不允许**用「重启完成时刻」手工补记——重启本身不证明这条连接已被禁用。重启后必须把 A 层与 B 层整套回读**重做一遍**，全部通过才记起点。判定结果一律写进该实例**本次运行**的状态文件（`effective` 才计数，其余为 `not_obtained`），上一轮留下的起点文件不得参与本轮判定。

`ECONNREFUSED` 的验收**不能**用日志尾部窗口：旧错误会一直留在文件里，即使变更完全生效也会被判失败并触发回滚、把噪声重新打开。也不能用全实例共用一个时间点：本项是人工**逐条、逐实例**禁用，某实例还有目标处于启用时，它的探活本来就会正常落错误，共用起点会把这些合法记录算成本轮失败。必须「每实例各自的生效起点 + 该实例只数起点之后的新增」，且**生产 V2 与 NP 两份分别回读**。

变更前（仅作取证基线，**不作为验收起点**；验收起点是上面 B 层的生效确认时刻）：

```powershell
$instances = @{
  V2 = "C:\ProgramData\HASHIWorkbenchV2\state\logs\workbench-server-observability.jsonl"
  NP = "C:\ProgramData\HASHIWorkbenchNP\state\logs\workbench-server-observability.jsonl"
}
$cursor = @{}
foreach ($k in $instances.Keys) { $cursor[$k] = (Get-Item $instances[$k]).Length }
@{ t0 = (Get-Date).ToUniversalTime().ToString("o"); cursor = $cursor } |
  ConvertTo-Json -Depth 4 | Set-Content "C:\ProgramData\_ops-cleanup-probe-cursor.json" -Encoding utf8
```

#### 本次验收的运行标识（**每次验收都必须新建，绝不复用上一轮起点**）

固定名称的起点文件会被上一轮结果污染：本轮某实例判失败时只是跳过，旧文件仍在，计数脚本只要看到文件存在就采信它的时点——于是**本轮没通过的实例被上一轮的记录判成已生效**。所以起点必须跟**本次**验收绑定。

每次开始验收（含失败后的每一次重试、以及重启后的整套回读）**先执行这一段**：生成新的 `run_id`，落盘本次期望清单，把任何遗留的起点与状态文件改名作废（改名不删除，保留现场），并把本次每个实例的初始状态写成 `pending`：

```powershell
# 0) 本次验收的运行标识：每次验收都必须重新执行，不得沿用上一轮的任何起点文件。
$runId = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
$expect = @{
  V2 = @('hashi1','hashi2','hashi7')
  NP = @('hashi1','hashi2')
}
# 作废旧起点与旧状态（只改名不删除）：固定名称的 _ops-cleanup-t0-*.json 与任何其他 run 的文件
# 一旦改名，就不再匹配 *_t0-*.json / *_status-*.json 的读取条件，无法参与本次判定。
foreach ($p in @("_ops-cleanup-t0-*.json", "_ops-cleanup-status-*.json")) {
  Get-ChildItem "C:\ProgramData" -Filter $p -ErrorAction SilentlyContinue | ForEach-Object {
    Rename-Item -Path $_.FullName -NewName ($_.Name + ".stale-" + $runId) -Force
    "已作废旧记录：{0}" -f $_.Name
  }
}
@{ run_id = $runId; started_at = (Get-Date).ToUniversalTime().ToString("o"); expect = $expect } |
  ConvertTo-Json -Depth 4 | Set-Content "C:\ProgramData\_ops-cleanup-run.json" -Encoding utf8
# 本次每个实例先落 pending：只有 A 层与 B 层逐条通过，才会被改写成 effective。
foreach ($k in $expect.Keys) {
  @{ run_id = $runId; instance = $k; state = 'pending'; reason = '尚未验收'; checked_at = $null; targets = @{} } |
    ConvertTo-Json -Depth 4 | Set-Content ("C:\ProgramData\_ops-cleanup-status-$runId-$k.json") -Encoding utf8
}
"{0}: 本次验收运行标识已建立（各实例初始 pending，旧起点已全部作废）" -f $runId
```

每次重启后要整套重新回读时，**同样从头再执行这一段**（换新的 `run_id`），不允许沿用重启前那个 `run_id` 的任何记录。

B 层确认某个实例生效后，立刻为**本次运行**落这个实例的生效起点。起点文件名带 `run_id`，并且无论通过还是失败都把判定结果写进该实例的状态文件——`effective` 才允许计数，其余一律 `not_obtained`（证据未取得）：

```powershell
# 逐实例落起点与状态（必须在上面「本次验收的运行标识」之后执行；可在另一个会话里跑，run_id 从文件读）。
# 任何 Missing / Duplicate / NoFlag / Enabled，或 A 层/B 层读不到，都写 state=not_obtained。
function Get-TargetState([object[]]$rows, [string]$name) {
  $hit = @($rows | Where-Object { $_.id -eq $name })
  if ($hit.Count -eq 0) { return 'Missing' }
  if ($hit.Count -gt 1) { return 'Duplicate' }
  if (-not ($hit[0].enabled -is [bool])) { return 'NoFlag' }
  if ($hit[0].enabled -eq $false) { return 'Disabled' }
  return 'Enabled'
}
$run = Get-Content "C:\ProgramData\_ops-cleanup-run.json" -Raw | ConvertFrom-Json
$runId = $run.run_id
$instances = @{
  V2 = @{ targets = @('hashi1','hashi2','hashi7'); cfg = "C:\ProgramData\HASHIWorkbenchV2\state\connections.json"; api = "http://127.0.0.1:5176" }
  NP = @{ targets = @('hashi1','hashi2');          cfg = "C:\ProgramData\HASHIWorkbenchNP\state\connections.json";   api = "http://127.0.0.1:5185" }
}
foreach ($k in $instances.Keys) {
  $statusFile = "C:\ProgramData\_ops-cleanup-status-$runId-$k.json"
  $ts = @{}
  $reason = $null
  foreach ($n in $instances[$k].targets) { $ts[$n] = 'NotChecked' }
  try {
    $cfg = @((Get-Content $instances[$k].cfg -Raw | ConvertFrom-Json).connections)
    foreach ($n in $instances[$k].targets) { $ts[$n] = Get-TargetState $cfg $n }
    $cfgBad = @($instances[$k].targets | Where-Object { $ts[$_] -ne 'Disabled' })
    if ($cfgBad.Count) { $reason = "A 层未通过：" + (@(foreach ($n in $cfgBad) { "$n=$($ts[$n])" }) -join ' ') }
  } catch { $reason = "A 层配置读不到：$($_.Exception.Message)" }
  if (-not $reason) {
    try {
      $live = @((Invoke-RestMethod -Uri "$($instances[$k].api)/api/hashi/connections" -TimeoutSec 10).connections)
      foreach ($n in $instances[$k].targets) { $ts[$n] = Get-TargetState $live $n }
      $liveBad = @($instances[$k].targets | Where-Object { $ts[$_] -ne 'Disabled' })
      if ($liveBad.Count) { $reason = "运行态未确认：" + (@(foreach ($n in $liveBad) { "$n=$($ts[$n])" }) -join ' ') }
    } catch { $reason = "B 层读不到：$($_.Exception.Message)" }
  }
  if ($reason) {
    @{ run_id = $runId; instance = $k; state = 'not_obtained'; reason = $reason; checked_at = (Get-Date).ToUniversalTime().ToString("o"); targets = $ts } |
      ConvertTo-Json -Depth 4 | Set-Content $statusFile -Encoding utf8
    "{0}: 证据未取得（{1}）→ 本次不生效，不参与判定" -f $k, $reason
    continue
  }
  @{ run_id = $runId; instance = $k; effective_at = (Get-Date).ToUniversalTime().ToString("o"); targets = $ts } |
    ConvertTo-Json -Depth 4 | Set-Content ("C:\ProgramData\_ops-cleanup-t0-$runId-$k.json") -Encoding utf8
  @{ run_id = $runId; instance = $k; state = 'effective'; reason = 'A+B 逐条确认禁用'; checked_at = (Get-Date).ToUniversalTime().ToString("o"); targets = $ts } |
    ConvertTo-Json -Depth 4 | Set-Content $statusFile -Encoding utf8
  "{0}: A+B 逐条确认禁用，本次生效起点已落盘" -f $k
}
```

每个实例生效后各观察 30 分钟，再按**本次运行、该实例自己**的起点计数。判定**只认本次 `run_id`、且状态为 `effective`** 的实例；缺状态文件、状态不是 `effective`、`run_id` 不符、起点文件缺失、起点里还有非 `Disabled` 目标，全部判「证据未取得」并**不参与判定**——不得用旧起点或另一个实例的结果收口：

```powershell
$logs = @{
  V2 = "C:\ProgramData\HASHIWorkbenchV2\state\logs\workbench-server-observability.jsonl"
  NP = "C:\ProgramData\HASHIWorkbenchNP\state\logs\workbench-server-observability.jsonl"
}
$runFile = "C:\ProgramData\_ops-cleanup-run.json"
if (-not (Test-Path $runFile)) {
  throw "缺少本次运行标识 _ops-cleanup-run.json：先执行『本次验收的运行标识』，不允许用任何旧起点计数"
}
$run = Get-Content $runFile -Raw | ConvertFrom-Json
$runId = $run.run_id
foreach ($k in $logs.Keys) {
  $statusFile = "C:\ProgramData\_ops-cleanup-status-$runId-$k.json"
  $stampFile  = "C:\ProgramData\_ops-cleanup-t0-$runId-$k.json"
  if (-not (Test-Path $statusFile)) { "{0}: 本次运行无状态记录（本次未验收）→ 证据未取得，不参与判定" -f $k; continue }
  $st = Get-Content $statusFile -Raw | ConvertFrom-Json
  if ($st.run_id -ne $runId) { "{0}: 状态记录不属于本次运行 → 证据未取得，不参与判定" -f $k; continue }
  if ($st.state -ne 'effective') { "{0}: 本次验收未通过（{1}）→ 证据未取得，不参与判定（不得用旧记录替代）" -f $k, $st.reason; continue }
  if (-not (Test-Path $stampFile)) { "{0}: 声明生效但缺本次起点文件 → 证据未取得，不参与判定" -f $k; continue }
  $stamp = Get-Content $stampFile -Raw | ConvertFrom-Json
  if ($stamp.run_id -ne $runId) { "{0}: 起点不属于本次运行 → 证据未取得，不参与判定" -f $k; continue }
  $bad = @($stamp.targets.PSObject.Properties | Where-Object { $_.Value -ne 'Disabled' })
  if ($bad.Count) { "{0}: 起点记录里仍有非 Disabled 目标（{1}）→ 证据未取得，不参与判定" -f $k, ((@($bad | ForEach-Object { "$($_.Name)=$($_.Value)" })) -join ' '); continue }
  $t0 = [datetime]::Parse($stamp.effective_at).ToUniversalTime()
  $f = $logs[$k]
  $hits = @(Get-Content $f | Where-Object { $_ -match 'ECONNREFUSED' } | ForEach-Object {
      try { $_ | ConvertFrom-Json } catch { $null }
    } | Where-Object { $_ -and ([datetime]$_.at).ToUniversalTime() -ge $t0 })
  "{0}: 生效起点之后新增 ECONNREFUSED = {1}（起点 {2:o}｜run {3}）" -f $k, $hits.Count, $t0, $runId
}
```

期望：**本次 `run_id` 下、状态为 `effective` 的实例各自为 0**。任一 `effective` 实例不为 0 判失败，按回滚步骤恢复；状态为 `not_obtained` 或本次没有状态记录的实例，一律判「证据未取得」——必须补做 A+B 整套回读（新的 `run_id`），**不得**用上一轮起点、也不得用另一个实例的结果收口。

**边界如实写明**：起点之前、该实例仍有目标处于启用时产生的 `ECONNREFUSED` 属**合法**记录，既不计入失败，也不作为「噪声已止」的证据——它们只保留在取证基线里。

**归因说明**：日志记录里没有连接身份字段（`details` 只有 `method`／`target`／`cause_code` 等，`target` 是上游路径而非 `connection_id`），所以无法按连接名过滤。本项之所以成立，前提是**按实例**把该实例的目标连接全部禁用并确认进程已采纳：此后该实例起点之后任何新增 `ECONNREFUSED`，都只能来自它仍在启用的连接，属真问题而非历史噪声，按失败处理。跨实例的计数互不干扰：V2 的起点不影响 NP 的判定，反之亦然。

---

## 第 4 项｜Exchange：维持现状，仅记录结论与复测时机

### 现状证据（2026-12-01 09:54 取证）

| 检查 | 结果 |
| --- | --- |
| `C:\Users\thene\projects\HASHI4\agents.json` → `exchange` | `enabled: false`，`url: wss://remote.barryli.phd/v1/connect`，`credential_ref: exchange_hashi_pilot_barry` |
| `127.0.0.1:8787` 监听 | 无（0 条 LISTEN） |
| supervisor 日志 | 自 2026-11-30 20:29 起每 5 分钟一条 `Exchange connection ended (EXCHANGE_DISABLED) phase=configuration`，累计 160 条，最近 09:49:04 |

历史 502 结论（沿用卡 `77837630`，本卡不重复排查）：专用隧道健康，但上游 origin 未监听 → 公网 `/healthz` 与 `/v1/connect` 返回 502；根因是试点实例凭据全部过期（有效凭据 0 个，Origin 启动要求有效双向路由 ≥ 2 条）。

### 口径（本次定死）

- 本卡**不改** Exchange 配置、不拉起 origin、不动凭据。
- 现状是「已关闭但仍每 5 分钟打一条 WARNING」，属噪音而非故障；彻底静音需代码改动（`enabled=false` 时停止周期重试或降为 debug），另开卡处理。
- 恢复真正由卡 `77837630` 的凭据轮换流程负责，验收必须分三步：Origin 起来 → HASHI4 握手 → 消息路由。

### 下次复测时机

- 触发条件：`77837630` 完成凭据轮换后立即复测。
- 兜底时间：**2026-12-02T10:00+11:00** 做一次例行复测，即使轮换未完成也记录一次现状。

### 复测步骤与判据（三段各自独立取证，缺一段即未恢复）

**铁律**：`enabled=false` 时 `remote/exchange_transport.py:253-258` 的 `_current_config_and_token()` 会**提前抛 `EXCHANGE_DISABLED`**，根本不发起连接。所以「supervisor 日志里没有 `CONNECTION_FAILED`」不能作为恢复证据——origin 就绪、HASHI4 仍禁用、日志干净，这三者同时成立恰恰是「没连上」而不是「连上了」。同理，`/healthz` 只取状态码、丢弃响应正文，也证明不了 origin 的业务就绪。

#### 第 ① 段｜Origin 已监听且公网就绪

```powershell
# 监听
(Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue | Measure-Object).Count   # 期望 1
# 公网健康：必须打印正文，不能只看状态码
curl.exe -s -i https://remote.barryli.phd/healthz
```

判据：8787 出现 LISTEN，且 `/healthz` 返回 HTTP 200、**响应正文里 `public_ready` 为 true**。正文原样留档；拿不到正文记「证据未取得」。

#### 第 ② 段｜HASHI4 客户端实际 ready

`GET /exchange/status` 在本机 Remote 上（HASHI4：`127.0.0.1:8771`）：路由在 `remote/api/server.py:4672-4684`，要求回环来源**且**共享令牌证明（同文件 `:4645-4658`，缺失时 `401 Shared token required`）。

```powershell
curl.exe -s http://127.0.0.1:8771/exchange/status
```

**判据必须用该接口真实返回的字段，不要用 `ready`**——`remote/exchange_transport.py:152-196` 的 `status()` 里没有 `ready` 字段，写成 `ready=true` 的条件永远无法满足。实际字段是：

| 字段 | 含义 | 恢复时需要 |
| --- | --- | --- |
| `ok` | 接口是否正常返回 | `true` |
| `enabled` | 该端配置是否启用 Exchange | `true` |
| `connected` | 握手是否已就绪 | `true` |
| `state` | `ready`／`disconnected`／`disabled` | `ready` |
| `routes_stale` | 路由授权是否已过期 | `false` |
| `authority_id`／`registered_instance_id`／`instance_alias` | 对端身份 | 原样留档 |
| `connection_epoch`／`connected_at` | 本次连接代际与建立时刻 | 原样留档 |
| `capabilities` | 协商到的能力（含授权路由能力） | 原样留档 |
| `last_error_code` | 最近一次失败码 | 原样留档 |

**两种「disabled」形态要分清**：

- **transport 未装配**（`_exchange_transport is None`）→ 该路由返回 **503**，正文 `{"ok":false,"state":"disabled","error":"Exchange transport unavailable"}`；
- **transport 已装配、但配置关闭** → 返回 **200**，正文 `enabled=false`、`connected=false`、`state="disabled"`。

所以判未恢复的正确写法是「`state != "ready"` 或 `enabled=false`」，而不是「看到 503 才是禁用」。带 `routes_stale=true` 同样判未恢复。

朴素 curl 不带共享令牌证明会得到 `401 Shared token required` —— 这是「证据未取得」，不算恢复，也不算恢复失败；取得证据的前提是按 `remote/security/auth.py` 的共享令牌证明机制构造请求（或用已持有该令牌的本机客户端发起），并原样记录返回正文。

#### 第 ③ 段｜已授权消息路由

`authorized_routes` 是**该端自己的出站视图**：`remote/exchange_transport.py:182-189` 给的是 `to`（对端地址）、`message_kinds`、`available`，**没有 route id**。它只说明「本端被授权向谁发什么」，不能证明反方向，也不能证明真实投递。

所以双向授权必须**按方向、按端**分别取证：

1. **HASHI4 → 对端**：HASHI4 自己的 `/exchange/status` 里，`authorized_routes` 必须存在 `to` 指向对端、`available=true` 的条目；同时记录 `authorized_routes_supported`、`routes_grant_revision`、`routes_refreshed_at`、`routes_observed_at`（授权版本与刷新时刻，替代并不存在的 route id）。
2. **对端 → HASHI4**：到**对端自己的** Remote 上取同一接口的 `authorized_routes`，确认其中存在 `to` 指向 HASHI4 且 `available=true` 的条目。对端的取法与第 ② 段相同（回环来源 + 共享令牌证明）。
3. **授权侧佐证（可选但有据可查）**：在 Exchange origin 上跑 `pilot-status`（`src/hashi_exchange/cli.py` 的 `pilot-status`），记录 `enabled_grants`、`enabled_grant_routes`、`active_grant_routes` 三个计数；它们来自 `pilot.py:707-733` 的 `grants` 表，是授权事实的来源，但只是计数，不能替代 1、2 两向的具体条目。

**真实投递证据要单独记录，不能当授权证据**：发一条消息（拿到 `message_id` 与对端回执）说明链路可用，但它不证明双向授权存在；反过来，两向授权齐全也不证明投递成功。两者分开列，缺任一向的授权条目即判「连上但用不了」，不得算恢复。

#### 汇总口径

- ①②③ 三段各自给出正向证据，任一缺失即判未恢复。
- 禁用状态本身只作为「现状」记录，不作为任何一段的证据。
- 不做任何配置变更；恢复动作由卡 `77837630` 的凭据轮换流程负责。

### 回滚

无变更，无需回滚。

---

## 附：证据采集命令（只读，可重复执行）

```powershell
# 三项死连接可达性
foreach ($u in "172.27.254.1:8766","172.27.254.1:8767","192.0.2.1:8774") {
  $h,$p = $u.Split(':')
  $c = New-Object System.Net.Sockets.TcpClient
  $ar = $c.BeginConnect($h,[int]$p,$null,$null)
  $ok = $ar.AsyncWaitHandle.WaitOne(1500,$false) -and $c.Connected
  "{0,-24} {1}" -f $u, ($(if($ok){"OPEN"}else{"CLOSED"}))
  $c.Close()
}

# BGE 告警 24h 计数
Get-ChildItem "C:\Users\thene\projects\HASHI4\logs" -Recurse -Include *.log,*.jsonl |
  Where-Object { $_.LastWriteTime -gt (Get-Date).AddHours(-24) } |
  Select-String "Semantic vector memory encoder unavailable" -SimpleMatch |
  Measure-Object | Select-Object -ExpandProperty Count
```
