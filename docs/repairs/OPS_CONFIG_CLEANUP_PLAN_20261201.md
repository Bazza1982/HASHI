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

**第 1 条｜目标进程已加载目标版本**：取受影响进程自身的版本回执（`orchestrator/version_info.py` 输出的 `commit`／`build_time`／`generation_id`／`build_id`），与本 PR 合并后的目标提交逐项比对一致。

**第 2 条｜该进程的启动时刻晚于热更新时刻**：从热更新回执拿到完成时间，再确认受影响进程的启动时间晚于它；若进程没换过，说明热更新没真正落到它身上，判未生效。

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

```powershell
# 回读启用状态
(Get-Content "C:\ProgramData\HASHIWorkbenchV2\state\connections.json" -Raw | ConvertFrom-Json).connections |
  ForEach-Object { "{0,-8} enabled={1}" -f $_.id, $_.enabled }
```

`ECONNREFUSED` 的验收**不能**用日志尾部窗口：旧错误会一直留在文件里，即使变更完全生效也会被判失败并触发回滚、把噪声重新打开。必须用「变更前记录游标 + 变更后只数游标之后的新增」，并且**生产 V2 与 NP 两份分别回读**。

变更前（先执行，把游标落盘）：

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

变更后观察 30 分钟，再执行（只统计游标之后、且 `at` 不早于 `t0` 的记录）：

```powershell
$instances = @{
  V2 = "C:\ProgramData\HASHIWorkbenchV2\state\logs\workbench-server-observability.jsonl"
  NP = "C:\ProgramData\HASHIWorkbenchNP\state\logs\workbench-server-observability.jsonl"
}
$probe = Get-Content "C:\ProgramData\_ops-cleanup-probe-cursor.json" -Raw | ConvertFrom-Json
$t0 = [datetime]::Parse($probe.t0).ToUniversalTime()
foreach ($k in $instances.Keys) {
  $f = $instances[$k]
  $start = [long]$probe.cursor.PSObject.Properties[$k].Value
  if ((Get-Item $f).Length -lt $start) { $start = 0 }   # 文件轮转过则从头读，仍按时间过滤
  $fs = [IO.File]::Open($f, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
  try {
    [void]$fs.Seek($start, [IO.SeekOrigin]::Begin)
    $sr = New-Object IO.StreamReader($fs)
    try { $text = $sr.ReadToEnd() } finally { $sr.Dispose() }
  } finally { $fs.Dispose() }
  $hits = @($text -split "`r?`n" | Where-Object { $_ -match 'ECONNREFUSED' } | ForEach-Object {
      try { $_ | ConvertFrom-Json } catch { $null }
    } | Where-Object { $_ -and ([datetime]$_.at).ToUniversalTime() -ge $t0 })
  "{0}: 游标之后新增 ECONNREFUSED = {1}" -f $k, $hits.Count
}
```

期望：V2 与 NP 都为 0。任一份不为 0 判失败，按回滚步骤恢复。

**归因说明**：日志记录里没有连接身份字段（`details` 只有 `method`／`target`／`cause_code` 等，`target` 是上游路径而非 `connection_id`），所以无法按连接名过滤。本项之所以成立，前提是**三条死连接一次性全部禁用**：此后同窗口内任何新增 `ECONNREFUSED`，都只能来自仍在启用的六条连接，属真问题而非历史噪声，按失败处理。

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

`GET /exchange/status` 在本机 Remote 上（HASHI4：`127.0.0.1:8771`），但它要求回环来源**且**共享令牌证明（`remote/api/server.py:4689-4708`）：

```powershell
curl.exe -s http://127.0.0.1:8771/exchange/status
```

- 取消用配置（`enabled=false`）时该接口返回 **503** 且 `{"state":"disabled"}` —— 这是「未恢复」，必须原样记录。
- 朴素 curl 不带共享令牌证明会得到 **401 `Shared token required`** —— 这是「证据未取得」，同样不算恢复。
- 取得证据的前提：按 `remote/security/auth.py` 的共享令牌证明机制构造请求（或用已持有该令牌的本机客户端发起），记录返回正文。

判据：返回正文里 `ready` 为 `true`、`routes_stale` 为 `false`。禁用状态或 401 一律判未恢复。

#### 第 ③ 段｜已授权消息路由

从第 ② 段的 `authorized_routes` 里确认存在 HASHI4 参与的收发双向授权（记录 route id 与两端 instance）；若条件允许，再记录一次真实投递的 route id 与两端回执。查不到 HASHI4 参与的授权，判「连上但用不了」，不得算恢复。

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
