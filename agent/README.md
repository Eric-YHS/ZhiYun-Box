# 智云盒 Agent（详细说明）

跟踪项目正式投产或项目收入证据：交代需求 → 查公开资料 → 核验事实 → 提醒或明确不提醒。
支持持久记忆、定时复核、条件纠正、确认与撤销。

所有命令从包含 `agent/` 的仓库根目录、在原生 PowerShell 执行；解释器是该目录下的
`.venv-agent\Scripts\python.exe`。新机器先按 [安装说明](docs/INSTALLATION.md) 创建环境，
现有环境无需重装。

## 先体验

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')

# 最短离线演示：每次新建 output/demo/<随机编号>/demo.db
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo

# 完整隔离体验：QwenPaw 工具循环、离线模型、ReMe 本地检索、有界调度
# 首次请选一个空目录；同用户、来源与原始需求重跑会续接原关注
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\trial-review --source corpus --seconds 15

# 换成深交所公开公告（需要网络；有资料不等于条件成立）
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\trial-announcements-review --source announcements --seconds 30

# 巨潮公开公告使用独立来源身份，同样按显式公司/项目注册表查询
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\trial-cninfo-review --source cninfo --seconds 30

# 重置本程序创建且带 .zhiyunbox-trial.json 标记的体验目录
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\trial-review --reset --source corpus --seconds 15
```

`demo` 固定离线，`trial` 默认离线；只有显式 `--real-model` 才使用已配置模型及 QwenPaw bridge，
缺凭据或框架会报错。体验库不受 `ZHIYUNBOX_DB` 影响。`demo --db 路径` 可指定新库，遇到现有
库或 WAL/SHM 文件会拒绝覆盖。`trial` 仅使用指定目录内的库、记忆、公告缓存和心跳；不会接管
无标记的旧目录。重置先检查全部目标，发现链接指向外部时保留所有文件并报错；无关文件保留。

`--seconds` 控制调度段时长，首次查证与已开始任务的收尾另受单轮预算约束。新进程状态读回
使用离线模型，只验证同一用户的记忆恢复。

同目录串行重跑 `trial` 保留后来修改的条件、理由及停止状态，不重新初查；待补充或尚未完成
建立的草稿给出绑定续答命令。不同用户、来源或 `--text` 是新请求。旧版或崩溃遗留若无法证明
来源，会保留状态并停止自动新建；请先核对草稿。并发首次运行不保证创建幂等。

`demo` 最后的完整体验命令明确选择 QwenPaw、受控语料和离线模型；先按安装说明装好框架依赖。
记忆后端未开启时，本地业务投影仍可保存并恢复；`doctor/status/memory` 分别说明后端状态和本
用户已通过来源校验的本地记录，记录存在不等于本次查询命中。

体验输出会说明实际运行时、模型、记忆后端和来源。体验目录中的 `heartbeat.json` 给出运行时
间、查证结果分类、失败原因和退出状态。框架或记忆后端不可用时，以输出中的降级状态为准。

## 日常操作

下面用一个单独的库演示。`<watch_id>`、`<change_id>` 换成上一步返回的标识；使用同一 `--db`
和用户身份继续操作。

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')

.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db ask "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db watches
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db watch <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db check <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db ask "我关心的是这条产线能否贡献收入，不是投产就提醒" --watch <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db change <change_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db undo <change_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db inbox
```

多目标变更等需要确认的操作会返回预览及命令；使用页面给出的完整确认命令。疑问、引用和
否定不会授权执行。`stop <watch_id>` 停止关注并保留历史，`resume <watch_id>` 恢复。

成功更正、撤销或恢复后，可沿输出的完整 `serve` 命令继续办理活动事项的到期任务与队列；
命令返回不会驻留调度，停止事项不会自动恢复。

系统明确问出的单目标创建提案，可沿输出命令绑定 `--draft` 回答“可以”；该短答不能代替多目标
变更的令牌确认。

