# 开发指南

[文档索引](README.md) · [项目首页](../README.md)

面向修改代码、配置与文档的开发者。代理协作约定见根目录 [AGENTS.md](../AGENTS.md)。

每次开发必读[工程设计指南](engineering-guidelines.md)。实现或修改每个模块时，核对可能变化的假设、数据与接口的维护责任、持久兼容策略和相称的工程投入；在 PR 中简述依据、设计选择与验证。小改可以用一句判断完成，不要求每次重新统计上游历史。

## 目录

- `bin/zootd-maa`：使用项目隔离目录的 maa-cli 入口。
- `bin/zootd-planner`：来源同步、库存解析、规划和能力账本 CLI。
- `bin/zootd`：统一宿主入口；`run` 转入完整启动器。
- `bin/zootd-codex-advisor` / `bin/zootd-codex-supervisor`：分别承载规划 NOOP 诊断和非完整模式异常分类；两者均为基于 Codex SDK 的只读结构化 adapter。
- `bin/zootd-agy-recovery`：完整 run 失败后的无 sandbox 操作型恢复 adapter，经 `maa_planner/agy_cli.py` 调用 Antigravity CLI（默认 `gemini-4-neon-xhigh`）；持续故障规则维护（`maa_planner/fallback_maintenance.py`）复用同一 `agy` 适配边界并启用隔离 sandbox。
- `pyproject.toml` / `.venv/`：由 `uv` 管理的官方 Python Codex SDK 与 Copilot 导航/证明视觉依赖的项目本地运行环境；不固定 SDK 版本，随最新稳定版升级，SDK 自动安装配套 Codex runtime。因 05:00 定时器会自动升级浮动依赖且受管运行要求干净 Git 工作树，本机 `uv.lock` 纳入 `.gitignore`。Copilot 父进程和 worker 使用同一解释器，在设备及预算操作前检查所需模块；新增证明依赖时同步更新直接依赖声明和该检查。
- `scripts/run-daily.sh`：Waydroid、自动刷图和 daily 的一键编排。
- `maa_planner/dashboard.py` / `dashboard_insights.py` / `skland_monitor.py` / `web/`：默认监听所有 IPv4 接口的标准库 HTTP 服务与无构建步骤的中文 Web 面板；本轮日志、库存和规划的只读解释独立于成功验收，森空岛后台同步独立于运行证据。`tests/test_dashboard.py` 验证历史证据、分页及只读 HTTP 边界；`tests/test_dashboard_insights.py` 验证文件哈希、运行窗口、完整刷图路线、明细缺失与字段最小化；`tests/test_skland_monitor.py` 验证监控字段最小化、周期、并发、旧数据与错误边界。
- `maa_planner/skland_attendance.py` / `systemd/zootd-skland-sign.service`：早晨日常成功及清理完成后的森空岛双游戏签到，复用凭据但使用独立 POST 白名单与当前展示状态；`tests/test_skland_attendance.py` 离线验证角色、签名/请求体、奖励验收、重复签到、部分失败、并发锁与旧日期。
- `maa_planner/bark.py`：早晚托管与签到 service 结束后的可选 Bark 结果推送，以及恢复 controller 驱动的 agent 进出状态推送；复用已验证读取器与 `dashboard_insights.py` 的受限刷图路线解释，以 systemd 执行身份隔离旧结果；`tests/test_bark.py` 离线验证完整证明、刷图关卡与边界、旧记录、失败、奖励、协议响应与凭据隐藏。
- `maa_planner/operator_box.py` / `skland.py` / `box_cli.py`：独立 experimental Box 模型、森空岛协议与本机交互登录；`tests/test_skland.py` 使用合成 fixture 离线验证，不发送短信或调用真实账号。进度见 [Copilot 路线图](copilot/README.md)。
- `maa_planner/prts.py` / `prts_cli.py`：独立 experimental PRTS adapter、关卡映射和查询/获取入口；`tests/test_prts.py` 使用合成 fixture 验证，不访问真实 API。
- `maa_planner/copilot_local.py`：显式本地完整作业来源，共用 Copilot 的匹配、导航和证明；`tests/test_copilot_local.py` 验证文件字节快照、变化拒绝、身份与参数边界，不访问设备或 PRTS。
- `maa_planner/battle_data.py` / `battle_solver.py` / `battle_cli.py`：独立的活动出怪数据图、路线覆盖候选和 Box 约束的本地作业编译校验；`combat_model.py` 计算有限技能/敌人状态下的伤害和阻挡情景，`copilot_practice.py` 处理同轮三次演习门槛；相关 `test_battle_*`、`test_combat_model`、`test_copilot_practice` 使用合成输入，不启动游戏。用法与求解 skill 见[活动关求解](copilot/event-solver.md)。
- `maa_planner/navigation_catalog.py` / `copilot_navigation.py` / `navigation_cli.py`：游戏数据快照、分区导航和零战斗验收（复用 MAA [`StageNavigationTask`](https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/dev/src/MaaCore/Task/Fight/StageNavigationTask.cpp) 的 `Episode*`、`ClickStageName`、`FullStageNavigation`、`ClickedCorrectStage`，以 Custom 执行导航而不启用 Fight）；`tests/test_navigation.py` 覆盖 NL-9、DS-1、MN-EX-7、新活动、窗口、难度和缓存完整性。
- `maa_planner/copilot_matcher.py`：独立 experimental 离线 matcher、静态身份映射与候选排序；`tests/test_copilot_matcher.py` 覆盖练度、未知数据、助战和全局分配，不启动游戏。
- `maa_planner/copilot_retry.py`：候选失败/系统失败分类与候选数、设备执行次数、理智预算；`tests/test_copilot_retry.py` 离线验证 A 失败 B 成功、整轮快照复用、预算及停止边界。
- `maa_planner/copilot_proof.py` / `copilot_plot.py` / `copilot_capability.py`：新鲜三星观察、共享剧情辅助生命周期、活动/已保存代理证明与用户维护的账号别名；`tests/test_copilot_proof.py` / `tests/test_copilot_capability.py` 验证运行身份、时序、失败拒绝、账号提示、错误提醒、零理智约束和既有账本幂等登记；剧情协议回放及兼容限制见[样本说明](../tests/fixtures/copilot/README.md)，实机状态见 Phase 5。
- `maa_planner/copilot_run.py` / `copilot_core.py` / `copilot_static.py`：显式有限候选 Copilot 实验、隔离 Core 回调与静态身份；`tests/test_copilot_run.py` 离线覆盖两种助战策略、身份映射、锁与终态证据，`tests/test_copilot_preflight.py` 用 fake MaaCore API 验证突袭模式未确认时不追加作业及零战斗检查的证据顺序。
- `maa_planner/`：来源适配、确定性策略、库存、能力证明、缓存、阶段账本及 LLM 权限边界。
- `config/farming.toml`：活动、freshness、选关和库存目标策略。
- `config/material-recipes.toml`：严格校验的经典 T1→T2→T3 合成链，只用于蓝材料等价库存计算，不执行合成。
- `config/fight-decision.jq`：启动器对规划器 `FIGHT` JSON 的独立执行契约。
- `config/annihilation-decision.jq`：周剿灭排程的独立执行契约。
- `config/tasks/sanity-fight.toml`：原生自动连战 Fight（series=0），由 MaaCore 持续清理体力与两天临期药；普通药和源石禁用，关卡非交互注入。
- `config/tasks/verify-fight.toml`：保留的显式单场任务；自动 preflight 不调用它，不额外打一场来检测代理。
- `config/tasks/annihilation.toml`：每次只执行一笔、随后核对客户端周进度的剿灭事务。
- `config/tasks/depot.toml`：把原生 StartUp 与当次仓库扫描合在同一个 MaaCore 任务链中。
- `config/tasks/proxy-preflight.toml`：原生三段 Custom 预检的手工兼容入口。托管刷图通过 `maa_planner/farming_navigation.py` 调用与 Copilot 共享的导航 worker。
- `config/tasks/daily.toml`：可重入的基建、公招和信用商店维护；无人机目标由启动器非交互注入；基建拆成普通设施换班和受保护宿舍恢复两个原生 Infrast 阶段；公招先以 09:00 自动确认普通 3–5 星并保护 `支援机械`，随后用独立的原生 Recruit 阶段以 03:50 自动确认小车；若同槽有保证 4/5 星则仍优先高星，只有 6 星留给人工确认；不会在中途关闭启动器持有的 Waydroid 会话。
- `config/infrast/protected-dorm.json`：四间宿舍的官方自定义排班；没有任何具名干员，只允许从游戏“未进驻”筛选结果自动补位。
- `config/tasks/award-only.toml`：固定放在整轮最后的普通任务奖励领取；同时供轻量 E2E 复用，不进入基建、公招、商店、邮件或战斗。
- `config/profiles/waydroid.toml`：Waydroid 连接配置。
- `config/host.env`：Waydroid profile、`MAA_FARM_MODE` 和运行策略；统一入口固定执行 `daily`。
- `scripts/update-maa-runtime.sh`：隔离安装 stable Core 和全部资源，验证整套候选后原子提升为 live；旧资源脚本仅保留为兼容入口。
- `systemd/`：用户级 service/timer；05:30 安全更新完整 MAA runtime，06:00/18:00 完整链路各预留 9 小时 50 分钟运行与 4 分钟清理。
- `var/`：MaaCore、资源、来源缓存、决策、日志和运行状态，不提交 Git。
- `scripts/update-codex-sdk.sh`：更新项目 SDK 与配套 runtime，使用独立锁避免与 adapter 并发升级。
- `docs/`：按运维、配置、架构、开发、恢复及历史分工的专题文档。

