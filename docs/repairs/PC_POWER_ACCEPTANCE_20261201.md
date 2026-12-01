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

### `Safe` 与 `NonAdmin` 仍可能让这台机器真的关机

这两个阶段**会下真实电源指令**，取消只是尽力而为：`shutdown.exe` 接受之后，能否撤销取决于
Windows 与实例两侧是否都如实回报。因此：

- **`Safe` 一旦发现取消没有确认**（回执说 `rejected`/`unknown`，或磁盘记录还在），**立即结束本轮**，
  剩余检查全部记 skip，直接进入收尾恢复；**不会**再发第二条真实电源指令。
- 只有在本轮取消已确认、并且实例两种动作都报 `pending=false`、磁盘无记录时，
  `Safe` 才会发第二条真实指令（`/pcshutdown`）。这道确认在 `S7c` 里，是 `S8` 的前置。
- **`NonAdmin` 一旦实例其实是提权的**，脚本会立刻取消它刚排下的倒计时；**取消未被确认时记失败**，
  明确写出“倒计时可能仍在”，不会写成“已取消”或“跳过”。
- 退出码优先级：**失败（3）压过跳过（2）**。同一轮里先出现 skip、后出现 fail，最终退出码必须是 3。

操作者必须清楚：即使一切按预期执行，这两个阶段也在拿这台机器的断电风险做交换。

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
   - `B2` **打开本轮的 receipt 文件逐字段核对**（不是只看 expectation 的副本）：`ok=true`、
     `action`、`seconds`、主机名都对得上，`effective_at` 与**排程记录里的计划生效时刻**一致（±2 秒）。
     这个基准是实例自己写下的 `scheduled_wall` / `deadline_wall`（`Destructive` 阶段校验动作与窗口后
     存进 expectation 的 `scheduled_at` / `planned_at`），**不是脚本收到 HTTP 应答的时刻**：
     回执投递慢几秒是常事，拿到达时间当接受时间会把一份诚实的回执判成“早了”；
   - `B3` 开机时间晚于**本轮的关机事件**（既不是只晚于下令，也不是只晚于计划时刻）：
     关掉之后人工过几个小时再开机是允许的，所以时间约束落在关机事件上、不落在开机上；
     如果日志里找不出属于本轮的关机，`B3` 直接记失败，不拿“开机晚于计划”凑数；
   - `B4` 先问正式状态接口：两种动作都 `pending = false`（这一步也会消化上一轮开机留下的过期记录）；
   - `B4b` 没有“结果不明”的残留尝试；
   - `B5` 磁盘上的倒计时记录已消失（在 `B4` 之后读，避免把真实重启误判成失败）；
   - `B6` 系统日志要串成**一条链**，缺任何一环都不签收：
     ① **一条 1074 带着本次动作的注释 `Hashi /pc<action>`**
        （见 `orchestrator/commands/pc_power.py` 的 `_build_argv`：
        `shutdown.exe /s|/r /f /t <n> /c "Hashi /pc<action>"`），
        落在“排队时刻 −60 秒 .. 计划时刻 +120 秒”；
     ② **机器真的在计划时刻附近关机**（6006 日志服务停止 / 13 系统关闭），
        落在“计划时刻 −60 秒 .. +300 秒”——时间约束就在这里；
     ③ **关机之后有过一次开机**（12/6005/6009）。
     **竞争下令只在“本轮下令 → 实际关机”这一段里查，而且包含同动作的重复下令**：
     先取消、再下一次 `/pcreboot`，日志里会留下两条相同注释，只有第二条真的触发，
     第一轮不能拿它签收；**已经在本轮下令之前完成的其他电源周期不否决本轮**
     （旧逻辑按“距本轮下令 600 秒内的另一动作下令”一律判冲突，会误拒），
     但还没走完的旧倒计时仍然否决；
     只看到通用开机事件、机器是被别的东西（例如 Windows Update）重启的、
     或者机器其实是意外断电（41/6008）——一律判“证据不足”或“歧义”，不签收；
   - `B7` 实例重新可服务；`B8` 附实例日志末 80 行，供人工比对时间。

