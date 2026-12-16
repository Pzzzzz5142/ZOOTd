# LLM 诊断与整轮恢复

[文档索引](README.md) · [项目首页](../README.md)

说明三个 adapter 的职责、触发条件和审计方式。恢复代理的操作约束以版本化的[恢复 scope 与 FAQ](llm-recovery-scope.md)为准。

## 恢复指令维护

反复故障的长期统计、保守程序化修复和自动规则发布由独立的[持续故障机制](fallback-maintenance.md)负责。普通恢复 agent 的权限与 scope 不变；维护 agent 只能修改纯声明式规则代码与回放样本，不能自动修改恢复 controller、launcher、安全授权或成功证明。

自动维修的操作细则统一维护在 [恢复 scope 与 FAQ](llm-recovery-scope.md)。启动 prompt 只保留高层任务、契约路径与 SHA-256、证据信任边界和结构化输出要求；不内嵌 Markdown 全文，也不另写一份细则。代理在行动前（含续跑）从项目根目录读取完整契约并核对摘要，adapter 仍在调用模型前校验契约与事故身份。

以后新增或修改恢复约束，优先修改该契约并提升版本，同步 controller 的契约版本和相关测试；需要程序强制执行的边界同时更新确定性校验。不要再把约束复制进 Python prompt。测试应验证契约引用、事故证据与身份校验，而不是要求 prompt 包含操作细则。

## LLM 诊断与整轮恢复

活动更新、MAA 结构化窗口校验、周剿灭排程与完成证明、库存、效率计算、选关、参数校验、代理能力判断和每个阶段的成功条件全部是确定性 Python/Shell 程序。LLM 不在正常热路径中；脚本已经取得完整强证据时，本轮模型调用次数严格为零。

这里有三个职责不同的入口：

- `[agent]` 是规划器的局部顾问。只有确定性 `plan` 已得到 `NOOP`，并且原因指向上游来源不可用、schema 变化或一图流关卡映射缺失时才调用。它不能把 `NOOP` 改成 `FIGHT`。仅缺少导航路线时按刷图顺序换关。已有导航在运行中失败，由 supervisor 记录 `farming/navigation-failed` 和证据，完整恢复代理按事故绑定的范围修复该关导航。
- `[supervisor]` 维护 launcher 的整轮确定性账本。每轮先把预期阶段和 Git 版本写入不可覆盖的起始事件，随后只追加阶段终态。非完整模式和合成探针仍可调用原来的只读分类器。
- `[supervisor].recovery_*` 是完整 run 失败后的操作型恢复代理。cleanup 先写死失败终态并释放运行锁，再通过 `bin/zootd-agy-recovery` 调用本地 Antigravity CLI（`agy`，默认模型 `gemini-4-neon-xhigh`）以 `--dangerously-skip-permissions` 与关闭 terminal sandbox（`enableTerminalSandbox=false`、`allowNonWorkspaceAccess=true`）启动一次完全无 sandbox、无命令审批的持久会话；`conversation_id` 写入该事故忽略态目录的 `agy-conversation.json`，可供 `--conversation` 续跑和事后审计。它能用 shell/网络直接检查 DNS、Waydroid、ADB、游戏 UI、ANR、journal 和日志，处理游戏内资源更新与官服 APK 强制更新、点安全弹窗、等待/重启、受管 runtime 回滚，修复后反复执行新的完整 launcher。正常整轮仍然零模型调用。

规划顾问 stdout 是受限 JSON：

```json
{
  "schema_version": 1,
  "classification": "stage_mapping",
  "confidence": 0.8,
  "summary": "诊断说明",
  "mappings": [
    {
      "stage_code": "AT-8",
      "yituliu_stage_id": "act44side_08",
      "reason": "映射依据"
    }
  ],
  "evidence_refs": ["引用的证据路径或字段"]
}
```

`classification` 只能是 `stage_mapping`、`source_schema`、`source_conflict` 或 `unknown`；建议中的关卡必须来自确定性候选集。每次 `plan` 都会写入 `decision.evidence.agent`，明确说明是否符合调用条件、是否真的调用。成功建议和错误都只写审计，不改变本次 `NOOP`。

操作型恢复的目标不是“给建议”，而是“得到一轮新的完整成功”。事故输入直接附带失败时/恢复时 runtime receipt、保留上一代 Core、最近一次成功 full run、升级身份差异和逐阶段差异，避免模型只看到当前失败片段。原失败 run 永远保留 `failed`；恢复前后追加 `recovery-started` 和 `recovery-finished`，新 run 另建哈希链。即使模型声称已经修好，Python controller 仍会重新读取新 run 的完整事件链，并要求它在本次 `recovery-started` 之后启动、精确携带父 run ID＋128-bit attempt ID＋slot、使用 `full` 模式、所有预期阶段均 accepted、进程状态 0且最终事件为 `success`。历史成功 run 或只改写 `latest-run.json` 都不能冒充这次恢复。子 run 继承全部恢复身份环境变量，因此不会递归创建另一个恢复代理；同一个恢复线程继续查看新证据并重试。

