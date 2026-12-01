# /pcreboot 与 /pcshutdown 真机电源验收（2026-12-01）

白板卡：`8748480b-c0c2-4efc-be41-6acc687a549a`
代码来源：HASHI #311（合并提交 `54b0ee83`），实现位于 `orchestrator/commands/pc_power.py`。
本文件只描述验收，不改代码。

## 1. 这份验收要证明什么，不证明什么

要证明的四件事（全部来自白板卡）：

| 编号 | 要证明的事 | 证明方式 |
|---|---|---|
| A | 命令真的能让这台电脑重启/关机 | 真机执行 + 重启后核对开机时间与回执 |
| B | 窗口期内取消真的取消 | 命令取消 + 系统层面无残留排定 |
| C | 重复下令只有一次动作 | 第二次回执必须是 `pc_power_already_scheduled`，且磁盘记录未被替换 |
| D | 非管理员如实报权限不足 | 命令回执必须是 `pc_power_permission_required`，不得假报成功 |

不证明的内容：不验证 Windows 自身的关机时序精度；不验证 Telegram/Workbench 的界面文案；不验证生产实例。

## 2. 红线（违反即停止）

1. **绝不在 HASHI4 或任何承载生产 HASHI 的机器上执行**。脚本默认把主机名 `A9_MAX` 与实例名 `hashi4` 列为禁止项，命中即拒绝运行并以退出码 4 结束，且拒绝发生在任何系统调用之前。
2. 只在**一台指定的非生产 Windows 机器**上执行，且该机上没有生产 HASHI 实例。
3. 若目标是某个非生产实例，必须先确认该实例**不是**生产实例、且其工作目录不是生产目录。
4. 执行期间不要在这台机器上跑其他会设置关机计划的工具。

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
| 证据目录 | 会在其中写入 `results-*.json`、回执、日志片段；`Destructive` 阶段的回执必须保留到重启之后 |
| 两个账户 | 一个管理员账户（跑 A/B/C 与真机电源），一个**标准用户**账户（跑 D） |

判定实例主目录是否正确的依据：命令的倒计时记录写在
`<实例主目录>\state\instance\host_power_countdown.json`，脚本据此判断“有没有在倒计时”。

## 4. 脚本

路径：`scripts/verify_pc_power_acceptance.ps1`（纯 ASCII，兼容 Windows PowerShell 5.1）。

六个阶段，每个阶段都可重复执行；除 `Destructive` 外都不会让机器断电：

```powershell
# 1) 只检查脚本自身接线，不联网、不下令
.\scripts\verify_pc_power_acceptance.ps1 -Phase SelfTest -Instance <实例名>

# 2) 只读前置检查：红线、通道可达、命令目录、无残留倒计时
.\scripts\verify_pc_power_acceptance.ps1 -Phase Preflight -Instance <实例名> -Port <端口>

# 3) 安全全流程：下令→查状态→重复下令→取消→参数校验（全程取消，不断电）
.\scripts\verify_pc_power_acceptance.ps1 -Phase Safe -Instance <实例名> -Port <端口> -Agent <agent>

# 4) 真机断电/重启（会真的关机，必须显式确认）
.\scripts\verify_pc_power_acceptance.ps1 -Phase Destructive -Instance <实例名> -Port <端口> `
    -Action shutdown -Seconds 30 -IUnderstandThisMachineMayRestart `
    -EvidenceDir C:\pcpower-evidence-20261201

# 5) 机器重新开机后：核对回执、无残留排定、服务恢复
.\scripts\verify_pc_power_acceptance.ps1 -Phase AfterBoot -Instance <实例名> -Port <端口> `
    -Action shutdown -EvidenceDir C:\pcpower-evidence-20261201

