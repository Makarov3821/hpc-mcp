# 安装使用登记与维护门禁

Phase 16C 提供同一 Linux 主机、同一系统用户下的协作协议，协调安装源码、共享 Python 环境和任务状态的使用。它不是身份认证或跨主机分布式锁。[独立执行器](UPGRADE_EXECUTOR.md) 已实现备份、安装、恢复以及 quick／full 分级验收。

## 正常运行

`hpc-mcp`、`python -m hpc_mcp`、旧的 `hpc_mcp.cli:main` console 入口、协调器和同步 worker 都先取得使用锁，再加载业务模块／初始化数据库。普通 CLI 也参与登记，包括可能初始化表结构的查询命令。新安装的 console 入口为 `hpc_mcp.bootstrap:main`；旧 editable 包装器指向 cli.main 时仍进入同一保护入口。

每个进程持有自己的私有锁，以及源码、Python 环境和状态路径的共享锁，直到退出。同一安装的多个客户端／状态目录可以共存；不同安装同时使用同一个规范化状态路径时拒绝启动。共享同一个 Python 环境的不同 checkout 也属于相关安装，因为依赖更新会同时影响它们。

登记包括规范化安装／环境／配置／状态路径、入口类型、PID、启动时钟、boot ID、PID namespace、可执行文件 inode 和完整启动参数的摘要。不会在状态响应中回显原始 argv 或环境变量。PID、时间或心跳不能单独证明进程已结束：只有私有内核锁释放才清除陈旧登记。锁还在而身份无法核实时保留为 unknown，并阻止独占进入。

MCP `installation_status` 返回已登记用户、旧／未知进程、门禁阶段、阻止原因和 ready_for_exclusive；不返回维护 token，也不发送信号。`server_version.installation_lock_enforced` 和 settings_get.version 表明当前进程是否经过保护入口。直接嵌入业务类的 Python 调用不自动获得该保证；应在导入业务模块前使用 installation_guard.using。

## 控制目录

默认使用本机临时目录下私有的 `hpc-mcp-runtime-UID/`。可在启动配置中设置绝对的 `HPC_MCP_CONTROL_DIR`，指向同主机上统一使用的私有目录。该目录及子目录必须由当前用户拥有、权限为 0700，记录／锁文件为私有普通文件；拒绝符号链接等不安全对象。

所有共享安装／状态的客户端和外部维护命令必须使用同一控制目录。MCP 启动环境不会自动传给 agent 的 shell；update_plan.coordination.admin_argv_prefix 会携带已观察到的控制目录，外部执行时应保留。不要将控制目录放进源码、虚拟环境或任务状态目录，也不要通过清理缓存删除正在使用的控制目录或锁文件。目录中的运行登记不替代任务历史或升级备份。

协议固定限制为每条 JSON 记录最多 64 KiB、同时登记最多 2048 项，每个安装的环境／状态／配置路径索引各最多 64 项。达到限制时停止并要求检查，不通过超时或删除活跃登记腾出位置；只有已经消失且没有活跃声明的路径会从目录索引中整理，不删除任何任务数据。

默认临时目录不保证跨系统重启保存，不能只凭本节 IPC 协议保证半完成安装可恢复。需要持久门禁时可统一指定私有持久目录；16D 另有持久升级日志和源码／环境／状态启动标记，即使 IPC 丢失也会拒绝加载业务模块。共享 NFS 安装涉及其他主机、容器看不到相关进程、或各客户端控制目录不一致时，不能声称已经排除所有占用，应停止自动维护并人工核实。

## 独立维护入口

该模块只依赖标准库，不加载 MCP、应用业务或初始化任务数据库。以下是协调命令，不是安装命令；先保存 begin 返回的 token，status 不会再次显示它。

```bash
# 使用与服务相同的 Python 和控制目录，路径均替换为实际绝对路径。
/ABS/REPO/.venv/bin/python -m hpc_mcp.installation_guard \
  --control-dir /ABS/CONTROL --state-dir /ABS/STATE begin --reason 'User-approved upgrade'
/ABS/REPO/.venv/bin/python -m hpc_mcp.installation_guard \
  --control-dir /ABS/CONTROL status
# 尚未进入独占窗口、决定放弃升级时：
/ABS/REPO/.venv/bin/python -m hpc_mcp.installation_guard \
  --control-dir /ABS/CONTROL cancel --token TOKEN
```