## 战术求解开发约定

`battle_generator.py` 负责共同准备与验收，`battle_search.py` 维护末段防守领域结构，
`battle_strategies.py` 提供可替换的贪心/回溯算法，`battle_portfolio.py` 提供离线进程比较。
扩展接口、兼容性与机制模型后续方案见[求解器架构](copilot/solver-architecture.md)。

使用本项目程序化求解器时，战术迭代必须改进已有求解器的不足，再由程序重新生成计划和 Copilot 作业。私有计划 JSON 是程序的输出，不是绕过程序缺陷的开发入口。此约定同样适用于首次构造候选，不能先人工写出整套战术，再把编译成功称为程序求解。

按作业来源区分两种流程：

| 作业来源 | 战术修改方式 |
|---|---|
| 本项目求解器生成或拟生成的计划、Copilot JSON | 修正可复用的求解逻辑、模型或约束，重新生成；禁止直接修改私有 JSON 中的战术选择 |
| 从 PRTS 获取的现成 Copilot 作业 JSON | 鼓励按账号和失败证据直接修改 JSON，适配已有攻略；保留来源、原件和修改依据 |

PRTS 例外仅指实际获取的现成作业。用 PRTS 查询关卡、敌人或干员资料后自行编写的计划，以及读取这些资料生成的计划，仍遵守程序化求解流程。文件名含 `prts`、`upstream` 或附有 PRTS 资料链接，不足以证明作业来源。

