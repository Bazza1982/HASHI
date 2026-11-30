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

### 执行步骤（代码卡落地后）

1. 新卡专项改动 → PR → 代码审核 → 合并。
2. 合并后重启 HASHI4 Core 生效。
3. 观察 24h：`Semantic vector memory encoder unavailable` 条数应从千级降到「每进程数次」。

### 回滚步骤

- 回退该 PR 的合并提交，重启 Core。日志恢复为现状（60 秒窗口）。
- 本条不涉及配置或数据，无状态残留。

### 验收命令

```powershell
Get-ChildItem "C:\Users\thene\projects\HASHI4\logs" -Recurse -Include *.log,*.jsonl |
  Where-Object { $_.LastWriteTime -gt (Get-Date).AddHours(-24) } |
  Select-String "Semantic vector memory encoder unavailable" -SimpleMatch |
  Measure-Object | Select-Object -ExpandProperty Count
```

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

观察 30 分钟：`workbench-server-observability.jsonl` 新增 `ECONNREFUSED` 应为 0（`Get-Content ... -Tail 2000 | Select-String ECONNREFUSED`）。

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

### 复测步骤与判据

```powershell
# 1) origin 是否监听
(Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue | Measure-Object).Count

# 2) 公网健康
curl.exe -s -o NUL -w "%{http_code}`n" https://remote.barryli.phd/healthz

# 3) HASHI4 侧传输状态
Get-Content "C:\Users\thene\projects\HASHI4\logs\hashi-remote-supervisor.log" -Tail 50 |
  Select-String "Exchange connection ended"
```

判据：8787 有 LISTEN、`/healthz` 返回 200 且 `public_ready: true`、supervisor 最近 10 分钟无 `CONNECTION_FAILED` → 视为恢复。
三项缺一即未恢复，按原样记录，不做任何配置变更。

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
