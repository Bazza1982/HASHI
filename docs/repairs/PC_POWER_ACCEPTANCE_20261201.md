# /pcreboot 与 /pcshutdown 真机电源验收（2026-12-01）

白板卡：`8748480b-c0c2-4efc-be41-6acc687a549a`
代码来源：HASHI #311（合并提交 `54b0ee83`），实现位于 `orchestrator/commands/pc_power.py`。
本文件只描述验收，不改代码。

## 1. 这份验收要证明什么，不证明什么

要证明的四件事（全部来自白板卡）：

| 编号 | 要证明的事 | 证明方式 |
|---|---|---|
| A | 命令真的能让这台电脑重启/关机 | 真机执行 + 开机时间、系统电源事件、回执三方对照 |
| B | 窗口期内取消真的取消 | 命令取消 + 系统层面无残留排定 |
| C | 重复下令只有一次动作 | 第二次回执必须是 `pc_power_already_scheduled`，且磁盘记录未被替换 |
| D | 非管理员如实报权限不足 | 回执必须是 `pc_power_permission_required`，且没有排定任何倒计时 |

不证明的内容：不验证 Windows 自身的关机时序精度；不验证 Telegram/Workbench 的界面文案；不验证生产实例。

## 2. 红线（违反即停止）

1. **绝不在 HASHI4 或任何承载生产 HASHI 的机器上执行**。生产名单（主机 `A9_MAX`、实例 `hashi4`）
   是**编译在脚本里的常量**，没有任何参数能移除它；`-AlsoForbiddenHosts` / `-AlsoForbiddenInstances`
   只能**追加**拒绝项，不能放宽。拒绝发生在任何阶段代码之前，命中即退出码 4。
2. 只在**一台指定的非生产 Windows 机器**上执行，且该机上没有生产 HASHI 实例。
3. 若目标是某个非生产实例，必须先确认该实例**不是**生产实例、且其工作目录不是生产目录。
4. 执行期间不要在这台机器上跑其他会设置关机计划的工具。
5. **`AfterBoot` 阶段只读**：它不会调用 `shutdown /a`，也不会撤销任何倒计时。
   全局取消只存在于显式的紧急分支 `-Phase Recover -Force`，而且同样受第 1 条约束。

## 3. 前置条件

| 项 | 要求 |
|---|---|
| 操作系统 | Windows（命令在其他平台上会被直接拒绝，报 `pc_power_windows_only`） |
| 机器 | 非生产 Windows 机器，能随时断电重启，无人依赖 |
| 实例 | 一台非生产 HASHI 实例正在运行，`/api/admin/command` 可达 |
| 实例端口 | 该实例 Web 端口（例：非生产实例 1881x） |
| 管理令牌 | 实例设置了 `admin_token` 时，需要提供（环境变量 `HASHI_ADMIN_TOKEN` 或 `-AdminToken`） |
| 承载命令的 Agent | 任一个已启用的 Agent 名（默认 `yun`） |
| 实例主目录 | 默认 `%LOCALAPPDATA%\HASHI\instances\<实例名>`，可用 `-InstanceHome` 覆盖 |
| 证据目录 | 写入 `results-*.json`、回执、`expectation-*.json`、日志与事件片段；`Destructive` 的产物必须保留到重启之后 |
| 两个账户 | 一个管理员账户（跑 A/B/C 与真机电源），一个**标准用户**账户（跑 D：以标准用户启动的一次性实例） |

判定实例主目录是否正确的依据：命令的倒计时记录写在
`<实例主目录>\state\instance\host_power_countdown.json`，脚本据此判断“有没有在倒计时”。

## 4. 脚本

路径：`scripts/verify_pc_power_acceptance.ps1`（纯 ASCII，兼容 Windows PowerShell 5.1）。

七个阶段，每个阶段都可重复执行；只有 `Destructive` 会让机器断电：

```powershell
# 1) 只检查脚本自身接线，不联网、不下令
.\scripts\verify_pc_power_acceptance.ps1 -Phase SelfTest -Instance <实例名>

# 2) 只读前置检查：红线、通道可达、命令目录、无残留倒计时
.\scripts\verify_pc_power_acceptance.ps1 -Phase Preflight -Instance <实例名> -Port <端口>

# 3) 安全全流程：下令→查状态→重复下令→取消→参数校验（会下真实指令，但全程在期限内取消）
.\scripts\verify_pc_power_acceptance.ps1 -Phase Safe -Instance <实例名> -Port <端口> -Agent <agent> `
    -IUnderstandThisMachineMayRestart