### 改进求解器并重新生成

1. 保存准确关卡与难度、来源 revision、graph、Box、求解策略和本次失败证据，定位缺失能力：例如选人、实际技能范围、伤害与打数、首开与回转、费用排程、阻挡、治疗或活动机制。将战术缺陷与导航、编队、结果证明故障分别处理。
2. 在已有模块中修正可复用逻辑，必要时增加有明确数据依据和适用边界的机制 adapter，并增加能暴露原缺陷的相关回归测试。不能把整套关卡部署顺序或账号阵容硬编码进脚本，再声称已实现战术生成。
3. 用固定输入重新生成新的计划和作业，记录代码版本、输入及输出哈希、生成入口与参数，核对战术变化确实来自程序。需要更新事实或 Box 时，保留旧快照并说明输入变化，不把它与算法改进混为一谈。
4. 编译、静态校验与受支持的战斗评估通过后，按当前授权运行演习及真实作战。代码修改先完成本指南的提交、PR 与合并流程；普通本地作业仍须同轮三次演习三星，实际成功仍由新鲜证明验收。具体命令和难度边界见[活动关求解](copilot/event-solver.md)。

禁止直接改私有计划或其编译产物中的干员、技能、模组、位置、朝向、部署顺序、技能动作、计时或击杀阈值来弥补求解器不足；用临时 Python、Shell 或补丁批量改写同样属于直接修改。不得篡改 graph、删掉 unknown、虚构练度或放宽校验来让候选通过。

