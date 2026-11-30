# HAL — Hashi Automation Language

**语言规范（初版） | HAL Language Specification v0.1**

> 这是原始语言设计记录。当前已实现的事件、操作入口、跨实例派发与白板
> 接入见 [HAL 运行指南](HAL_RUNTIME_v0.1.md)。以运行实例的校验结果为准。

| 项目 | 内容 |
|---|---|
| 名称 | HAL — Hashi Automation Language |
| 版本 | v0.1（设计规范草案） |
| 语言设计 | HASHI 项目作者原创设计 |
| 规范日期 | 2026-11-23 |
| 状态 | 已确认的基础语法与语义；尚非实现或部署声明 |
| 执行归属 | HASHI HAL Runtime（规划） |
| 主要编辑入口 | Workbench Canvas 的 HAL 工作流构件（规划） |

## 1. 目标与原则

HAL 是一门由 HASHI 项目作者设计的**极简、事件驱动自动化语言**，借鉴 MUD 客户端自动练功、自动战斗脚本的易读风格，主要用于 HASHI Agent 与系统事件的触发、命令执行和连续自动化工作流。

设计原则：

1. **少量符号、少量关键词**。优先保持语法好学、直观，不提前扩展为通用编程语言。
2. **作者主导语法设计**。新增词汇与句式须由语言作者确认；实现方不得自行添加语法。
3. **事件与行为清晰区分**。以 `@`、`#`、`$` 和 HASHI 原生命令 `/` 区分不同元素。
4. **支持通配与运行时绑定**。不用为每个 Agent 重复配置相同的自动化规则。
5. **支持独立与连续工作流**。利用 `.` 和 `;`，不增加额外的流程控制关键词。
6. **语言驱动，UI 辅助**。HAL 是 Canvas 的按需工作流构件，不新建固定占屏的独立自动化面板。
7. **职责解耦**。HASHI 负责 HAL 解析与执行；Workbench 只提供编辑、可视化及状态查看。Canvas 基础功能不得依赖无关 Agent 的在线状态。

## 2. 已确认的符号与词汇

### 2.1 符号约定

| 符号 | 类别 | 含义 |
|---|---|---|
| `@` | Agent 标识及变量 | 指定 Agent、匹配范围或引用触发者 |
| `#` | 事件 | Agent 事件或系统事件 |
| `$` | HAL 行为 | HAL 定义的动作 |
| `/` | HASHI 原生命令 | 复用 HASHI 已支持的命令及参数 |
| `"..."` | 字符串 | 包裹 Prompt 文本；允许引用已定义变量 |
| `if` | 条件语句 | 声明触发条件 |
| `then` | 执行语句 | 声明条件满足后的操作 |
| `else` | 备用分支 | 条件不满足或显式失败时的分支；详见未决事项 |
| `.` | 规则链终止符 | 结束一个独立条件工作流 |
| `;` | 连续符 | 继续同一工作流，下一条规则依赖此前执行进度 |

> `.` 和 `;` 属于 HAL 语句结构，不是 Prompt 引号内的普通标点；在引号内仍按文本处理。

### 2.2 Agent 标识

| 词汇 / 形式 | 含义 |
|---|---|
| `@agent_a` | Agent A（示意标识） |
| `@agent_b` | Agent B（示意标识） |
| `@agent_any` | Agent 通配匹配：任意符合范围的 Agent 可触发 |
| `@agent_trigger` | 本次触发工作流的具体 Agent，运行时绑定 |
| `@rika@hashi4` | 具体 Agent 和所属 HASHI 实例的组合标识（示例） |

**重要区别：**`@agent_any` 是事件匹配用的通配符；`@agent_trigger` 是通配或具体 Agent 触发后绑定的**实际 Agent 身份**，不是第二个通配符。

例如事件源为 `@lily@hashi4` 时，本次运行中的 `@agent_trigger` 应解析为 `@lily@hashi4`。并发触发应各自保存自己的绑定，不能通过全局变量相互覆盖。

### 2.3 已提出的事件名称

| 事件 | 预期语义 | 状态 |
|---|---|---|
| `#turn_finish` | Agent 完成一轮工作 | 基础词汇已确定 |
| `#turn_error` | Agent 一轮工作出错 | 基础词汇已确定 |
| `#turn_commentary` | Agent 产生 commentary 事件 | 基础词汇已确定，具体触发粒度待明确 |
| `#system_idle` | 系统从有工作进入无 Agent 工作的空闲状态 | 基础词汇已确定，实例范围待明确 |
| `#hashideploy_finish` | 某次 HASHI 部署完成 | 用户给出的工作流示例名称；事件接口和成功语义待核实 |
| `#reboot_ok` | 某次重启成功 | 用户给出的工作流示例名称；事件接口和失败分支待核实 |
| `#whiteboard_stage` | 白板卡片提交了一次阶段跃迁 | 已实现（v2）：白板跃迁事件源，无 Agent 主语 |

