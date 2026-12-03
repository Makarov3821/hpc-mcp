# Agent 接口与设置参考

MCP 字典工具同时提供 JSON 文本内容及 `structuredContent` 对象，方便 agent 与程序客户端消费；工具通过 `tools/list` 暴露参数 schema，默认计算入口统一为 batch，注册应用参数由 application_get 发现。advanced 模式额外暴露专属应用工具，数量随注册表变化。协议验证见 `tests/test_stdio.py`，需要安装官方 MCP extra；验证只操作临时配置、快照、模板和历史，不访问集群。

## 工具模式与统一计算入口

默认额外提供 local_cache_cleanup、cluster_work_cleanup，完整参数见 [MAINTENANCE.md](MAINTENANCE.md)。dry_run=true 预览返回 review_token；确认后 dry_run=false、review_token、confirmation_note 执行原范围。默认 older_than_seconds=604800、include_failed=false、limit=100、offset=0，支持 cluster／project_root／run_ids；本地另有 categories／max_input_cache_bytes。维护批准独立于作业计划，strict 模式需要对应签名，不自动安装定时任务。

默认 `serve`／`serve --tool-profile batch`：单个或多个任务统一走 batch_plan、batch_start、batch_advance；batch_status 查本地，batch_refresh 查调度器，管理控制为 batch_pause／resume／review。默认支持 job_status 和异步同步的预览、启动及查询。单任务准备／授权／提交、阻塞式 job_sync、模板提交、高级 workflow、旧 profile 读取与手动作业清理仅在 `serve --tool-profile advanced` 暴露；下面列出的完整参考包含这些高级接口，CLI 始终保留。切换需要重启连接，不迁移状态或重交任务。

安装／集群接入／脚本适配、application_list/get、历史、取消、日志、回执恢复、用量及全局监控仍默认可用。settings_get.tool_catalog 提供精确隐藏列表；不自动切换高级模式。默认隐藏工具不仅不显示，tools/call 也不可调用；已有后台服务直接复用核心模块，不受目录曝光影响。

## 接入／适配流程基础设施

正常收尾通过 automation.release_policy 固定必要／可选输出、策略和无应用检查时的明确限制，随批次／任务计划一次批准；retention_finalize(run_ids) 只重新核验已有规则，不授予权限或删除数据。后台自动推进，batch_status 提供缓存的 finalization／cleanup_ready；实际删除仍复核。详见 [正常收尾](FINALIZATION.md)。

默认另提供 cluster_registry_probe、retention_status、retention_hold、retention_release、cluster_registry_reconcile。新提交自动保留，释放需精确计划和确认；全部声明释放后才能远程清理。节点冲突阻止删除，第二节点不打开数据库；解除冲突需独立确认。参数与 CLI 见 [跨 agent 保留登记](RETENTION.md)。

setup_flow 与计算 workflow 分开，资料位于 state/onboarding/<flow_id>/workspace。详见 [流程工作区指南](SETUP_FLOWS.md)。Phase 9A 固定目录与历史，9B 已接入业务步骤、冻结确认与独立审阅循环。

| 工具 | 参数／行为 |
| --- | --- |
| setup_flow_create | kind,request_key,label=""；幂等创建 cluster_setup 或 application_adaptation，返回 workspace |
| setup_flow_get / setup_flow_resume | flow_id；读取状态／恢复已记录操作，不授权新提交或激活 |
| setup_flow_list | limit=50,offset=0；分页流程记录 |
| setup_flow_events | flow_id,limit=100,after_id=0；分页事件与错误 |
| setup_flow_step | flow_id,expected_revision,action,payload；合法接入／适配步骤，字段见 SETUP_FLOWS.md |
| setup_flow_confirm | flow_id,expected_revision,confirmation_token,confirmation_note；冻结计划检查后保存配置／激活版本 |
| setup_flow_close | flow_id,expected_revision,outcome,artifacts=null；受管业务流程只能 confirm 完成；close 用于 abandoned，旧基础记录兼容原关闭 |
| setup_flow_cleanup | flow_id,expected_revision,dry_run=true；仅清理已关闭工作区，保留历史、引用和应用 |

CLI 为 setup-flow-create/get/list/events/resume/step/confirm/close/cleanup；create --request-key 必填，close/cleanup --revision 必填，close 使用 --outcome 与可选 --artifacts-file，cleanup --apply 才删除。分配／读取／放弃无需 clusters.toml，接入确认和应用安装依赖明确的集群配置。step 使用 --action／--payload-file，confirm 使用 token 与 --note。

## 本地 handler runner

`handler_runner_status(probe=true)` 读取配置、权限和实际隔离能力；`handler_runner_configure(settings,confirmation_note)` 完整替换配置，要求用户确认。默认 isolated，仅 Linux bubblewrap+seccomp；不可用不会静默降级。trusted 显示宿主文件／网络权限。配置项、范围、依赖固定及 CLI 见 [执行器说明](HANDLER_RUNNER.md)；settings_get 返回相同配置，prepare／依赖派生保存执行证据。

## 任务执行授权

| 工具 | 参数／行为 |
| --- | --- |
| job_submission_plan | run_id,automation=null；冻结脚本／输入 SHA、完整设置、目录与输出／自动动作范围，返回 review_token；不上传 |
| job_authorize | run_id,review_token,confirmation_note；用户确认当前精确计划，变更／跨任务 token 拒绝；不提交 |
| job_revoke_authorization | run_id；撤销未来 submit／sync／cleanup 权限，不取消已在集群的作业 |

所有提交入口（含 template_run）共用门禁；只读状态／历史／回执恢复保留。automation 字段、CLI、可收窄的同步范围、清理许可、worker token 与旧任务迁移见 [提交授权说明](SUBMISSION_AUTHORIZATION.md)。workflow_start 为具体执行计划批准自动提交；派生快照需新确认。

## 集群引导与应用插件

首次启动无应用处理方法；新接入使用 setup_flow 业务流程，cluster_probe/configure 保留只读检查／手动配置兼容入口，settings_get 提供参数。script_inspect 只分析用户来源，持久报告可用 onboarding_report 读取；软件发现最多 module avail，不搜索磁盘。profile_get/list 仅保留旧配置历史，旧 profile 写入、准备和验证工具已撤出 MCP。

| 工具 | 参数／行为 |
| --- | --- |
| application_list | 空安装返回空列表；列出 active／versions 与中断删除状态 |
| application_get | application, version=null；返回完整 manifest、来源文件哈希、代码审阅和真实验证范围 |
| application_install / application_update | bundle_dir；静态保存新 draft，不执行、不激活 |
| application_review_request | application,version,author_session；生成冻结材料与独立 reviewer 检查清单 |
| application_review_submit | application,version,review_token,report；保存独立报告，revise 阻止激活，pass 进入用户确认 |
| application_activate | application,version,review_token,confirmation_note；用户确认独立审阅通过的精确版本，记录集群设置并激活 |
| application_prepare | application,cluster,input_path,project_root,parameters=null,version=null,compact=true；仅准备，未知应用返回 application_not_registered |
| application_validate | run_id；读真实任务状态、稳定同步注册日志并核验哈希／显式标记，不提交 |
| application_remove | application,dry_run=true；预览／完整删除，非终态任务引用阻止删除，不删计算数据 |
| application_cleanup | older_than_seconds=86400,dry_run=true；清理暂存及无活动引用的非当前版本 |

advanced 模式重启后从 manifest 注册 <application>_prepare 工具，参数 schema 可发现；当前连接中的专属工具固定启动时版本，通用分发使用当前应用／集群绑定版本。默认 batch 模式通过 application_get 发现参数，batch_plan 内部调用注册 handler。修改插件文件会拒绝调用，更新走新版本；已有任务与依赖派生固定原版本。固定管理操作不调用 LLM；agent 首次改造源码并启动独立 reviewer，修改后重复审阅。参阅 [完整插件契约](APPLICATIONS.md)。