### 步骤 3 —— `/pcreboot 60`，重启完成且服务恢复

同步骤 2，`-Action reboot -Seconds 60`，用**另一个** `-RunId`，产物分别是
`receipt-reboot-<RunId>.json` 与 `expectation-reboot-<RunId>.json`，两份证据互不覆盖。

### 步骤 4 —— 窗口期内 `/pcreboot cancel` 与 `/pcshutdown cancel`

由 `-Phase Safe` 覆盖（不断电，但会下真实指令）：`S1` 下令被接受 → `S3` 状态显示倒计时 →
`S4` 重复下令被拒且 `S4b` 原记录未被替换 → `S5` 取消成功且磁盘记录被删除 →
`S6` 再取消明确回答“没有待取消的动作” → `S7c` 实例两种动作都报无倒计时 →
`S8` 关机命令同样可取消。

两条失败纪律（第 3 轮复审要求）：

- **`S5` 取消未确认（`rejected`/`unknown`）或磁盘记录仍在 → 本轮立即结束**：`S5c` 记失败，
  `S6`/`S7`/`S8` 全部记 skip，直接进入 `finally` 的收尾恢复；**不会再发第二条真实电源指令**
  （原来会继续走到 `S8`，等于在倒计时可能仍在跑的时候再排一次关机）。
- `S7c` 是 `S8` 的前置：取消已确认但实例仍报 `pending`、或有“结果不明”的残留、或磁盘还有记录，
  就不发 `/pcshutdown`，只记 skip 并写清原因。

人工复核点：取消后 120 秒内机器**不得**重启或关机。

### 步骤 5 —— 非管理员执行，如实报权限不足

由 `-Phase NonAdmin` 覆盖，**一条指令、不重下**：

1. 用标准用户启动一个一次性实例（不要注册为服务、不要以管理员身份启动）。
2. 用同一个标准用户跑 `-Phase NonAdmin`。
3. 期望：`N1` 回执是 `ok=false`、`error_code=pc_power_permission_required`，
   `N2` 磁盘无记录，`N3` `pending=false`——**没有**任何倒计时被排定。
4. 如果实例本身是提权的：脚本会立刻取消它刚排下的倒计时，然后
   - **取消已确认且磁盘记录消失** → `N1/N2/N3` 记为 **skip**，写明
     “实例以管理员运行、已接受该指令、倒计时已取消且记录已清除，本机不可执行此场景”；
   - **取消未被确认（回执说无、或记录仍在）** → `N1/N2/N3` 记 **fail**，写明
     “倒计时可能仍在，请立即跑 `-Phase Recover`”，并以退出码 3 结束。
   绝不允许在没有证据的情况下写“已取消”或“跳过”。脚本判断的依据是**实例自己的回执**，
   不是调用脚本的 Shell 是否提权。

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
   日志能读但**找不到带 `Hashi /pc<action>` 注释的 1074 事件**时记 **fail（证据不足）**：
   通用开机事件只证明“机器开过机”，不证明是谁让它开的，因此这一轮不签收。
   若该轮指令被取消、从未送到 Windows，本来就不会有 1074 事件，这种情况同样按“证据不足”处理。

## 9. 签收表

| 项 | 结果 | 证据 | 执行人 | 时间 |
|---|---|---|---|---|
| A 关机生效（步骤 2） | 待执行 | | | |
| A' 重启生效（步骤 3） | 待执行 | | | |
| B 取消生效（步骤 4） | 待执行 | | | |
| C 重复下令不叠加（步骤 6） | 待执行 | | | |
| D 非管理员如实拒绝（步骤 5） | 待执行 | | | |

## 10. 已经验证到哪一步（脚本层面，非生产）