# 4) 标准用户场景：只发一条指令，期望被拒（pc_power_permission_required）
.\scripts\verify_pc_power_acceptance.ps1 -Phase NonAdmin -Instance <标准用户运行的实例> -Port <端口> `
    -IUnderstandThisMachineMayRestart

# 5) 真机断电/重启（会真的关机，必须显式确认）
.\scripts\verify_pc_power_acceptance.ps1 -Phase Destructive -Instance <实例名> -Port <端口> `
    -Action shutdown -Seconds 30 -RunId run-20261201a -IUnderstandThisMachineMayRestart `
    -EvidenceDir C:\pcpower-evidence-20261201

# 6) 机器重新开机后：只读核对回执、系统电源事件、服务恢复
.\scripts\verify_pc_power_acceptance.ps1 -Phase AfterBoot -Instance <实例名> -Port <端口> `
    -Action shutdown -RunId run-20261201a -EvidenceDir C:\pcpower-evidence-20261201

# 7) 应急：撤销仍在进行的倒计时（先问 HASHI；只有 -Force 才碰系统层）
.\scripts\verify_pc_power_acceptance.ps1 -Phase Recover -Instance <实例名> -Port <端口> [-Force]
```

退出码：`0` 全过；`2` 本机不可执行（记为跳过，不算通过）；`3` 有检查失败；`4` 前置条件拒绝。

### 缓冲区纪律（`Safe` 与 `NonAdmin` 会用真实指令）

| 参数 | 值 | 为什么 |
|---|---|---|
| 倒计时窗口 | 120 秒 | 比所有请求的最坏耗时之和还长 |
| 取消安全边界 | 25 秒 | 剩余时间低于它就不再发任何“需要倒计时还活着”的请求 |
| 单次 HTTP 超时 | 5 秒 | 一次慢请求吃不掉缓冲区；六次连续慢请求也吃得下 |
| 电源指令超时 | 20 秒 | `shutdown.exe` 本身要在调用里跑完 |

`Safe` 的收尾在 `finally` 里执行，用 5 秒超时同时取消两种倒计时，然后复查磁盘与状态。

### 回执语义：`rejected` 不等于 `unknown`

正式实现把结果分成 `rejected`（确定没生效）与 `unknown`（问过 Windows 但没法证明结果）。
脚本照此区分：`unknown` **绝不**被写成“没有倒计时”，而是明确报“状态不明，请跑 `-Phase Recover`”。

## 5. 逐条验收步骤

### 步骤 2 —— `/pcshutdown 30`，倒计时出现、到点关机

1. `-Phase Preflight`，必须全过（无残留倒计时、通道可达）。
2. `-Phase Destructive -Action shutdown -Seconds 30 -RunId <本次标识>`。
3. 记录回执里的 `effective_at` 与脚本写下的 `expectation-shutdown-<RunId>.json`
   （里面有绝对时间、主机名、动作、窗口，供重启后比对）。**不要重复执行第 2 步覆盖它。**
4. 机器在 30 秒后断电。
5. 重新开机后执行 `-Phase AfterBoot -Action shutdown -RunId <本次标识>`：
   - `B2` 回执本身证明“这台机器上这个动作被接受”（动作、主机、绝对时间都对得上）；
   - `B3` 开机时间晚于回执写入时间（证明真的断电过；别的机器或别的开机的证据过不了）；
   - `B4` 先问正式状态接口：两种动作都 `pending = false`（这一步也会消化上一轮开机留下的过期记录）；
   - `B4b` 没有“结果不明”的残留尝试；
   - `B5` 磁盘上的倒计时记录已消失（在 `B4` 之后读，避免把真实重启误判成失败）；
   - `B6` 系统日志里能找到这次断电之后的电源事件（1074/6005/6006/6008/41），并落盘；
   - `B7` 实例重新可服务；`B8` 附实例日志末 80 行，供人工比对时间。

### 步骤 3 —— `/pcreboot 60`，重启完成且服务恢复

同步骤 2，`-Action reboot -Seconds 60`，用**另一个** `-RunId`，产物分别是
`receipt-reboot-<RunId>.json` 与 `expectation-reboot-<RunId>.json`，两份证据互不覆盖。

### 步骤 4 —— 窗口期内 `/pcreboot cancel` 与 `/pcshutdown cancel`

由 `-Phase Safe` 覆盖（不断电，但会下真实指令）：`S1` 下令被接受 → `S3` 状态显示倒计时 →
`S4` 重复下令被拒且 `S4b` 原记录未被替换 → `S5` 取消成功且磁盘记录被删除 →
`S6` 再取消明确回答“没有待取消的动作” → `S8` 关机命令同样可取消。
人工复核点：取消后 120 秒内机器**不得**重启或关机。

### 步骤 5 —— 非管理员执行，如实报权限不足

由 `-Phase NonAdmin` 覆盖，**一条指令、不重下**：

1. 用标准用户启动一个一次性实例（不要注册为服务、不要以管理员身份启动）。
2. 用同一个标准用户跑 `-Phase NonAdmin`。
3. 期望：`N1` 回执是 `ok=false`、`error_code=pc_power_permission_required`，
   `N2` 磁盘无记录，`N3` `pending=false`——**没有**任何倒计时被排定。
4. 如果实例本身是提权的：`N1/N2/N3` 一律记为 **skip**，并在结果里写明
   “实例以管理员运行、已接受该指令、倒计时已立即取消，本机不可执行此场景”。
   这种情况下报告必须写“未执行”，不得写成通过。
   脚本判断的依据是**实例自己的回执**，不是调用脚本的 Shell 是否提权。

### 步骤 6 —— 重复下令只有一次动作

由 `-Phase Safe` 的 `S4` / `S4b` 覆盖：第二次 `/pcreboot 120` 必须返回
`error_code=pc_power_already_scheduled` 且带 `remaining_seconds`；
同时磁盘记录的 `scheduled_mono` 与第一次**完全相同**，证明没有产生第二个倒计时。

## 6. 恢复手段（三层，从轻到重）

| 层 | 触发场景 | 动作 | 影响 |
|---|---|---|---|
| 1 | 测试中留下倒计时 | `-Phase Recover`，内部用 `/pc<action> cancel` | 只撤销 HASHI 自己记录的倒计时 |
| 2 | HASHI 不可达/拒绝，且确知倒计时属于本机 HASHI | `-Phase Recover -Force`（脚本执行 `shutdown /a`） | 会撤销**本机任何**倒计时，包括别人排定的 |
| 3 | 机器已进入关机流程 | 短按电源键/等待完成 | 无法中断，按正常断电处理 |

`Recover` 的报告口径（按 `shutdown.exe` 真实退出码）：

| 退出码 | 脚本结论 |
|---|---|
| 1116 | 通过：系统里没有任何待执行的关机 |
| 0 | 通过：确实撤销了一个倒计时 |
| 5 | **失败**：拒绝访问，撤销没有发生（需要提权重跑） |
| 其它 | **失败**：写出实际退出码与输出，不把“没成功”说成成功 |

若磁盘有记录但 HASHI 不可达或拒绝取消，脚本会明确写出是“不可达 / 拒绝 / 结果不明”，
不会拿 `shutdown /a` 的返回掩盖 HASHI 的状态。

## 7. 证据清单（随卡归档）

- `results-selftest.json` / `results-preflight.json` / `results-safe.json` /
  `results-nonadmin.json` / `results-destructive.json` / `results-afterboot.json`
- `receipt-<action>-<RunId>.json`、`expectation-<action>-<RunId>.json`（每轮独立，不互相覆盖）
- `power-events-<action>-<RunId>.json`（系统电源事件）
- `os-abort-<hhmmss>.txt`（只有 `Recover -Force` 才产生）
- `instance-log-tail-<action>.txt`（实例日志末 80 行）
- 人工填写：断电时刻的屏幕照片或录像（可选）、开机后 `/version` 输出

## 8. 已知不能自动化的部分

1. “屏幕上确实出现了倒计时”属于用户可见行为，脚本只能证明服务端回执与系统状态；
   以回执 `effective_at` + 人工观察共同确认。
2. 日志与回执的一致性：脚本只附日志片段，时间对齐由人判断。
3. 非管理员场景需要一台以标准用户运行的一次性实例，不能由脚本自己切换身份。
4. 断电瞬间的行为受机器电源策略（快启动、休眠）影响，需在验收记录里注明该机器的设置。
5. `B6` 依赖系统日志可读；读不到时记 skip 并写出原因，不当成通过。

## 9. 签收表

| 项 | 结果 | 证据 | 执行人 | 时间 |
|---|---|---|---|---|
| A 关机生效（步骤 2） | 待执行 | | | |
| A' 重启生效（步骤 3） | 待执行 | | | |
| B 取消生效（步骤 4） | 待执行 | | | |
| C 重复下令不叠加（步骤 6） | 待执行 | | | |
| D 非管理员如实拒绝（步骤 5） | 待执行 | | | |

## 10. 已经验证到哪一步（脚本层面，非生产）

- 语法解析 0 错误；`SelfTest` 9/9 通过（含“生产名单编译在内且不可清空”“缓冲区纪律算得过来”）。
- 在**本机（生产）**上试过全部六个可下指令的阶段：一律在阶段代码之前被拒，退出码 4，
  没有任何系统调用；包括 `Recover -Force`（紧急分支同样被生产名单挡住）。
- 用离线假实例（不是 HASHI，不碰电源）驱动判定路径：`Preflight` 6/6、`Safe` 18/18、
  `NonAdmin` 拒绝路径 5/5、`NonAdmin` 提权环境正确记 skip、
  `AfterBoot` 在“机器其实没重启”时如实判 B3/B6 失败、用别的动作的 RunId 查不到期望文件时拒绝。
- 第 2–6 步的**真机**结论仍然为空：必须在指定的非生产机器上执行，不得以推理代替实测。
