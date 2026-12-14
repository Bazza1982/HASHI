# 新机部署强制 Checklist（HASHI / Workbench v2 / Hashi Compute / SOK）

> 核心原则：**不能指望任何 AI 或任何操作者靠自觉避坑。** 所有已知部署坑已固化进
> `scripts/harden_new_machine_deployment.ps1` 与本清单。**只读代码、只看进程存活、只测 TCP
> 握手，一律不算完工。** 必须贴出下列实测输出。

适用：一台全新的 Windows 主机首次部署，或重装后重新拉起。

---

## 0. 一条命令拿到计划（默认 dry-run，不改主机）

```powershell
# 防火墙计划：谁在 Block、要先删什么、再加什么
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\harden_new_machine_deployment.ps1 -Action firewall -Json

# 自启动计划：每个组件的权限分层与包装器
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\harden_new_machine_deployment.ps1 -Action autostart -Json

# 端到端验收（退出码：0 全通过 / 1 有检查判错 / 2 无判错但机器给不出证据）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\harden_new_machine_deployment.ps1 -Action verify -Json `
  -BaseUrl http://<LAN_IP>:8766 -ApiBaseUrl http://<LAN_IP>:18800 `
  -WorkbenchApiUrl http://127.0.0.1:3001 -WorkbenchUrl http://127.0.0.1:5176/ `
  -LogPath D:\Projects\HASHI\logs\workbench-server.jsonl `
  -PeerBaseUrl http://<PEER_LAN_IP>:8766 -PeerApiToken <peer 的 18800 Token> `
  -PeerAgentUrl http://<PEER_LAN_IP>:18800 -PeerReceiptFile <对端回执.json>
