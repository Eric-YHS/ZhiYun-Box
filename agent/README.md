# 智云盒 Agent 使用说明

智云盒围绕公司和项目管理关注事项，保存理由与条件，定期查证资料，并将结果整理为提醒。

## 体验入口

所有命令从仓库根目录执行，环境安装见 [安装说明](docs/INSTALLATION.md)。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\first-trial --source corpus --seconds 15
```

| 入口 | 体验内容 |
|---|---|
| `demo` | 七步演示：建立关注、状态恢复、复核、纠正、独立事项、撤销和收件箱 |
| `trial --source corpus` | QwenPaw、ReMe、演示资料和15秒调度 |
| `trial --source announcements` | 深交所公开公告 |
| `trial --source cninfo` | 巨潮公开公告 |
| `trial --real-model` | 调用已配置的模型服务 |

`demo` 每次创建 `output/demo/<随机编号>/demo.db`。`trial` 在指定目录保存数据库、记忆、公告缓存和心跳。同目录、同用户、同来源、同原话再次运行时，会继续原关注。

首次体验选择空目录，同一目录按顺序运行。重新开始时，使用输出中的 `trial --reset` 命令。`--seconds` 控制调度时长，首次查证及已开始的任务按单轮预算收尾。

## 建立关注

```powershell
$db = 'output\my-agent\state.db'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我，我看好它的新增产能"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watches
```

回复包含事项标识和下一步命令。将标识填入 `$watchId`，后续沿用同一数据库与用户：

```powershell
$watchId = '返回的watch_id'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watch $watchId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db check $watchId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db inbox
```

待补充的请求会返回绑定草稿的续答命令；需要确认的修改会返回预览和完整确认命令。

## 调整条件

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "提醒条件改为项目收入证据" --watch $watchId
```

将回复中的变更标识填入 `$changeId`，查看变更或撤销：

```powershell
$changeId = '返回的change_id'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db change $changeId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db undo $changeId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db stop $watchId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db resume $watchId
```

条件修改后，相关任务按新版本重评。关注理由、条件和来源资料各自保留版本，可通过事项详情和变更记录回看。

## 持续运行

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db serve --seconds 900 --heartbeat output\my-agent\heartbeat.json
```

`ask` 保存关注，`serve` 执行持续检查和队列任务。操作回复中的完整 `serve` 命令会带上当前数据库、用户、来源与模型配置。

| 参数 | 用法 |
|---|---|
| `--seconds 900` | 运行15分钟 |
| `--until 00:05` | 运行到本地时间00:05；当天已过时顺延次日 |
| `--stop-file 路径` | 文件出现时退出 |
| Ctrl+C | 手动停止 |

省略时长参数可持续运行。退出时等待已开始的有界任务收尾，并关闭应用资源。

## 状态与记忆

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db status
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db trace $watchId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db memory --query "一期项目 投产"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db memory --history
```

`status` 展示运行时、模型、来源和记忆状态。`trace` 展示最近一次查证的工具轨迹、证据和读取进度。`memory --query` 查看本次召回，`--history` 回看记忆版本。

| 查证状态 | 含义与后续动作 |
|---|---|
| `committed` | 已提交本轮结果，可结合 `unread_documents` 查看剩余材料 |
| `no_material` | 本轮查询完成，沿现有计划继续跟进 |
| `incomplete` | 已保存读取进度，运行 `serve` 接续处理 |
| `failed` | 按记录的原因与重试时间继续处理 |
| `stale` | 当前规则或执行代次已更新，该轮保留为历史 |

## 配置

配置通过环境变量设置，显式命令行参数优先。

