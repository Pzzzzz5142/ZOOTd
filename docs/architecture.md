# 架构与执行契约

[文档索引](README.md) · [项目首页](../README.md)

说明确定性规划、执行链路及证据边界。日常操作见[运维手册](operations.md)。

## 架构与授权边界

```mermaid
flowchart LR
    M[MAA 活动表与本地资源<br/>窗口/候选关卡/掉落/版本/导航] --> P[确定性策略]
    Y[明日方舟一图流<br/>掉率/样本/综合效率] --> P
    I[每日 Depot 库存<br/>库存目标] --> P
    C[账号 + 活动实例 + 关卡<br/>非三星隔离账本] --> P
    M --> W[确定性周剿灭排程<br/>空窗优先 / 整周活动则周一]
    W --> X[客户端周进度<br/>current / total]
    P --> D{FIGHT / NOOP}
    D -->|FIGHT| E[活动关 maa-cli 执行]
    D -->|NOOP| F[AP-5 → 1-7<br/>常驻回退]
    E -->|活动战后继续清理尾数| F
    D -->|NOOP| A[可选 LLM 诊断顾问]
    A --> R[只写审计建议<br/>不授予执行权限]
    F --> Q[本次 MaaCore 日志证明<br/>成功更新 / 异常隔离]
    Q --> S[逐阶段确定性账本<br/>追加写入 + SHA-256 哈希链]
    S -->|全部有强证据| Z[整轮成功<br/>不调用 LLM]
    S -->|失败 / 降级 / 缺证据| L[无 sandbox LLM 恢复<br/>诊断 / 修复 / 整轮重跑]
    L -->|所有阶段可重入| S
    L -->|明确 scope blocker| B[保留失败与恢复审计]
```

各输入只承担单一职责：

