# hpc-mcp：Agent 安装与接入指南

项目仓库：[Makarov3821/hpc-mcp](https://github.com/Makarov3821/hpc-mcp)。

当前版本 **0.1.2**，更新与迁移说明见 [变更记录](CHANGELOG.md)。旧安装保留原配置和整个状态目录，首次迁移按第 7 节执行。

这是供 Codex、OpenCode 等 agent 使用的本地 stdio MCP 服务。通过用户已有的 SSH 配置管理 LSF／Slurm 集群：环境检查、队列查询、普通批处理作业提交、历史、状态、日志、取消和结果同步。

**Agent 按本指南完成安装、注册、集群引导和验收。** MCP 服务不调用模型 API，不需要 OpenAI API key。完整参数见 [接口参考](docs/REFERENCE.md)，目标集群验收见 [测试清单](docs/PLUGIN_TESTING.md)。

## 1. 确定安装位置与前置条件

**首次安装默认放在当前 agent 的数据目录下，只有用户明确指定其他位置时才更改。** 源码、虚拟环境、配置和状态统一收纳在专用 `hpc-mcp/` 子目录中，项目输入与最终输出保留在原项目位置。

| 客户端 | 默认安装根目录 |
| --- | --- |
| Codex | 当前 `CODEX_HOME` 下的 `hpc-mcp/`；未设置时为 `~/.codex/hpc-mcp/` |
| OpenCode | 实际数据目录下的 `hpc-mcp/`；通常为 `~/.local/share/opencode/hpc-mcp/` |
| 其他 agent | 该客户端实际数据目录下的 `hpc-mcp/`；无法确定时询问用户 |

OpenCode 数据目录与注册配置所在目录是两个位置，按客户端实际设置核对。[OpenCode 数据存储说明](https://opencode.ai/docs/troubleshooting/#storage)。多个客户端默认分别安装；共享安装或状态目录须由用户明确指定。

安装前先检查已有 MCP 注册条目及其路径。**已有安装原地更新，不因新默认值搬迁源码或历史。** 默认目录不可写时报告具体路径，等待用户指定替代位置；不要自行退回当前项目、临时目录或其他安装位置。

默认目录布局：

```text
<agent 数据目录>/hpc-mcp/
├── repo/                 # Git checkout；专用虚拟环境为 repo/.venv/
├── config.toml           # 集群连接及用户默认值
└── state/                # 历史、输入快照、监控记录
    ├── handler-runner.json # 可选执行器配置；默认 isolated
    ├── onboarding/      # 接入／适配流程的受管工作区
    ├── applications/    # 注册 handler、manifest、来源与版本证据
    └── profiles/*.json   # 旧配置，仅供迁移时读取

<项目 A>/
├── B/test1.gjf           # 原始输入；输出按选择回到 B/
└── .hpc-mcp-sync/        # 同步暂存，成功归位后删除
```

输入快照可能包含大型 checkpoint，应按需要设置输入容量与保留策略。没有声明 project_root 的旧式任务，其输出也可能保存在 state 中；项目模式不额外在 state 留一份已归位输出。

本地需要 Python 3.11+、Git、OpenSSH 和 rsync。注册 handler 默认隔离执行，需要 Linux、bubblewrap 和 libseccomp；远程需要 Bash、Python 3.8+（含标准库 sqlite3、fcntl）、rsync、sha256sum 以及 LSF／Slurm 命令。非 Linux 环境默认不能执行 handler，可信兼容模式须用户明确接受扩大的宿主权限，Windows 原生运行尚未支持。详见 [执行器权限与配置](docs/HANDLER_RUNNER.md)。

```bash
python3 --version
command -v git
command -v ssh
command -v rsync
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes YOUR_SSH_ALIAS 'hostname; id -un'
```

SSH User、IdentityFile、Port、ProxyJump 留在用户的 OpenSSH 配置中。主机密钥未登记时按用户环境核验。远程 work_root 应已存在且可写，并能被计算节点访问；应用路径从用户提供的脚本或明确设置获取。

## 2. 安装本地服务

先按所用客户端确定安装根目录，下面两种选择只执行一种。用户明确指定其他位置时，将 HPC_MCP_HOME 替换成该绝对路径。

Codex：

```bash
# Codex：沿用当前 CODEX_HOME，未设置时使用 ~/.codex。
HPC_MCP_HOME="${CODEX_HOME:-$HOME/.codex}/hpc-mcp"
```

OpenCode：

```bash
# OpenCode：先核对实际数据目录；默认位置示例。
HPC_MCP_HOME="$HOME/.local/share/opencode/hpc-mcp"
```

检查该目录尚未安装后，再执行首次安装。已有 repo 时转到第 7 节更新，不覆盖配置、状态或已有 checkout。

```bash
mkdir -p -- "$HPC_MCP_HOME"
HPC_MCP_HOME="$(cd -- "$HPC_MCP_HOME" && pwd -P)"
git clone https://github.com/Makarov3821/hpc-mcp.git "$HPC_MCP_HOME/repo"
cd -- "$HPC_MCP_HOME/repo"
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements-mcp.lock -e '.[mcp]'
export HPC_MCP_CONFIG="$HPC_MCP_HOME/config.toml"
export HPC_MCP_STATE="$HPC_MCP_HOME/state"
.venv/bin/hpc-mcp --config "$HPC_MCP_CONFIG" --state-dir "$HPC_MCP_STATE" --help
.venv/bin/hpc-mcp --state-dir "$HPC_MCP_STATE" handler-runner-status
```

确认执行器返回 `available: true`。缺失依赖或宿主禁止 namespace 时报告诊断，按用户授权安装系统依赖／调整运行环境；不要自行切换 trusted。此检查不执行应用源码或远程作业。

HTTPS clone 不需要 GitHub SSH 身份。已经配置 GitHub SSH 的用户也可将来源改为 `git@github.com:Makarov3821/hpc-mcp.git`，目标仍是同一个 repo 目录。GitHub 与计算集群的 SSH 身份分别管理。

安装使用官方 Python MCP SDK v2（`mcp>=2,<3`）。`requirements-mcp.lock` 固定已验收依赖（Linux／Python 3.14／SDK 2.3.0），通过 `-c` 约束安装。下载或兼容性失败时报告安装未完成，不静默忽略约束；标准库 CLI 能启动不代表 MCP 协议可用。

后文 `/ABS/HPC_MCP` 代表上述安装根目录的**实际绝对路径**；`/ABS/A` 为项目根目录，YOUR_SSH_ALIAS 为用户的集群别名。TOML／JSON 注册片段中的路径须替换成实际值，不依赖 shell 变量、`~` 展开或当前工作目录。

注册和后续 CLI 操作始终指定同一套绝对 `--config`、`--state-dir`。没有显式路径时优先读取环境变量 `HPC_MCP_CONFIG`，其次读取当前目录的 `config.toml`。目录中只有旧 `clusters.toml` 时继续读取旧文件。状态目录仍默认使用 `.hpc-mcp`。上述 export 只影响当前 shell，客户端注册应显式写入路径。

发行包、CLI 命令和注册名为 `hpc-mcp`，Python 模块名为 `hpc_mcp`。

## 3. 配置集群

新安装的 MCP 保留集群与任务基础工具，**没有内置 Gaussian／VASP 执行方法**。先完成连接设置，再由用户提供脚本注册应用。`serve` 可在配置文件尚不存在时启动空服务。

1. 创建 cluster_setup 流程，提供 SSH alias 和已有设置；流程中的 cluster_probe 保存身份、调度器、队列与目录证据。软件发现最多有界 module avail，不扫盘；缺失信息由用户补充。
2. 新接入使用 setup_flow_create(kind="cluster_setup") → setup_flow_step(cluster_inputs/cluster_probe) → 展示计划 → 用户确认 setup_flow_confirm；常用队列、核数和软件环境从用户脚本进入应用配置，不推断执行方式。独立 cluster_configure/config-set 保留为显式手动设置入口。
3. 配置保存后调用 cluster_registry_probe，建立共享保留登记并核对实际登录节点。相同 work_root 路径的配置会提示核对；共享 workspace_id 出现不同节点时停止清理，第二节点的提交也会在上传前阻止。新任务默认保留；批次可一次批准正常收尾后的自动释放规则，否则阶段结束后确认 retention_release，再独立清理。详见 [跨 agent 保留登记](docs/RETENTION.md)。
4. 用户提供提交脚本或 qg16／qvasp 源码，进入下面的标准应用注册流程。登录检查不表示计算节点软件已验证。

### 修改默认值与生效时间

把偏好写入 MCP 与 CLI 共用的 `config.toml`。已有安装若显式指定了 `clusters.toml`，直接编辑那份文件即可。可复制[最小示例](config.example.toml)，或用 `hpc-mcp config-template > defaults.reference.toml` 导出完整模板供对照。

例如，在已有的 `lab` 集群配置下添加这一节，日后每个新批次都会使用这些值。

```toml
[clusters.lab.batch.limits]
submissions_per_minute = 20
max_submissions_per_tick = 20
max_in_flight = 88
poll_interval_seconds = 30
```

多个集群共享的值写在 `[batch.limits]`。每个字段依次取本次显式参数、集群设置、全局设置、内置值。检查实际读取的文件和有效值可用 `hpc-mcp --config "$HPC_MCP_CONFIG" config-check --cluster lab`，在 Codex 中可调用 `settings_get(cluster="lab")`。

| 修改内容 | 何时生效 |
|---|---|
| 批次限额、任务数上限、应用参数、脚本资源与验证预算 | 保存文件后，同一 MCP 连接创建的新计划即采用新值。相同 `request_key` 恢复首次冻结的计划。 |
| 查询、分页、清理等调用默认值 | 下次调用省略对应参数时生效。 |
| 后台协调器参数 | 下次启动协调器时使用。已有实例继续按启动时的参数工作。 |
| MCP 工具模式及启动路径 | 重新启动 MCP 服务后生效。 |

完整模板还列出下列设置，可以只复制需要调整的字段。

| 相关操作 | 配置段 |
|---|---|
| 提交、生成脚本、选择队列和节点、限制计划大小 | `batch`、`applications`、`scripts`、`planning` |
| 监控、连接集群、传输与回传 | `monitor`、`probe`、`ssh`、`sync`，以及已有的 `clusters.<名称>` 连接和传输字段 |
| 插件执行预算、脚本检查、结果日志验证 | `runner`、`setup`、`inspection`、`validation` |
| 释放结果、清理、历史、用量及显示 | `finalization`、`retention`、`maintenance`、`history`、`accounting`、`display` |
| MCP 工具模式、检查更新及执行升级 | `server`、`updates`、`upgrade` |

`server`、`runner`、`setup`、`inspection`、`history`、`accounting`、`display`、`updates`、`upgrade` 只接受全局设置。按集群覆盖的字段用于有对应集群的操作，跨集群的独立 workflow 使用全局提交默认值。

应用默认值可写在 `[clusters.lab.applications.vasp.parameters]` 等表内，字段由安装并激活的插件版本决定。示例插件提供 Gaussian 安装和临时目录、VASP 的 MPI 初始化脚本、HDF5 库目录和队列分支等站点参数。已有安装需注册并启用新版插件才能使用新增字段。

### 用户脚本 → 应用插件 → 固定执行

agent 首次改造用户源码：普通 LSF／Slurm 脚本作为生成目标，写一个保持原格式的 Python 生成器；批处理器保留原生成函数与条件分支，只改参数／目录接口并拆除直接提交。handler 负责生成；MCP 接管独立任务快照、上传、提交、状态与输出归位。日常不重新解释源码，不在 MCP 内部调用 LLM。

标准包包含 handler.py、manifest.json 和 original/ 原脚本。详细契约、请求／响应、错误与清理边界见 [应用插件指南](docs/APPLICATIONS.md)。插件位于 `state-dir/applications/应用/versions/版本/`，不写源码安装目录或用户项目。

新适配使用 `setup_flow_create(kind="application_adaptation", request_key="本次唯一意图")`，由 setup_flow_step 完成原脚本存档、安装与独立审阅循环。只在返回的 workspace 写 bundle 和报告，不在工作目录／项目／repo 写学习资料，默认不生成 GAUSSIAN.md。审阅通过后，用 setup_flow_confirm 确认精确计划并激活；不能手动关闭为 completed 或从普通激活工具绕过。完成或显式放弃后，再 setup_flow_cleanup 预览／清理，保留历史。详见 [流程指南与动作参数](docs/SETUP_FLOWS.md)。

1. setup_flow_step(application_source) 保存用户给出的原脚本与哈希；agent 在 workspace/bundle 编写 handler、manifest 和匹配的 original/。
2. setup_flow_step(application_install) 安装新草稿版本并绑定来源、集群与流程。
3. setup_flow_step(application_review_request) 返回固定材料；agent 启动全新上下文 reviewer，不共享改造对话或作者结论。
4. setup_flow_step(application_review_submit) 原样保存报告；revise 时按意见修订、安装新版本再审阅。没有独立 reviewer 能力时等待，不能模拟报告。
5. pass 后展示 confirmation_plan，用户核对，再 setup_flow_confirm 激活。配置／报告变化或旧 token 不能授权；重启 MCP 刷新应用工具。
6. 日常默认 batch_plan → 用户确认 → batch_start → 按需 batch_advance／batch_refresh，单个输入也使用一项 tasks；批次内部通过注册 handler 准备独立 run。真实小任务完成后核对应用判据，激活不等于真实验证通过。application_prepare／job_submit 等低层接口用于明确的仅准备、手动操作或诊断。

未注册软件返回 application_not_registered，并请求用户提供模板。不会猜测软件路径、MPI 环境或 Slurm 转换；未迁移的 packing／批量扫描明确排除，多任务用多个独立 run 与 workflow 管理。

[Gaussian](examples/applications/gaussian/) 与 [VASP](examples/applications/vasp/) 是仓库原脚本的迁移样例，**不会自动安装**。先复制到 agent 数据目录，按用户脚本修改 manifest 中 clusters、队列和路径，再独立审阅、用户确认。还有普通 [LSF](examples/applications/hello_lsf/)／[Slurm](examples/applications/hello_slurm/) 模板样例。

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state setup-flow-create application_adaptation \
  --request-key gaussian-lab-001 --label gaussian
# 使用返回的 workspace 和最新 revision；source-request.json 指定原脚本路径。
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state setup-flow-step FLOW_ID --revision REVISION \
  --action application_source --payload-file /ABS/WORKSPACE/source-request.json
# 后续安装与审阅按流程指南执行；通过且用户确认后：
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state setup-flow-confirm FLOW_ID CONFIRMATION_TOKEN \
  --revision REVISION --note '用户确认了精确版本与适用集群'
```

更新使用新的 application_adaptation 流程：存档来源 → 安装修订版本 → 独立 review → 用户确认，已有任务绑定旧版。删除先 application_remove 预览，再用 dry_run=false（CLI --apply）执行；未提交／活动任务先处理，输入／输出／任务历史与共享 Python 依赖保留。安装失败暂存和无引用旧版本可用 application_cleanup 清理，默认只预览。

CLI 探测示例（`--queue-details` 可选择附加原始队列限制信息）：

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state cluster-probe YOUR_SSH_ALIAS
```

探测、脚本报告和任务历史保存在同一 agent 状态目录；应用插件与注册证据按版本保存。旧 profile_get/list 仅用于迁移时读取。应用插件样例中的路径、队列和资源必须按用户脚本调整。验证只覆盖记录的具体版本、参数和布局；改变参数不继承验证，集群设置变化会拒绝准备，须显式审阅并重新激活／验证。远程软件内容变化无法通过本地读取自动发现，站点变更后应显式重新验证。

已有安装继续使用注册时指定的配置文件路径。下面是用户明确要求直接手动设置时的兼容 CLI；新接入优先使用 setup_flow，不用这些命令跳过受管确认：

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --state-dir /ABS/HPC_MCP/state --config /ABS/HPC_MCP/config.toml config-set lab \
  '{"ssh_host":"YOUR_SSH_ALIAS","scheduler":"lsf","work_root":"/shared/home/user/jobs","output_mode":"all"}'
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --state-dir /ABS/HPC_MCP/state --config /ABS/HPC_MCP/config.toml config-get lab
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --state-dir /ABS/HPC_MCP/state --config /ABS/HPC_MCP/config.toml check lab
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --state-dir /ABS/HPC_MCP/state --config /ABS/HPC_MCP/config.toml info lab
```

Slurm 使用 `"scheduler":"slurm"`。命令只在登录环境初始化后可用时，设置 `init_scripts` 为远程初始化文件的绝对路径。该文件会被执行，不能放入作业提交等副作用。

配置接口只更新指定设置、保留其他集群，写入前完整校验。也可使用 [TOML 示例](clusters.example.toml)。配置和状态目录无需放入版本控制。

`check` 的 `ok:true` 表示必要命令、目录权限和队列查询通过；共享存储、队列提交授权仍需实际作业验证。SSH 失败、解析失败和 warning 均应分别报告。

## 4. 注册到 Agent 客户端

只修改所选客户端的对应条目，保留用户其他设置。客户端目录不可写时提供准备好的配置片段，明确说明注册尚未完成。

### Codex

可以使用官方 CLI 注册命令：

```bash
codex mcp add hpc-mcp -- /ABS/HPC_MCP/repo/.venv/bin/hpc-mcp \
  --config /ABS/HPC_MCP/config.toml --state-dir /ABS/HPC_MCP/state serve
codex mcp list
```

如需指定超时，可在用户或项目 Codex 配置的相应条目中设置：

```toml
[mcp_servers.hpc-mcp]
command = "/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp"
args = ["--config", "/ABS/HPC_MCP/config.toml", "--state-dir", "/ABS/HPC_MCP/state", "serve"]
startup_timeout_sec = 20
tool_timeout_sec = 1200
```

重启对应客户端后用 `/mcp` 检查连接。[官方 Codex MCP 文档](https://developers.openai.com/codex/mcp)

### OpenCode

合并到所选作用域的 `opencode.json`／`opencode.jsonc`，不要覆盖整个文件：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "hpc-mcp": {
      "type": "local",
      "command": ["/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp", "--config", "/ABS/HPC_MCP/config.toml", "--state-dir", "/ABS/HPC_MCP/state", "serve"],
      "enabled": true,
      "timeout": 20000
    }
  }
}
```

OpenCode 的 `timeout` 是工具发现超时（毫秒）；长耗时调用的执行限制需按所用版本另行确认。Codex 的 `tool_timeout_sec` 则应覆盖 SSH、传输和校验耗时。[官方 OpenCode MCP 文档](https://opencode.ai/docs/mcp-servers/)

## 5. 验收 MCP 工具与作业流程

正常收尾可在批次 automation.release_policy 中固定必要输出、可选输出与释放条件，随批次一次确认；MCP 在调度成功、必要文件校验归位及应用／依赖检查后自动结束对应声明。没有规则的请求仍保持手动保留，不推断科学结果正确。配置示例与恢复入口见 [正常收尾与自动释放](docs/FINALIZATION.md)。

日常维护使用默认可用的 local_cache_cleanup、cluster_work_cleanup：默认预览保留 7 天后的候选数据，用户确认精确 token 后批量执行。未明确释放保留声明的任务、活动任务、待恢复安装和未校验的结果保留；最新归位输出、项目输入与历史不删。集群工具仅清理已登记的 work_root/run_id，不清空根目录或未知文件夹。类别、筛选、签名审批及 CLI 见 [缓存与工作目录清理](docs/MAINTENANCE.md)。

默认 `serve` 使用 `batch` 工具模式：单个和多个输入统一走 batch_plan／batch_start／batch_advance，按需 batch_status／batch_refresh，不暴露 application_prepare、专属 prepare、逐项 job_submit／job_sync、模板提交或高级 workflow 等替代计算入口。安装／适配管理、参数发现、历史、取消、诊断和全局监控仍可用。settings_get.tool_catalog 返回当前模式与隐藏列表。CLI 和内部单任务模块继续保留，任务历史与后台进程不变。

仅在用户明确需要手动操作或高级依赖时，使用 CLI，或将服务启动参数改为 `serve --tool-profile advanced` 并重启 MCP；该模式恢复完整工具集，仍执行原有授权检查。模式在启动时固定，agent 不应为了绕过失败自动切换。升级后旧客户端的工具缓存需要重启刷新；已有 run 直接恢复，不重新提交。

**日常计算默认使用 batch，单个输入也一样。** agent 生成输入卡后，同一请求、集群与项目的输入放入同一个 tasks 列表，一次 batch_plan；核对整批脚本／输入哈希、回传与自动动作，用户确认一个 token 后 batch_start。MCP 内部逐项准备、授权和登记，默认在当前会话推进一轮，以每项 job_id 确认提交；剩余任务由 batch_advance 继续。关闭客户端后集群继续计算。重连时用 batch_refresh 查调度器，job_sync_preview／job_sync_start 取回结果；新批次由 start_monitor 决定是否启用后台托管，可按批次传入或在配置文件中设定。批次按需启动的协调器完成后台任务后自行退出。同一批次可以包含多张输入卡。每项仍有独立 run 和远程目录；准备失败或输出冲突阻止整批提交，重复请求不会重交。完整参数、定向恢复和 CLI 见 [批量计算](docs/BATCH.md)。低层工具用于用户明确要求的手动操作、仅准备、已有 run 恢复或高级依赖流程；已有 run 不重新准备成新批次。

需要 agent 退出后仍能推进完整任务时，先在 job_submission_plan 中明确批准 auto_submit／auto_sync 及回传、清理范围，再 job_authorize、job_lifecycle_start、monitor_start。用 job_lifecycle_get 读取持久进度和 pending_action；遇到 needs_attention 检查 failed_step 后 job_lifecycle_resume，已确认作业不重交。调度状态、应用判据和同步结果分别返回；无判据为 unverified，失败保留诊断数据，自动远程清理还要求共享保留声明全部释放，并在调度成功、判据通过且输出校验后执行。详见 [计算生命周期与恢复](docs/LIFECYCLE.md)。

每个新会话先调用 `update_check`，若 `update_available=true`，向用户提示上游提交并用 `update_plan` 预览兼容性；决定更新时用 `save_plan=true` 保存独立执行计划。网络失败代表未知，不应说已是最新。然后从客户端调用 `settings_get`、`cluster_list`、`cluster_check`、`cluster_info`。`settings_get` 暴露完整设置模板、配置路径和状态路径；`cluster_configure` 可持久化更新集群，立即作用于当前服务。

以下为安装验收或明确手动诊断的低层流程，使用 CLI 或 advanced 工具模式；日常默认使用上面的 batch。用户授权测试计算后，使用符合目标队列的微型脚本（[LSF 示例](examples/hello-lsf/job.sh)、[Slurm 示例](examples/hello-slurm/job.sh)）：

1. `job_prepare(cluster, input_dir, script)`：返回本地快照和计划，不提交；检查上传清单与实际提交命令。
2. `job_submission_plan(run_id, automation=null)`：展示实际脚本、输入哈希、完整集群设置、远程目录和同步／清理权限；用户核对后 `job_authorize(run_id, review_token, confirmation_note)`。
3. `job_submit(run_id)`：复查精确授权、上传、校验、提交，取得 `job_id`。响应不明时调用 `job_recover`，不要创建重复作业。
4. `job_status`、`job_logs`：确认调度状态和日志；避免高频轮询。
5. `job_sync`：取回结果，查看 `output_dir`、`output_manifest`、`sync_options` 和 `final`。
6. 重启 MCP 后用 `job_list`／`job_get` 验证同一状态目录下的历史仍可读。

应用插件任务按 handler 返回的明确 outputs 同步；低层 job_prepare 未指定规则时仍可采用全文件模式。内部回执、符号链接不下载。已有作业保留旧的过滤设置。Agent 可以在批准范围内取具体文件；扩大选择或更换目标／覆盖策略须先用 job_submission_plan(automation={sync_options:...}) 展示并重新确认。下面为同步参数示例：

```json
{
  "run_id": "r_实际编号",
  "mode": "filtered",
  "includes": ["*.log", "*.chk", "results/***"],
  "excludes": ["results/tmp/***"],
  "layout": "direct",
  "overwrite": "replace",
  "checksum": true,
  "compress": false,
  "timeout": 600
}
```

未指定 project_root 时，`direct` 将最新结果放在 state 中的 `run_id/outputs/`；`replace` 会先把旧输出归档到 `sync-history/`。项目任务默认回原任务目录，不允许 replace，见下一节。`snapshot` 为每次同步创建独立目录。也可传 `destination` 指定其他本地目标；具体冲突及过滤规则见 [接口参考](docs/REFERENCE.md)。

安装验收应报告：客户端是否真正连接、发现了哪些工具、集群检查结果，以及作业提交／结果同步是否实际验证。仅运行 `serve` 没有输出是等待 stdio 请求，不能据此判定握手成功。

### 在原项目目录中提交独立任务与回传

一个输入卡或任务目录对应一次 `job_prepare` 和一个独立远程 `r_*` 目录。agent 自行识别用户选定的任务、生成对应运行脚本，再逐个调用；服务不扫描或自动提交其他输入卡；需要生成运行脚本时使用第 6 节的生成器或模板。

例如项目根目录为 `/ABS/A`，输入卡为 `/ABS/A/B/test1.gjf`，agent 在同目录准备仅运行该输入的 `test1-job.sh`。用下面的 MCP 参数准备：

```json
{
  "cluster": "lab",
  "project_root": "/ABS/A",
  "input_dir": "/ABS/A/B",
  "script": "test1-job.sh",
  "input_files": ["test1.gjf"],
  "outputs": ["test1.log", "test1.chk"],
  "max_input_bytes": 16777216
}
```

`input_files` 为精确的相对文件列表，提交脚本自动包含；续算所需的 chk 等依赖必须明确加入。省略它则快照整个任务目录，按输入排除规则过滤。`max_input_bytes` 限制保存的输入体积，超限会拒绝准备；快照不一定小，不能将大型依赖误当作无成本缓存。Gaussian 的 `%chk` 和运行命令必须与所声明的输出路径一致。

提交后使用返回的 `run_id` 查询状态、日志和同步。项目模式必须声明非空的过滤输出；`job_sync(run_id)` 默认将上述结果放回 `/ABS/A/B/test1.log`、`test1.chk`，保留远程相对路径。已有同名结果默认报错；明确使用 `overwrite="merge"` 可覆盖，上传清单中的输入仍受保护。项目目录回传不允许 `replace`，以免归档整个输入目录。多个任务应使用各自的输出名，避免通配符匹配公共 `stdout.log` 引起冲突。

同步暂存位于 `/ABS/A/.hpc-mcp-sync/<run_id>/<attempt_id>/`，成功安装结果后删除暂存并移除空父目录，不额外保存输出副本到 agent 状态目录。失败暂存保留以供排查。原有未指定 `project_root` 的作业继续使用原同步布局；显式 `destination` 也仍可选择其他结果位置。

清理失败／过期暂存可调用 `job_cache_cleanup(run_id, older_than_seconds=86400, dry_run=true)` 预览，授权计划须包含相应 cleanup_policy，再用 `dry_run=false` 执行。CLI 对应：

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml --state-dir /ABS/HPC_MCP/state \
  cache-cleanup RUN_ID --older-than-seconds 86400
# 实际清理：在同一命令末尾添加 --apply
```

清理与提交／同步共用作业锁，仅处理该作业的同步暂存；不会删除输入快照、历史、已回传文件或远程数据。需要定时时，由 agent 按用户要求配置系统定时器重复执行指定作业的清理命令；默认不启动后台协调器；需要服务内自动保留策略时显式使用下节 monitor 工具。相同选择规则、目标和远程文件指纹下，失败下载可复用暂存续传；规则或文件变化时创建新尝试。

## 6. 低层工具、同步与监控

日常应用任务默认通过 batch_plan 调用已注册 handler，明确提供提交脚本时也可使用 batch 的脚本任务。用户明确要求底层生成或模板操作时，可使用 `script_generate`、`job_prepare_generated` 或版本化模板；参数与边界集中在 [接口参考](docs/REFERENCE.md)。

现有脚本先用 `script_inspect` 只读分析，核对 SHA、行号与未解析项，再编写 handler 或导入低层模板。分析不执行原源码，Python 提交器不能直接作为批处理脚本提交。示例见 [脚本分析](examples/inspection/) 和 [MPI／GPU／容器资源](examples/resources/)；远程路径与队列须按站点调整。

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state script-inspect /remote/job.sh --cluster lab
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml \
  --state-dir /ABS/HPC_MCP/state script-generate slurm /ABS/HPC_MCP/repo/examples/resources/mpi-slurm.json
```

需要反复使用声明资源的模板时，可参考 [LSF](examples/templates/gaussian-lsf.json)／[Slurm](examples/templates/gaussian-slurm.json) 定义。`template_import` 保存新版本，`template_plan` 固定参数和输入快照；核对计划后 `template_run` 才提交。后续状态、日志与回传使用该计划的 run_id。

`gaussian_inspect` 只读分析输入卡；注册 handler 后，默认用 batch_plan 的 application="gaussian" 任务，即使只有一张卡。application_prepare／gaussian-prepare 为仅准备或手动操作保留。回传日志后用 `gaussian_result(run_id, log_path="test1.log")` 分析终止证据，或用 `application_validate` 检查插件判据。输入卡修改由 agent 明确完成，应用结果与调度状态分开记录。

### 同步与存储

大文件先 `job_sync_preview` 检查选择、容量与空间，再 `job_sync`；需要后台传输时用 `job_sync_start`，保存 operation_id 并通过 `job_sync_operation` 查询。失败后先核对诊断与续传条件。结果归位及覆盖策略见第 5 节；完整限制见 [同步参考](docs/REFERENCE.md#同步预检续传与异步操作)。

`job_cache_cleanup`、`job_storage_cleanup`、`input_cache_cleanup` 和 `job_remote_cleanup` 默认预览，核对并批准对应清理范围后才显式应用。删除输入快照会失去重放材料；远程清理要求共享保留声明全部释放，且只保留已经选择并校验的下载结果。参数与保护条件见 [存储参考](docs/REFERENCE.md#存储与远程清理)。

### 显式启用常驻监控

先通过 job_submission_plan／job_authorize 明确批准 auto_sync=true 与固定同步／清理策略，再 `monitor_watch` 登记已提交 run，再 `monitor_start` 启动协调器；登记本身不启动。通过 `monitor_status` 和 `monitor_notifications` 查询进度、完成或需处理事件。`monitor_stop` 请求优雅停止，随后查询状态确认退出，已有 detached 同步 worker 可独立完成。

自动清理默认关闭，需明确设置 cleanup_policy；查询预算、重试和保留策略见 [监控参考](docs/REFERENCE.md#常驻监控与自动整理)，配置示例见 [examples/monitor](examples/monitor/)。

本机关闭／休眠期间无法查询或下载，远程作业仍按调度器管理；醒来后按最新状态继续，不补跑积压轮询。detached 进程可跨 MCP 客户端退出，但不自动开机启动，注销时能否保留也取决于本机会话管理。需要服务托管时，可审查 [systemd 用户单元模板](examples/monitor/hpc-mcp-monitor.service)，将其中 /ABS/REPO 设为安装根目录下的 repo，/ABS/CONFIG 设为实际配置文件路径，/ABS/STATE 设为 state；使用实际绝对路径替换后安装到 ~/.config/systemd/user/hpc-mcp-monitor.service；它使用前台 monitor-run 和已有登记策略，不要同时另起 monitor-start：

```bash
systemctl --user daemon-reload
systemctl --user enable --now hpc-mcp-monitor.service
systemctl --user status hpc-mcp-monitor.service
# 更新或暂时停止：
systemctl --user stop hpc-mcp-monitor.service
# 卸载托管：
systemctl --user disable --now hpc-mcp-monitor.service
rm -- ~/.config/systemd/user/hpc-mcp-monitor.service
systemctl --user daemon-reload
```

模板采用 on-failure 重启和 control-group 停止方式；服务退出可能中断同组同步 worker，恢复后识别 interrupted 并按暂存续传，不保证 worker 跨服务停止存活。若用户希望注销后／开机无登录时仍运行，应单独确认该运行需求及系统策略，再配置用户 lingering；不擅自改变其他用户服务设置。[systemd 服务配置](https://github.com/systemd/systemd/blob/main/man/systemd.service.xml)、[进程停止范围](https://github.com/systemd/systemd/blob/main/man/systemd.kill.xml)、[用户 lingering](https://www.freedesktop.org/software/systemd/man/252/loginctl.html)。Windows／macOS 服务托管及系统单元实机验收尚未实现；当前进程锁和身份检查面向 Linux。

### 批量任务、依赖与用量

多个独立 prepared run 用 `workflow_plan` 登记；核对精确计划后 `workflow_start` 记录授权，再通过 `workflow_tick` 或协调器推进。停止后续提交用 `workflow_pause`；停止监控不撤销工作流授权。依赖产物形成新的输入快照后暂停为 awaiting_authorization，用 workflow_review 查看具体脚本与哈希，用户确认新 token 后 workflow_start 继续。完整权限流程见 [提交授权](docs/SUBMISSION_AUTHORIZATION.md)，依赖映射和失败处理见 [工作流参考](docs/REFERENCE.md#工作流接口)。

`job_usage` 查询单任务记账，`usage_report` 汇总本地缓存；缺失指标保持未知。参数、单位与统计范围见 [记账参考](docs/REFERENCE.md#记账接口)。

## 7. 更新与旧版本迁移

MCP 提供 `update_check(force=false, max_age_seconds=86400, timeout=10)` 和 `update_plan`。前者通过公开 GitHub HTTPS API 比较本地提交与上游 `main`；后者接受 `selected_tool_profile="batch"|"advanced"`、`save_plan=false` 和 `verification="quick"|"full"`，返回兼容性摘要、固定提交及独立执行计划，不在 MCP 连接内安装。当前版本号可能不变，因此以提交而非版本号判断更新。检查结果保存在指定状态目录的 `update-check.json`，默认一天复用；服务启动不主动联网。会话提示依赖 agent 调用工具。

更新查询使用轻量引用及不附带文件差异的分页比较，每个响应最多读取 1 MiB。失败时 `update_available=null`；按 `error_code`、`retryable` 和 `suggested_action` 处理，限流时遵守 `retry_after_seconds`。响应过大或格式错误不能靠反复重试解决。`last_successful_check` 只是带时间、`stale=true` 和 `same_installation` 标记的旧证据，不代表本次已验证或已是最新；失败不覆盖原成功缓存。计划同时提供文字 `blockers` 和结构化 `blocker_details`。

```bash
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml --state-dir /ABS/HPC_MCP/state update-check
/ABS/HPC_MCP/repo/.venv/bin/hpc-mcp --config /ABS/HPC_MCP/config.toml --state-dir /ABS/HPC_MCP/state update-plan --force --selected-tool-profile batch --save-plan
```

示例明确选择升级后使用 batch；需要兼容手工入口时显式选择 advanced。执行前检查 `compatibility` 中的目标默认值、生效模式、隐藏／更名工具和推荐入口，不静默修改客户端启动配置。独立 CLI 无法知道客户端原来是否写了 `--tool-profile`；也可用 `--configured-tool-profile default|batch|advanced` 报告已经核实的原配置。目标元数据缺失、无效或需要手动迁移时不生成更新命令，不能把当前版本的默认值套给目标版本。

用 `hpc-mcp --version` 查看简要版本，用 `hpc-mcp version --json`、MCP `server_version` 或 `settings_get.version` 查看启动时记录的提交、当前磁盘提交和工具模式来源。提交或版本变化会标记 `reload_required=true`；工作区有改动或缺少提交信息时可能返回 `null`，不保证旧进程已加载新版。重连后重新查询，而不是只看磁盘 HEAD。完整字段及元数据边界见 [升级与版本诊断](docs/UPDATES.md)。

`installation_status` 查询同主机使用登记与维护阻止原因。`execution_plan.available=true` 且保存成功后，审阅 `execution_plan_path` 和精确 `review_token`，通过独立执行器升级：

```bash
/ABS/HPC_MCP/repo/.venv/bin/python -m hpc_mcp.upgrade apply --plan /ABS/PLAN.json --dry-run
/ABS/HPC_MCP/repo/.venv/bin/python -m hpc_mcp.upgrade apply --plan /ABS/PLAN.json \
  --review-token TOKEN --confirmation-note '用户已确认固定版本更新' \
  --backup-dir /ABS/BACKUPS/upgrade-001
```

执行器协调停止新工作、等待同步与协调器收尾，并等待用户关闭相关 MCP 连接；持有独占锁后备份环境、完整状态、SQLite、配置、旧提交及依赖清单，再执行固定 fetch／ff-only／锁定依赖安装。已有远程作业继续运行。只有 active_sync／active_coordinator 阻止时，顶层 ok 可能为 false 而独立计划仍可用于协调收尾；其他阻止原因先解决。有本地修改、分叉、非官方来源或未知恢复协议时不自动执行。目标要求 full 验收时，先明确选择 verification="full" 并重新审阅计划；不静默扩大执行范围。

默认 quick 检查固定提交、依赖、CLI、真实 SDK 握手与工具模式、配置／应用绑定、历史内容及适用的隔离执行器；初始化均在独立源码／环境／状态副本中进行。full 额外运行目标的完整 unittest 回归并报告通过／失败／跳过、耗时和私有日志。验收不执行已注册 handler、不连接集群或提交计算。

失败保留持久日志与启动标记，用 status／resume／abort／rollback 显式处理；代码／环境回退不覆盖新增任务历史或配置。备份和验收副本不自动清理。安装完成后，用原绝对配置／状态路径和已审阅模式重连，再调用 `upgrade_report(transaction_dir="/ABS/BACKUPS/upgrade-001")` 查看统一报告并确认**当前连接**已重载；其他客户端分别核对。不会自动重交任务或恢复监控。完整命令和恢复入口见 [升级执行器](docs/UPGRADE_EXECUTOR.md)，门禁及首次迁移边界见 [安装协调](docs/INSTALLATION_CONTROL.md)。

旧版没有这些工具、更新检查仍因完整响应超限而失败，或不识别新的兼容性参数时，需要先按以下命令手动更新一次。执行前人工核对目标工具目录及 batch／advanced 选择；备份数据后更新，重启仍使用原来的配置、状态路径，并确认 `server_version`／`update_check`／`update_plan` 可用。

停止客户端中的本服务，备份当前配置文件 和**整个状态目录**（包含数据库、输入快照、输出及归档），再进入原安装的 repo 更新：

```bash
cd -- /ABS/HPC_MCP/repo
git status --short
# 如有本地代码修改，先保存并处理；工作区干净后继续。
git pull --ff-only
.venv/bin/python -m pip install --upgrade -c requirements-mcp.lock -e '.[mcp]'
.venv/bin/hpc-mcp --help
```

更新不会主动覆盖集群配置或清空作业历史。若快进更新失败，报告分支分歧并处理，不自动重置工作区。重启客户端，重新检查 MCP 工具、`cluster_check` 和 `job_list`；更新不会自动提交测试作业。

从 `xn02-mcps` 迁移时，在旧虚拟环境中先执行 `.venv/bin/python -m pip uninstall xn02-mcps`，再按上面的命令安装。旧命令 `xn02`、模块 `xn02_mcps` 和环境变量 `XN02_CONFIG`／`XN02_STATE` 已改为新名称，需要同步修改自己的启动脚本和客户端配置。

Codex 的旧条目可用 `codex mcp remove xn02-clusters` 移除，再按第 4 节注册 `hpc-mcp`；OpenCode 删除旧 `mcp["xn02-clusters"]` 条目并添加新条目，保留其他服务。注册名前先查看现有配置，避免留下两个同时运行的副本。

旧安装仍使用原注册的源码与配置路径，第 2 节的默认布局只用于首次安装。

**已有 `.xn02/` 状态目录继续通过 `--state-dir /ABS/OLD_INSTALL/.xn02` 使用。** 不要仅为了改名移动状态目录：数据库记录包含输入快照和输出的绝对路径。旧远程回执仍能恢复和过滤，新作业使用 `.hpc-mcp-*` 回执。集群名和 SSH 别名（例如 `xn02`）属于用户的连接配置，无需改名。若仓库本身也搬过目录，应保留旧快照路径可访问，或先完成路径迁移再验收旧作业。

## 8. 卸载与数据清理

清空本地状态前，先通过 retention_status 检查本安装的远程保留声明，并按用户意图释放或保留；持有者身份也在状态库中，丢失后其他安装不会自动接管。共享 work_root/.hpc-mcp-registry 不能作为本机缓存随卸载删除，详见 [保留登记](docs/RETENTION.md)。

先调用 monitor_stop 并确认 stopped；若使用 systemd 托管，先按第 6 节的服务托管步骤禁用并移除用户单元。通过 job_sync_operation 确认已开始的 worker 完成或中断，再停止客户端中的本服务、解除注册并卸载 Python 包：

共享安装还应通过 installation_status 核对其他连接与后台使用者；维护门禁未解决时按 [安装协调](docs/INSTALLATION_CONTROL.md) 收尾。用户级控制目录可能服务多个安装，不随单个安装的卸载整目录删除，也不把锁文件当作可随时清理的缓存。

```bash
codex mcp remove hpc-mcp
codex mcp list
/ABS/HPC_MCP/repo/.venv/bin/python -m pip uninstall hpc-mcp
```

只执行实际使用的客户端步骤。OpenCode 用户删除对应配置作用域中的 `mcp["hpc-mcp"]` 条目；手动配置 Codex 的用户删除对应 `[mcp_servers.hpc-mcp]` 表。重启客户端，确认服务不再出现；迁移遗留的旧条目也应移除。

包卸载保留配置文件、本地状态目录、显式指定的同步目标，以及集群上的作业和文件。卸载不会取消远程作业：需要取消时，应在解除注册前调用 `job_cancel` 或使用调度器命令，并确认结果。

默认安装的卸载范围是该 agent 数据目录中的专用 hpc-mcp/ 子目录，不是整个 agent 数据目录。用户指定的外部安装按实际注册路径处理。

完全移除时，先核对配置里的本地状态路径和各集群 `work_root`，备份需要保留的结果，再删除已确认归本项目使用的本地配置、状态、同步目标、专用虚拟环境和 checkout。远程只清理确认属于本项目且作业已结束的 `r_*` 目录，不删除共享 `work_root` 或 SSH 密钥／配置。不要把卸载当成授权清空计算结果；agent 应按用户指定的保留或清理范围执行。

## 开发与当前边界

安全审查发现、修复状态和剩余边界见 [安全风险与修复计划](security-plan.md)。同步支持持久化安装恢复，SSH 输出超限立即终止。历史事件按页读取，常规遥测默认每个 run 保留最近 1000 条，授权等审计事件只通过显式 history-archive 归档。需要独立审批主体背书时，使用 [可选外部签名审批](docs/EXTERNAL_APPROVALS.md)，私钥由独立审批端持有，MCP 只验证公钥与签名。

可选签名模式使用 `approval` extra：`.venv/bin/python -m pip install -c requirements-mcp.lock -e '.[mcp,approval]'`。默认安装与客户端声明模式继续使用 `.[mcp]`。

在 repo 根目录执行：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 -m compileall -q src tests
# 安装 MCP extra 后，使用其虚拟环境执行完整测试，包括真实 stdio 子进程：
.venv/bin/python -m unittest discover -s tests -v
```

源码在 `src/hpc_mcp/`，测试在 `tests/`。标准库 CLI 可通过 `PYTHONPATH=src python3 -m hpc_mcp` 使用，适合依赖安装前的诊断。

离线回归包括原 qg16 的 256 组、qvasp 的 576 组条件逐字对照，原 CLI 安全预览产物与 MCP 快照比较，LSF／Slurm 模板的离线提交／同步／卸载，以及官方 SDK 现代／旧版 stdio、重启后的动态工具与 schema。完整验收需安装 MCP extra；缺少 SDK 会明确跳过，不能视为协议通过。插件真实 Gaussian／VASP 计算及客户端重启刷新仍需目标环境验收，见 [验收清单](docs/PLUGIN_TESTING.md)。

当前支持新集群只读探测、脚本证据提取、应用配置确认及短作业验证、MPI／GPU／容器生成、Gaussian 输入与结果分析和带预检／续传的同步；常驻监控和自动回传为显式启用。批量并发控制、任务依赖和用量统计已有实现；数组及复杂 Python 入口完整兼容仍待开发，packing 已取消。LSF 状态查询支持 `bacct`／`bhist` 归档回退及终止原因，归档已清理或不可访问时仍无法补齐最终状态。详细规则见 [接口参考](docs/REFERENCE.md)。

## 许可证

本项目采用 GNU General Public License v3.0（`GPL-3.0-only`）。完整许可条款见 [LICENSE](LICENSE)。
