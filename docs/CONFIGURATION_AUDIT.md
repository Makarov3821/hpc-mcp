# HPC MCP 默认值审查

审查基线为 `386dc8b`。本次扫描覆盖 `src/hpc_mcp/` 下全部 65 个 Python 模块，另核对 CLI、MCP 工具签名、应用示例及其生成器。下文保留改造前的行为和设计建议。当前实现和读写入口见 [README 配置说明](../README.md#修改默认值与生效时间)与[批次限额](BATCH.md#提交限额)。可使用 `hpc-mcp config-template` 查阅实际支持的配置段和内置默认值。

## 提交一个批次，实际会遇到哪些限制

| 现有字段 | 内置值 | 生效位置与含义 |
|---|---:|---|
| `submissions_per_minute` | 10 | 每个 workflow 单独记录最近 60 秒的提交尝试。先记录预留，再调用提交，失败也可能占用额度。 |
| `max_submissions_per_tick` | 1 | 一次推进最多发起的提交数。前台 `batch_start` 先推进一轮，后续通过 `batch_advance` 推进。 |
| `max_in_flight` | 2 | 每个 workflow 的在途数。排队、运行、上传中和回执不确定的作业均可能占位。 |
| `poll_interval_seconds` | 60 秒 | 同一 workflow 两轮推进之间的最短间隔。提前调用前台推进也会延后；后台模式还受协调器自身调度影响。 |
| 批次任务总数 | 500 | 规划时检验任务清单长度，workflow 还有独立校验。现有 `limits` 不能改它。请求本身另限 1 MiB，冻结计划另限 4 MiB。 |

前三个字段目前各接受 1–500，间隔接受 5–86400 秒。CLI 的 `batch-plan --limits` 接收 JSON；MCP 的 `batch_plan(limits=…)` 接收对象。它们调用同一个规划服务。每个普通批次有自己的 workflow，两批同时运行时各自计数。把同一套默认值配置给整个集群，也不会产生跨批次的共享计数器。

用两项临时脚本任务运行 CLI，只创建计划。传入 `{"submissions_per_minute":20,"max_submissions_per_tick":20,"max_in_flight":88,"poll_interval_seconds":30}`，冻结计划中的四项与输入一致。只传 `{"max_in_flight":12}`，冻结结果为每分钟 10、每轮 1、在途 12、间隔 60 秒。按第一组设置，一轮最多尝试 20 项。如果这一轮用完 20 个名额，30 秒后即使可以再推进，仍需等滚动窗口腾出额度。

实现依据见 [批次规划和重放](../src/hpc_mcp/batch.py)、[workflow 限额校验与下次推进时间](../src/hpc_mcp/workflow.py)、[提交预留、计数和恢复](../src/hpc_mcp/workflow_engine.py)。

## 哪些默认值应当开放

| 范围 | 当前行为 | 建议 |
|---|---|---|
| 批次提交 | 四个常用字段只能随请求传入。默认每轮 1 项且至少隔 60 秒，通常先碰到这两个限制。 | **优先**增加全局与按集群的逐字段默认值。保留四个单批次覆盖字段及原有零配置行为。在计划摘要直接返回最终四项。 |
| 单批任务总数 | 500 同时出现在 batch、workflow 和若干全量取回、校验路径。当前计划按整体序列化和校验。 | 新增独立的 `max_tasks_per_batch` 规划设置，第一版可在 1–500 之间调整。若实际需求是一次提交超过 500 项，应同时改 workflow 校验、批量操作分页和计划大小处理，再提高支持上限。 |
| 高级 workflow | `max_status_commands=20`、`max_status_jobs=50`、`max_submit_attempts=3`、`max_handoff_bytes=1 GiB` 同属 `WorkflowLimits`。交接大小用于依赖任务间的文件传递。 | 查询预算和重试上限提供高级默认值，交接预算放在依赖工作流部分；普通独立任务的配置示例只需展示四个常用字段。独立 workflow 可包含多个集群的 run，建议走全局默认和显式覆盖，避免按第一个 run 选择集群。 |
| 后台监控和自动回传 | `MonitorSettings` 有轮询、重试起始与最大间隔、同步尝试次数、查询并发、每轮作业数与命令数、同步数、合并查询、清理间隔、通知保留条数。可显式传设置，省略时相关入口可复用持久化的运行设置。`examples/monitor/settings.json` 是示例。 | 用一节配置给新启动的协调器提供默认值，显式参数按字段覆盖。已有协调器继续使用正在运行的设置并报告差异。协调器的查询总预算与单个 workflow 预算保留各自作用域，后台推进时按剩余额度执行。工作流查询目前会重新构造 `MonitorSettings`，要让实际查询并发和合并查询选项也能继承。 |
| 独立作业生命周期 | 协调器另有“每轮最多发起一次独立生命周期提交”的逻辑，`max_sync_operations` 则限制监控引擎发起的自动同步。 | 独立生命周期有提高吞吐需求时，可开放其每轮提交数并标注作用域。手动同步和自动同步的并发约束分别说明，避免把监控参数展示成整台机器的硬上限。 |
| 应用与脚本资源 | Gaussian 示例默认 `queue="Gaussian"`、`cpus=28`；VASP 示例默认 `queue="xppn2"`、`nodes=4`、`cores_per_node=28`。已注册应用从 manifest 补默认值，可通过任务的 `parameters` 覆盖。结构化脚本生成另有 `Resources`，历史模板也有自己的参数定义。 | 给注册应用加“集群 × 应用”的默认参数，经过该版本 manifest 校验，再与显式任务参数合并。qg16、qvasp 和后续插件共享这一入口。对结构化脚本，可设置集群常用的 `queue/account/time_minutes` 等；节点、核数等只在对应资源语义下生效。用户自带的提交脚本按原内容处理。 |
| 输入、回传与传输 | 集群 TOML 已支持 SSH/传输超时、输入排除、缓存、输出筛选、回传布局、覆盖策略、校验、压缩、断点续传、输入及输出大小和磁盘预留。handler runner 另有本地执行配置和输入预算，默认 64 MiB；集群上传输入默认 1 GiB。 | 把现有集群键原样纳入统一文件；runner 数值预算也由同一文件提供。列明各项来源和生效阶段，特别是应用准备可能先碰到 runner 的输入上限。同步计划预览继续显示本次实际选择的文件范围和预算。 |
| 存储与历史 | 单 run 缓存及存储清理默认 1 天，输入缓存清理默认 1 天、10 GiB，维护入口默认 7 天；历史事件归档默认 1 天。适用对象不同。 | 让常用的保留时长与容量成为维护默认值，按对象命名。把“哪一批数据达到清理条件”与“是否运行清理、对哪些对象应用”分开。 |
| 集群探测与诊断 | 已配置集群的探测若省略 timeout，探测入口仍传入 30 秒，可以覆盖集群已有的 `command_timeout`。脚本检查、日志读取、分页和更新检查已有单次参数。 | 对已配置集群的探测优先继承 `command_timeout`；初次探测没有集群信息时保留兜底。日志行数、分页大小、更新请求超时等同时提供持久默认值和单次覆盖。 |

实现依据见 [集群配置与写回](../src/hpc_mcp/config.py)、[协调器](../src/hpc_mcp/coordinator.py)、[监控设置](../src/hpc_mcp/monitor.py)、[监控查询](../src/hpc_mcp/monitor_queries.py)、[应用参数与绑定](../src/hpc_mcp/applications.py)、[结构化脚本](../src/hpc_mcp/scripts.py)、[handler runner](../src/hpc_mcp/handler_runner.py)、[存储](../src/hpc_mcp/storage.py)、[维护](../src/hpc_mcp/maintenance.py)、[集群探测](../src/hpc_mcp/cluster_probe.py)。

## 哪些设置可以精简

| 项目 | 建议处理 |
|---|---|
| 普通 batch 的 `auto_submit`、`auto_sync` | 该入口要求两项均为 true，传 false 会报错。从普通批次的可选设置列表和示例移除；兼容旧请求中的 true，保留冻结计划中的授权记录。底层手动和仅监控流程仍使用这两个字段。 |
| 自动同步的 `stable_only` | 自动路径固定要求 true，从该路径的常规输入说明中移除。手动同步仍能选择稳定性要求，旧授权仍可核对。 |
| 设置发现接口里的手写副本和能力标志 | `settings_get` 直接写入了批次 500 项、1/4 MiB、生命周期每轮 1 项等数字，又同时返回 `arrays=false`、`packing=false`、执行器是否实现等说明。数值从实际校验和解析逻辑生成。功能支持情况归入只读能力说明，保留旧响应字段过渡。当前工作流默认值也应在 batch 入口直接可见。 |
| 旧 profile 的 `is_default` | 当前模块用它读取旧数据库记录；注册应用按集群绑定和版本选择。保留历史展示，不把旧表重新引入为应用参数默认值来源。 |
| 前台与后台说明 | [接口参考](REFERENCE.md) 仍写 `start_monitor=true`；新建批次实际默认前台，和[批次文档](BATCH.md)一致。应统一说明；后台选项继续保留，供明确需要离线推进的批次使用。 |

## 补充扫描：容易在作业中途才遇到的值

“现有入口”标明今天能在哪里改。写着“固定”的项需要接入解析器或调整实现，单改 TOML 目前没有效果。

| 环节 | 当前实际值与触发条件 | 现有入口 | 建议放置或处理 |
|---|---|---|---|
| 注册应用的结果校验 | 有 validation 规则时，在线校验把单文件和总下载预算都设为 2 MiB。本地校验也只接受 2 MiB，失败标记查全文，成功标记只查解码后末尾 8192 个字符。放宽集群下载上限无效。 | 固定；manifest 能指定日志和标记 | `validation` 或应用覆盖中设日志预算、成功标记尾窗；改为流式查标记和验哈希，在线与已下载两条路径使用同一规则。超过预算应报告“无法校验”的原因。[实现](../src/hpc_mcp/applications.py) |
| Gaussian 专用接口 | 输入卡检查限 4 MiB。独立结果分析器对已同步日志流式读全文，`max_bytes` 默认 1 MiB，可选 1 KiB–16 MiB，限制保留的标记文本。 | 卡大小固定，标记预算可按调用传 | `applications.gaussian.inspection` 分别命名这两项，与通用插件校验分开。[实现](../src/hpc_mcp/gaussian.py) |
| VASP 目录输入、handler 准备 | 在默认隔离模式中，runner 先复制所选输入目录（应用排除规则后），这时 handler 尚未返回最终的 `input_files`。默认输入 64 MiB，每次复制最多 8192 项，目录也计数。旧 WAVECAR 等文件即使不打算提交也可能耗尽快照预算。 | 字节预算在 runner 设置；条目数固定 | `runner` 中提供输入字节和条目预算；对能预先声明输入的插件，支持复制前按明确清单选择。预览应区分准备快照与最终上传大小。[实现](../src/hpc_mcp/handler_runner.py) |
| runner 其他资源 | 内存 256 MiB、staging 64 MiB、依赖 32 MiB、超时 30 秒、协议输出 256 KiB。超时和输出分别取 runner 设置与 manifest 限额的较小值。 | runner 配置／manifest | 在 `runner` 汇总数值，展示申请值、两层限额与实际值。切换 trusted 模式沿用现有授权。[实现](../src/hpc_mcp/handler_runner.py) |
| 提交与任务依赖 | 单个提交脚本文本限 1 MiB，单 run 计划限 4 MiB，workflow 另验 4 MiB。每个 workflow 最多 1000 条依赖，每条边最多 64 个文件映射。文件交接另受 `max_handoff_bytes` 和目标 run 输入预算限制。 | 大小、边数、映射数固定；交接字节可按 workflow 传 | `planning` 和 `workflow` 提供分层容量设置。报错指出触发的是脚本、单 run、workflow 还是整批。[单 run](../src/hpc_mcp/submission.py) · [依赖](../src/hpc_mcp/workflow.py) |
| SSH 与结果同步 | SSH 和 rsync 共用 `ConnectionAttempts=1`、`ServerAliveInterval=5` 秒、`ServerAliveCountMax=2`。rsync 预览清单还受 `ssh_output_limit`（默认 1 MiB）限制。回传检查本地可用空间要容得下所选文件的两倍再加预留（默认 256 MiB）；异步 worker 超过 30 秒未登记 PID，查询进度时会判为中断。 | SSH 三项、worker 宽限固定；输出上限与预留在集群配置 | 集群可设连接重试与保活，`sync` 可设 worker 启动宽限。预览要列出清单字节上限与磁盘需求；两倍空间来自续传时新旧文件共存，作为计算公式展示。[SSH](../src/hpc_mcp/ssh.py) · [预览](../src/hpc_mcp/sync_support.py) · [worker](../src/hpc_mcp/operations.py) |
| 应用适配、安装和脚本检查 | 适配时源文件最多 32 个、共 2 MiB；安装包最多 128 文件、共 2 MiB。manifest 最多绑定 32 个集群、32 个依赖。脚本检查默认 256 KiB、上限 1 MiB，远程检查还校验 base64 展开后能否装进 SSH 输出预算。Python 静态分析限 20000 个 AST 节点，部分结果分类只返回前 256 项。 | 脚本读取预算可按调用传；其余所列容量固定 | 在 `setup`、`inspection`、`runner` 暴露业务容量、返回的截断信息和有效上限。调高安装包大小时，runner 内部复制插件的 2 MiB 上限也要同步。[适配](../src/hpc_mcp/setup_workflows.py) · [应用](../src/hpc_mcp/applications.py) · [脚本检查](../src/hpc_mcp/script_inspection.py) · [Python 检查](../src/hpc_mcp/python_inspection.py) |
| 探测和环境初始化 | module 列表默认读取 32 KiB（1–256 KiB）；默认探测 module、不查队列详情，最多探测 64 条路径。集群设置流程里，探测证据默认 3600 秒有效（30–86400 秒）。结构化环境配置最多 128 步，单个 module_load 最多 32 个模块。 | module、队列、超时、证据有效期可按调用传；数量上限固定 | `probe` 和 `scripts.environment`；在执行远程探测前核对路径数和预算。[探测](../src/hpc_mcp/cluster_probe.py) · [设置流程](../src/hpc_mcp/setup_workflows.py) · [环境](../src/hpc_mcp/environment_setup.py) |
| qg16、qvasp 的站点差异 | qg16 的版本到安装根目录映射、默认 scratch 根目录直接写在 handler 中；qvasp 的 `bin_dir` 可传，但 MPI 初始化路径、HDF5 库目录、队列 `xp40mc12` 对可执行文件后缀的例外仍直接写在代码中。 | 部分 manifest 参数可传，剩余站点选择固定 | 在 `clusters.<名称>.applications.<应用>` 提供经插件声明和校验的站点参数。同步改示例生成器，否则下次重新生成会覆盖修改。当前已声明的 Gaussian 9 个、VASP 13 个参数应全部能设默认值，含 VASP 输入和输出清单。[Gaussian](../examples/applications/gaussian/handler.py) · [VASP](../examples/applications/vasp/handler.py) · [生成器](../tools/build_application_examples.py) |
| 通用脚本、容器、scratch | 生成脚本文件名默认 `hpc-mcp-job.sh`。指定容器后 runtime 默认 apptainer，挂载默认只读；指定 scratch 后变量名默认 TMPDIR、退出清理默认为 true。未指定容器、launcher 或 scratch 时不会自动启用。 | 已有模板／每次传 spec | `scripts` 提供常用名称和结构化选项；只在用户选用对应功能时合并。环境、路径、挂载方式和资源进入最终脚本预览。[模板](../src/hpc_mcp/templates.py) · [执行](../src/hpc_mcp/execution.py) |
| 结果释放与维护 | 必要、可选输出各限 256 条；每种必要模式的最低匹配数默认 1，可设至 50000。维护扫描每个候选目录树最多 50000 项，单页默认 100、最多 500；维护计划、保留释放和对账预览均有 1 小时有效期。远程登记一请求最多 500 个 run，每个任务最多 1000 个不同 holder。 | 匹配数、分页可按调用传；上述容量和计划时效多为固定值 | `finalization`、`maintenance`、`retention` 分开列容量和时效；远程端与本地端必须使用一致的请求上限。匹配数表示特定结果要求，保留计划对该值的确认。[收尾](../src/hpc_mcp/finalization.py) · [维护](../src/hpc_mcp/maintenance.py) · [保留](../src/hpc_mcp/retention.py) · [远程登记](../src/hpc_mcp/registry_remote.py) |
| 日志、历史、用量 | 日志默认 stdout 最后 100 行，最高 1000 行。普通列表常见默认 50、事件 100、用量报告 500（最高 5000）；单次用量查询默认刷新。每 run 保留 1000 条遥测；事件详情超过 64 KiB 时列表只给摘要，事件页限 1 MiB；详情单次 16384 字符；归档每次至多 1000 条、16 MiB。 | 读取偏好可按调用传；保留、折叠与字节上限多为固定值 | `display`、`history`、`accounting`。持久化默认页长、日志行数、是否刷新、保留量和归档预算，分页游标仍由读取者传入。[作业日志](../src/hpc_mcp/jobs.py) · [事件](../src/hpc_mcp/history.py) · [归档](../src/hpc_mcp/history_archives.py) · [用量](../src/hpc_mcp/accounting.py) |
| 更新、升级与启动 | 更新缓存默认 24 小时、HTTP 超时 10 秒，升级验证默认 quick；执行器等待默认 300 秒、磁盘预留 64 MiB，依赖安装 900 秒，验收探针 120 秒、全量回归 1800 秒。MCP 工具集默认为 batch，新批次默认为前台。 | 部分有 CLI/MCP 参数，阶段超时多为固定值 | `updates`、`upgrade`、`server`。用户可持久选择等待时间、验证强度和工具集；给后台批次保留显式覆盖，保持前台开箱默认。[更新](../src/hpc_mcp/updates.py) · [执行器](../src/hpc_mcp/upgrade_execute.py) · [验收](../src/hpc_mcp/upgrade_acceptance.py) |

协议标识、哈希算法、回执真实性、文件路径边界和显式批准属于正确性规则。用户能调整的运行预算应有键名、单位、作用范围与生效时间。仍有实现上限时，在设置查询中显示该上限；预览能计算的需求当场核对，远程结果大小等事前未知的需求标为未知。每次实际删除、批准、撤销或释放的对象继续由具体操作指定。

验证方式：用临时日志和已完成同步的模拟记录直接调用本地插件校验器，2 MiB 加 1 字节触发了 `application log exceeds validation budget`。Gaussian 大日志流式分析、同步预览限额的两个离线测试通过。注册插件完整流程的测试在准备阶段因本机隔离能力探测失败而中止，未走到日志校验。

## 文件怎么设计

只读一份用户选定的 `config.toml`。保留 `--config`、`HPC_MCP_CONFIG` 显式选路径；迁移期为已有安装兼容原 `clusters.toml`。当新旧文件同时存在，默认选择新文件并在诊断中显示实际路径，避免读取或写入两个活动配置源。未写字段使用内置值。

* 全局段放可继承的默认值。`[clusters.<名称>]` 保留集群连接字段，可包含该集群专用的子表。CLI、MCP、前台推进、协调器与同步子进程共用同一选择逻辑；协调器仍然按需启动。
* 现有 `load_config` 只接受 `clusters` 顶层；`ConfigManager.set` 会重建集群文件。新读写器须只更新指定键，保留其他段、用户注释和并发修改。更新现有集群时，解析出的连接对象和运行偏好要分别计算摘要，避免调整批次频率触发已有应用重新绑定。[读写器](../src/hpc_mcp/config.py)
* 当前安装控制也以 `clusters.toml` 为默认文件名；普通快照和隔离 handler 的默认排除规则均含该旧文件名。迁移应把实际选中的配置文件路径排除在输入包之外，并贯通安装控制、升级备份及恢复。[安装控制](../src/hpc_mcp/installation_guard.py) · [handler 快照](../src/hpc_mcp/handler_runner.py)
* 将已有 runner 数值设置与协调器运行设置迁移到同一用户配置入口，写明迁移来源和优先级。已确认作业的冻结值、后台运行状态、插件版本以及外部审批凭据仍各有其存储职责。允许用户从同一配置选择审批策略的引用，沿用已有信任与确认机制。

以下是提案示例，取用户给出的四个数演示单个集群的偏好。缺少文件或字段时沿用现行内置默认。

```toml
[clusters.lab]
ssh_host = "lab-login"
scheduler = "lsf"
work_root = "/shared/jobs"

[clusters.lab.batch.limits]
submissions_per_minute = 20
max_submissions_per_tick = 20
max_in_flight = 88
poll_interval_seconds = 30

[clusters.lab.applications.vasp.parameters]
nodes = 4
cores_per_node = 28
```

1. 新建批次逐字段按 **显式调用值 > 集群默认 > 全局默认 > 内置默认** 解析。全局批次字段放在同一文件的 `[batch.limits]`。例如只传 `{"max_in_flight":12}`，在示例集群应得到每分钟 20、每轮 20、在途 12、间隔 30 秒。四项只是用户偏好，现有类型与范围校验继续适用。文件有拼写错误或非法值时指出路径和字段。
2. MCP、CLI 和 `settings_get(cluster)` 共用解析器；设置查询展示有效值、文件位置、字段来源、支持范围与生效时机。提供由同一 schema 生成的完整注释模板和本地配置校验入口；每项只定义一次，以免工具签名或 argparse 的默认值盖过用户设置。预览和确认绑定本批实际参数。应用参数由 manifest 提供兜底，经过集群应用默认和任务显式参数覆盖，最终按当前插件 schema 校验。
3. 有效值冻结在新计划里。相同 `request_key` 恢复时，省略的字段使用首次冻结值；如果显式传入与原计划不同的值，沿用冲突处理。更改文件只影响新计划；兼容旧计划、旧确认摘要、历史运行和正在工作的协调器。
4. 首轮先做四项常用提交参数、配置发现、CLI/MCP 一致性和重放测试；随后接入监控及应用资源偏好，再单独处理调高容量上限和维护默认值。