`#system_idle` 应是**进入空闲的事件**，而不是只要持续空闲就反复触发的轮询条件。具体作用域（单个 HASHI 实例或其他范围）尚待作者决定。

### 2.4 HAL 行为

| 行为 | 含义 | 状态 |
|---|---|---|
| `$prompt` | 向指定 Agent 发送 Prompt | 基础词汇已确定 |
| `$stop` | 停止指定目标或相关执行 | 基础词汇已确定，目标与停止范围待明确 |

### 2.5 HASHI 原生命令

HAL 允许在 `then` 后复用 HASHI 已存在的 `/` 命令，不为这些命令另造 HAL 行为词。

讨论中的命令示例：

- `/reboot max`
- `/hashideploy`

这些是**预期调用形式**，并非本文已经验证其当前 HASHI 版本中真实存在、参数有效或可由自动化执行。

## 3. 基础句式

### 3.1 指定 Agent 的事件触发

```hal
if @rika@hashi4 #turn_finish then /reboot max.
```

解释：指定的 Agent 完成一轮工作后执行 HASHI 命令。

### 3.2 任意 Agent 触发 + 运行时变量

```hal
if @agent_any #turn_finish then @rika@hashi4 $prompt "@agent_trigger has finished work; please go review the work".
```

解释：任意符合监听范围的 Agent 完成一轮工作，就由 `@rika@hashi4` 接收提示词。`@agent_trigger` 在**当前工作流运行实例**内替换成具体触发者。

### 3.3 无 Agent 主语的系统事件

```hal
if #system_idle then /reboot max.
```

解释：系统级事件可直接位于 `if` 之后，不必虚构一个 Agent 主语。

### 3.4 连续工作流

```hal
if #system_idle then /hashideploy;
if #hashideploy_finish then /reboot max;
if #reboot_ok then @lily $prompt "重启成功，看看新代码加载是否完整".
```

解释：第一条是工作流入口；第二、三条依赖前面的执行进度，**不能独立监听并启动新的工作流**。第三条的事件还必须对应此工作流实例中的重启，不应被其他工作流或人工操作产生的同名事件误触发。

### 3.5 `else` 的讨论示例

```hal
if #reboot_ok then @lily $prompt "重启成功，看看新代码加载是否完整" else @lily $prompt "重启失败，请检查报告原因".
```

`else` 已由作者提出，但**准确触发语义尚未最终确定**。特别是「尚未收到 `#reboot_ok`」不等于「重启已失败」。实现前必须确定失败事件或失败状态如何对应 `else`，不能擅自把超时或未知状态等同于失败。

### 3.6 白板阶段跃迁触发（v2）

```hal
if #whiteboard_stage where [project="Hashi", to_stage="in_review"] then
  @{reviewer} $prompt "【评审请求】{card_id} HEAD {head_sha} 第 {round}/{max_rounds} 轮：{next_step}";
if @agent_any #turn_finish then @{implementer} $prompt "【整改】{card_id}：{next_step}".
```

- **条件**：`where [key="value", ...]`，可用键为 `project`、`from_stage`、`to_stage`、`category`，取值来自事件本身；阶段名是作者数据，代码里不写死，白板新增自定义阶段无需改 HAL。角色字段见 §3.7。
- **变量**：`{card_id}`、`{work_key}`、`{project}`、`{from_stage}`、`{to_stage}`、`{revision}`、`{round}`、`{max_rounds}`、`{implementer}`、`{reviewer}`、`{tester}`、`{pr_url}`、`{head_sha}`、`{last_verdict}`、`{test_env}`、`{next_step}`。
- **角色路由**：`@{reviewer}` / `@{implementer}` / `@{tester}` 取卡片上该字段的值；写 `yun` 即本实例，写 `yun@hashi6` 走既有点对点通道。字段为空时如实失败，不猜测接收人。
- **幂等**：同一张卡的同一 `revision` 只派发一次（键为 `<card_id>:rev:<revision>`）。
- **停转**：阶段被熔断（`fused`）、进入 `halted` 类阶段、或白板判定这次跃迁超出返工预算时，不派发并在卡片上留言通知；进入人类门禁阶段同样停转，但只有本来会触发规则或在跑执行时才通知。熔断理由（含预算用尽、阶段表不可读）一律落到执行记录里，执行不会「通知了却没停」。
- **停转以卡片为准**：每次派发（含重试）前都读一次卡片的当前状态。因此 Agent Run 完成事件先于白板事件被处理时，也不会把整改派进一张已经被熔断的卡；白板读不到时暂缓该卡链路，等能读到时再继续。
- **游标**：启用规则时只记下当前白板位置，不重放历史；与 Agent Run 事件游标互相独立。出现缺口（事件已被清理）时按白板契约改读卡片当前状态，缺口之前的跃迁无法重放也不假装重放。
- **阶段表**：门禁与返工预算的判定每次都读白板的当前定义，不使用缓存——白板主人随时可以改定义，旧表会让自动化穿过刚加上的门禁。
- **配置**：`HASHI_HAL_WHITEBOARD_URL`（默认 `http://127.0.0.1:4417`，设为空字符串即停用该事件源）、`HASHI_HAL_WHITEBOARD_TOKEN`（`key` 模式下的 Bearer 令牌）。