# 6) 应急：撤销仍在进行的倒计时
.\scripts\verify_pc_power_acceptance.ps1 -Phase Recover -Instance <实例名> -Port <端口>
```

退出码：`0` 全过；`2` 本机不可执行（记为跳过，不算通过）；`3` 有检查失败；`4` 前置条件拒绝。

## 5. 逐条验收步骤

### 步骤 2 —— `/pcshutdown 30`，倒计时出现、到点关机

1. `-Phase Preflight`，必须全过（无残留倒计时、通道可达）。
2. `-Phase Destructive -Action shutdown -Seconds 30`。
3. 记录回执里的 `effective_at`（例：`18:42:10`），屏幕应显示该时间；脚本同时把回执写入
   `<证据目录>\receipt-shutdown.json`。
4. 机器在 30 秒后断电。**不要**在此期间做其他操作。
5. 重新开机后执行 `-Phase AfterBoot -Action shutdown`，检查：
   - `B2` 开机时间晚于回执写入时间（证明真的断电过）；
   - `B3` 倒计时记录已消失；
   - `B4` HASHI 报 `pending = false`；
   - `B5` 实例重新可服务；
   - `B6` `shutdown /a` 返回 1116（系统里没有任何待执行的关机）；
   - `B7` 附带实例日志末 80 行，供人工比对日志与回执的时间是否一致。

### 步骤 3 —— `/pcreboot 60`，重启完成且服务恢复

同步骤 2，把 `-Action` 换成 `reboot`、窗口 60 秒；`AfterBoot -Action reboot` 复核同一组检查。
两份回执分别保存为 `receipt-reboot.json` 与 `receipt-shutdown.json`。

### 步骤 4 —— 窗口期内 `/pcreboot cancel` 与 `/pcshutdown cancel`

由 `-Phase Safe` 覆盖（不断电）：`S1` 下令被接受 → `S3` 状态显示倒计时 → `S5` 取消成功且磁盘记录被删除 →
`S6` 再取消明确回答“没有待取消的动作” → `S8` 关机命令同样可取消。
人工复核点：取消后 45 秒内机器**不得**重启或关机；`shutdown /a` 返回 1116。

### 步骤 5 —— 非管理员执行，如实报权限不足

必须**以标准用户身份**、在**非提权**的 HASHI 实例上执行：

1. 用标准用户启动一个一次性实例（不要注册为服务、不要以管理员身份启动）。
2. 用同一个标准用户跑 `-Phase Safe`。
3. 期望：`/pcreboot 45` 的回执是 `ok=false`、`error_code=pc_power_permission_required`，
   且 `S2`（磁盘无记录）、`S3`（`pending=false`）仍然成立——即**没有**任何倒计时被排定。
4. 如果实例本身是提权的：这一条**不可执行**。脚本在 `Preflight` 里以 `P5` 记为 skip，
   报告里必须写“未执行”，不得写成通过。

### 步骤 6 —— 重复下令只有一次动作

由 `-Phase Safe` 的 `S4` / `S4b` 覆盖：第二次 `/pcreboot 45` 必须返回
`error_code=pc_power_already_scheduled` 且带 `remaining_seconds`；
同时磁盘记录的 `scheduled_mono` 与第一次**完全相同**，证明没有产生第二个倒计时。

## 6. 恢复手段（三层，从轻到重）

| 层 | 触发场景 | 动作 | 影响 |
|---|---|---|---|
| 1 | 测试中留下倒计时 | `-Phase Recover`，内部用 `/pc<action> cancel` | 只撤销 HASHI 自己记录的倒计时 |
| 2 | HASHI 不可用或在飞 | `shutdown /a`（脚本 `-Phase Recover -Force`） | 会撤销**本机任何**倒计时，包括别人排定的 |
| 3 | 机器已进入关机流程 | 短按电源键/等待完成 | 无法中断，按正常断电处理 |

安全设计说明：

- 命令自己只在**能证明倒计时是自己排的**（磁盘记录 `state=accepted` 且属于本次启动）时才调用 `shutdown /a`；
  因此“取消”不会误伤别人排定的关机。
- `Safe` 阶段用 `try/finally` 包住：无论中间哪一步抛错，收尾都会同时取消两种倒计时，并复查磁盘无记录。
- `Destructive` 必须同时满足：非生产主机、非生产实例、无已存在倒计时、显式 `-IUnderstandThisMachineMayRestart`、
  窗口在 5–300 秒之间。缺任何一条即拒绝（退出码 4），不做任何系统调用。

## 7. 证据清单（随卡归档）

- `results-selftest.json` / `results-preflight.json` / `results-safe.json` / `results-afterboot.json`
- `receipt-shutdown.json`、`receipt-reboot.json`
- `afterboot-abort.txt`（`shutdown /a` 的退出码与输出）
- `instance-log-tail.txt`（实例日志末 80 行）
- 人工填写：断电时刻的屏幕照片或录像（可选）、开机后 `/version` 输出

## 8. 已知不能自动化的部分

1. “屏幕上确实出现了倒计时”属于用户可见行为，脚本只能证明服务端回执与系统状态；
   以回执 `effective_at` + 人工观察共同确认。
2. 日志与回执的一致性：脚本只附日志片段，时间对齐由人判断。
3. 非管理员场景需要一台以标准用户运行的一次性实例，不能由脚本自己切换身份。
4. 断电瞬间的行为受机器电源策略（快启动、休眠）影响，需在验收记录里注明该机器的设置。

## 9. 签收表

| 项 | 结果 | 证据 | 执行人 | 时间 |
|---|---|---|---|---|
| A 关机生效 | 待执行 | | | |
| A' 重启生效 | 待执行 | | | |
| B 取消生效 | 待执行 | | | |
| C 重复下令不叠加 | 待执行 | | | |
| D 非管理员如实拒绝 | 待执行 | | | |

本文件与脚本在指定非生产机器之前**只完成第 1 步**；第 2–6 步必须在该机器上实测，不得以推理代替。