- 语法解析 0 错误；脚本保持纯 ASCII；`SelfTest` 9/9 通过（含“生产名单编译在内且不可清空”
  “缓冲区纪律算得过来”）。
- 在**本机（生产）**上试过全部可下指令的阶段（`Preflight`/`Safe`/`NonAdmin`/`AfterBoot`/`Recover`，
  含 `Recover -Force`）：一律在阶段代码之前被拒，退出码 4，没有任何系统调用。
- 离线假实例（不是 HASHI，不碰电源；脚本副本临时清空生产名单，仓库里的脚本未改动）驱动复审
  指出的失败路径，**58 项断言全过**：
  - `Safe` 注入“取消结果不明”：退出码 3、`S5c` 失败、`S6/S8` 记 skip，
    假实例的请求日志里**没有任何 `/pcshutdown <秒>` 指令**，收尾仍执行取消；
  - `Safe` 正常流程：`S7c` 通过后才出现唯一的 `/pcshutdown 120`，`S8/S8b` 通过，退出码 0；
  - `NonAdmin` 注入“实例提权且取消未确认”：`N1` 失败并写明未确认，退出码 3（不是 2）；
  - `NonAdmin` 标准用户拒绝：`N1/N2/N3/N4` 全过，退出码 0。
- **时间基准（第 4 轮）**：让假实例把 HTTP 应答**压后 6 秒**再返回。`Destructive` 仍记
  `D2` 通过；写入 expectation 的 `planned_at` 就是实例记录里的 `deadline_wall`，
  与回执里的 `effective_at` 一致；同一份 expectation 交给 `AfterBoot`，`B2` **通过**——
  按旧基准（到达时间 + 窗口）会差 6.1 秒、判成“回执早了”，正是复审指出的误判。
- **事件归因（第 4 轮）**：合成事件行覆盖七种形态——完整链（下令→关机→开机）pass；
  关机后人工几小时再开机 pass；**下了令但没关机、四小时后 Windows Update 重启 fail**；
  同窗口第二条下令 fail 歧义；意外断电 41 fail；开机早于关机 fail；只有通用开机 fail“证据不足”；
  窗口外的同注释下令 fail；另一个动作的注释 fail。
- 反向验证：三处修复逐条改回复审前的写法，离线断言各自转红——把基准退回到达时间 → 3 条红
  （`B2` 报“回执早了”）；把“任意电源转换”当关机证据 → 5 条红（四小时后的无关重启被判 pass）；
  取消“多条下令覆盖窗口”的检查 → 2 条红。这些检查不是空跑。
- **竞争下令与关机归因（第 5 轮）**：竞争检查的区间改成“本轮下令 .. 实际关机”，并包含同动作的重复下令；
  已在本轮下令前完成的其他电源周期不再否决。两条复审判例：
  - 10:00 首次 `/pcreboot 60` 被接受后取消，10:03:30 第二条同动作下令、10:04:02 关机、10:04:17 开机
    → 判 `fail`（另一条关机下令落在本轮的“下令..关机”区间内），旧写法会判 `pass`；
  - 09:59 一次 `/pcshutdown` 已在 09:59:10 关机、09:59:40 开机完成，本轮 10:00:02 `/pcreboot`、
    10:01:01 关机、10:02:30 开机 → 判 `pass`，旧写法的 ±600 秒规则会误拒；
  - 还有一个未走完的旧倒计时（09:58:30 的 `/pcshutdown`、本轮下令前没有关机）→ 仍判 `fail`。
  反向验证：把“同动作重复下令不算竞争”改回去 → 第一条判例转红；
  把“已完成的旧周期不否决”改回去 → 第二条判例转红。
- 第 2–6 步的**真机**结论仍然为空：必须在指定的非生产机器上执行，不得以推理代替实测。
  `B6` 的真机取证（Windows 1074 注释、6006/13 关机、启动时间）同样属于真机部分，
  本轮只有离线合成事件和这台机器自己的历史日志。