### 3.7 逻辑分组 `@@team` 与按角色过滤（v3a）

多条并行 Lane 共用同一项目时，用 `define` 把一组 Agent 命名，再按卡片上的角色字段过滤：

```hal
define @@lane2 = [@may@HASHI4, @lin_yueru@HASHI4].
if #whiteboard_stage where [implementer in @@lane2, to_stage="in_review"] then @lin_yueru@HASHI4 $prompt "卡片 {card_id} 待复审，HEAD {head_sha}".
if #whiteboard_stage where [reviewer in @@lane2, to_stage="changes_requested"] then @may@HASHI4 $prompt "卡片 {card_id} 需整改（第 {round}/{max_rounds} 轮）".
```

- **声明**：`define @@name = [成员, ...].`，组名格式 `@@[A-Za-z_][A-Za-z0-9_-]*`，成员为 `@agent` 或 `@agent@instance`，至少一个。同一组名不得重复声明；引用未声明的组在编译期报错（带行号/列号）。作用域是本脚本，不含 `define` 的旧脚本语义完全不变。
- **角色条件键**：`implementer`、`reviewer`、`tester`、`actor`，可与 `project`、`from_stage`、`to_stage`、`category` 自由组合，全部 AND。
- **两种写法**：`implementer="may"`（等价比较）与 `implementer in @@lane2`（成员归属）；`in` 只用于角色字段。
- **身份归一化（防手抖）**：角色字段比较的是归一化后的 Agent 基本名——去掉前导 `@` 与 `@instance` 后缀、忽略大小写。因此卡片上写成 `may`、`@may@HASHI4`、甚至误写成 `may@HASHI7` 都能命中 `@may@HASHI4` 这条规则，不会因为手抖漏触发。空值永不匹配；事件里缺少该字段也永不匹配。
- **Lane 隔离**：各组员集合互不相交时，一条跃迁只会命中本 Lane 的规则；归一化只吸收后缀差异，不会把一个 Agent 变成另一个 Agent。
- **`actor` 的来源映射**：白板事件里 `actor` 是连接账号，局域网/HMAC 客户端一律写成共享账号（如 `lan-shared`），真实的人只出现在自报的 `actor_display` 里。HAL 在映射事件时统一处理一次：`actor` 取可归属的人员标签（共享账号时回退到 `actor_display`），原始账号保留在 `actor_account`，来源记在 `actor_source`（`actor` / `actor_display`），并带 `actor_verified`。**`actor_display` 是自报标签，只可用于路由，不构成任何授权依据**；两者都拿不到可归属人员时 `actor` 为空，`actor` 条件一律不匹配，不做猜测。
- **冻结**：`in @@team` 的成员在编译期展开并随执行冻结，之后修改脚本里的组定义不会改变已在跑的执行。
- **诊断**：`/api/hal/validate` 的返回包含 `teams` 摘要（组名与成员），条件里带 `op`（`equals`/`in`）、`team` 与 `members`。

### 3.8 批量聚合与空闲池路由（v3b）

卡片一张张到位时，不必每来一张就派一次活：按「该阶段已积攒多少张卡」触发一次批量处理，并把活分给组里第一个空闲的人。

```hal
define @@qa_pool = [@ajiao@HASHI4, @mimi@HASHI4].
if #whiteboard_stage where [project="Hashi", to_stage="merged", stage_count>=4] then @idle(@@qa_pool) $prompt "本批 {stage_count} 张卡待测：{batch_cards}" .
```