CLI 对应 application-list/get/install/update/review-request/review-submit/activate/prepare/validate/remove/cleanup。review-request 的 --author-session、review-submit 的 --report-file、activate 的 --note 必填；remove／cleanup --apply 才删除。gaussian-prepare CLI 是注册 gaussian 的兼容调用名，不能传旧 spec／changes。旧 profile CLI 写入／执行明确报迁移错误；不自动迁移或重交历史任务。

## 结构化脚本生成

`script_generate(scheduler, spec)` 纯预览，不执行命令或写文件。`spec` 接受以下字段，未知字段拒绝：

| 字段 | 内容 |
| --- | --- |
| `command` | 必填非空字符串数组，程序及 argv；不是待解析的 Shell 命令 |
| `resources` | 下表中的资源设置，默认 CPU 为 1 |
| `environment` | 环境变量名到字符串值的对象，默认空对象 |
| `init_scripts` | 计算节点上可信初始化文件的绝对路径数组，默认空数组 |
| `setup_steps` | 默认空数组；按顺序执行 source／module_load／module_purge／export，非空时不能同时设置 init_scripts 或 environment |
| `stdin`／`stdout`／`stderr` | 可选的执行目录内相对文件路径；不允许绝对路径或 `..` |
| `output_directories` | 可选相对目录数组，在执行时 mkdir；默认空数组 |
| `launcher` | 可选 `{kind, arguments?}`，kind 为 srun/mpirun/mpiexec，arguments 为受支持的启动器选项 argv |
| `container` | 可选可信远程镜像、运行时及挂载；见下节 |
| `scratch` | 可选单节点临时目录策略；见下节 |
| `remote_dependencies` | `{path, kind}` 数组，远程绝对路径；kind 为 file/directory/executable，运行前检查，不上传 |

| 资源字段 | 语义 |
| --- | --- |
| `cpus` | 默认 1，每任务 CPU；Slurm `--cpus-per-task`，LSF 总 slots = tasks × cpus |
| `tasks` | 默认 1，MPI 进程数；大于 1 必须显式声明 launcher |
| `nodes` | 默认 null；Slurm 省略按 1 生成，精确节点数不得超过 tasks；LSF 仅接受 null/1，不假装 ptile 能指定精确多节点数 |
| `tasks_per_node` | 可选正整数；Slurm 当前要求均匀布局 nodes × tasks_per_node = tasks；LSF 按 cpus 换算为 span[ptile=slots]，全任务同 host 时用 span[hosts=1] |
| `slurm_gres` | Slurm 原生 `gpu[:MODEL]:COUNT`，按节点申请；与 GPUs per task 互斥 |
| `slurm_gpus_per_task` | Slurm 原生 `[MODEL:]COUNT`，须使用 srun；站点需要支持相应 TRES 配置 |
| `slurm_constraint` | Slurm 节点 feature 表达式，限制为单行字面量字符集 |
| `lsf_gpu` | LSF 原生冒号分隔字符串，必须包含 num=N[/task\|host]；支持字段取决于站点版本，不转换为 Slurm |
| `queue` | Slurm partition／LSF queue；省略使用调度器默认值 |
| `memory_mb`／`memory_scope` | 必须一起指定；Slurm `job` 仅单节点，`per_node` 使用 `--mem`，`per_cpu` 使用 `--mem-per-cpu`；LSF 仅接受 `lsf_reservation`，生成显式 MB 的 `rusage[mem=...]` |
| `time_minutes` | 正整数分钟，渲染为调度器对应的时间格式 |
| `account`／`qos` | Slurm 专用标识，不自动转换为 LSF 参数 |
| `lsf_resource_requirement` | 可选 LSF 原生资源表达式，由用户核对站点支持，不自动转换到 Slurm |