```

验收口径（与脚本常量一致）：
- 连接契约单独走 **3001**（`-WorkbenchApiUrl`），不要和 18800 的 Agent API 共用地址。
- `-ApiToken` 缺失 ⇒ `api_agents_list` 记「未验证」；返回空对象 `{}` 判 **fail**（不是一个 agent）。
- `-PeerBaseUrl` 指向**另一台机器**的 HASHI Remote（`8766`），`-PeerAgentUrl` 指向**同一台机器**的 Agent API（`18800`）—— 两者是不同端点。脚本要求对端 `/health` 200 且自报 instance，再用 Token 拉一次 `-PeerAgentUrl/api/agents`，并校验响应确实是 agent 列表（`{}` 不算）。
- 但上面两次请求**都从本机发出**，只证明「本机能到对端」，不构成反向证据。反向方向必须由对端自己留下回执：`-PeerReceiptFile` 指向对端写下的 JSON（至少含 `peer_instance` 与 `reached_instance`），只有 `reached_instance` 等于本实例 id 才判 `peer_reverse_receipt: pass`；缺回执＝未验证、本机读不到自身 id＝未验证、名字不符＝fail。回环地址或缺 Token 同样只能记「未验证」。
- `firewall_no_conflicting_block` 同时检查**待删除的端口 Block** 与**待翻转的本部署程序 Block**，两者任一残留都判 fail；归属不明的 Block（包括限定了本地或远端地址的规则）会保留。涉及此类规则的变更候选列入 `unclear_blocks` 并由 `firewall_unclear_block` 报 `not_verified`（退出码 2），绝不静默通过。

`-Apply` 才会真正改主机（需要管理员）。**脚本本身不做任何写入，除非你显式 `-Apply`。**

---

## 1. Windows 防火墙（最隐蔽的坑，必须按顺序）

Windows 自带防火墙有一条**显式 Block 优先于 Allow** 的规则：新机首次运行 `python.exe` /
`node.exe` 时，系统会自动生成 `Private` 配置下的入站 **Block** 规则。此时你再 `Allow` 端口也没用，
局域网对端永远连不上 —— 这是最容易被误判成「服务没起来」的坑。

顺序必须是 **先删 Block，再放行**：

1. 扫描 `Private` 下的入站 `Block` 规则：**只有显式写明 `8766` / `18800` 端口、协议为 TCP、没有 `Program` 限定（`Program: Any` / `*` 视为「无程序限定」）、也没有本地或远端地址限定的才列入删除候选。同一规则名称若包含地址限定，端口级删除和程序级翻转均跳过该名称。已有 `Allow` 只有在**其 `LocalPort` 覆盖 8766/18800（或为 `Any`）**时才算已具备，只放行别的端口的规则不算。带程序限定的 Block 属于那个程序：本部署解释器的用 `-Name` 翻转成 Allow，别人的原样保留并报告）；`python.exe` / `node.exe` 的程序级 `Block` 用 `Set-NetFirewallRule -Name ... -Action Allow` **翻转成 Allow**（Windows 重启后会重新生成该规则，删除会被系统改回来），且只翻转 `-CodeRoot` 之下的解释器，其余列在 `ignored_blocks` 里原样不动。判断「程序级规则已存在」时要求该 Allow 为**已启用、入站、覆盖 Private（或 Any）、TCP/Any**——只有一条 Public Allow 视为缺失，会补建 Private 规则
   （脚本 `-Action firewall` 的 `deletes` 就是这份清单）。
2. 放行（Profile 均为 `Private,Domain`）：
   - `TCP 8766` — HASHI Remote
   - `TCP 18800` — HASHI Workbench API
   - `ICMPv4 Type 8` — Ping（排障要用）
3. **强制校验当前活动网卡是 `Private` 专用网络**（`Domain` 不算）：
   ```powershell
   Get-NetConnectionProfile | Select-Object Name, NetworkCategory
   Set-NetConnectionProfile -NetworkCategory Private   # 若上面不是 Private
   ```
   脚本在网卡不是 `Private` 时**拒绝** `-Apply`。

验收（必须贴）：`-Action firewall -Json` 的 `deletes` 为空，且
`-Action verify` 的 `firewall_no_conflicting_block` 为 `pass`。

---

## 2. 开机登录自启动（Task Scheduler `AtLogOn`）

**权限分层（不可混）**

| 组件 | RunLevel |
|---|---|
| HASHI 实例 | `Highest`（管理员） |
| Workbench v2 | `Limited` |
| Hashi Compute | `Limited` |
| HLI Host | `Limited` |
| SOK | `Limited` |

**触发器与设置**：`AtLogOn`、`ExecutionTimeLimit = 0`（0 表示不限时）、
`-AllowStartIfOnBatteries`、`-DontStopIfGoingOnBatteries`、`MultipleInstances = IgnoreNew`。

**包装器铁律**：**禁止**在 PowerShell 5.1 包装脚本里使用
`$ErrorActionPreference = 'Stop'` 搭配 `*>>`。Node / Python / Uvicorn 只要往 stderr 写第一行，
整个进程就会被直接杀掉（看起来像「服务莫名退出」）。统一改成：

```powershell
cmd /c ""<resolved command> >> "<log>" 2>&1""
```

验收（必须贴）：`-Action autostart -Json` 里五个任务的 `run_level` 如上表，
且 `wrapper` 含 `>>` 与 `2>&1`、不含 `*>>`。---

## 3. Token / 凭据 / 模型配置清单

**HASHI**

- `secrets.json`：**UTF-8 无 BOM**（PowerShell 5.1 的 `Set-Content -Encoding utf8` 会写 BOM，
  用 `[IO.File]::WriteAllText($p,$t,(New-Object System.Text.UTF8Encoding($false)))`）。必须写齐：
  `hashi_remote_shared_token`、`brave_api_key`、`openrouter-api_key`、`deepseek-api_key`、
  `her-provider-*_api_key`。
- `agents.json`：`api_host: 0.0.0.0`、`remote_port`、`her_providers`，
  以及 HERV3 `tools.allowed: ["*"]`（含 browser tools 与 playwright 检查）。

**Workbench v2 / Hashi Compute**

- 自动更新窗口设为 `22:00`–`10:00`（夜间空闲窗口）。
- 私有仓 GitHub Token 通过官方 API / `TokenVault`（DPAPI）写入，**不要**落明文。
- 明确标注：两者**不是** Windows Service 模式，切流（用户注销/切换会话）时会停；
  需要常驻请配合第 2 节的自启动任务。

---

## 4. 给 Agent 的强制端到端验收 Checklist

> 每条都要**粘贴实测输出**。禁止用「TCP 能连上」「进程还在」「日志没报错」代替。

- [ ] `GET http://<LAN_IP>:8766/health` → 明文 **HTTP 200**（不是 `TcpClient` 连上就算）
- [ ] `GET http://<LAN_IP>:18800/api/hashi/connections` → `mode: "connected"`、
      `remote_authenticated: true`、`gateway_authenticated: true`、`workbench_online: true`