- **`stage_count` 聚合条件**：只支持数值比较 `>=`、`==`、`>`，阈值必须是正整数；写成 `stage_count="4"`、`stage_count>=0`、`stage_count in @@team` 都在编译期报错，**不会静默不匹配**。只允许用于 `#whiteboard_stage`（其他事件没有「该阶段有多少张卡」这个概念）。
- **条件键清单**：`project`、`from_stage`、`to_stage`、`category`（§3.6）；`implementer`、`reviewer`、`tester`、`actor`（§3.7）；`stage_count`（§3.8）；`escalated`（§3.9）。
- **计数口径**：统计当前停在「本条规则声明的 `to_stage`」（未声明时用事件本身的 `to_stage`）、且属于「本条规则声明的 `project`」（未声明则不限项目）的卡片；已进入本批次账本的卡不重复计数。**计数永远来自白板实时读取**：读不到白板时该规则本轮不匹配，不做猜测。
- **按「进入阶段」计数，不按 revision 计数**：卡片只是被改了「下一步」或加了评论时 revision 会上升，但它并没有离开该阶段，**不得因此重新计入**。只有白板发出的跃迁事件（卡片真正重新进入该阶段）才会清掉该卡在本阶段的账本行，从而重新计数。
- **入场身份以事件的 revision 为准**：一页里可能同时送来四条跃迁事件，而白板快照此时已经显示四张卡都在该阶段，账本行记的正是这些 revision。因此只有 **严格更新** 的入场事件（`revision` 大于账本里记的值；revision 对每张卡单调递增）才算重新入场，才会清行；同一页里更早的那些事件 revision 相等，属于「已经被这批计过」的卡，**不得删除自己刚写的账本**。
- **模板变量**：`{stage_count}` 是本批张数；`{batch_cards}` 是每张卡一行的紧凑清单（卡片 ID、work_key、PR 链接、短 HEAD），按 `updated_at` 排序。
- **防重复轰炸账本**：`hal_batch_receipts` 以 `(owner, rule_id, workflow_index, stage, card_id)` 为主键，记录每张卡被计入哪一批。1→2→3 张不触发，第 4 张触发一次并记账；5/6/7 张不触发，第 8 张才开第二批。**账本按规则、工作流、阶段各自独立计算**：同一阶段上另一条规则已派发过的卡，不会让这条规则以为自己已经派过；同一阶段在不同工作流里也是不同的批次。
- **记账时机**：批次成员随执行冻结保存，**只在该批派发被接受之后才记账**，并且记账发生在唯一的派发出口，所以排队后重试成功的批次同样会记账（不会出现「重试成功了却没记账、下一张卡又把旧四张重派一遍」），而派发失败的批次不会白白吞掉四张卡。
- **等待中的批次先占住自己的卡**：批次还在排队（空闲池全忙）时没有账本行，但它冻结的成员就是「这批要处理谁」。所以规划时把**仍在活动的执行所持有的卡片**一并视为已占用，第 5 张卡到来时只看到 1 张未计卡，不会另开一个重叠批次。该批被接受后转为正式账本，终止失败后自动释放（占位是从活动执行推导的，不另存副本）。
- **`@idle(...)` 的两种写法**：`@idle(@@team)` 引用已声明的命名团队；`@idle([@a, @b@HASHI4])` 直接内联候选名单（原卡要求的形式）。两种写法的成员校验、编译期冻结、忙碌判定与排队/重试逻辑完全相同，只是名单来源不同（内联形式不依赖 `define`，也不再被误报为语法错误）。
- **`@idle(@@team)` 路由**：按 `@@team` 的声明顺序挑第一个「在线且空闲」的成员；忙碌判断复用运行时既有的 busy 判据，不另立一套。池内全部忙碌时**排队**（沿用既有的瞬时失败重试，幂等键不变），**绝不静默丢单，也绝不派给池外的人**。本实例无法观测的成员（`@name@其他实例`）一律跳过而不假定其空闲。重试时按冻结的程序重建派发意图（而不是只读回执里的目标），因此候选名单不会丢——有成员空闲后就能正常派出去，不会退化成永久失败。
- **人类门禁与聚合规则**：人类门禁管的是「谁可以把卡**推进**这个阶段」，而聚合规则只**观察**已经停在该阶段的卡片、不推进任何卡，因此门禁不会拦住它——「四张卡合并完成后派测试」在 `merged` 这类受控阶段上照样能触发。**同一阶段上另有普通规则命中时也不影响它**：观察规则独立评估、独立派发，而那条普通规则照旧被门禁挡住并留下停转记录。门禁对其它规则的停转行为一条都没改：卡片上有在跑的链路时照旧停转并通知。合并与部署本身仍由白板门禁把关（Agent 身份不可进入受控阶段），HAL 不会替人放行。
- **Lane 隔离**：每条规则只引用自己 Lane 的组，`@idle` 的候选集合在编译期冻结，跨 Lane 不可能互相串台。

