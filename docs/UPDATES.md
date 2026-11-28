# 升级兼容性与版本诊断

MCP 查询上游、解释迁移差异并生成固定提交计划。安装级登记、门禁、独立备份／升级／恢复和 quick／full 分级验收已实现。日常操作见 [独立执行器](UPGRADE_EXECUTOR.md)，协调协议和首次旧版迁移边界见 [安装协调](INSTALLATION_CONTROL.md)。

## 确认进程实际记录的版本

```bash
hpc-mcp --version
hpc-mcp version --json
```

简要格式为 `hpc-mcp 0.1.1 (COMMIT, source, main, clean)`。JSON、MCP `server_version` 和 `settings_get.version` 使用同一结构：

| 字段 | 含义 |
| --- | --- |
| display／disk_display | 启动时与当前磁盘版本的人类可读标识 |
| process.pid／started_at | 本进程 PID 与启动观察时间；不是用于发送信号的进程身份凭证 |
| process.installation | 启动时固定的包版本、提交、分支、工作区及安装类型 |
| process.tool_profile | configured、effective、source；来源可为 default、argument、api，非服务 CLI 为 not_applicable |
| disk | 本次查询读取的磁盘身份；不会覆盖 process 中的原记录 |
| reload_required／reload_reasons | 提交、版本、安装位置或已知工作区状态变化时为 true；同提交的干净源码为 false；脏工作区或身份不足时可为 null |
| installation_lock_enforced／installation_control | 受保护的 CLI／MCP 入口为 true，附控制目录、协议和 draining 状态；绕过入口的嵌入调用为 false |

版本查询不联网、不加载集群配置、不创建状态目录，但保护入口会维护私有 IPC 使用登记。draining 阶段允许诊断；独占或恢复阶段会在导入业务模块前拒绝启动，此时用独立 installation_guard status 查询。Git 不可用时保留已知包版本和安装类型；官方 VCS 安装可使用发行元数据中的提交，没有提交时保持未知。不从目录名推测版本，不回显非官方 origin 中可能存在的凭据。

MCP 握手版本包含启动短 SHA，适用时含 `.dirty`。磁盘 HEAD 前进后，存活进程仍报告原启动提交；重连再查询才能确认新进程的启动身份。使用登记协调的是遵守协议的更新；直接手工修改运行中的源码仍可能产生混合加载，因此 `identity_scope` 明确只保证启动观察，不宣称所有已加载模块与提交逐字一致。

## 预览工具模式迁移

MCP `update_plan(force=false, max_age_seconds=86400, timeout=10, selected_tool_profile=null, save_plan=false, verification="quick")` 使用本服务实际记录的启动模式。没有显式 override 时采用目标声明的默认值；原启动显式指定 batch／advanced 时保留该值。selected_tool_profile 是本次预览的明确选择，不改变当前模式或客户端文件。save_plan=true 时将可执行计划保存到状态目录，后续用独立执行器处理，不在 MCP 连接内安装。verification 可明确选择 full；CLI 对应 --verification quick|full，选择被纳入精确计划 token。

独立 CLI 无法读取其他客户端的实际启动参数，因此不把“未传参数”解释成“客户端使用默认值”：

```bash
# 已核实客户端没有显式设置工具模式时：
hpc-mcp --config /ABS/clusters.toml --state-dir /ABS/state \
  update-plan --configured-tool-profile default
# 已核实原客户端显式使用 advanced 时：
hpc-mcp --config /ABS/clusters.toml --state-dir /ABS/state \
  update-plan --configured-tool-profile advanced
# 明确选择目标 batch 模式；需自行保留其他启动参数并更新客户端条目：
hpc-mcp --config /ABS/clusters.toml --state-dir /ABS/state \
  update-plan --selected-tool-profile batch
```

未报告原配置且未选择目标模式时，迁移摘要保留未知；有可用更新时不生成执行命令。MCP 不自动改成 advanced，也不静默重写客户端配置。

`compatibility` 包含：