默认保持单任务共享内存行为；可显式配置 MPI/GPU，不生成数组配置。LSF 内存预留按 slot 或 job 的作用范围由站点配置决定；预留不等于硬限制。[Slurm sbatch](https://slurm.schedmd.com/sbatch.html)、[LSF 资源要求](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=o-r)。

脚本使用 `set -euo pipefail`、引用的 source/export 和最后的 `exec`（启用 scratch 时由 EXIT trap 清理并保留原退出码），保留程序退出码。argv、环境值、重定向路径使用 Shell 引用；若用户显式选择 `bash -c` 等解释器，其内部代码仍由用户负责。初始化先执行，随后设置声明的环境变量；这些 compute 初始化与集群登录环境的 `init_scripts` 是分别配置的。声明的 stdout/stderr 父目录在远程执行时创建，stdin 与 stdout/stderr 不可同名。

`setup_steps` 最多 128 项，逐项引用且不改变原顺序：`{kind:"source",path:"/absolute/init.sh"}`、`{kind:"module_load",modules:["openmpi/4.1"]}`、`{kind:"module_purge"}`、`{kind:"export",name:"OMP_NUM_THREADS",value:"4"}`。module_load 最多 32 个字面模块名，不接受选项／命令替换；不自动初始化模块系统。该设置只在作业执行时运行；source 是用户确认的可信代码。声明的整数 OMP_NUM_THREADS 仍受 CPU 校验；容器暂不支持 ordered export steps，容器环境继续使用 environment/init_scripts。

`job_prepare_generated(cluster, input_dir, spec, outputs, project_root?, input_files?, script_name?, output_exclude?, input_exclude?, max_input_bytes?)` 把生成脚本只写入状态目录的输入快照，并返回原有 prepared run 与 `rendered`。历史中的 generation 保存有效资源、执行配置和警告，即使后续清理快照仍可核对当时的设置。默认 `script_name="hpc-mcp-job.sh"`，限定为非保留的文件名，不覆盖原输入。同样要求明确输出过滤；显式输入列表自动包含脚本和 stdin，其他依赖仍需声明。`job_submit` 才上传／执行。CLI `script-generate SCHEDULER SPEC.json`、`prepare-generated CLUSTER INPUT_DIR SPEC.json --output PATTERN ...`。

## MPI、容器与临时空间

`launcher.kind="srun"` 仅用于 Slurm，自动加 `--ntasks` 和 `--cpus-per-task`；`mpirun`／`mpiexec` 自动加 `-np`／`-n`。任务／CPU／节点计数不允许被 arguments 覆盖。srun 转发 mpi、cpu-bind、distribution、hint、label、unbuffered、exclusive、kill-on-bad-exit 选项；MPI 转发 map-by、bind-to、rank-by、mca、host、hostfile、oversubscribe 及部分 MPICH 的 bootstrap/bind-to/hostfile/genv/env 选项。不接受任意别名或多应用 config。`--map-by` 中 PE 须匹配 cpus，ppr:N:node 须匹配显式 tasks_per_node。

OpenMP 线程通过 environment 显式设置；整数 OMP_NUM_THREADS 不得超过 cpus。LSF slots 的 CPU 作用范围与 MPI host/bootstrap/binding 必须按实际站点配置；不会自动从分配槽位推导正确主机文件。[LSF span 语义](https://www.ibm.com/docs/SSWRJV_10.1.0/lsf_admin/span_string.html)、[Slurm GPU 资源](https://slurm.schedmd.com/gres.html)。LSF 自定义 resource requirement 不能再包含 span；声明 lsf_gpu 时也不能叠加 GPU 资源表达式。Gaussian 输入分析不提供 MPI/Linda 执行适配。

`container` 字段：runtime 默认 apptainer，可选 singularity；image 必填远程绝对文件路径，运行前检查可读；binds 默认为空数组，每项为 `{source, destination, read_only=true}`，路径必须绝对且不能含逗号／冒号；gpu 可选 nv/rocm，须同时请求调度器 GPU。启动顺序为 launcher → container exec → command。运行时必须支持 --no-eval；声明环境通过 APPTAINERENV_／SINGULARITYENV_ 显式传入，避免镜像默认值覆盖及二次求值。自动以 rw 挂载 run cwd 并设置容器 cwd，保持相对输入／输出位置。镜像、初始化脚本和挂载内容是可信远程依赖，既不复制到输入快照，也不保证每个节点的可用性、镜像不可变或 MPI ABI 兼容。[Apptainer exec](https://apptainer.org/docs/user/latest/cli/apptainer_exec.html)、[环境与求值](https://apptainer.org/docs/user/latest/environment_and_metadata.html)、[SingularityCE exec](https://docs.sylabs.io/guides/4.6/user-guide/cli/singularity_exec.html)。

`scratch` 必填 root（远程绝对目录）；environment_variable 默认 TMPDIR，也可显式指定 GAUSS_SCRDIR 等非保留变量；cleanup 默认 true。执行时 mktemp 新建唯一私有目录，结束时只删除该新目录并保留程序退出码；cleanup=false 保留供诊断。scratch 不改变 cwd，也不自动回传其中数据；持久结果必须由程序写到 run 目录。容器中显式挂载 scratch，并传入对应变量。只支持能确定单 host 的布局；节点突然离线、SIGKILL 或磁盘故障可能留下目录。生成器不探测／创建远程 root，实际权限由运行环境决定。

## 已有脚本只读分析

`script_inspect(script_path, cluster=null, max_bytes=262144)`：默认读取本地 UTF-8 普通文件，拒绝文件符号链接；指定 cluster 时通过已配置 SSH 读取一个远程绝对路径，禁止遍历路径，不跟随文件链接，不递归取依赖。max_bytes 为 1..1048576，远程还受 ssh_output_limit 限制。配置中的可信登录 init_scripts 仍按正常 SSH 规则初始化，分析的源脚本不执行。

返回 source（位置、来源、大小、SHA-256）、带源码行号／原文／certainty 的 directives、evidence、commands、paths、unresolved、extracted_spec，以及 template_draft。Slurm 第一条可执行语句之后的指令标为 inactive；LSF stdin 模式的后置指令继续分析，重复资源采用后项，所有原始证据保留。调度指令内容是字面量，变量不会被展开；run 名、cwd 和调度器日志由 job_submit 覆盖。[Slurm sbatch](https://slurm.schedmd.com/sbatch.html)、[LSF 作业脚本](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=bsub-write-job-scripts)。

静态 Bash 子集支持常用资源、内存／整分钟时间、source 绝对路径、export、module load／purge、mkdir -p、单条 argv 命令及 stdin/stdout/stderr 重定向。交错的初始化及模块操作生成有序 setup_steps。命令替换、变量、分支、循环、多行、追加／复杂描述符、多个命令和未知选项保持 unresolved；引用中的动态符号也保守拒绝转换。没有 shebang 时解释器为 inferred，LSF -n 的 MPI／共享内存含义也必须核对。候选 argv 路径仅 inferred，不自动确定依赖。

`.py` 后缀或 Python shebang 选择 AST 分析：返回候选 constants、CLI parameters、嵌入配置和潜在副作用 evidence，保留行号和原文；不求值名称、调用、f-string、分支或生成器。AST 限 20000 节点、常量递归深度 12、容器元素 128，各报告类别最多 256 项；syntax warning／动态逻辑保留未解析证据，Python 不产生自动 template_draft。MCP／CLI 的 script_inspect 保存报告并返回 report_id，供来源审阅与插件迁移参考。

仅无未解析项、单调度器、单静态命令并有明确程序输出时返回通过生成器验证的模板草案；requires_review 始终 true，不证明 Shell 语义完全等价。agent 核对初始化顺序、资源、所有输入、输出和路径后，才能将 draft 作为 definition 传给 template_import；报告本身不是 definition。不改写原脚本，复杂场景仍可用 job_prepare 保存原文。CLI：`script-inspect FILE [--cluster NAME] [--max-bytes N]`。示例见 `examples/inspection/`。

## 计算生命周期与恢复

日常计算默认 [batch 入口](BATCH.md)，单个输入同样用一项 tasks：batch_plan(request_key,name,cluster,project_root,tasks,automation=null,limits=null,start_monitor=null,monitor_settings=null,compact=true)；batch_start(batch_id,review_token,confirmation_note)；只读 batch_status(batch_id,limit=50,offset=0,include_completed=false)。控制工具为 batch_pause、batch_resume(task_ids=null)、batch_review(compact=true)。默认前台推进，任务数、请求和计划大小默认分别为 500 项、1 MiB 和 4 MiB，可在 `[batch]` 设定。明确清单、每项独立快照、一次批准和后台归位；删除默认关闭，未知应用仍需用户脚本。低层工具保留手动／仅准备／诊断／已有 run 和高级依赖场景。SDK annotations 区分只读状态与生成／执行副作用，但不承诺跳过客户端审批。

以下工具复用提交授权、monitor 和同步 worker。默认不启用，状态在 run.lifecycle 与事件中持久保存；查看不连接集群。完整流程与恢复示例见 [LIFECYCLE.md](LIFECYCLE.md)。

| MCP 工具 | 行为 |
| --- | --- |
| job_lifecycle_start(run_id) | 当前精确授权须包含 auto_sync；未提交任务还须 auto_submit。显式启用，不提交、不启动协调器。需要检查的失败不由重复 start 自动重试。 |
| job_lifecycle_get(run_id) | 返回 lifecycle、scheduler、application_result、sync、cleanup、pending_action，分别表达调度、判据与归位。 |
| job_lifecycle_list(limit=50, offset=0) | 分页读取已登记任务，limit 1..500。 |
| job_lifecycle_pause(run_id) | 停止未来推进并停用本任务监控；已在运行的作业／worker 继续。 |
| job_lifecycle_resume(run_id) | 检查失败并修正后，凭当前批准重试未完成步骤；不重交已确认的 job_id。 |
| job_lifecycle_tick(run_id) | 推进一步；不替代 monitor 的有预算查询与同步。 |

CLI 对应 lifecycle-start/get/list/pause/resume/tick。monitor_start 的协调器推进到期生命周期，最多每轮 max_jobs_per_cycle 项、一次独立提交；批量提交由 workflow 的限额控制。未注册判据为 unverified，失败／取消仍回传诊断但保留缓存与远程数据。注册标记通过且本地输出 SHA 校验后才按批准策略自动清理。参数／路径／授权变化须重新确认，派生快照仍独立确认；远程清理失败可只重试清理。

## 模板与固定计划

模板为结构化 JSON 定义，包含必填 `scheduler`、非空 `outputs`，以及通用 `spec`。可选字段为 `parameters`、`script_name`、`input_files`、`input_exclude`、`output_exclude`、`max_input_bytes`。`parameters` 是名字到 `{type, default?, description?}` 的映射；支持 string、integer、boolean，没有 default 就是必填。`{{name}}` 全值占位保留参数类型，嵌入字符串时转为文本；只替换值、不替换键，不求值，不允许未知参数或未声明占位。资源整数应用全值占位，argv 和环境最终仍须是字符串。

| MCP 工具 | 行为 |
| --- | --- |
| `template_import(name, definition)` | 校验后在状态 SQLite 中创建新版本，保留已有版本及 SHA-256；不执行或导入任意脚本源码 |
| `template_list(limit=50, offset=0)` | 按名称分页列出每个模板的最新版本 |
| `template_get(name, version=null)` | 读取指定版本；省略版本取最新；校验存储内容的 SHA-256 |
| `template_plan(name, cluster, input_dir, parameters=null, version=null, project_root=null)` | 绑定参数、校验调度器、生成脚本并准备输入快照；不提交，返回 `plan_id=run_id` |
| `template_run(plan_id)` | 提交已通过 job_submission_plan／job_authorize 授权的计划，沿用提交锁、防重与不明回执恢复；不重新读取最新模板 |

每个计划保存模板名、版本、定义校验值、完整定义、参数和实际脚本；准备快照变化会阻止提交，原目录变化不会改变快照。模板更新对已有计划无影响；每次重新规划创建新 run。模板操作不自动修改计算输入卡，也不扫描其他任务。目录回传与缓存规则保持不变。

CLI 对应 `template-import NAME DEFINITION.json`、`template-list`、`template-get NAME [--version N]`、`template-plan NAME CLUSTER INPUT_DIR --parameters JSON [--version N] [--project-root A]`、`template-run PLAN_ID`。模板定义最大 256 KiB；名称最长 100 字符，使用字母／数字／点／下划线／短横线。任意 Shell/Python 提交入口通过应用 handler 迁移，模板接口不自动导入源码。

## 设置层级

优先级为：本次工具参数 → 作业准备时保存的文件选择 → 集群默认值。传输超时、校验、压缩和布局默认使用当前集群配置。
`None`/参数省略表示继承；空列表表示明确不包含／不排除任何模式。所有生效的同步参数保存到 `sync_options` 和事件历史。

`config-template` 导出可编辑的完整模板，`config-check --cluster lab` 校验文件并展示该集群解析出的默认值。`settings_get()` 返回全局默认值与运行时路径，`defaults` 为有效设置，`sources` 标注文件中的逐字段覆盖来源。`settings_get(cluster)` 返回有效设置；`cluster_configure(cluster, settings)` 接受部分 JSON 设置并原子保存 TOML，立即更新服务中的配置。
服务启动时的配置路径和状态路径分别由 `--config`/`HPC_MCP_CONFIG`、`--state-dir`/`HPC_MCP_STATE` 设置，不能在运行中移动历史数据库。

## 独立项目任务

`job_prepare` 新增 `project_root`（项目母目录 A）和 `input_files`（精确相对文件列表，自动包含提交脚本）。`input_dir` 必须在 A 内；省略列表则按原规则快照整个任务目录。每次准备创建独立作业，调用方负责选择输入、生成运行脚本和声明依赖。

指定 `project_root` 时必须提供非空 `outputs`，使用过滤同步。准备记录固定的项目和输入目录；默认回传到输入目录，按远程相对路径归位。可显式指定其他 `destination`，但目标不能包含状态目录，也不能位于状态目录内部（该 run 的受管 outputs 除外）；回传输入目录同样不能包含状态目录。回传到输入目录仅允许 `error`／`merge`；`error` 原子安装且拒绝覆盖并发创建的同名文件，`merge` 原子替换同名结果，两者都禁止覆盖上传清单中的输入和跟随目标符号链接。完整文件先暂存到目标文件系统再安装，目标目录组件通过目录 fd 打开并拒绝符号链接。多文件安装并非整体原子操作，安装中断可能留下部分结果；sync_installation 持久化目标、备份、文件身份和哈希，按原参数重试可接续，发现其他写入者修改结果则拒绝覆盖。

暂存在 `A/.hpc-mcp-sync/<run_id>/<attempt_id>/`，成功后移走或删除，并移除空父目录；失败暂存保留。`job_cache_cleanup(run_id, older_than_seconds=86400, dry_run=true)` 在作业锁下预览或清理过期暂存，返回路径及字节数。CLI 为 `cache-cleanup RUN_ID --older-than-seconds N [--apply]`。仅处理登记作业的暂存目录，不删除快照、历史、已安装结果或远程目录；不内置定时器。未指定项目的旧作业也可清理状态目录中的 `sync-attempts/`。

## 集群设置全表

| 字段 | 默认值／约束 | 用途 |
| --- | --- | --- |
| `ssh_host` | 必填，主机名或 SSH 别名 | 复用 OpenSSH 的用户、密钥、端口和跳板配置 |
| `scheduler` | 必填，`lsf`/`slurm` | 调度器适配 |
| `work_root` | 必填，远程绝对路径 | 独立执行目录的根位置 |
| `init_scripts` | `[]`，远程绝对路径数组 | 每次远程命令前执行的可信初始化文件 |
| `connect_timeout` | `10`，1–300 秒 | SSH 建连超时 |
| `command_timeout` | `30`，1–300 秒 | 单个远程命令超时 |
| `transfer_timeout` | `300`，1–86400 秒 | 单次 rsync 超时 |
| `ssh_output_limit` | `1048576`，正整数 bytes | 单个命令 stdout/stderr 的解析大小上限 |
| `output_mode` | `all`/`filtered`，默认 `all` | 全目录或按规则选择 |
| `output_include` | `["**"]` | filtered 模式包含规则 |
| `output_exclude` | `[]` | 排除规则，优先于包含规则 |
| `sync_layout` | `snapshot`/`direct`，默认 `snapshot` | 独立快照或直接 outputs 目录 |
| `sync_overwrite` | `error`/`replace`/`merge`，默认 `error` | 已存在目标的处理策略 |
| `transfer_checksum` | `true` | rsync 使用内容校验比较文件 |
| `transfer_compress` | `false` | rsync 传输压缩 |
| `max_input_bytes` | `1073741824`，正整数 bytes | 准备时允许的输入总大小 |
| `input_exclude` | `.git,.venv,__pycache__,.aws,.ssh,.codex,.agents,.hpc-mcp,.xn02,.hpc-mcp-sync,clusters.toml` 数组 | 输入排除，按文件名或相对路径 glob 匹配；当前配置文件按实际路径单独排除 |

修改 `ssh_host`、调度器、工作根目录或初始化文件不会迁移旧作业，旧作业会拒绝使用不一致的连接配置。
其他设置可更新后立即使用；从文件手动修改设置需重启当前 MCP 进程。
配置接口会规范化整个配置文件，不保留原 TOML 注释；不同写入操作使用文件锁避免丢失更新。

## 作业工具参数

| 工具 | 参数 |
| --- | --- |
| `job_prepare` | `cluster,input_dir,script,outputs?,output_mode?,output_exclude?,input_exclude?,max_input_bytes?` |
| `job_submit` | `run_id` |
| `job_status` / `job_recover` / `job_cancel` / `job_get` | `run_id` |
| `job_list` | `cluster?`, `limit=50`（1–500）, `offset=0` |
| `job_logs` | `run_id`, `stream=stdout`（stdout/stderr）, `lines=100`（1–1000） |
| `job_sync` | `run_id,mode?,includes?,excludes?,destination?,layout?,overwrite?,checksum?,compress?,timeout?` |

`outputs` 或 `includes` 显式传入时默认采用 filtered，除非另行指定 all。all 忽略包含列表，仍应用排除列表。
模式是相对于远程执行目录的 rsync glob：无斜杠的 `*.chk` 匹配各层文件名，`results/***` 匹配该目录全部内容。
空包含列表在 filtered 模式下选择零个文件；返回无匹配文件 warning。绝对模式、`..`、控制字符和反斜杠被拒绝。

## 同步目标与冲突语义

- `snapshot`：默认目标为 `state/run_id/outputs/同步编号/`，不覆盖旧同步。
- `direct`：默认目标为 `state/run_id/outputs/`。
- `destination`：指定本地目标，优先于 layout；输出直接置于该目录，不增加同步编号。
- `error`：目标已存在时拒绝，尚未发起下载。
- `replace`：先下载到 staging，成功后归档整个旧目标到 `state/run_id/sync-history/同步编号/`，再安装新结果。返回 `sync_backup`；可用该路径定位被移动的旧输出。
- `merge`：成功下载后合并目标，覆盖同名文件、保留没有下载的旧文件。`output_manifest` 只描述本次下载文件，不包含保留的旧文件。

输入目录、输入快照、历史数据库与文件系统根不能用作覆盖目标。目标中的符号链接被拒绝。
内部 `.hpc-mcp-*` 和旧版 `.xn02-*` 回执始终被排除；符号链接不下载，特殊文件不作为结果文件支持。这些是接口边界，不能通过 include 模式关闭。
失败下载保留 staging；续传和大小上限见下文。全部下载可能很大，先预览并设置相应上限。

`final=true` 需要本次成功查询到终止状态且传输成功；运行中或查询失败返回 partial。它表示所选文件传输完成，不保证应用计算正确或覆盖执行目录之外的输出。
非项目旧作业默认不写回输入目录；项目作业默认归位。同步不会自动清理远程结果，远程清理是独立工具。

## CLI 对应选项

```bash
hpc-mcp --config /abs/config.toml config-get lab
hpc-mcp --config /abs/config.toml config-set lab '{"sync_layout":"direct","sync_overwrite":"replace"}'
hpc-mcp prepare lab /abs/input job.sh --output-mode filtered --output '*.chk' --output '*.log' \
  --output-exclude '*.tmp' --input-exclude '*.bak' --max-input-bytes 2147483648
hpc-mcp sync RUN_ID --mode all --exclude '*.tmp' --destination /abs/results \
  --overwrite replace --checksum --compress --timeout 600
hpc-mcp sync RUN_ID --mode filtered --include 'results/***' --layout direct \
  --overwrite merge --no-checksum --no-compress
```

重复的列表选项构成替换列表，而不是追加默认列表；CLI 显式空列表通过 config-set JSON 配置，MCP 可以直接传 `[]`。
`--help` 可发现全部选项；CLI 输出 JSON，成功退出码 0，失败退出码 1。

## 操作可靠性

prepare 创建本地输入快照，不执行脚本或上传。submit 先要求 job_submission_plan／job_authorize 的当前授权，再在校验快照、上传与远程 SHA-256 校验后提交，覆盖作业名、工作目录和调度日志路径。
调度 CPU、内存、队列、时限等资源配置目前写在实际脚本中，不提供任意 scheduler_options，也不改写程序内部路径。
上传的脚本和文件名不能含控制字符或反斜杠；符号链接和明显的数组指令被拒绝。运行数据、内部回执和状态目录不可作为普通输入。

提交意图保存在 SQLite，远程原子目录锁避免重复提交。响应丢失后只读回执恢复，不能盲目重试；回执缺失或响应无法解析维持 submission_unknown。
上传失败可重试，拒绝提交需重新 prepare；取消只是请求，状态查询确认最终结果。
Slurm 查询 squeue 再尝试 sacct。LSF 首先使用包含 `exit_reason` 的 `bjobs -a -o`，旧版本不支持该字段时回退到原三列格式；必要时使用 `bjobs -l` 补充终止原因，再尝试 `bacct -l -S` 和 `bhist -a -l -n 0 -S` 查询记账／事件归档。历史查询从准备日期前一天开始，涵盖时区差异；归档保留、权限和命令超时仍可能限制查询结果。

LSF 返回 `exit_code`、`exit_reason`、`termination_reason`、`signal` 及 `status_source`。仅 `EXIT` 且终止原因明确为 `TERM_OWNER`／`TERM_FORCE_OWNER`／`TERM_ADMIN`／`TERM_FORCE_ADMIN`／`TERM_BUCKET_KILL` 时归一化为 `cancelled`；限制超时、外部信号或原因不明的 `EXIT` 保持 `failed`。取消请求和退出码 130 本身不证明取消，原始状态仍保留为 `EXIT`。原因语义依据 [IBM 终止原因文档](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=logging-termination-reasons)。

长格式只解析匹配作业 ID 的块及调度器时间戳事件，有作业名时校验其是否为 run_id；重复记录和不支持的格式记入诊断，不猜测结果。已有实时状态或退出码与历史冲突时保留优先观测。所有查询失败时保留最后状态并返回错误，任务消失不推断成功。已有 `EXIT` 观测但无法补齐原因时仍返回该观测和失败查询诊断。

环境检查不会创建目录。队列可见不表示可以提交；共享目录可访问性需计算节点验证。LSF 槽位统计、Slurm 每节点内存及 GRES 原始字符串均保留调度器意义。
SSH 强制免交互和主机身份校验，身份参数在 OpenSSH 配置管理；本服务不存储密钥或密码。

## 常驻监控与自动整理

监控只作用于显式登记且已确认提交的 run，不扫描新输入，不调用提交／取消或远程清理。所有控制、任务策略和通知都保存在同一状态 SQLite；协调器使用独立进程和状态目录级 flock 单实例锁。MCP 连接退出不影响 detached 模式；本机停止时无法继续本地查询／下载，恢复后从已有身份和同步操作接续，不补发重复作业。

| 工具 | 参数／行为 |
| --- | --- |
| `monitor_watch` | run_ids（1..500）、auto_sync=true、sync_options=null、cleanup_policy=null、reset=false；固定有效同步规则、目标、覆盖及限制，仅登记、不启动 |
| `monitor_unwatch` | run_id；停用后续动作，保留记录；已登记同步 worker 或已开始清理可以完成，不取消远程任务 |
| `monitor_start` | settings=null；省略重用已保存监控设置，保存配置文件路径并在动作前重读集群配置。重复启动返回 already_running，修改监控设置须先停；返回 starting 后查询状态 |
| `monitor_stop` | 无参数；请求优雅退出，不等待长查询；用 status 确认停止，已有 detached 同步 worker 独立完成 |
| `monitor_status` | limit=50（1..500）、offset=0；本地读取 alive、heartbeat、状态、最新循环、监控策略、进度、错误、最后调度观测和日志路径，不访问 SSH |
| `monitor_notifications` | after_id=0、limit=50（1..500）；返回终态整理、重试、需处理事件；保存 next_after_id 为下次游标，cursor_gap 表示旧通知已淘汰 |

同一策略重复 watch 不重置进度或重试计数；显式 reset=true 或改变策略才重新启用。阶段为 watching、syncing、retry_wait、complete、needs_attention、disabled。只有本轮有效查询确认终态才开始回传；状态缺失、解析失败或断网保留原调度观测并退避。成功、失败、取消均可回传日志；调度终态与 Gaussian 应用成功仍是不同判断。重试达到 sync_max_attempts 后停止自动同步，不自动把覆盖策略改为 merge。空输出选择也计为失败，防止无结果时清除快照。

每个状态查询窗口以 poll_interval_seconds 为最小间隔，同时限制任务数、SSH 命令数及并发。同集群／scope 的即时状态优先合并 squeue 或 bjobs；缺失记录、旧字段不支持及无原因的 LSF EXIT 走原有逐任务归档／原因回退，仍占查询预算。预算用完的任务延后且按上次实际查询时间公平推进，不使用陈旧成功状态作决定。worker 内的同步前后状态检查另受其超时及并行同步容量限制。[Slurm 查询接口](https://slurm.schedmd.com/squeue.html)、[LSF 多任务查询](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=reference-bjobs)。

`settings_get.monitor` 暴露以下全部协调器设置；未知字段、bool 代替整数或超界值拒绝：

| settings 字段 | 默认／范围 |
| --- | --- |
| poll_interval_seconds | 60，5..86400 |
| retry_initial_seconds / retry_max_seconds | 60 / 3600；5..86400 / 5..604800，最大不得小于初始；指数退避，实际推进仍受查询窗口和预算限制 |
| sync_max_attempts | 5，1..100；连续失败上限 |
| query_concurrency | 2，1..8；查询组并发上限，组内回退串行 |
| max_jobs_per_cycle | 50，1..500 |
| max_status_commands_per_cycle | 20，1..500；一个窗口内状态 SSH 命令预算 |
| max_sync_operations | 2，1..16；包括其他工具发起的 active worker；不会阻止用户另外手动启动 worker |
| batch_queries | true；可关闭以适配旧站点 |
| cleanup_interval_seconds | 3600，30..604800 |
| notifications_limit | 1000，10..10000；只淘汰通知，不删除作业历史 |
| input_cache_cleanup | null 默认关闭；可显式设置 older_than_seconds（默认 86400）及 max_cache_bytes（默认 10 GiB），均非负整数 |

watch 的 sync_options 同 job_sync，省略项在登记时解析并固定；stable_only 强制 true。已有 worker 会被接管查询，不重复启动；进程中断后沿已有操作记录与 resume 规则恢复，目标冲突保持报错。已有完整下载必须与请求规则匹配并逐文件 SHA 校验才复用；结果被用户修改后不会默默重新覆盖，进入 needs_attention。协调器／worker 动作前重读配置文件；设置或授权变化使自动动作拒绝并进入 needs_attention，重新计划／确认／登记后恢复。已有目标身份保护仍生效。

cleanup_policy 默认 `{sync_cache_age_seconds:null, storage_categories:[], storage_age_seconds:604800}`，全部关闭。显式年龄为非负整数；storage_categories 只接受 snapshot、sync_history、old_outputs。每次清理都要求新确认终态、完整且非空的已下载结果及本地 SHA 校验；沿用作业锁与原有路径保护，保留最新项目结果和历史。snapshot 包括原始／有效输入，删除后不能重放。大结果校验会产生本地读取开销；输入内容缓存的全局保留策略是独立、显式启用的本地机制，不依赖远程查询。没有自动远程删除功能。

日志为 STATE/monitor.log，最多当前文件及两个约 1 MiB 的轮转文件；进程中断状态由 PID 和唯一实例标识判断，不会把 PID 复用当成协调器存活。heartbeat 是上次写入时间，长查询或本地校验期间可能滞后，alive 为实际进程身份检查。通知是本地可拉取数据，不发送桌面、邮件或 Slack 消息。

CLI：monitor-watch RUN_ID... [--no-auto-sync] [--sync-options JSON] [--cleanup-policy JSON] [--reset]；monitor-unwatch RUN_ID；monitor-start [--settings JSON]；monitor-stop；monitor-status [--limit N --offset N]；monitor-notifications [--after-id N --limit N]。monitor-run 使用前台进程及同一控制锁，供可选服务管理器调用；与 detached 模式不要同时启动。停机、更新及服务安装／卸载步骤见 README。systemd 用户服务可能在停止时终止同 cgroup 内的同步 worker，此时重启后按 interrupted／resume 规则恢复，不承诺该模式的 worker 跨服务停止继续执行。

## 更新检查与安装维护

- `update_check(force=false, max_age_seconds=86400, timeout=10)`：每个新会话调用一次，向用户报告可用更新。公开 HTTPS API 比较本地提交和官方仓库 main；不访问 SSH。使用 `/git/ref/heads/main` 验证引用／commit SHA，再比较固定 SHA 的 `per_page=1&page=2`，避开第一页的文件差异；不回退请求完整 diff 或执行 fetch。`force` 跳过缓存，缓存最长 604800 秒，0 禁用复用；每次请求超时 1..60 秒，最多两个请求，每个响应最多读取 1 MiB＋1 字节用于判断超限。
- 查询失败返回 `ok=false`、`update_available=null`，即使已取得目标 SHA 也不据此宣称可安全更新。`error_code` 区分 `upstream_timeout`、`upstream_network_error`、`upstream_rate_limited`、`upstream_http_error`、`upstream_response_too_large`、`upstream_invalid_response`；`error`／`message` 为安全说明，另有 `retryable` 和 `suggested_action`。HTTP 错误附 `http_status`，限流元数据有效时附 `retry_after_seconds`；不回显响应体、URL 或原始异常。响应过大和无效响应不建议盲目重试。
- 失败不覆盖成功缓存；若有旧结果，`last_successful_check` 包含原查询时间、提交和关系摘要、`stale=true`，以及是否仍对应当前提交／版本的 `same_installation`。旧结果只是历史证据，不用于生成本次更新命令。查询和计划可以写成功查询缓存，不修改 checkout、配置、任务或运行状态。
- `update_plan` 接受相同检查参数，另有 `selected_tool_profile=null|"batch"|"advanced"`，重新读取本地 Git 状态后返回 `check`、`version`、`compatibility`、文字 `blockers`、结构化 `blocker_details`（error_code／message／retryable）、`commands`、`restart_required`。对固定目标 SHA 最多另发一次 128 KiB 有界元数据请求；文件最大 64 KiB，缺失／无效不猜测兼容性。当前客户端模式取自服务启动参数，独立 CLI 需要已核实的 `--configured-tool-profile default|batch|advanced` 或显式 `--selected-tool-profile batch|advanced`。
- `compatibility` 展示当前模式来源、目标版本／默认模式／生效模式、隐藏／新增隐藏／更名工具、动态应用工具可见模式、推荐 batch 入口、Python／迁移／验证要求及重载提示。选择模式只改变预览，不写客户端配置或处理旧任务。目标兼容性未知、声明需要手动迁移、Python 不满足或磁盘已变化须重启时，阻止生成更新命令。完整字段见 [升级与版本诊断](UPDATES.md)。
- 本地超前为 `local_history_ahead`，历史分歧为 `history_diverged`，与上游网络失败分别报告。每条命令包含 `argv`（优先使用）、`cwd` 和供人阅读的 `display`。只为干净的官方 main editable/source 安装生成固定提交的快进方案，存在启动中／运行中／停止中的协调器或 queued／running 同步操作时阻止更新（先停止协调器，再查询／等待 worker 完成）；本地超前、分叉、其他 origin 或普通 wheel 安装需要人工处理。已经最新时 commands 为空。
- 工具不执行更新。停止 MCP 连接后再次核对 Git 工作区，备份配置和完整状态目录，依次执行命令，失败即停。重启使用相同绝对配置、状态路径，然后验证工具发现和历史读取。远程作业继续由调度器运行，无需重新提交。
- `settings_get.updates` 暴露默认检查参数及 `cached_check`。缓存是历史结果，可能过期；需要及时判断时调用 `update_check`。状态目录只多出一个小型 JSON 缓存，不修改任务数据。不自动配置定时任务或客户端文件，也不自动安装更新。
- `server_version`／`settings_get.version` 本地只读报告启动身份与磁盘身份，`reload_required` 可为 true／false／null。MCP 握手版本也包含启动提交短 SHA 和 dirty 标记；非 Git 安装缺失字段保持未知。`settings_get.tool_catalog` 增加 configured_profile／profile_source。CLI 提供 `--version` 和 `version --json`，无需集群配置或创建状态目录；update_check 和 update_plan 的版本诊断不写入查询缓存。
- `installation_status` 无参数，默认模式与 advanced 均可发现；返回安装／环境／已知配置状态范围、用户身份、旧／未知进程、门禁阶段、blockers 和 ready_for_exclusive，不显示 token、不停止进程。受保护入口会维护私有 IPC 登记，`settings_get.installation_maintenance` 暴露协议、控制目录环境变量和边界。`update_plan.coordination` 给出必须保持的外部门禁参数，Git／pip 命令本身不构成已持有独占锁。后台协调器收到门禁后停止推进，已预约／已运行同步可以结束；不取消远程作业。独立标准库入口为 `python -m hpc_mcp.installation_guard`，完整用法、内核锁和手动恢复限制见 [安装协调](INSTALLATION_CONTROL.md)。

## Gaussian 分析与插件调用

`gaussian_inspect(input_file)` 是现有只读输入分析，保留资源、checkpoint、分段和未解析行；不能注册执行方法。`gaussian_result(run_id,log_path?,max_bytes=1048576)` 分析同步且哈希一致的 Gaussian 日志，非旧 Gaussian 准备任务应明确 log_path。应用结果与调度状态独立。

gaussian_prepare 不再内置。安装并激活 gaussian handler 后，advanced 模式重启从 manifest 注册此方法；参数为 cluster,input_path,project_root,parameters=null,compact=true，schema 暴露原生成参数。默认模式使用 batch_plan 的 Gaussian 任务。不接受旧 spec／changes。默认输入规范由 agent 完成，checkpoint 依赖通过声明输入和已有文件交接处理。

## 同步预检、续传与异步操作

`job_sync` 增加 `resume?`、`max_file_bytes?`、`max_total_bytes?`、`reserve_bytes?` 和 `stable_only=false`。高级 job_sync 的省略项沿用既有默认值。默认 batch 模式的 job_sync_preview 和 job_sync_start 从已确认计划继承参数，超出授权范围的请求被拒绝。

| 集群设置 | 默认值 | 约束 |
| --- | --- | --- |
| `max_output_file_bytes` | 10737418240（10 GiB） | 正整数 |
| `max_output_bytes` | 21474836480（20 GiB） | 正整数 |
| `sync_reserve_bytes` | 268435456（256 MiB） | 非负整数 |
| `sync_resume` | true | boolean |
| `input_cache` | false | boolean；影响下一次准备，不迁移已有快照 |

`job_sync_preview(run_id,mode?,includes?,excludes?,max_file_bytes?,max_total_bytes?,reserve_bytes?,timeout?)` 使用 rsync dry-run，选择语义与实际传输相同；返回 files/path/size/mtime、count、bytes、free_bytes、required_free_bytes 和 blockers。只查询远程，临时本地预览目录自动删除。元数据输出受 `ssh_output_limit` 限制，超过时失败，不把截断清单当完整结果。

同步自动执行预检，估算两倍所选大小加 reserve 的空间需求；目标和暂存不同文件系统时分别检查。传输中周期性检查暂存占用，超过总量上限两倍则终止进程，增长可能有检查间隔内的超量，非硬磁盘配额。rsync 单文件限制及下载后的路径／大小复核避免静默遗漏被当作成功。

失败暂存只有在完整选项及源清单 fingerprint 一致时复用；拒绝 symlink，私有 `.hpc-mcp-transfer-partial` 从不安装成结果。源变化或选项变化创建新暂存。传输完成后重新查询状态并比对源大小／mtime，再安装结果；这不是远程原子快照，元数据不变的并发写入仍可能无法识别。`stable_only=true` 要求前后都确认终态，否则保留缓存返回失败。默认允许运行中同步，但结果是 partial。`sync_transfer_stats` 可报告 rsync 统计的 transferred_bytes／reused_bytes；`sync_progress` 报告暂存或已安装大小，不代表网络实时速度。

安装阶段中断后，按原参数与 resume=true 重试 job_sync；系统先复核授权、路径和远程 fingerprint，按已记录的 inode 与 SHA-256 识别本次已安装文件，补齐剩余文件并登记完成，最后才删除下载暂存。pending 安装不允许静默改换选项或覆盖其他写入者的新文件；冲突保留证据，先人工核查。成功登记后暂存清理失败记录 sync_staging_cleanup_error，已安装结果仍为成功。系统不是整批事务回滚，也不能自动恢复更新前未记录安装日志的中断。

## 审批与历史维护

settings_get.approval / approval_status 显示 client_attested 或 external_signed。后者要求受保护的启动参数 --approval-policy 或 HPC_MCP_APPROVAL_POLICY，以及独立保管的签名私钥。approval_request 返回精确动作的签名模板，approval_import 只验证并保存凭据，不执行动作；application_activation_plan 返回完整激活材料与 approval_token。角色、签名格式、委托和迁移边界见 [外部签名审批](EXTERNAL_APPROVALS.md)。

job_get(run_id, events_after_id=0, event_limit=100) 的事件最多 100 条（可指定 1..500），events_next_after_id 为后续页游标。history_events(run_id, after_id=0, limit=100) 返回 events 与 next_after_id；事件包含稳定 id，索引支持按 run 和游标读取。事件页还有约 1 MiB 的内容预算；超过 64 KiB 的单条 detail 返回 detail_omitted=true 与原始字节数/SHA-256。history_event_detail(run_id,event_id,offset=0,limit=16384) 按字符读取原 JSON 文本，拼接 text 后解析，next_offset 为下一段；原始证据仍在数据库或归档中。

常规 status_observed、status_unavailable、sync_progress、sync_installation_progress 保留紧凑摘要，每个 run 合计保留最近 1000 条；完整最新诊断和安装日志仍在 run 中。授权、撤销、计划、完成等审计事件不会自动删除。

history_archive(older_than_seconds=86400, limit=1000, dry_run=true) 预览或显式归档旧事件，每次最多 1000 条和 16 MiB 未压缩内容。预览返回 plan 和 approval_token，绑定精确事件 ID、证据摘要和参数。应用时先在 state/history-archives 写入完整 JSONL gzip、fsync 文件与目录，再在同一数据库事务中登记 SHA-256 并删除对应事件行。写入失败保留数据库事件；归档成功保留 run、结果、审批凭据。history_archives(limit=50, offset=0) 列出归档路径与哈希。SQLite 删除旧事件后复用空页，不自动 VACUUM；归档文件继续占用磁盘，保留/外部备份应按用户需要安排。

CLI 对应 history-events RUN_ID --after-id ID --limit 100、history-archive --older-than-seconds 86400 --limit 1000（加 --apply 执行）、history-archives。严格签名模式下，实际归档需要匹配精确预览的 history_archive 签名；默认模式需由调用者先取得用户授权。SSH stdout/stderr 通过有界管道读取，每条流最多 ssh_output_limit 字节，超限立即终止本次进程组并返回 output_limit，不写入无界临时文件。

`job_sync_start(run_id,options={})` 接受公开 job_sync 参数对象，启动独立进程，返回持久 operation_id。`job_sync_operation(operation_id)` 返回 queued/running/succeeded/failed/interrupted、progress 和 result/error。一个 run 仅允许一个已登记活动操作；中断后先查询再重试。重启 MCP 不终止既有 worker；机器关机不会继续传输，未结束操作需核查后恢复，不会自动提交计算任务。操作历史保存配置快照、配置路径和精确授权 token；执行时重读配置并检查 token，不存 SSH 密钥；run.last_sync_operation 保存最近操作编号，agent 重启后可从 job_get 找回。

CLI：`sync-preview` 对应预览参数，`sync` 增加 `--[no-]resume`、`--max-file-bytes`、`--max-total-bytes`、`--reserve-bytes`、`--stable-only`；`sync-start RUN_ID --options JSON`，`sync-operation OPERATION_ID` 查询状态。

## 存储与远程清理

| 工具 | 默认参数与边界 |
| --- | --- |
| `job_cache_cleanup` | 既有失败暂存清理，older_than_seconds=86400，dry_run=true；不删除输入／结果 |
| `job_storage_cleanup` | run_id,categories=["sync_history"],older_than_seconds=86400,dry_run=true；categories 可选 snapshot／sync_history／old_outputs，只处理终态且同步 complete 的任务 |
| `input_cache_cleanup` | older_than_seconds=86400,max_cache_bytes=10737418240,dry_run=true；按年龄或容量从最旧的共享 blob 开始清理 |
| `job_remote_cleanup` | run_id,dry_run=true；重新确认终态、验证非空已下载结果本地哈希和原提交回执、复查已选远程文件清单，在执行删除的同一 SSH 命令中核对远程 SHA-256 并拒绝符号链接路径，检查远程 canonical 路径后才允许删除 |

本地清理保留数据库、manifest、模板和应用证据元数据，保护最新结果及项目中已归位的输出。删除 snapshot 会记录 snapshot_removed，之后无法从这些文件重放；旧输出／归档删除不可恢复。所有本地清理受操作锁约束，拒绝路径越界和 symlink。

开启 input_cache 后，输入先以 SHA-256 存为 blob，再独立复制／reflink 到快照；不 hardlink 原输入、缓存或其他快照，修改一份不会污染另一份。缓存复用前校验内容；不支持 CoW 时会额外复制占用磁盘。清理缓存不删除快照，维护事件写入 events 的 maintenance 标识。默认不启用，也不创建后台计时器。

远程清理默认预览目录用量。预览和实际删除都拒绝已选文件的变化、缺失或新出现的匹配文件，须重新同步后再清理；远程校验失败也会保留目录。删除前校验不是远程不可变快照，仍需确保其他进程不会在校验后继续写入。dry_run=false 永久删除本 run 中未回传的文件，先确认已选择全部需要保留的数据；成功记录 remote_removed，不修改其他目录。同步完成只表示所选文件完整，并不表示已下载所有输出。CLI `storage-cleanup RUN_ID --category ...`、`input-cache-cleanup`、`remote-cleanup RUN_ID`，对应删除需显式加 `--apply`。

## 工作流与用量统计

### 工作流接口

| MCP 工具 | 参数与动作 |
| --- | --- |
| workflow_plan | `name, run_ids, dependencies=null, limits=null, automation=null`；名称 1..100 字符，1..500 个未提交 prepared run，至多 1000 条依赖；automation 冻结每项回传／清理权限，可批准 auto_sync 后显式启用生命周期；登记后禁止直接 job_submit。返回禁用计划与 review_token。 |
| workflow_review | `workflow_id`；暂停并冻结当前具体执行快照，返回新 review_token，不授权；派生输入／配置变化后先审阅再确认。 |
| workflow_start | `workflow_id, review_token, confirmation_note`；凭据须匹配固定计划，记录明确用户授权，note 1..4096 字符。仅启用，不立即提交或启动进程。 |
| workflow_pause | `workflow_id`；停止后续放行，已预留的上传／提交可能完成；不取消作业、不停止同步、不释放登记。恢复用 workflow_start。 |
| workflow_retry | `workflow_id, task_ids`；任务标识为初始 run_id，仅重置未提交准备／上传任务，清除依赖传输跟踪；不启用暂停计划。调度器拒绝或计算失败须准备新任务。 |
| workflow_status | `workflow_id=null, limit=50, offset=0`；指定编号返回完整状态，否则分页列表，limit 1..500。只读本地。 |
| workflow_tick | `workflow_id`；已授权且到期才推进，可查询、恢复回执、启动依赖同步和提交。查询结局未知不释放在途容量；提交结局未知不盲目重交。 |

限制在计划中固定，可通过 settings_get 发现；派生快照形成后暂停为 awaiting_authorization，workflow_review 展示具体输入与脚本，再 workflow_start 确认新 token。旧 token 不继承权限。修改限制仍需新计划。

| limits 字段 | 默认与范围 |
| --- | --- |
| max_in_flight | 2，1..500；此工作流排队／运行／挂起／未知提交总量，不是账户配额 |
| submissions_per_minute | 10，1..500；滚动 60 秒窗口，计入提交尝试，重启保留 |
| max_submissions_per_tick | 1，1..500 |
| max_status_commands | 20，1..500；单轮调度状态查询预算 |
| max_status_jobs | 50，1..500；轮转查询窗口 |
| poll_interval_seconds | 60，5..86400 |
| max_submit_attempts | 3，1..500；失败不自动反复提交，显式 retry 重置 |
| max_handoff_bytes | 1073741824，1..1099511627776；一次派生输入的依赖文件总量，同时受原 max_input_bytes、同步容量和磁盘余量限制 |

协调器按监控全局周期推进一个到期工作流，共享状态查询预算；回执恢复、上传和同步 worker 的命令不属于这个状态预算。监控开启本身不授权提交，只有 workflow_start 启用的计划可放行。monitor_stop 停止协调器推进但保留工作流启用状态；彻底禁止后续手动／后台放行须 workflow_pause。协调器与 worker 重新读取配置文件；生效设置改变后旧授权失效，需重新审阅确认。

依赖条目：`{run_id: 子任务初始编号, parent_run_id: 父任务初始编号, condition: ..., files: [...]}`。内部父任务来自本计划，外部父任务须已确认提交；拒绝循环。所有条件要求新鲜成功终态：scheduler_succeeded 仅调度成功；application_succeeded 另外检查 Gaussian 应用日志；files_ready 必须明确映射文件。应用判据只接受带 Gaussian 应用元数据的父任务，其他应用尚未适配。

```json
[
  {"run_id":"CHILD_RUN_ID","parent_run_id":"PARENT_RUN_ID","condition":"files_ready",
   "files":[{"source":"test1.chk","target":"old.chk"}]}
]
```

files 每条边至多 64 项，source／target 均为字面相对路径，不支持源通配符，目标不能与已有子输入或其他映射重叠。父失败／取消阻塞子任务；缺文件、哈希变化、同步失败进入 needs_attention。依赖同步沿用原覆盖策略，不能自动改为 merge。核对后 retry；完成后已禁用的计划需重新 start。

文件校验通过后，从原子任务快照生成新的独立执行 run，保存父编号／源路径／目标路径／SHA／大小。原 prepared run 与项目输入不变；tasks 的 key 始终是原 run_id，tasks[key].run_id 才是实际执行编号。最终结果自动回传需另行 monitor_watch 实际编号；依赖交接不等于完整结果回传。数组暂缓，packing 不实现。

CLI 将工具名下划线换为连字符；workflow-plan 的 run_ids 为位置参数，依赖使用 `--dependencies-file /ABS/edges.json`，限制使用 `--limits '{"max_in_flight":1}'`。workflow-start 使用 `--confirmation-note`，workflow-retry 后列初始任务编号。所有命令沿用统一配置／状态路径。

### 记账接口

- `job_usage(run_id, refresh=true)`：对已确认提交的单任务查询 LSF bacct／Slurm sacct，并核对编号和 run 名。返回 usage 中的 metrics、declared_resources、missing_metrics、source 和 checked_at；申请值来自准备时生成器定义，普通脚本没有该定义则未知。`refresh=false` 只读缓存。失败刷新保留旧记录并标记 stale；记录过期、权限不足、身份歧义不能解释为零用量。
- `usage_report(cluster=null, project_root=null, since=null, until=null, limit=500, offset=0)`：只汇总已缓存登记任务，limit 1..5000，offset 非负；时间边界为带时区 ISO 格式，过滤**本地任务创建时间**，不是集群记账结束时间。返回 total_matching_runs、truncated、stale_runs；totals 是当前页汇总，每个指标附 known_runs／missing_runs。无已知值则 sum=null，不累加峰值内存。

时间单位为秒，内存规范化为 bytes，申请内存的 per_cpu／per_node 作用范围保留。Slurm CPUTimeRAW 是分配 CPU 时间，TotalCPU 是实际 CPU 时间；不把父记录与步骤 CPU 重复相加。MaxRSS 是报告步骤中的任务峰值，不能解释为整个作业的总内存峰值；步骤原记录随结果保留。LSF 无单位内存保持未知，MEM 口径由站点采集决定。站点返回 0 时保留并提示可能存在采集缺口，不自动调整已确认配置。[Slurm sacct](https://slurm.schedmd.com/sacct.html)、[LSF bacct](https://www.ibm.com/docs/en/spectrum-lsf/10.1.0?topic=reference-bacct)。

```bash
hpc-mcp job-usage RUN_ID
hpc-mcp job-usage RUN_ID --no-refresh
hpc-mcp usage-report --project-root /ABS/A --since 2026-10-01T00:00:00+08:00 --limit 100
```