### 3.9 升级接管状态条件 `escalated`（v3c）

卡片被自动接管时，救援者通常要先把 `implementer` 改成自己，原车道的规则才不再命中。这套约定漏做一步，卡片就会被静默退回原车道。`escalated` 让规则直接判断「这张卡是否已经被自动升级接管过」，不再依赖任何人去改字段：

```hal
define @@lane3 = [@yun@HASHI4, @zelda@HASHI4].
if #whiteboard_stage where [to_stage="changes_requested", escalated="false"] then @yun@HASHI4 $prompt "卡片 {card_id} 需整改（第 {round}/{max_rounds} 轮）".
if #whiteboard_stage where [to_stage="changes_requested", escalated="true"] then @mimi@HASHI4 $prompt "卡片 {card_id} 处于接管中，请由接管者处理（第 {round}/{max_rounds} 轮）".
```

- **取值只有两个**：`escalated="true"` 与 `escalated="false"`（大小写不敏感）。写成 `escalated="1"`、`escalated=yes`、`escalated in @@team` 都在编译期报错——布尔条件写成别的形式会永远不匹配，那比报错更难查。
- **来源是 HAL 自己的账本**：值取自 HAL 的返工账本（`hal_card_rework.escalated`），即「这条卡是否已经用掉那一次自动接管」。不读白板字段，不采信 Agent 自报，也不看 `implementer` 写的是谁。
- **只用于带卡片上下文的事件**：`#whiteboard_stage` 与 `#rework_exhausted`。写到 `#turn_finish`、`#turn_error` 这类没有卡片上下文的事件上时，编译期直接报错并点名 `escalated`（不是静默不匹配）；`/api/hal/validate` 会原样返回该诊断。
- **可与其它条件并列**：和 `project`、`to_stage`、角色字段等自由组合，全部 AND；不引入新语法符号。
- **读不到账本就不匹配**：账本读不出来时该键不注入，带 `escalated` 的条件一律不命中——卡片停在原地等下一次可读的跃迁，绝不猜成「没有接管过」。
- **在 `#rework_exhausted` 上恒为 `false`**：这个事件只在该卡尚未用掉那一次自动接管时才会被 HAL 派生出来；用掉之后 HAL 不再派生它，而是停下等人工。因此写在这个事件上的 `escalated="false"` 是等价写法，写 `escalated="true"` 则永远不命中。
- **与预算判定的时序**：人工介入可能刚刚把一次性额度还回来，因此该键在「人工介入处理之后、任何规则判定之前」读取，与熔断判定看到的是同一时刻的账本。
- **向后兼容**：不含 `escalated` 的脚本编译结果与运行行为完全不变（旧脚本无需任何修改）。
- **诊断**：`/api/hal/validate` 的条件摘要里 `escalated` 显示为 `key=escalated`、`op=equals`、`value=true|false`。

### 3.10 阶段闭环：已认领即开工，落不了地要出声（v3d）

「已认领」（`claimed`）以前没有任何规则监听：卡片被认领后没人叫开工，就停在原地。这条规则补上闭环的第一环：

```hal
if #whiteboard_stage where [to_stage="claimed"] then @{implementer} $prompt "开工：卡片 {card_id}（{project}）已由你认领，请立刻开始；开工后把阶段切到 working，完成后推 PR 并把 pr_url/head_sha 写回卡片、阶段切到 in_review；若无法开工则切 blocked 并写明原因。第 {round}/{max_rounds} 轮，下一步：{next_step}".
```

可直接使用的文本见 `docs/hal-rules/claimed-start-work.hal`。