`generate` 提供有界的普通关末段防守候选生成：从已建模技能和 Box 中选择阻挡、输出、治疗与回费，搜索位置和朝向，再生成部署顺序。它仍不是完整地图模拟器；当前支持范围、来源绑定与拒绝条件见[活动关求解](copilot/event-solver.md)。`analyze --candidates` 只排名几何位置，`evaluate` 评估固定作业，`compile` 编译已有计划。如果缺少所需的机制或排程能力，应明确报告并在任务范围内实现，再运行生成结果；无法补齐时停止该路线的战术执行并说明缺口，不能退回手填私有计划。不能用新增一个伤害模型、随后仍手改部署计划的组合，宣称已完成程序化战术迭代。

可复用代码、脱敏测试与文档进入 Git；账号计划、Box 和运行证据留在忽略的 `var/`。每次候选另存，运行期间不得改动源文件，也不得重写旧结果。旧的人工私有计划保留为历史证据，不能直接当作符合本约定的生成结果。

### 适配 PRTS 现成作业

直接修改前保留 PRTS 作业 ID 或来源 URL、获取的原始 JSON 字节及 SHA-256；每轮将修改另存为本地候选，记录与原件或上一版的差异及原因。直接适配账号练度、替换干员、调整战术或时序时，仍需核对准确关卡与难度、Box、动作合法性、预算及执行证明，不能绕过原有运行契约。此路线不要求为了修改攻略而实现新的求解算法，也不把修改后的作业冒充求解器生成结果。

上述来源与修改方式是开发约定，当前 JSON schema 和本地执行接口并未自动强制识别它们。交付时分别说明求解程序改进、PRTS 作业适配、离线验证与实机结果；现成攻略通关不能作为本项目求解器已具备相应生成能力的证明。

## 测试策略