| 环境变量 | 用途 |
|---|---|
| `ZHIYUNBOX_DB` / `ZHIYUNBOX_OWNER` | 数据库路径与用户标识 |
| `ZHIYUNBOX_SOURCE` | `corpus`、`http`、`announcements`、`cninfo` |
| `ZHIYUNBOX_MODEL_PROVIDER` | `auto`、`heuristic`、`openai_compat` |
| `ZHIYUNBOX_MODEL_BASE_URL` / `ZHIYUNBOX_MODEL` / `ZHIYUNBOX_API_KEY` | 模型服务地址、模型名与密钥 |
| `ZHIYUNBOX_API_KEY_ENV` | 指定密钥变量，默认 `ZHIYUNBOX_API_KEY` |
| `ZHIYUNBOX_MODEL_PROFILE` | 可选模型档案；直接设置接口时留空 |
| `ZHIYUNBOX_FRAMEWORK` / `ZHIYUNBOX_FRAMEWORK_MODEL` | 运行时与模型桥接模式 |
| `ZHIYUNBOX_MEMORY` / `ZHIYUNBOX_MEMORY_BACKEND` / `ZHIYUNBOX_MEMORY_DIR` | 记忆开关、后端与目录 |
| `ZHIYUNBOX_CRON` / `ZHIYUNBOX_TZ` | 检查计划与时区，默认 `30 19 * * *` 和 `Asia/Shanghai` |

接入模型时使用 `openai_compat`、`qwenpaw` 和 `bridge` 的组合，填写地址、模型名与密钥。配置示例见 [config.example.ps1](../config.example.ps1)。

密钥优先取指定环境变量，其次取所选模型档案，再读取 `DASHSCOPE_API_KEY` 或 `OPENAI_API_KEY`。

## 执行流程

```mermaid
flowchart LR
    U[用户请求] --> I[识别公司、项目与条件]
    I --> D[必要补充与确认]
    D --> S[(SQLite：事项与计划)]
    T[首次检查或定时触发] --> C[读取当前任务]
    S --> C
    C --> A[QwenPaw：调用取证工具]
    A --> E[资料与候选事实]
    E --> R[原文核验与条件判断]
    R --> S
    R --> O[Outbox：本地提醒]
    A --> Q[保存进度与安排接续]
    Q --> C
    S --> M[ReMe：记忆检索]
    M --> I
```

## 核验与接续

收入证据按项目、期间、指标、金额和原文出处核对；投产证据按披露中的项目与状态核对。提醒附带依据，事项详情保留判断和资料的版本记录。

长文按原文哈希和读取范围保存检查点，后续检查从已有进度接续。公告列表跨进程保存分页与轮转位置。正常正文续读使用短冷却，取数故障按退避计划重试。

PDF 解析缓存最多保存4份、合计4MiB的页快照。每次下载核对原件 SHA，再使用对应快照。

## 测试与代码

```powershell
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

测试使用临时数据库、演示资料和接口替身。当前共1158项，完整框架环境中1155项通过，3项依赖真实公告缓存。

| 模块 | 职责 |
|---|---|
| [cli.py](zhiyunbox/cli.py)、[app.py](zhiyunbox/app.py) | 命令与资源装配 |
| [understand.py](zhiyunbox/understand.py)、[orchestrator.py](zhiyunbox/orchestrator.py)、[services.py](zhiyunbox/services.py) | 需求、确认与变更 |
| [checks.py](zhiyunbox/checks.py)、[rules.py](zhiyunbox/rules.py) | 查证与业务判断 |
| [extraction.py](zhiyunbox/extraction.py)、[income_assertions.py](zhiyunbox/income_assertions.py) | 原文读取与收入断言 |
| [framework.py](zhiyunbox/framework.py)、[runtime.py](zhiyunbox/runtime.py) | 工具循环与调度 |
| [memory.py](zhiyunbox/memory.py)、[memory_reme.py](zhiyunbox/memory_reme.py) | 记忆与检索 |
| [announcement_source.py](zhiyunbox/announcement_source.py)、[announcements.py](zhiyunbox/announcements.py)、[cninfo.py](zhiyunbox/cninfo.py)、[announcement_listing.py](zhiyunbox/announcement_listing.py) | 公告查询与取证 |