- **目标来自卡片本身**：`@{implementer}` 由该卡的 `implementer` 字段解析，不硬编码任何人；同一条规则对所有车道都成立。
- **字段为空时不再静默**：`implementer`/`reviewer`/`tester` 为空时，这条规则无法路由。旧行为只是把执行标成失败、悄悄结束——卡片看起来正常，自动化却完全看不见它。现在会写一条 `unroutable` 通知（`/api/hal/notices` 可读），并在**卡片上**留一条评论，写明是哪张卡、哪个字段为空、规则名和轮次。同一张卡同一版本同一字段只报一次，恢复重试不会重复刷屏。
- **它不猜人**：字段为空时绝不改派给「看起来合适」的 Agent，也不沿用上一次的目标。人补上字段、再次触发该阶段即可继续。
- **`to_stage="initiated"` 的诚实诊断**：白板只在卡片**移动**到某阶段时写跃迁事件；**创建卡片不是一次移动**，不会产生任何事件（实测线上 614 条跃迁，无一条由建卡产生）。因此监听 `to_stage="initiated"` 的规则只会被「把已有卡片移回该阶段」触发，新卡永远不会被它捡到。编译/校验时这类入口会得到 `creation_is_not_a_transition` 诊断，说明这一点而不是让作者写出一条看起来正常、实际永不触发的规则。要让新卡自动分派，需要白板在创建时也写事件（白板侧改动，另行安排），或用时间/扫描类触发（与 heartbeat 同批）。
- **与既有链路互不影响**：待评审、需修改、已通过、已合并、返工熔断各条规则照旧各自评估；同一阶段上多一条规则不会让另一条重复派发，去重仍按（规则、工作流、事件）与（卡片、版本）判定。
- **派发前重读卡片，按当前事实**：`@{role}` 的目标取自跃迁快照，而事件与派发之间可能隔着排队、重试或崩溃恢复。真正发出前会重读卡片：卡片已经离开该入口阶段，或分工字段已经换成别人，这次派发就作废（不发出任何东西，执行为 `failed` 并写明「已作废」）。依赖阶段（非入口阶段）只核对分工字段，不要求卡片还停在入口阶段。
- **目标忙就排队，不叠加**：轮询池一直有「先空闲再派发」的保护，单个 `@{role}` 目标以前没有。现在目标 Agent 正在进行别的回合时，本次派发保持待发状态（不写回执、不消耗重试次数），等它空下来由既有恢复通道用同一幂等键重发一次。
- **通知可补送**：卡片评论失败（或本机没有白板）时，通知行不会被当成「已送达」。同一行会在后续轮次里按固定间隔重试投递，成功即标记送达；去重仍按（卡片、版本、角色），补送不会让同一处缺口出现第二条记录。

## 4. `.` 与 `;`：最重要的执行规则

### `.` — 独立条件工作流的结束

以 `.` 结束一条规则链。其后的新 `if` 可以成为另一条独立的事件监听工作流。

```hal
if @agent_any #turn_error then @lily $prompt "有 Agent 发生错误".
if #system_idle then /reboot max.
```

上面是两个独立入口，彼此不依赖。

### `;` — 当前工作流继续

正式连续符为 `;`。以 `;` 结束当前阶段意味着下一条 `if` 属于同一工作流，必须等待此前阶段推进到该处才会成为有效等待条件。

```hal
if #system_idle then /hashideploy;
if #hashideploy_finish then /reboot max.
```

当其他无关部署产生 `#hashideploy_finish` 时，第二条不应自行启动。每次工作流执行具有自身上下文，用于关联该次命令及后续事件。

## 5. 字符串与变量替换

- Prompt 使用双引号 `"..."` 包裹。
- 引号内允许使用**已定义的** `@`、`#`、`$` 变量或引用；目前唯一已明确定义替换含义的变量是 `@agent_trigger`。
- 引号中的普通 `@`、`#`、`$` 字符不得一律强制解释为变量，例如邮箱地址或 `$100` 应能作为普通文字保留。
- 尚未定义具体的转义规则、未知变量的错误处理及未来事件变量的命名方式；这些不属于 v0.1 已确定内容。

## 6. 运行模型与组件边界（已确定的架构方向）

1. **HASHI 作为 HAL Runtime 的归属方**，负责语法解析、验证、事件匹配、变量绑定、连续工作流状态及命令或动作派发。
2. **Workbench Canvas 提供 HAL 工作流构件**，按需加入 Canvas；不建立常驻的独立 IF–THEN 编辑模块。
3. **HAL 编辑器复用 Canvas 已有 Inspector**。仅在选择 HAL 构件时显示，不额外挤压或固定占领 Canvas 主工作区。
4. **运行不依赖 Workbench 页面是否打开**；单个 Agent 离线不能无理由禁用整个 Canvas。
5. **复用现有事件、会话和命令能力**；HAL 不应再引入第二套同类事件或 Agent Run 执行机制。
6. **HAL 与 HASHI Protected Core 解耦**：优先以独立模块集成现有接口，不把脚本解释器硬塞进 Agent 核心执行循环。
7. 现有 Workbench HEA 的持久化、事件监听、幂等及恢复能力值得复用，但具体迁移方案须经代码审查确认，不能假定文件可以直接搬迁。
8. **画布是自动化规则的唯一真相来源**。每条 HAL 规则必须记录 `canvas_id` 与 `node_id`，只能在所属画布处于打开状态、且该画布是当前活动画布、且仍绑定到一个可见节点时启用和派发；删除画布节点必须先停用并移除对应规则。画布被显式关闭（不是关闭浏览器标签）后规则保留但不再派发；删除画布则连同规则一并删除。同一时刻只有一张画布参与派发，其他画布（含已关闭画布）的规则不得执行。该判定与派发准入在同一事务内完成，因此切换画布后，已排队的派发和重试都不会落到旧画布上。
9. 存量迁移只补录 `migration_key` 中可解析的画布归属；已启用但没有任何画布归属的孤儿规则在升级时停用并写 notice，绝不静默删除。自动选定活动画布只发生在那次引入画布注册表的迁移中；之后重启一律沿用已记录的状态，已关闭的画布保持关闭，要重新打开必须显式 open，且 open 不会抢占当前活动画布。
10. **Canvas binding confirmation.** Activation checks the exact saved node-to-rule bindings supplied by Workbench in `{"bindings": {"node-id": "rule-id"}}`. A list of node IDs alone activates the Canvas without confirming legacy rules. Removing a binding stops its rule and settles its active executions. The rule is kept so its node can be rebound and enabled. Undo uses the existing disable endpoint with the Canvas and node IDs to stop just that binding.
11. **画布级联删除与画布写入共用一条提交边界**。删除节点要先删 HAL 规则、再提交画布命令，中间必然等待远端服务；这期间对该画布的其它写入必须被拒绝（`canvas_write_in_progress`，409，可重试），而不是抢先把版本推进、让原请求在规则已删后返回冲突。只有原请求确实还能完成时，`retry_safe` 才为 true。