启用 Bark 后，controller 自动发送恢复 agent 进场与退出状态；退出消息以 controller 验收和终态审计为准，内部续跑不重复发送。推送由 controller 完成，不依赖模型执行通知命令，也不改变恢复 scope；配置、状态含义与送达边界见[运维手册](operations.md#bark-结果推送)。

恢复后的 service 结算另从本次父 run 的终态审计读取 agent `summary` 与 `actions_taken`，压缩展示诊断、关键证据和修复方法，并附独立验收结论与审计路径。报告继续使用 schema v2，旧报告也能展示；新报告的中文简写与证据信息要求见版本化契约。子运行与本次 service 通过恢复身份关联，不要求 SDK 传递 systemd 环境变量；agent 不自行追加结算推送。

恢复 `agy` 会话没有 sandbox：模型生成的 shell 在当前用户权限下可直接访问文件系统和网络，也不会遇到命令审批；它不会凭空获得 root，但已经存在的 `sudo -n` 能力可用于有证据、可回滚的临时网络修复。允许动作和停止条件由版本化的 [恢复 scope 与 FAQ](llm-recovery-scope.md) 定义，其中明确覆盖“正在获取更新”、游戏 ANR、DNS/CDN 差异、游戏内资源更新、从鹰角官方下载官服 APK 并保留数据覆盖安装、点 `Wait`、重启 Waydroid、受管 runtime 回滚，以及临时网络变更。若需永久修复，agent 可自选本地 repair branch，提交、验证、push 并向默认分支发 PR，但不能直接提交 base、force-push 或 merge。当前事故只允许 controller 应用既有、声明式的 `config/tasks/*.toml` 修复；修改 Python、Shell、执行入口、安全策略或审计生产者的 commit 可以发 PR，但不能用来证明当前事故已恢复。GitHub PR 还会通过 `gh pr view` 校验 open 状态、head branch/commit、base 和仓库归属；不可验证的 PR 会显著记录，却不抹掉已独立证明的运行恢复。它仍禁止无人值守登录/验证码/六星公招确认、清空游戏数据、购买、绕过签名校验、强制降级、切换客户端渠道、持久宿主网络策略改动和修改当前 scope/审计。

所有受管阶段都按可重入处理，包括 daily：无论父 run 已进入或完成基建、公招、商店，恢复代理都可重新执行一轮完整 launcher；`unsafe-stateful-replay` 不再是 blocker。每个 agent 内部子 run 失败后仍由同一恢复会话继续分析和整轮重试。

daily 的 `GameOffline` 先由启动器进行快速中断和一次确定性会话重建；成功后的完整 daily 重试仍需通过原有证据验收，本地修复或重试失败才调用 LLM。触发条件、等待上限和日志见[运维手册](operations.md#手动运行与检查)。

工作区不干净也会先写入失败 full run，再由 cleanup 触发同一个恢复 agent；未提交代码仍不能进入游戏任务。controller 在调用 agent 前只读备份原始 Git 状态、tracked/index 二进制补丁与未跟踪文件归档，并将路径、大小和 SHA-256 写入恢复起始事件。备份与含 base HEAD 的 manifest 存在 `var/state/preserved-worktrees/<run-id>/<attempt-id>/`，不随 7 天日志清理删除。agent 可在确认没有开发冲突后保留 stash，或把无关未跟踪文件移入忽略的保留目录，再以原 HEAD 重跑。成功后保持主工作区干净，不自动还原阻塞定时运行的文件。备份被修改、仍为 dirty 或没有新 full 成功均不能通过恢复验收；正在开发等无法安全整理的情况允许保留完全未变的原状态并明确报告 scope blocker。具体权限见[恢复契约](llm-recovery-scope.md#startup-failures-and-pre-existing-worktree-changes)。审计存储、Python/planner 或全局锁本身不可用仍可能无法启动恢复，错误由 service journal 保留。

手动运行的终端挂断（SIGHUP）也会记录失败并进入整轮恢复；后续输出写入 `var/state/host/<run-id>-hangup.log`，cleanup 和恢复子进程忽略重复 HUP，不再依赖已断开的终端输入输出。只有启动器实际收到 SIGINT（如 Ctrl-C）或 SIGTERM 时才按显式停止处理，不自动重启任务，以保留 systemd 停止和槽位交接的语义。普通命令返回 129/130/143 本身不代表操作者取消，不能据此跳过恢复。嵌套恢复仍由已有恢复线程接管，不递归调用代理。

服务器临时维护属于可等待的恢复条件，不能以 `stage-closed` 提前结束；维护窗口、轮询、剩余预算与终态规则见[恢复契约](llm-recovery-scope.md#server-maintenance-and-reopening)。

没有代理作战或关卡未开放属于局部游戏状态：自动模式应跳过该候选并尝试下一候选/常驻回退；用户明确指定的唯一关卡不可用，或所有合规候选/回退都不可用时，才允许以 `proxy-unavailable` 或 `stage-closed` scope blocker 结束。游戏内资源下载和官服 APK 更新都属于恢复范围；若商店要求人工账号操作，代理改用 `https://ak.hypergryph.com/downloads/android_lastest` 动态解析当期官服 APK，并通过 ADB replacement install 保留数据。

两个只读 adapter 的真实连通性仍用合成探针验证：

```bash
./bin/zootd advisor-check
./bin/zootd supervisor-check
jq . var/state/planner/latest-advisor-probe.json
jq . var/state/supervisor/latest-probe.json
```

两个探针都只发送合成故障，不读取真实游戏状态、不启动 Waydroid/MAA，也不修改基建或任何游戏数据；结果原子写入最近状态并按时间归档。恢复 adapter 不提供会触碰真实游戏的合成探针；可用 `./bin/zootd recover RUN_ID morning` 显式恢复一个尚未尝试恢复的失败 full run。`doctor` 会同时检查项目 `.venv` 的 Codex SDK 本地 runtime 登录态，以及本地 `agy` CLI 版本与 `agy login --status` 登录态，均不自动发起模型请求。两个只读诊断 adapter 固定使用项目 `.venv` 的 Codex SDK，不再解析或执行外部 `codex` CLI；两个自动修复代理（整轮恢复与持续故障 fallback 维护）使用本地 `agy` CLI。

两个只读诊断 adapter 通过官方 Python Codex SDK 直接提交显式文本输入和 JSON Schema 结构化输出，使用 ephemeral thread、空临时工作区、`Sandbox.read_only`，并关闭执行、联网、MCP、plugin 和 subagent 能力。恢复代理（`bin/zootd-agy-recovery` → `maa_planner/agy_recovery.py`）和持续故障维护代理（`maa_planner/fallback_maintenance.py`）通过共享的 `maa_planner/agy_cli.py` 调用 `agy` headless `stream-json` 协议，默认模型固定为 `gemini-4-neon-xhigh`（可用 `MAA_AGY_RECOVERY_MODEL` / `MAA_AGY_FALLBACK_MODEL` 覆盖），以 `--json-schema` 约束结构化输出、禁用斜杠命令和无关 MCP；恢复代理关闭 sandbox 并支持经 `agy-conversation.json` 的 `--conversation` 续跑（截图路径经校验后由代理通过 `read_file` 查看），维护代理则在隔离 worktree 中开启 `--mode accept-edits --sandbox` 并禁止非工作区访问和网络工具。调用使用隔离后的最小环境，并由 `--print-timeout` 与外层进程组超时共同负责取消和回收。默认恢复预算为九小时，仍共享外层 service 的 590 分钟运行总预算和 4 分钟清理时间。controller 将本次预算截止时间与剩余秒数附在事故输入中；运输错误和报告字段校验错误最多续跑同一会话一次，反馈具体错误并保留原 attempt 身份、截止时间及剩余预算。两次仍无合法报告时失败关闭；虚构成功或未声明的 Git 工作树变化也不能通过验收。这里的无 sandbox 权限是 operator 明确选择，实际停止条件来自本仓库 scope。[Codex SDK 官方说明](https://learn.chatgpt.com/docs/codex-sdk)

### Codex SDK 定期更新

`pyproject.toml` 只声明 `openai-codex`（与 Copilot 视觉依赖），不为 SDK 设置版本上限或固定版本。`scripts/bootstrap.sh` 与 `scripts/update-codex-sdk.sh` 都通过 `uv sync --upgrade --no-python-downloads` 更新项目 `.venv` 中的最新稳定版；SDK 自带的匹配 runtime 一起升级，不依赖全局 `codex` 命令。因本机每日自动升级浮动依赖且受管运行要求干净工作树，本机生成的 `uv.lock` 纳入 `.gitignore`。

`zootd-codex-update.timer` 每天 05:00（Asia/Shanghai，与香港同为 UTC+8）执行更新；关机错过不补跑。更新器取得 MAA 全局锁与 SDK 独占锁，任务、诊断或恢复代理忙时本次跳过，下次定时再试。两个 Codex 诊断 adapter 和 `zootd-agy-recovery` 执行期间持有同一共享锁。更新后执行 `uv pip check`、SDK 导入和配套 runtime 版本检查，实际版本及错误写入 systemd journal；版本检查不等同于真实模型调用成功。

手动更新：`./scripts/update-codex-sdk.sh`。安装并启用定时器：`./scripts/install-systemd.sh --enable`。查看记录：`journalctl --user -u zootd-codex-update.service`。