- [ ] 至少实测 1 台局域网对端 HASHI（如 EXAMPLE-LAN-PEER / 主控机）双向 Probe `authenticated: true`
- [ ] `workbench-server.jsonl` 中无 `remote_connection_fail`
- [ ] 防火墙无冲突的 `Private` 入站 `Block` 规则（第 1 节）
- [ ] 五个自启动任务的 `run_level` / `wrapper` 符合第 2 节
- [ ] 网卡类别为 `Private`

脚本已把上述可自动化的部分实现为 `-Action verify`：

| 退出码 | 含义 |
|---|---|
| `0` | 每一条**尝试过的**检查都通过 |
| `1` | 有检查跑到了并被判为错（例如 `/health` 返回 500、仍有 Block 规则） |
| `2` | 没有判错，但本机给不出证据（例如对端不可达、缺少字段） |

**退出码 2 不等于通过。** 必须在报告里写明哪一条没取到证据、为什么。

---

## 5. Hashi Compute / SOK 补充坑点

- **Hashi Compute**：GPU/加速后端按机器实际能力选择（`CUDA` / `NPU` / `ARM64`），
  不要照抄别的机器的配置；telemetry 与风扇/温度读数在 ARM64 与无独显机器上会缺项，
  属正常，不是部署失败。首次启动要等模型/权重目录就绪，别把「还在加载」当「崩了」。
- **SOK**：端口与 HASHI Remote（8766）不同，需单独放行并在 `18800` 的 Workbench
  连接里登记；`image-studios` 等页面依赖的静态资源走同一 API 端口，别只开前端端口。
- 两者都不以 Windows Service 运行：切流即停，与第 2 节自启动任务配套使用。

---

## 6. 与其他文档的关系

- 诊断向：`hashi doctor` 的 `lan` / `firewall` 只读探针（不改主机）。
- 本文负责**动作**（改防火墙、注册自启动）与**验收门槛**（必须贴输出）。
- 踩坑 FAQ（白板卡 `380cccda-e0bb-4488-9b75-407509b64704`）需同步本清单的验收项。

## 7. 反向回执与日志路径（脚本口径）

- `-PeerReceiptFile` 的 JSON 必须同时给出**对端身份**与**成功认证**：`peer_instance` 要与 `-PeerBaseUrl` 那个对端自报的 `instance.instance_id` 一致，且 `authenticated` / `auth_ok` / `reached_authenticated` 之一为 `true`。只写 `reached_instance` 的回执判 `fail`，不构成反向证据。
- 本机 id 从真实 Remote `/health` 的 `instance.instance_id` 读取（顶层 `instance_id` 仅作兼容回退）。
- `-LogDir` 会被解析成**同一个绝对路径**用于三处：计划里的重定向、目录创建、计划任务参数。相对值按脚本工作目录解析一次，绝不在任务里再按另一目录解释。