## 查状态与运行调度

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db status
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db trace <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db memory --query "一期项目 投产"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db memory --history
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db output\my-agent\state.db serve --seconds 900 --heartbeat output\my-agent\heartbeat.json
```

`serve --until 00:05` 按本地时区运行到指定时间（当天已过则次日）；`--stop-file 路径` 支持文件
触发退出。不带期限则运行到 Ctrl+C。停止先阻止新工作并等待已开始的有界查证收尾，再关库。
命令正常返回、报错和中断均关闭自身创建的应用上下文。

`check` 正常退出不等于查证完整成功；查看 `status/source_status`、`unread_documents` 与
`trace`。`failed/incomplete` 保留合法进度，自动补查须让同一配置的 `serve` 继续运行至重试
到期。

普通 `ask` 创建关注后不会驻留调度；沿回复中的完整 `serve` 命令可运行本用户活动事项的到期
任务与队列补办 15 分钟，未完成可继续运行，停止事项不会恢复。

## 配置

日常命令的配置来自环境变量，显式命令行参数优先。未指定库时默认 `agent/data/zhiyunbox.db`；
试用与验证请使用独立 `--db` 或 `trial`。

| 配置 | 用途 |
|---|---|
| `ZHIYUNBOX_DB` / `ZHIYUNBOX_OWNER` | 库与用户隔离；对应 `--db` / `--owner` |
| `ZHIYUNBOX_SOURCE` | `corpus`、`http`、`announcements`（深交所）、`cninfo`（巨潮）；对应 `--source`，未知值报错 |
| `ZHIYUNBOX_MODEL_PROVIDER` | `auto`、`heuristic`、`openai_compat`；对应 `--provider` |
| `ZHIYUNBOX_MODEL_BASE_URL` / `ZHIYUNBOX_MODEL` / `ZHIYUNBOX_API_KEY` | OpenAI 兼容模型接口；不把密钥写入仓库 |
| `ZHIYUNBOX_API_KEY_ENV` | 指定读取密钥的环境变量名，默认 `ZHIYUNBOX_API_KEY` |
| `ZHIYUNBOX_MODEL_PROFILE` | 可选：读取外部模型配置档案；企业部署保持为空 |
| `ZHIYUNBOX_FRAMEWORK` / `ZHIYUNBOX_FRAMEWORK_MODEL` | 框架 `auto/qwenpaw/builtin`；模型 `auto/offline/bridge` |
| `ZHIYUNBOX_MEMORY` / `ZHIYUNBOX_MEMORY_BACKEND` / `ZHIYUNBOX_MEMORY_DIR` | 记忆开关、本地投影或 `reme` 后端、工作目录 |
| `ZHIYUNBOX_CRON` / `ZHIYUNBOX_TZ` | 默认 `30 19 * * *` / `Asia/Shanghai` |

密钥优先使用显式指定的环境变量（默认 `ZHIYUNBOX_API_KEY`），其次是所选外部档案中的密钥；
都未设置时才兼容 `DASHSCOPE_API_KEY` / `OPENAI_API_KEY`。不读取 `.env` 文件。

模型接入企业自部署服务时，显式设置 `ZHIYUNBOX_MODEL_PROVIDER=openai_compat`：缺地址、模型名
或密钥会直接报“模型配置不完整”，不会静默退回离线模型。默认 `auto` 只在凭据完整时才走真实
模型。QwenPaw 工具循环用 `ZHIYUNBOX_FRAMEWORK=qwenpaw` +
`ZHIYUNBOX_FRAMEWORK_MODEL=bridge` 把真实模型接到 ReAct 循环上；缺框架时自动降级为内置
工具循环并在运行记录里写明原因。

## 执行路径（QwenPaw 模式）

```mermaid
flowchart LR
    U[用户请求或补充] --> I[需求理解：模型提出候选]
    I --> D[业务校验：必要澄清或确认]
    D -->|需要补充或确认| U
    D -->|通过校验| S[(SQLite：事项、规则与计划)]
    S --> C[CheckService：版本、租约与预算]
    T[首次查证或定时触发] --> C
    C --> A[QwenPaw：只读取证工具循环]
    A -->|失败或未读完| Q[保存进度，按退避时间补查]
    A --> E[原文与候选事实]
    E --> R[业务规则核验]
    R --> S
    R -->|符合当前提醒条件| O[Outbox → 本地收件箱]
    Q -->|到期| C
    S --> M[记忆投影：ReMe BM25]
    M -->|核对来源与作用范围| I