| 输入 | 用途 | 不能授予的权限 |
|---|---|---|
| MAA `StageActivityV2` 与本地资源 | 提供活动半开时间窗口、候选关、目标材料、最低 MaaCore 版本，并确认本地资源能导航 | 不决定哪一关最值得刷 |
| 明日方舟一图流 | 提供关卡掉率、样本量、期望理智和综合效率 | 不证明活动已经开放，也不能加入 MAA 候选集之外的关卡 |
| 每日 Depot 扫描 | 提供当前游戏日的库存观测；经典材料按[库存策略](configuration.md#配置库存策略)换算蓝材料等价库存 | 未识别到的目标蓝材料是“未知”；下级材料缺失只是不计入，绝不虚构库存 |
| 能力账本 | 保存三星成功审计和本轮明确观测到的非三星隔离 | 不能替代客户端判断是否保存代理；缺少本地记录不是拒绝理由 |
| LLM 顾问 | 诊断上游结构变化和可能的关卡映射问题 | 不能把 `NOOP` 改成 `FIGHT`，不能登记代理能力 |
| LLM 恢复代理 | 只在阶段失败、降级、缺失或 launcher 非零退出时启动；优先修复并跑通完整流程，必要时自选本地分支提交修复并发 PR | 不能伪造成功、修改当前 scope/审计、合并 PR，或跨越 scope blocker |

外部来源仅允许预设 HTTPS 域名。响应有大小限制、严格 JSON/结构校验、重复键和非有限数拒绝、请求体身份、SHA-256、条件请求与原子缓存；网络失败时只接受 freshness 范围内且哈希仍一致的缓存。活动关窗口只取自结构化的 MAA `StageActivityV2`；不再请求鹰角公告、解析 HTML 或维护文案正则。

## 完整运行链路

默认顺序如下：

1. 用一次纯本地检查核对静态安全契约和 05:30 更新器写入的 runtime generation receipt；不会启动 MaaCore。receipt 与 live Core、资源、API cache 或受管任务配置不一致时整轮失败关闭。
2. 两个槽位及恢复重跑优先复用当前游戏日有效快照；缺少有效快照时，用一个原生 `startup = true` 的 MAA task 启动游戏并扫描 Depot，每轮通常最多一次。已获准的持续故障规则仅可在普通 full run 没有完成有效扫描时替换一次精确 ANR 启动失败，见[例外边界](configuration.md#基建无人机)。以赤金 `150` 阈值确定无人机目标；快照有效期、缺失处理也见该专题。
3. 两个槽都运行同一份完整 daily（基建、普通公招、小车公招、信用商店）；daily 可重入，首次 attempt 未形成完整证明时直接重试一次，不受已有状态 marker 限制。
4. 每轮只联网刷新一次完整规划来源；18:00 与 06:00 使用同一路径。live MAA 资源仍只由独立的受控更新器写入。
5. 用本轮缓存离线计算本周剿灭窗口；到期时按单次代理事务执行，逐次读取客户端周进度，满额才登记完成。来源刷新失败不会在这个阶段再次轰炸同一端点。
6. 材料规划复用 daily 前校验过的每日 Depot 快照。已尝试但失败的 Depot 不会在同一轮重复；决策同样只离线校验并复用第 4 步缓存，不做第二轮网络刷新。
7. 仅当 JSON 为合法 `FIGHT` 且启动器二次校验有序候选的关卡码、活动实例、材料及临期药参数后，逐关执行零体力代理画面检查。
8. 零体力 preflight 只授权游戏已保存的代理，随后由 MaaCore 自动连战；同关本轮连续三次 Fight 调用失败才本轮隔离，前两次重试，成功重置。活动候选依序耗尽后才走 AP-5、1-7，完成状态须有新鲜尾数证据。
9. 若尚无新鲜、正常完成的低于 6 理智证明，依次尝试 `AP-5`、`1-7` 清理尾数。只有一场三星战斗但未清完时仍保留 `degraded` 并触发恢复，不能把运行时、导航或代理故障冒充成正常结束。
10. 无论前面的可选刷图是否成功，最后只运行独立的 `award-only`，领取普通任务奖励；它不能进入基建、公招、商店、邮件或战斗。
11. runtime、设备、Depot、daily、来源、剿灭、刷图、Award 和 cleanup 各写一个终态事件。`degraded`、`failed`、缺阶段或非零退出都会在清理设备后触发无 sandbox LLM 恢复；只有 controller 验证另一轮完整 run 全部 accepted 后，外层 service 才能转绿。

整轮编排只启动并持有一个 Waydroid 会话。各条 maa-cli 子命令复用同一个运行中的 Waydroid/ADB 设备；daily 和 award-only 都不负责关闭会话，启动器只在全部阶段结束或异常退出时统一清理一次。

启动器不会只凭 maa-cli 的退出码宣布成功：daily 日志必须恰有两次 `Infrast Start/Completed`、四次 `EnterFacility Dorm #`、两次 `Recruit Completed`，不得出现 `EnterFacility Training`，并包含 `Mall Completed` 与 `AllTasksCompleted`；最后的 award-only 独立日志必须包含 `Award Completed` 与 `AllTasksCompleted`，且不得出现 `Infrast`、`Recruit`、`Mall`、`Depot` 或 `Fight` 的开始/完成标记。统一入口固定使用 `INFO` 日志级别以保留这些证据。

游戏日统一定义为 `Asia/Shanghai` 当前时刻减四小时后的日期。定时槽的截止时间保证正常运行不会跨过 04:00；如果异常跨界，启动器会失败关闭，而不会在同一个 service 中再次执行基建、公招或商店。

## Fail-closed 条件

长期重复故障通过独立的[持续故障与自动 fallback 机制](fallback-maintenance.md)形成精简投影，不改写这里的阶段终态。新规则必须经过跨日期原生证据准入、版本化有限试运行及未来同类完整成功验收；实际宿主动作仍只由既有 launcher 的受限重试路径执行。

以下情况会拒绝相应活动候选或阻止活动 Fight 授权。进入候选执行后，不可用候选可转交后续候选及 `AP-5`、`1-7`；Depot、任务契约或决策执行校验失败也可能直接结束本轮刷图，不能保证总会回退。daily 位于刷图之前：

- 当前没有 MAA 活动，或进入活动结束前安全边界。
- 必需来源过期、不可用、结构异常、请求身份变化或缓存哈希失败。
- MAA 活动缺少合法最低版本，MaaCore 版本不足，或官方与通用导航均无对应路线。
- 一图流没有对应关卡/材料、样本不足，或数值异常。
- Depot 不完整、过期、属于其他命名空间，或目标材料未被观察到。
- 关卡已在本账号命名空间、本活动实例中被明确的非三星结果隔离。
- 零体力 preflight 缺少同设备本次完整导航链的精确详情证明，或随后独立代理检查链缺少 `UsePrtsSuccessCheck` 画面匹配；预检不要求或生成三星战斗证明。
- 决策 JSON 的 schema、关卡码、活动实例或执行参数未通过启动器二次校验。

## MAA Core 与资源一致性

`config/cli.toml` 固定 `resource.auto_update = false`，因为 maa-cli 的 Git 热更新会在 MAA 命令启动前直接改写 live overlay，无法先证明新资源与当前稳定 MaaCore 兼容。maa-cli 0.7.5 还会在每个任务前检查 API `tasks.json` 并最后覆盖同名 Core 任务；正式运行因此使用 `var/data/cache` 中已验证的快照，并把该快照的新鲜期设为 100 年，普通任务只装载而不联网换版。`var/cache/maa-runtime` 是指向该目录的兼容链接。项目的 `bin/zootd-maa` 会拒绝配置漂回 Git 自动更新，也会拒绝对 live 直接执行 `maa hot-update`、`install` 或 `update`。

这里并不停止 Core 或资源更新，而是把它们合并到 `./bin/zootd runtime-update`。更新器先在 `var/cache/maa-runtime-candidate.*` 复制当前代际，再用 maa-cli 安装最新 stable MaaCore 及其配套基础资源，同时取得最新 MaaResource 和 API tasks/活动表。候选按“最新 overlay/当前 overlay/仅基础资源”和“最新 API cache/当前 API cache”从新到旧组合，以候选 Core 对 daily、Award-only、剿灭、Depot、单进程代理 preflight 及两种 Fight 逐一 dry-run，并在提升前用候选代际实际生效的 `item_index.json` 核对蓝材料配方身份；选择第一个完整通过的组合。

Core 库、Core 基础资源、Git overlay 和 API cache 全部位于同一个 `var/data` 代际。通过候选使用 Linux 原子目录交换一次发布，随后再次验证；失败则用同一种原子交换恢复上一代。上一份完整 runtime 保存在 `var/cache/MaaRuntime.previous`。候选失败或网络不可用时不会接触 live；只要 live 自检仍通过，游戏 service 继续使用它。

每次完整验证成功后，更新器把 schema 3 generation receipt 原子写入 `var/state/runtime/maa-resource.json`。它密封 `var/data` 的文件身份/大小/时间 metadata、MaaCore 主库 SHA-256、API tasks 与活动表 SHA-256，以及真正参与候选 dry-run 的 `cli.toml`、任务、profile 和受保护宿舍配置摘要；`transition` 还保留当前代际启用时间及上一代 Core/resource 身份。规划目标、阈值等运行策略不被不必要地钉死，仍由每轮静态契约独立校验。18:00、06:00 和轻量 Award E2E 只重算并比较这份 receipt，再执行一次静态契约检查；它们不再逐项启动 MaaCore dry-run。更新器会在交换 live 前先写 `status = "promoting"`，因此中途掉电也不会让新旧代际被误认成已验证。旧 schema 2 receipt 只作为现有 live 的只读迁移桥接：必须匹配两份 hot-cache 哈希和全部静态契约；下一次 05:30 成功验证后自然升级为完整 schema 3。

05:30 `zootd-runtime-update.timer` 每天同时检查 stable Core 与官方 MaaResource `main`，所以不会因为资源暂时要求更高 Core 而永久钉死旧版。`./bin/zootd install-core`、`update` 和 `runtime-update` 都进入同一个事务式更新器；`resource-update` 只是旧命令的兼容别名。手工执行 `zootd-planner sync` 也只调用这个入口；正式游戏 service 已持有全局锁，所以仅刷新 HTTP 规划来源，不会在任务中途改 runtime。状态证据位于 `var/state/runtime/maa-resource.json`。

## 森空岛监控边界

`maa_planner/skland_monitor.py` 由 dashboard 服务持有，复用 `skland.py` 的只读路由、签名与官服角色选择。后台每 20 分钟执行认证、绑定、玩家信息查询；HTTP `/api/skland` 返回内存中的规范快照，读取锁不覆盖网络请求，慢请求不阻塞本地运行状态或访客读取。缺少凭据不创建目录；所有错误转为固定中文消息，不泄露原始异常或远端响应。账号不一致、字段类型错误、范围异常均拒绝更新；失败保留旧快照与原获取时间，使用 stale/unavailable 明确区分，不以缓存伪装本次成功。重启不恢复旧快照。

字段仅包括理智数量/上限/恢复时间、公招序号/原始状态/起止时间、无人机恢复参数、疲劳干员数量、交易站库存/上限和最近在线时间；UID 仅在服务端验证，不进入响应。字段协议参考开源客户端的 [Status/AP](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/arknights/models/status.py)、[Recruit](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/arknights/models/recruit.py)、[Building](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/arknights/models/building.py) 和 [Labor](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/arknights/models/buildings/base.py)。它不是官方稳定协议承诺；可选字段缺失保留 null，不把缺失数据解释为无待处理事项。

`web/app.js` 以 API 的服务端时间和浏览器单调时间计算时间差，每秒重算自然恢复与倒计时；每 10 秒读取缓存，重新回到前台时校时。理智按回满时间倒推 360 秒一个恢复周期，保留超上限数量；无人机依据 lastUpdateTime/remainSecs 线性推算并封顶。公招原始状态和推算时间同时展示；状态 1 按客户端 [ArkCard.recruit_finished](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/arknights/card.py) 解释为招募结束，其余状态需有正数起止时间才能计算倒计时。0/-1 的无效时间规范为 null，未知状态不猜成未开放或待聘用，计时结束也不作为实际完成证据。游戏区域与 supervisor 事件链相互独立，不授权执行或判断托管成功，也不写入 Box、运行审计、runtime receipt 或能力账本。

## 森空岛签到边界

`maa_planner/skland_attendance.py` 只由显式 `skland-sign` 命令或早晨 service 成功退出后的独立签到 service 调用；`After=zootd.service` 保证异步签到在日常与清理完成后开始。它复用现有凭据认证和绑定查询，但领取奖励的 POST 白名单独立于 Box/监控的只读 `ROUTES`，仅包含明日方舟 `/api/v1/game/attendance` 与终末地 `/web/v1/game/endfield/attendance`。签名与运输使用同一份请求体编码；终末地发送空 body，以 `sk-game-role: 3_{roleId}_{serverId}` 指定已验证的国服角色。协议依据为固定 revision 的[客户端请求实现](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/api/request.py)、[绑定结构](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/binding.py)与[终末地奖励结构](https://github.com/FrostN0v0/nonebot-plugin-skland/blob/886d19decf32a7bfb2980adba9254b41d1aadb2f/nonebot_plugin_skland/schemas/endfield/sign.py)；它们是开源客户端的观察，不是官方稳定 API 承诺。本机只读绑定核对不能替代真实奖励领取验收。

每款游戏独立选择唯一可用官服角色、提交与验收；未知身份、错误类型、重复角色、未识别业务错误或奖励结构停止受影响游戏，额外无关字段与其它游戏不影响本次请求。`10001` 也可能表示设备或角色错误，只有与已验证的“请勿重复签到”消息同时出现才记为已签到；成功必须有 `code/status=0` 和合法奖励明细，不能靠退出码或旧文件证明。下一次已知协议变化集中修改此 adapter，未知路由或 schema 不自动放宽。

schema 1 的 `var/state/skland-attendance.json` 是当前签到展示状态，以 0600 原子写入；执行前清除本次旧结果，每款游戏开始/结束均更新，保留另一款游戏当次成功。记录只包含上海日期、时间、状态、奖励名称/数量及固定错误类别，不保存身份或原始响应；独立文件锁约束并发，历史成功不授权本次跳过。面板 `/api/status` 投影校验后字段，并读取签到 service 状态区分中断；未知 schema 显示不可用，前一天记录不显示今日完成。面板 GET 不领取奖励。此状态不写入或代替 supervisor 追加式审计，不改变完整游戏阶段、奖励末位规则、恢复 scope、Box、能力账本或 generation receipt。

## 实验性 Operator Box 边界

独立 `box-login` / `box-sync` 入口位于 `maa_planner/box_cli.py`；Skland 的认证、签名、官服绑定、字段校验和错误分类集中在 `skland.py`，下游只消费 `operator_box.py` 的 `BoxProvider → OperatorBox`。凭据和原始玩家响应不进入 HTTP 公共缓存、普通日志或受管任务审计；只有最小规范快照落入本地状态目录。失败不会写出空 Box 代替错误。

技能使用 canonical ID，专精、模组等级和解锁状态保留未知值；名字、技能序号与模组编号由 matcher 调用方提供明确的静态数据映射。获取时间不意味着远端练度与客户端实时一致，静态匹配也不等于通关证明。Box 模块没有游戏执行能力；独立 `copilot_matcher.py` 接受 Box、候选和显式静态身份映射，离线完成全局位置分配、四档分类与稳定排序，缺少映射或数据时保留 unknown；独立 `prts.py` / `prts_cli.py` 只提供显式 PRTS 候选查询与单份完整作业获取，以游戏关卡目录和安装的地图身份进行两次复核。daily、planner、timer 与恢复 controller 均不调用这些实验模块。独立 `copilot_run.py` 在显式命令下串联 Box、静态身份表、匹配与有限候选重试，单轮复用 Box 和候选快照；`copilot_retry.py` 只允许明确候选失败换候选，未知或系统失败停止，每次执行前预留完整关卡费用，仅在新鲜证据确认未开战或实际战败后释放理智预留，执行次数不返还；`copilot_core.py` 以独立 MaaCore 子进程记录结构化回调，只有当次有序终态可记执行成功。`copilot_proof.py` 校验新鲜三星观察；显式证明模式由 `copilot_capability.py` 验证活动作用域，并用战后零理智关卡/代理证据经现有账本锁幂等登记。账号一致性由用户维护，运行前提示，使用配置的 account 别名且标记 `account_binding=user_managed`，不读取游戏 UID 或维护账号绑定文件。战斗或代理证明缺失不登记，不解除人工隔离，后续普通 Fight 仍须客户端 preflight。实验必须由用户显式触发，详见 [路线图](copilot/README.md)，登录与文件权限见[运维手册](operations.md#森空岛登录与-box-同步experimental)。

Copilot 作业允许空干员列表和空干员组。与 MaaCore 编队行为一致，空组（含重名空组）保留在候选快照和执行作业中，但不参与干员匹配、组名重复检查或固定编队分配；非空组仍执行原有校验。完整作业允许 `actions: []`，由 MaaCore 启动战斗后等待结束；缺失或非数组的动作列表仍拒绝，空动作不降低战斗终态与通关证据要求。

Copilot 独立运行资源层在 `Copilot@EndOfAction` 识别后明确等待 2500 毫秒，再由原生任务识别星级，避免结束标记出现时星级动画尚未完成而误判二星。延时放在结束任务的 `postDelay`：MaaCore v6.18.0 的 [ProcessTask](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/v6.18.0/src/MaaCore/Task/ProcessTask.cpp) 在识别后才执行 `preDelay`，而 `postDelay` 位于下一节点截图之前。等待不产生三星证据；普通三星/突袭模板、识别阈值、同链新鲜证明和普通二星 Stop 保持原有条件。2500 毫秒是当前观察支持的有限动画等待，不保证未来更长动画；仍误判或缺少完整证明时停止，不追认旧失败运行。

普通 Copilot 的顶层成功还必须通过新鲜三星证明，原生 `execution` 完成只是独立诊断事实；证明不足时停止且不换候选。`copilot_plot.py` 在证明与失败分类之间共享原生剧情生命周期，重复次数由合法任务边与执行阶段约束；辅助错误不能成为三星、候选失败或理智退款证据。具体 scope 与错误豁免见[剧情回调契约](copilot/phase-5-proof.md#剧情辅助回调与普通关成功)。

## Copilot 关卡目录与导航

目录缓存有效期为六小时。刷新先从公开游戏数据仓库的 GitHub API 解析 `master` 的当前 revision；只有该准确端点明确限流（429 或剩余额度为零的 403）时，才用 `git ls-remote` 查询同一仓库、同一分支。备用查询要求唯一且准确的分支引用及 40 位 SHA，随后仍下载该 revision 的全部四张表并正常校验；不是延长旧缓存时效。其它 403、认证错误、表下载失败、引用歧义及超时继续停止，不更换数据仓库。

`navigation_catalog.py` 从同一游戏数据 revision 的 stage、zone、activity、retro 表建立按普通/突袭模式隔离的关卡目录。突袭记录必须与实际普通记录的 code、zone、levelId、diffGroup 一致，保留独立的 canonical stageId 与 Tile 核对；PRTS 查询 ID 映射到普通版本，返回身份在本轮模式目录内重新解析。运行缓存和来源哈希位于 `var/cache/copilot-navigation/`，当期活动与分区窗口每次按当前时间检查；旧活动使用常驻表的 zone，而不是已经过期的复刻 zone。安装的 MAA `stages.json` 仅兼容既有 `_perm` 账本身份，Tile overview 用于核对可执行地图。原作业与绑定精确地图后的执行副本分别保存哈希，模式授权进入整轮快照和逐尝试结果；成功终态必须匹配执行副本的地图身份。模式过滤、确认及预算边界见[运维手册](operations.md#单次-copilot-通关实验phase-3)。

日常刷图和 Copilot 共用同一个导航目录、任务生成器、worker 和详情证明。目录遍历基础资源、MaaResource 与已提升的 API 缓存中的 `resource/tasks/**/*.json`，按任务名识别官方路线；常驻归档（retro）路线不复用遗留当期活动横幅的官方任务，仍走数据驱动的常驻入口。官方任务执行后仍须独立确认目标详情。没有适用官方任务时，`copilot_navigation.py` 按入口类别生成每次运行的 OCR/滑动任务，活动名、分区名、目标编号来自数据，不维护逐关导航配置。`navigation_layouts.py` 单独描述已有证据的 UI 适配：绿野幻梦归档版实验基地的两个 DV-S 隐藏关、长夜临光归档版城市霓虹的五个 NL-S 棋子入口。适配绑定活动、分区、关卡和难度身份；不根据 `-S-` 或 `apCost=0` 推断版式，不决定关卡是否存在。任务图、地图回退与特殊页证据共用选择函数，只有适配匹配且本次完整 Custom 证明成立，才调整隔离 Core 的特殊标题和按钮 ROI。未知版式继续通用导航，并须证明准确详情才能执行。地图选关先使用 MAA 的 `ClickStageName`；失败后由 `navigation_vision.py` 依次读取上游 `StageNavigation/SideStory/<前缀>/<编号>.png` 模板、执行上游 `MultiCopilotTaskPlugin::find_stage` 的白字 HSV 预处理，再对反色图执行相同处理以覆盖浅色卡片上的深色编号。不新增逐关模板，不修改 live runtime；使用当前 runtime 的 PaddleCharOCR 模型和 ClickStageName 替换规则，当前发布版 MaaCore v6.18.0 没有独立的地图 OCR API，因此 RapidOCR 仅提供推理调用。资源关列表保留横向位置时，使用原生滑动任务双向搜索数据中的分区名，入口最多滑动 9 次。

扫描每幅图最多两次全图检测及批量文字识别，不生成固定坐标窗口。单次扫描最多提出一个模板候选和每种字色各一个 OCR 候选，OCR 要求完整编号匹配、置信度不低于 0.5；每次候选之后重新截图。最多扫描 7 幅图、滑动 6 次，连续两次滑动后缩小灰度图的平均差异低于 3 时提前报告 `stage_not_found_on_map`，具体静止原因保存在识别记录。地图文字或模板只用于提出点击位置；成功仍要求目标详情页编号 OCR、同一 Custom 链完成、最终任务列表及本次时间边界内的新鲜回调。零战斗模式和作业执行复用同一证据门。

有实机理由的偏离：普通地图 OCR 使用 `isAscii=false`，防止把“通关 DP-1 解锁”剥成目标编号；锁定提示从游戏前置条件和活动提示表收集。深色字分支来自 DP-1 浅色卡片实机截图：白字掩码无命中，反色后能识别编号。这些证据不证明入口 ROI、EX tab 或所有活动地图均通用。离线测试限制生成任务数、候选列表、地图 OCR 和滑动预算，并拒绝未通过详情页确认的候选；跨入口类别的实机覆盖另行记录，不能以 fixture 代替。

`navigation_cli.py` 提供独立的零战斗验收。原生 [v5.28.0 ProcessTask](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/v5.28.0/src/MaaCore/Task/ProcessTask.cpp) 与 [v6.18.0](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/v6.18.0/src/MaaCore/Task/ProcessTask.cpp) 均将 `ExceededLimit` 定义为执行次数达到上限后的 `Runout`，转入 `exceeded_next`，空后续列表则正常结束。该通知既可表示禁用点击的 `0/0`，也可表示启动检测完成：[v5.28.0 StartUp 资源](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/v5.28.0/resource/tasks/tasks.json) 与 [v6.18.0](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/v6.18.0/resource/tasks/tasks.json) 均以 `maxTimes=3` 循环确认主界面，未配置 `exceededNext`。因此启动图的处理边界依据 SDK 生命周期语义，不维护节点名称或次数白名单，也不要求一个原生允许为空的显式后续分支。

启动验收仅在已开始的同设备 StartUp 链内，接受已观察 ProcessTask 子任务身份发出的 `ExceededLimit`，要求节点身份为非空字符串、严格整数 `exec_times >= max_times >= 0` 且通知不携带执行动作；随后必须有该 StartUp 链匹配的完成与最终任务列表，才继续接受同设备的 Custom 导航。数字 ID 作为不透明身份匹配，不固定为 0；入口扩展、新节点或新次数上限沿用同一已知语义。该生命周期通知不证明启动效果或目标到达，目标 OCR、Custom 完整终态及本次回调新鲜性仍必需；除下述地图滑动外的 Custom 超限、未理解的次数通知、无效计数、身份/顺序错误及原生错误继续拒绝。Stop 不等于正常 Runout：只保留 worker 明确执行的 Home 与 Terminal-Entry 识别 guard，绑定活动 Custom 身份和已有入口/识别语义；StartUp 或导航图里的停止及未知 Stop 均拒绝。SDK 改变通知或终态语义时须复核此窄边界，不能仅扩大成功事件集合。操作和限制见[运维手册](operations.md#单次-copilot-通关实验phase-3)。

官方活动导航有一种已观察到的正常滑动终止。UR-8 的 `UR-OpenOpt` 在首屏找不到目标时进入 `ChapterSwipeToTheRight` 自循环，达到上限后返回父任务继续找关。仅对 `maa` 路线，要求同一设备和 Custom 任务内最后一次滑动开始、完成和无动作的超限通知均绑定目标入口和相同正整数上限，随后依次观察父任务完成、精确关卡点击、导航返回、详情标题和完整终态。上限次数可以变化，未知流程仍拒绝。滑动本身不证明到达，也不能替代独立代理检查。

突袭执行在导航与 Copilot dispatch 之间增加独立 Custom 检查。`ZootdRaidPreflight` 复核目标编号，`ZootdRaidSwitch` 最多点击三次，`ZootdRaidConfirmed` 复用原生 `RaidConfirm` 的模板；此图只有模式切换与识别，不包含编队、开战或补充理智入口。worker 在本次内存回调流中绑定该检查的 task ID、设备 UUID 和 `first`，要求编号 → 模式识别 → TaskChainCompleted → AllTasksCompleted 顺序完整，才调用 `AsstAppendTask(Copilot)`。点击超限及系统错误否决，即使 Core 返回成功终态也不放行。失败阶段 `raid_preflight` 分类为不可重试的 `raid_unconfirmed`，预算预留继续保守保留。运行资源 overlay 同时把原生 `ChangeToRaidDifficulty.exceededNext` 改为 `RaidConfirm`，使 Copilot 内部再次切换时也不能因空后续任务跳过确认；不改写 live runtime。战后同链确认要求仍保留。

普通本地作业执行额外要求同轮三次演习三星。`copilot_practice.py` 将演习入口、开始、结果与新鲜三星绑定同任务，并在真实理智预留前核对三个不同 run 的执行作业及快照身份；演习结果不进入能力账本。`combat_model.py` 只输出注明假设和未建模项的战斗情景，不生成开战授权。兼容边界与实机状态见[战斗评估与演习门槛](copilot/combat-model.md)。

Box schema 1 新增可选 `favor_percent` 与 `default_equip_id`，对应森空岛已观察的 `favorPercent` 和 `defaultEquipId`。旧快照缺字段保持未知，空模组 ID 不猜测为某个已解锁模组。战斗评估 model 2 使用同 revision 的模组战斗表与实际等级、潜能选择效果；新的条件/模式效果不默认生效。该扩展不增加执行权限，演习门槛仍绑定当轮完整 Box 快照。
