# ZOOTd

ZOOTd 是由 MAA 和 Waydroid 驱动的罗德岛自主运营守护进程，面向明日方舟 **国服官服（Official）**：在 Waydroid 中运行 MAA，无人值守完成基建、公招、信用商店、每周剿灭、材料刷图和奖励领取。根据活动窗口、库存目标和一图流效率确定刷图关卡，默认目标为每种活动蓝材料 200 个等价库存；允许使用两天内到期的理智药，禁用普通药和源石。

定时任务每天 18:00、06:00（Asia/Shanghai）执行完整流程，支持无人登录时的 headless 模式。正常流程由确定性程序执行和验收，失败时调用 LLM 恢复代理。

项目目录和 systemd 单元统一使用 `zootd`；从旧版本升级请先按[运维手册](docs/operations.md#旧版本名称迁移)迁移部署。

## Quick Start

前提：Linux + systemd，已完成 Waydroid 初始化，并安装、登录国服官服客户端；已具备项目 Codex SDK（只读诊断）与本地 `agy` CLI（自动恢复与规则维护）可用的登录态。当前 systemd 单元与 adapter 路径按 `~/Projects/zootd` 配置，使用其他目录需先调整这些路径。首次部署细节见[运维手册](docs/operations.md)。

在项目根目录执行：

```bash
./scripts/bootstrap.sh
sudo ./scripts/install-network-fix.sh
sudo loginctl enable-linger "$USER"
./bin/zootd install-core

waydroid show-full-ui
waydroid adb connect
./bin/zootd probe
```

首次连接时，在 Android 中允许 ADB 调试并勾选“始终允许”，再确认 `probe` 通过。网络修复脚本会持久配置 Docker 转发策略，适用于当前可信家庭 LAN，详见运维手册。

```bash
./bin/zootd doctor
./bin/zootd run
```

受管运行要求 Git 工作树干净。手动运行成功后，启用定时托管：

```bash
./scripts/install-systemd.sh --enable
```

## 文档

- [运维手册](docs/operations.md)：部署、运行、Web 监控面板、定时器、更新回滚与排障。
- [策略与配置](docs/configuration.md)：库存目标、基建、剿灭与代理隔离。
- [完整文档索引](docs/README.md)：架构、开发、恢复契约与历史记录。