当前测试套件覆盖：无人登录的 service 与任务边界、非交互运行时任务参数、单进程 Depot 和单次来源刷新、MAA 活动窗口与库存共同授权刷图、活动后理智尾数回退、不安全输入 fail closed、剿灭与能力账本、Depot/HTTP 缓存完整性、只读顾问、绑定事故身份的无 sandbox 持久恢复 `agy` 请求与同会话运输重试、历史成功防伪装、修复文件白名单、所有阶段可重入、scope blocker、升级前后事故差异、自选修复分支/PR 的独立校验、整轮成功校验、阶段历史哈希链，以及 Core＋资源整代原子更新、generation receipt 与显式回滚。

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-sync python -m unittest discover -s tests -v
```

前端交互另有可选浏览器测试 `tests/test_dashboard_ui.py`，使用合成 API 响应，覆盖阶段计数、筛选、自动刷新、恢复时间线、缺失/异常记录、文本转义、手机布局及侧栏导航/浏览器前进后退/详情直达，以及森空岛的计时、超上限理智、缺失/旧快照与错误提示。默认环境未安装 Playwright 时跳过这组测试；需要验证前端时，可在项目外的临时环境安装并执行，不增加运行时依赖：

```bash
uv venv /tmp/zootd-ui-check
uv pip install --python /tmp/zootd-ui-check/bin/python playwright
/tmp/zootd-ui-check/bin/python -m playwright install chromium
PYTHONDONTWRITEBYTECODE=1 /tmp/zootd-ui-check/bin/python -m unittest discover -s tests -p test_dashboard_ui.py -v
```

这组测试完全在本地运行；更新器场景使用临时目录、假 Maa 和本地 Git 仓库，不启动 MaaCore、ADB、Waydroid 或游戏。真实设备 E2E 另用 `award-only.toml`，只在设备空闲时手工执行。

导航适配回归见 `tests/test_navigation_layouts.py` 和 [样本说明](../tests/fixtures/navigation/README.md)。范围检查使用真实游戏元数据中的其他 S 区与零费用关，协议检查使用早于两活动修复的六组脱敏 Custom 输入，并测试错误身份及缺失终态。可选 OCR 回放实际运行已安装模型，但图像只是公开编号裁片组成的测试画布；MN 底栏裁片用于棋子模板误命中检查。这些检查不等同完整实机 E2E，缺少 OCR 资源时须报告跳过，不把结构测试或合成画布称为跨活动实机通过。

MAA 自定义 MatchTemplate 任务使用 `baseTask` 时应显式指定继承任务的模板文件；派生任务名称可能参与默认模板路径生成。仅验证 `AsstLoadResource` 返回成功不能证明模板可识别，必须同时核对生成的模板参数。导航和模式检查的实机验收优先采用零战斗路线，并检查本次模板回调及完整 Custom 终态。

## 修改与运行历史

### 分支与提交约定

本仓库主分支为 `main`。每次开发，包括代码、配置和文档修改，都必须在独立分支完成，并提交、推送、创建 PR。PR 只允许 squash merge；合并后切回 `main` 并用 `git pull --rebase` 同步远端，交付时必须保持工作区干净且本地 `main` 与 `origin/main` 一致。除用户明确指定本次例外外，不直接在 `main` 修改、提交或推送。

标准流程：

1. 执行 `git fetch origin` 和 `git status`，确认没有遗留改动；切回 `main` 后检查 `git log --oneline origin/main..main`，确认没有未推送提交，再执行 `git pull --rebase`。
2. 用 `git switch -c <开发分支>` 创建本次工作的独立分支，再开始修改。
3. 完成相关验证，检查 diff，将本次改动明确加入暂存区并创建普通 commit。每次改动都要提交，不能以 dirty 工作区结束任务，也不能仅为绕过运行检查而提交未经核对的改动。
4. 执行 `git push -u origin <开发分支>`，通过 `gh pr create` 创建面向 `main` 的 PR，说明最终行为和验证结果。
5. 确认 PR 检查和仓库合并条件满足后，执行 `gh pr merge <PR编号> --squash`，将本次 PR 的改动合为一个提交进入 `main`。不使用 merge commit 或 GitHub 的 rebase merge；本地 `git pull --rebase` 用于同步，与 PR 合并方式是不同操作。不擅自 amend 或改写其他已有提交，不 force-push，也不绕过检查或分支保护。
6. 确认 PR 已合并后执行 `git switch main`、`git pull --rebase`，再用 `git status --short` 和 `git rev-list --left-right --count main...origin/main` 确认无未提交文件、提交差异为 `0 0`。

若发现遗留的未提交改动或本地 `main` 上未推送的提交，先用备份分支、stash 或补丁妥善保存，再整理到对应开发分支；不得删除或混入无关工作。不要把仅存在于本地 `main` 的提交带入新 PR 分支后又留在本地 `main`，以免后续远端合并导致主分支分叉。遇到凭据、网络或 PR 检查阻塞时，保留已验证的本地提交和干净工作区，明确报告尚未完成的 push、PR 或合并步骤，不声称流程已完成。

managed run 启动前要求 Git 工作树为 clean；未提交的代码修改会阻止游戏阶段，并留下失败审计进入恢复 agent，避免执行一个无法从历史恢复的版本。**无人值守恢复不适用自动合并步骤**：恢复 agent 的 tracked 修改必须位于 base 后代的独立分支并先提交，只能发 PR，不能合并；controller 会校验分支 ref、commit ancestry、changed paths、active checkout 和 GitHub PR URL。恢复后的 checkout 状态遵循[恢复 scope](llm-recovery-scope.md)，未声明或 dirty 的变化不能记为恢复成功。

代码历史与运行历史分开保存：Git 记录可执行代码和文档；`var/state/supervisor/runs/` 记录本地游戏运行证据，不提交可能含账号状态的日志。每个 run 起始事件固定当时的 Git HEAD、dirty 标志、status 哈希和 tracked diff 哈希；每个后续事件包含前一事件 SHA-256 且以 exclusive-create 写入，既不能覆盖旧阶段，也不能给同一阶段补写第二个“更好看”的终态。`latest-run.json` 只是可变索引，不是历史真相。