```

SQLite 保存业务状态；ReMe 提供检索投影。QwenPaw 负责取证工具循环，候选能否成为事实、是否
生成提醒，由业务层决定。

## 行为约束

收入必须属于同一项目、同一期间、同一来源断言；公司整体收入、对照期金额、试生产和计划投产
不能代替目标事实。原文明示零收入时不触发收入提醒；候选没有提取金额时显示“金额尚未核定”，
不据此推断公司没有披露金额。取数失败、来源缺页或单份正文未读完时不记为完整成功，保留合法
进度并补查。多文档批次可提交已完整读取的材料，`committed` 仍须结合 `unread_documents` 与
覆盖记录判断是否全部完成。当前规则检索排除被替代规则，`memory --history` 可回看历史。

旧 `accepted` 标签保留为历史记录；新判断、成功请求复用和未投递提醒会核对对应原证据资格。
复核未完成先补查，原事实和历史提醒原文不改写。

同一来源的完整原文已有存档，而旧的已核实事实无法通过当前核验时，会在原预算内重读该份
存档。完整重读会留下回执，未提取到新事实也不反复抽取；失败或未读完则保留进度继续补查。
其他有效事实和历史记录保留。`watch` 分别展示最近一次查证及历史入库时的核验状态。

长文检查点按原文哈希、项目、模型和范围校验；条件纠正、公告修订、来源缺页和超时各有独立
记账。有可信新增覆盖且明确因正常预算停止时，后台短冷却接续；真正失败仍保留退避。公告列表
跨进程续列，每轮保留请求预算，已列到末页的缓存有界复核首屏、尾边界及轮转中间页。

已读资料的有界复核也跨进程续接：先落盘预留再下载。状态文件暂时写不进去时按覆盖缺口上报
（`incomplete` 并重试），只读沿用已落盘的其他进程进度，不重复刚被预留的材料；写失败不会把
本轮说成完整成功。

同一进程可复用最多 4 份、合计 4MiB 的成功 PDF 页快照，每次仍下载并核验原件 SHA；新进程从
冷缓存开始。初查和条件重评的后台续读保留原请求目的，历史材料按既有结果呈现，运行记录保留
实际定时触发原因。

## 验证与代码入口

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

测试使用临时数据库、受控语料和接口替身，不调用真实模型、不发起外部网络请求。当前快照共
1158 项；在带完整框架依赖的独立环境中为 1155 通过、3 项跳过（需要可选的真实公告缓存，
不计为通过）。

| 入口 | 职责 |
|---|---|
| [cli.py](zhiyunbox/cli.py)、[app.py](zhiyunbox/app.py) | 命令、体验隔离、资源装配与关闭 |
| [understand.py](zhiyunbox/understand.py)、[orchestrator.py](zhiyunbox/orchestrator.py)、[services.py](zhiyunbox/services.py) | 需求候选校验、业务编排、确认、纠正与撤销 |
| [checks.py](zhiyunbox/checks.py)、[rules.py](zhiyunbox/rules.py) | 查证执行、事实核验与业务判定 |
| [extraction.py](zhiyunbox/extraction.py)、[income_assertions.py](zhiyunbox/income_assertions.py) | 连续原文分块、续读检查点、收入期间与数值绑定 |
| [framework.py](zhiyunbox/framework.py)、[runtime.py](zhiyunbox/runtime.py) | QwenPaw 工具循环、调度与心跳 |
| [memory.py](zhiyunbox/memory.py)、[memory_reme.py](zhiyunbox/memory_reme.py) | 记忆投影、生命周期与 ReMe 检索 |
| [announcement_source.py](zhiyunbox/announcement_source.py)、[announcements.py](zhiyunbox/announcements.py)、[cninfo.py](zhiyunbox/cninfo.py) | 显式主体登记、深交所/巨潮公告与逐页取证 |
| [announcement_listing.py](zhiyunbox/announcement_listing.py) | 公告列表分页、预算与跨进程续列检查点 |