## 7. 正确性约束（不是新增语法）

- `@agent_any` 必须支持真正的通配匹配，不要求每个 Agent 单独创建同一规则。
- 每次触发创建独立的运行上下文；并发触发的 `@agent_trigger` 不得串值。
- `;` 后的事件等待必须属于此前触发的工作流实例，不能由无关事件越级启动。
- 事件重复投递不得无条件重复执行同一次副作用动作。
- 编辑器关闭、Workbench 离线或某个无关 Agent 离线，不应无理由阻断 HASHI 的 HAL 执行。
- 对部署、重启等影响运行服务的命令，需要确定目标实例、执行结果及恢复语义；不能把「命令已发送」当作「命令成功完成」。
- `#system_idle` 不得在持续空闲期间高频重复触发；工作流自身引起的状态变化也不应造成无限重启循环。

## 8. 尚待语言作者明确的事项（不得自行扩展）

1. `@agent_any` 与 `#system_idle` 的默认监听范围，特别是多 HASHI 实例时的边界。
2. `@agent_a`、`@agent_b` 是正式可配置别名，还是仅为示意命名。
3. `$stop` 的目标写法、停止范围及其完成反馈。
4. `#turn_commentary` 的事件粒度和何时触发。
5. `else` 究竟对应哪个判定及失败状态，如何匹配到当前执行阶段。
6. `#hashideploy_finish`、`#reboot_ok` 是否为最终事件名称及其来源契约。
7. 连续工作流在执行失败、事件永不到达、HASHI 服务重启后如何处理等待及恢复。
8. 引号中的转义、未知变量处理、大小写与换行的正式词法规则。
9. `/` 原生命令的目标实例选择、允许调用范围及具体参数契约。
10. HAL 脚本如何与 Canvas 其他节点连接，以及是否需要同步可视化的具体格式。

以上项目为**待定事项，不是新功能需求**。HAL v0.1 不引入 `WAIT`、`EVERY`、`REPEAT`、变量赋值、循环、通用表达式或其他此前未由作者确认的关键词。

---

**规范原则：由语言作者定义语言；实现方只负责忠实执行、验证与提供简洁 UI。**

---

## 9. Rework round trips, human intervention and the takeover event (v4)

This section is written in English because it pins exact arithmetic that must be
readable next to the code; it does not replace the Chinese sections above.

### 9.1 `max_rounds = N` buys N COMPLETE round trips

The board starts a card at `round = 1` and raises `round` by one each time the
card enters a stage the definition marks `counts_round` (`changes_requested` in
the shipped definition). So:

| `changes_requested` return | board `round` | verdict with `max_rounds = N` |
|---|---|---|
| 1st | 2 | dispatch |
| ... | ... | dispatch |
| N-th | N+1 | dispatch |
| (N+1)-th | N+2 | refused: `refusing another rework cycle` |

The old rule compared raw `round` against `max_rounds` (`round >= max_rounds`)
and therefore stopped long before the N-th return. `max_rounds <= 0` keeps its
meaning: no cap, never "closed". A forward move (a stage that does not
`counts_round`) is never budgeted, at any round.

### 9.2 A trusted human intervention reopens a closed budget

HAL keeps its own per-card baseline in `hal_v1.sqlite` (`hal_card_rework`). The
board's `round` is never rewritten: it stays the audit record. Two signals
reopen a card whose budget is already closed (`spent >= max_rounds`), by moving
the baseline to the card's current round, which buys a fresh N complete trips:

1. **Board side.** A transition whose authenticated actor is the board's human
   owner. The shared LAN account every client writes is NOT a person: its
   `actor_display` is a self-declared label and never reopens anything.
2. **Run side.** A Run on the card's current implementer whose frozen PAO
   source and sender identify a person or their client. This includes Agent
   Presence and valid external clients. HASHI system sources, Agent senders,
   unknown provenance, and automation Run keys (`hal:` / `hea:`) do not reopen
   budgets. The Run need not name a card. A card with budget remaining is left
   alone.

Reopening also clears the one-shot takeover latch, and it RETIRES the takeover
queued by the closed fuse in the same durable step: the queue row is dropped and
its execution is settled, so a rescue that was already scheduled can never come
back after its backoff, take the card away from the human, or commit a baseline
over the new batch. A Run dispatched by HAL (`hal:` / `hea:` idempotency keys)
never reopens anything.

### 9.3 `#rework_exhausted` and the one automatic takeover

`#rework_exhausted` is a derived context event: HAL raises it itself on the
transition that spends trip N+1, carrying the same card context as
`#whiteboard_stage` (so every `where` condition - `project`, `implementer`,
`implementer in @@team`, `reviewer`, ... - and every card variable works).

```hal
if #rework_exhausted then @mimi@HASHI4 $prompt "白板卡片 {card_id}（项目：{project}，PR：{pr_url}，原实施者：{implementer}，原评审：{reviewer}）已达返工往返上限。请你接管修复，将 implementer 改为 @mimi@HASHI4（保留原 reviewer 不变），修完推送后切回 in_review".
```

- The exhausted card's own remediation is NOT dispatched; the chain stops and the
  humans hear it on the card.
- `stage_count` and every other `where` condition are judged by the SAME
  planner the dispatcher runs, with the same aggregated context and batch
  ledger. A takeover rule can never look "matching" to a pre-check and then be
  refused (or silently skipped) at dispatch.
- ONE takeover per card: when several workflows match, HAL dispatches the FIRST
  in rule-load order and then workflow order, logs the ambiguity, and sends
  nothing else. Two rescues would edit the same branch in parallel.
- A takeover is QUEUED first and COMMITTED only when its dispatch is ACCEPTED
  (a receipt exists). Until then the budget stays closed and only that queued
  execution may pass the fuse; a takeover that is refused permanently is
  dropped without spending the one shot, so the card stays stopped instead of
  silently reopening the original lane.
- Acceptance is proven EITHER by the live dispatch response OR by a durable
  terminal Run carrying the same idempotency key (the prompt timed out on the
  wire but really landed). Both proofs run through the same idempotent commit,
  so a rescue is opened exactly once however its acceptance was learned.
- A queued takeover is the ONE execution a closed fuse holds the card for: a
  later return on the same card settles every other execution but leaves it
  alive and retrying, and the stop notice reports the queue's REAL state
  instead of a snapshot taken before those halts.
- The dispatched receipt and the takeover commit are two separate writes. The
  recovery pass closes that window from the other side: an already dispatched
  receipt commits the takeover it proves BEFORE the stage advances. A crash
  between the two can therefore never leave a live queue row beside an unspent
  one-shot, which the rescuer's first return would answer with a SECOND rescue.
- If a matching takeover rule exists and the card has not escalated since the
  last human intervention, the accepted takeover records `escalated = true` and
  opens a new batch of N complete round trips for the rescuer. The batch starts
  at the board round carried by the attempt that first created the accepted
  Run. Each attempt sends its current round, and PAO freezes that round on the
  new Run. Retrying with the same key returns the existing Run and its original
  round. If no earlier attempt created the Run, the retry's round applies.
- The live dispatch response and the durable terminal Run both report this
  same round. HAL saves it with the dispatched receipt before opening the new
  budget, so a late response, board outage, or restart cannot move the start.
  An accepted legacy receipt without a round uses the known board round for a
  first dispatch, or the frozen trigger round for a replay or recovery. HAL
  can reopen the budget without resending that takeover. Permanent dispatch
  failure keeps the existing budget closed and is reported as a failure with
  no retry for that dispatch.
- A SECOND exhaustion never escalates again: it stops for a human decision, and
  the stop notice says the automatic escalation was already used.
- Only the owner's intervention (9.2) re-arms the takeover.

### 9.4 Why the board default matters

`max_rounds` is board configuration, resolved card -> project -> global and read
live on every judgement. HAL never invents a floor: raising the global default
to 5 is a board change, and it is what turns `max_rounds = 5` into five complete
round trips under this contract.