还可显式指定 --installation、--environment 来检查确定的范围；不根据这些参数推测进程实际使用的代码。状态会包含已知的配置／状态目录，begin 的 --state-dir 可补充本次已确认的状态范围；不扫描用户磁盘寻找其他安装。

begin 在短控制锁内固定范围并创建 draining 门禁：

1. 新服务连接、普通 CLI 和新的后台工作被拒绝；已有 MCP 连接拒绝新业务修改，保留只读诊断与 monitor_stop。
2. 协调器不再推进新任务，完成有界的当前步骤后写 stopped；远程调度作业继续计算。
3. 已经预约的子进程通过匹配的继承锁完成交接；已经启动的同步可以结束。新 worker 不能用伪造环境变量绕过门禁。
4. draining 时可在门禁已经固定的环境／状态路径中，新开 monitor-stop、monitor-status、sync-operation 和版本／帮助 CLI 完成收尾。这些进程也持有共享锁，独占窗口必须等它们退出；不允许借诊断入口引入未审阅的新状态目录，范围不全时应先取消未进入独占的门禁、补充路径后重新创建。
5. 关闭相关 MCP 连接；复核所有使用者、旧／未知进程、SQLite 协调器状态和 queued／running 同步。记录不明、数据库不可读或仍有内核锁均阻止独占进入。

ready_for_exclusive 是当次预览，不是长期通行证。InstallationControl.exclusive(token) 会在同一控制锁内再次核验，并取得源码、相关环境和状态的独占内核锁。保留该上下文直到整个维护窗口结束；不要把“查询 ready”当成已经持有独占锁后直接运行 Git／pip。16D 执行器在此窗口中完成固定计划；本节管理命令自身只协调门禁，不执行升级。

## 退出、崩溃与旧进程

| 情况 | 行为 |
| --- | --- |
| 正常用户进程退出 | 释放内核锁并删除自身登记；缺失路径的闲置目录索引可整理，不删除任务数据 |
| 用户进程被杀死 | 后续检查根据私有锁已释放清除陈旧登记，不按年龄接管活进程 |
| 独占上下文成功返回 | 门禁保持 awaiting_reopen，普通启动仍被拒绝 |
| 独占上下文抛异常 | 门禁保留 recovery_required |
| 独占维护进程崩溃 | 内核锁释放，但 exclusive 门禁不自动消失 |

未进入独占窗口时才允许 cancel。进入后需要显式 recover --token TOKEN --note '检查依据'，重新取得独占保护、完成检查，再用 reopen --token TOKEN --note '验证依据' 开放。活维护者仍持锁时不能 recover；旧 token 不能清除新门禁。recover 不恢复代码、依赖或数据库，reopen 只表示用户明确重开协调门禁，返回 upgrade_verified=false，不宣称升级已验收。失败过的窗口不能借 recover→cancel 跳过重开检查。

旧进程没有新锁。维护检查只读取本地 /proc 中同用户的相关入口、准确参数／环境来源和进程身份，不使用宽泛 pkill，不执行旧脚本。发现相关未登记进程或无法确定来源的 HPC 进程时阻止进入；首次升级需人工关闭并复核旧连接，不能宣称旧版本已经受新锁保护。读取环境仅用于核对模块来源，不回显环境内容，也不以 venv 目录名猜测 editable 源码位置。

## 验证

```bash
PYTHONPATH=src:tests .venv/bin/python -m unittest test_installation_guard -v
```

测试使用临时仓库／环境与本地子进程，覆盖多客户端、路径别名、共享环境／状态冲突、锁继承、启动前拒绝、PID 证据、崩溃／异常恢复、旧进程、数据库阻止及真实 modern／legacy MCP 修改拒绝和历史保留。真实 SDK 和 Linux 隔离检查应在支持这些系统调用的环境运行。