- configured_tool_profile、current_effective_tool_profile、current_profile_source。
- target_package_version、target_default_tool_profile、target_effective_tool_profile。
- hidden_tools、newly_hidden_tools、renamed_tools、dynamic_prepare_tools_profile；旧版本目录不明确时新增隐藏列表保持 null。重命名声明只作展示，不在当前进程注册别名。
- recommended_entrypoints、compatibility_startup_option 和 target_startup_option。切换时保留现有 Python、绝对配置／状态路径及其他启动参数，不能只复制 serve 子参数丢弃其他设置。
- minimum_python、manual_migration_required、full_verification_required、required_upgrade_checks、behavior_changes、client_reload_required。

`client_config_modified=false`、`task_data_migrated=false` 表明本次只读预览；不会迁移、重新准备或重交历史任务。当前 batch 隐藏手工准备／提交、阻塞式同步与进阶工作流入口，日常一张或多张输入均使用 batch_plan／batch_start，后续可按需 batch_advance、batch_refresh 或异步回传；需要手工兼容入口时显式选择 advanced。动态应用 prepare 工具也只在 advanced 中发现，已注册 handler 仍可通过 batch 使用。验收应检查选定模式与必要入口，不固定工具数量。

## 固定目标的元数据契约

源文件为 `src/hpc_mcp/upgrade_metadata.json`，同时纳入 wheel。schema_version=1 声明包版本、支持／默认模式、进阶工具集合、可选更名列表、推荐入口、动态应用工具可见模式、最低 Python 和迁移／验证要求。发布前回归核对它与 pyproject.toml、tool_catalog.py 一致。

计划通过官方 contents API、固定 `ref=目标完整SHA` 读取它：响应最大 128 KiB、解码文件最大 64 KiB，验证文件路径、类型、base64、大小及字段结构，并返回文件 SHA-256。目标 main 在此后前进不会改变计划目标。迁移文本是声明数据，不能执行为命令。

目标缺失元数据、格式／schema 不支持或读取失败时保留 unknown／invalid 及具体原因。成功的 SHA／关系查询缓存不充当兼容性证明，兼容性失败不污染该缓存；每次生成计划重新读取固定目标元数据。需要手动迁移、Python 不满足或本进程磁盘身份已经变化时也阻止生成命令。旧版本没有元数据时应人工审阅升级，不绕过检查或凭当前默认值补造目标信息。

旧客户端内的更新工具不会自动获得本节的新逻辑。首次从缺少该能力或检查已损坏的版本升级，应按 README 的手工迁移流程先核对工具模式、停止相关连接和后台操作、备份后快进更新，再用新连接验收；不能声称旧进程已受新协议保护。

installation_control_protocol 和 upgrade_recovery_protocol 声明目标启动锁／恢复执行协议；旧元数据缺省为 0，仍可预览迁移。当前要求安装锁协议 1、恢复执行协议 2，后者包含“验收通过后才开放”。16D 的协议 1 执行器不能识别必需验收声明，因此拒绝自动安装本版本，首次按 README 人工迁移；原来保存的协议 1 事务继续用自己的冻结 runner 恢复，不用新代码替换它。不能凭当前实现补造目标能力。

required_upgrade_checks 可声明 history／sdk／dependencies／handler_runner／full；未知检查名称阻止计划，声明只选择内置检查，不执行元数据中的任意命令。full_verification_required=true 或要求 full 时，必须明确选择 full 计划。已保存计划缺少 verification 时按 quick 处理，不能据此绕过目标要求。

重连后调用 upgrade_report(transaction_dir)，统一读取持久验收依据与当前连接的启动身份。源码、环境、配置／状态路径、完整 SHA、干净身份、工具模式和成功验收均匹配时才返回 client_reload_verified=true；该判断只覆盖当前连接，不改写 journal，也不代表所有客户端、远程连接或真实计算已经验收。单独 CLI `upgrade-report /ABS/TRANSACTION` 只读取本地报告，重载判断保持 false。

日常 update_check 最多两次轻量请求、每次最多 1 MiB；update_plan 最多另发一次有界元数据请求。timeout 作用于每个请求。已有版本检查的结构化失败原因、旧缓存标记和固定提交／快进约束继续有效。
