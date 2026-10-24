# 固定版本升级与恢复

独立执行器支持同一 Linux 主机、同一用户下的官方 main 干净源码安装和专用虚拟环境。源服务须支持安装锁与持久恢复标记，目标元数据须声明兼容协议；普通 wheel 安装、未知协议或手动迁移要求不自动执行。首次从旧版迁移仍按 [README](../README.md#7-更新与旧版本迁移) 人工停机、备份和安装。

当前恢复执行协议为 2，包含必需验收；16D 的协议 1 执行器会拒绝安装本版本，避免略过新要求。尚未结束的旧事务仍使用该事务内保存的冻结 runner，不覆盖恢复文件。

## 保存并审阅计划

从正在使用的 MCP 调用 `update_plan(save_plan=true)`，核对 compatibility、execution_plan.plan 和 review_token。CLI 可使用：

```bash
/ABS/REPO/.venv/bin/hpc-mcp --config /ABS/clusters.toml --state-dir /ABS/state \
  update-plan --configured-tool-profile default --save-plan
```

原客户端显式指定模式时，将 default 换为已核实的 batch／advanced；需要改变目标模式时用 --selected-tool-profile。预览不修改客户端配置。默认 verification="quick"；要运行 full，使用 MCP update_plan(verification="full", save_plan=true) 或 CLI --verification full，重新审阅对应 token。目标声明必须 full 时不能使用 quick 自动执行。

`execution_plan.available=true` 才能使用独立执行器。`execution_plan_path` 指向状态目录中私有的 upgrade-plans/TOKEN.json，固定源码／目标完整 SHA、元数据摘要、官方来源、Python／Git、控制目录、已知配置／状态范围和目标工具模式。新增使用范围或配置变化后重新生成计划。只有 active_sync／active_coordinator 等待收尾时，顶层 ok 可能为 false 而独立计划仍可用；其他阻止原因必须先解决。

## 预检与执行

```bash
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade apply \
  --plan /ABS/state/upgrade-plans/TOKEN.json --dry-run \
  --backup-dir /ABS/BACKUPS/upgrade-001
# 用户审阅精确计划后，记录确认依据再执行：
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade apply \
  --plan /ABS/state/upgrade-plans/TOKEN.json \
  --backup-dir /ABS/BACKUPS/upgrade-001 \
  --review-token TOKEN --confirmation-note '用户已确认本次固定版本更新' \
  --wait-seconds 300
```

dry-run 检查绑定、占用和备份空间估算，不创建备份、门禁或改动安装；会读取本地协调登记。实际执行前关闭相关 MCP 连接，或在执行器创建 draining 门禁后关闭。协调器正常收尾，已有同步等待结束；不会终止客户端进程、取消远程作业或重交任务。超时保留事务，收尾后 resume。--wait-seconds 范围为 0–86400。

备份目录必须全新、在源码／环境／控制／状态／配置范围外；默认是 checkout 同级 backups/upgrade-随机ID。请放在持久磁盘，不放临时目录。执行器复制为该目录内的独立标准库程序，再移交执行，避免 Git／pip 替换自身。该副本采用只读文件和摘要核验，不是对同一系统用户的防篡改认证。

独占窗口内重新核验范围，然后备份完整虚拟环境、状态、配置、SQLite 一致性副本、依赖清单和旧提交 Git bundle。备份复制文件而不创建可写硬链接，包含敏感本地数据，应保留私有权限。符号链接保持原样，其目录外目标不另行复制；恢复依赖原系统 Python 等基础环境仍可用。固定 fetch → 祖先核验 → ff-only → 使用目标 requirements-mcp.lock 安装；main 后续前进不改变目标。Git／pip 子进程继承独占锁，独立看护进程在执行器退出后终止并回收仍在运行的命令。

## 查看、继续、放弃与回退

JSON 结果提供 backup_dir／journal。按该目录的实际绝对路径执行：

```bash
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade status --transaction /ABS/BACKUPS/upgrade-001
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade resume --transaction /ABS/BACKUPS/upgrade-001
# 仅安装尚未改动时放弃：
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade abort --transaction /ABS/BACKUPS/upgrade-001
# 完整备份已完成后，明确恢复代码和虚拟环境：
/ABS/REPO/.venv/bin/python -m hpc_mcp.upgrade rollback --transaction /ABS/BACKUPS/upgrade-001
```

源码或虚拟环境已经损坏时，用仍可用的系统 Python 3.11+ 直接运行保存的入口，无须导入安装中的包：

```bash
/usr/bin/python3 -I -S /ABS/BACKUPS/upgrade-001/runner/run.py \
  resume --transaction /ABS/BACKUPS/upgrade-001
```

resume 继续记录中的 apply 或 rollback；失败时不自动回退。源码／环境／状态中的 .hpc-mcp-upgrade.json 与持久 journal 阻止半完成安装启动，即使临时 IPC 目录丢失仍有效。不要手工删除标记或用协调门禁的 reopen 绕过恢复。已有进程／数据库记录不明、备份改变或本地代码被修改时停止，检查私有日志；不按超时接管。

rollback 先备份当前配置和任务状态，只恢复代码和虚拟环境，**不会将旧历史或旧配置覆盖回去**。恢复前的环境、部分备份和部分恢复副本均保留供核查，不自动清理。恢复本身中断后也可 resume。需要恢复业务数据时，另行审阅备份和新增事件，不能以代码回退代替数据恢复决策。

## 完成的含义

默认 quick 在独占窗口内检查：

- 固定提交与干净工作区、pip check、验收前后真实配置／状态文件保持不变。
- 独立 checkout 和环境副本上的受保护 CLI 帮助／版本、新进程完整 SHA。
- 备份配置加载、应用版本／依赖内容／集群绑定，仅读取与哈希 handler，不执行它。
- 官方 SDK auto／legacy 握手、选定工具模式、动态 handler 工具发现与历史读取。
- 历史先用 SQLite 一致性副本核验，再允许在副本初始化；逐表比对原有列的完整行内容，允许新增表／列，原有行被改写或删除则失败。初始化不会写真实历史。
- 有活跃应用时核验原有 isolated 运行能力；没有应用可说明原因后跳过。已有 trusted 设置保留并如实报告；目标明确要求隔离时不能跳过或降级。

full 额外在独立副本上运行目标的整个 unittest tests/，记录测试总数、失败／错误／跳过数量和跳过项。目标缺少测试、没有执行任何测试或回归失败均不能通过。full 会执行仓库测试代码；不会因选择 quick 自动扩大到 full。

report.json 位于 verification-N/ 下，逐项列出 passed／failed／skipped、是否必需、耗时及私有日志路径。副本会额外占用环境和状态大小的磁盘空间，预检容量不足即停止；副本和失败记录保留，不自动清理。独立副本用于避免验收初始化改写任务数据，不替代 handler 的系统隔离边界。

执行器的 installation_complete=true 表示本地安装和所选验收已完成，client_reload_verified 仍为 false。用原来的绝对配置／状态路径和审阅后的工具模式重连，调用 `upgrade_report(transaction_dir="/ABS/BACKUPS/upgrade-001")`，当前连接的启动 SHA、环境、配置／状态路径和模式全部匹配才确认重载；逐个核对其他客户端。CLI `hpc-mcp upgrade-report /ABS/BACKUPS/upgrade-001` 只读取本地报告，不确认 MCP 重载。

监控仍需明确授权恢复；不自动启用协调器或清理策略。报告将 cluster_read_only 与 real_computation 分别标为 skipped 并说明原因。需要时另行调用 cluster_check 做只读联网核验；真实计算先授权，不能把 quick／full 通过等同于高斯或 VASP 计算正确。

测试：`PYTHONPATH=src:tests .venv/bin/python -m unittest test_upgrade_executor test_upgrade_acceptance -v`。测试使用临时 Git／虚拟环境和本地命令替身，不联网安装依赖或操作真实集群。
