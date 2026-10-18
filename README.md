# 智云盒 Agent

智云盒的 Agent 后端：用一句自然语言交代金融项目跟踪需求，Agent 保存关注理由、提醒条件和
任务计划，按计划读取公开资料、核验项目投产或收入证据，在条件满足时生成本地提醒；支持条件
更正、确认、撤销、停止、恢复和持久记忆。

## 能力

- 自然语言建立关注：保存原始需求、关注理由、提醒条件、计划与版本。
- 只读取证：QwenPaw 工具循环只注册只读工具，模型负责提出候选，是否成为事实由业务规则决定。
- 公开资料核验：深交所、巨潮公告来源；主体必须先登记，不按名称相似自动归属。
- 持续检查：APScheduler 按计划触发，Outbox 负责本地提醒投递与恢复。
- 本地记忆：ReMe 本地 BM25 检索，按用户、事项与来源范围核对。
- 条件变更：确认、更正、撤销、停止、恢复都有版本与租约代次约束；历史提醒和原证据不改写。

## 目录

```
agent/
  zhiyunbox/                     运行源码
  tests/                         测试（临时库、受控语料、接口替身）
  docs/INSTALLATION.md           安装与依赖说明
  requirements.txt               核心依赖（离线 demo）
  requirements-framework.txt     完整框架依赖（QwenPaw + ReMe）
  requirements-runtime-constraints.txt
  data/corpus/                   受控演示语料（虚构公司，13 篇 + 索引）
  data/announcements/registry.json  公开公告主体映射（证券代码 → 公司/项目）
config.example.ps1               企业自部署模型的配置示例
```

## 环境

- Windows 10/11 + PowerShell 5.1 及以上（已在 Windows + PowerShell 实测）。
- Python 3.13（已验证 3.13.14）。QwenPaw 2.2.1 声明支持 `>=3.11,<3.14`。
- 业务状态保存在本地 SQLite 数据库。

## 安装

所有命令都在仓库根目录执行。首次安装时创建虚拟环境，后续使用现有环境。

```powershell
py -3.13 -m venv .venv-agent

# 只跑离线 demo：核心依赖
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements.txt

.venv-agent\Scripts\python.exe -m pip check
```

QwenPaw 工具循环与 ReMe 记忆使用完整框架依赖（包含核心依赖）：

```powershell
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
```

依赖从 PyPI 在线安装，约束文件用于固定关键传递依赖的版本。安装细节与 Windows 长路径
问题的处理见 [agent/docs/INSTALLATION.md](agent/docs/INSTALLATION.md)。

## 最短离线演示

`demo` 固定使用离线模型与受控语料，不需要模型凭据和网络：

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

每次在 `output/demo/<随机编号>/` 下新建独立数据库；`demo --db 路径` 可指定新库，遇到已存在
的库或 WAL/SHM 文件会拒绝覆盖。`doctor` 可查看当前实际启用的模型、记忆与来源：

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
```

## QwenPaw + ReMe + 受控语料

`trial` 是一个目录、一个库的隔离体验：真实 QwenPaw 工具循环、ReMe 本地 BM25、受控语料和
有界调度，默认离线模型（不需要凭据）：

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\first-trial --source corpus --seconds 15
```

输出会列出本次实际启用的运行时、模型、记忆后端与来源，并给出继续调度和重置体验目录的可
执行命令。换公开公告来源时使用 `--source announcements`（深交所）或 `--source cninfo`
（巨潮），需要网络；有资料不等于条件成立，是否提醒由业务核验决定。

## 连接企业自部署模型

模型走 OpenAI 兼容接口。在运行命令的同一个 PowerShell 窗口设置服务地址、模型名和密钥，
即可连接企业自部署模型。

| 变量 | 说明 | 示例 |
|---|---|---|
| `ZHIYUNBOX_MODEL_PROVIDER` | `openai_compat` 表示只走真实模型，配置不全直接报错 | `openai_compat` |
| `ZHIYUNBOX_MODEL_BASE_URL` | OpenAI 兼容接口地址 | `http://localhost:8000/v1` |
| `ZHIYUNBOX_MODEL` | 模型名（以企业部署实际提供为准） | `your-model-name` |
| `ZHIYUNBOX_API_KEY` | 企业自己的密钥；不要写入仓库 | 由企业填写 |
| `ZHIYUNBOX_FRAMEWORK` | 工具循环运行时 | `qwenpaw` |
| `ZHIYUNBOX_FRAMEWORK_MODEL` | `bridge` 表示把真实模型接到 QwenPaw 循环 | `bridge` |
| `ZHIYUNBOX_MODEL_PROFILE` | 外部配置档案；企业部署请保持为空 | 空 |

配置示例见 [config.example.ps1](config.example.ps1)，复制到本地 shell 填写即可。

```powershell
$env:ZHIYUNBOX_MODEL_PROVIDER = 'openai_compat'
$env:ZHIYUNBOX_MODEL_BASE_URL = 'http://localhost:8000/v1'
$env:ZHIYUNBOX_MODEL         = 'your-model-name'
$env:ZHIYUNBOX_API_KEY       = '<企业密钥>'
$env:ZHIYUNBOX_FRAMEWORK     = 'qwenpaw'
$env:ZHIYUNBOX_FRAMEWORK_MODEL = 'bridge'
$env:ZHIYUNBOX_MODEL_PROFILE = ''
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')

.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
```

`doctor` 输出里的运行时与模型名称是本次实际启用结果。要点：

- 默认 `ZHIYUNBOX_MODEL_PROVIDER=auto`：有完整凭据才走真实模型，缺凭据时降级为离线解析型
  模型以保证工程可运行；企业验证真实模型能力时请显式设为 `openai_compat`，缺配置会直接报错。
- 密钥优先读 `ZHIYUNBOX_API_KEY`，也可用 `ZHIYUNBOX_API_KEY_ENV` 指定别的变量名；未设置
  时才兼容 `DASHSCOPE_API_KEY` / `OPENAI_API_KEY`。密钥只在内存使用，不写入仓库或日志。
- 当前客户端总是发送 `Authorization: Bearer <key>`，因此即使内网部署不做鉴权，也需要填一
  个占位密钥，否则按“配置不完整”报错。
- 模型接口使用 OpenAI 兼容的 Chat Completions 协议，配置通过当前 shell 的环境变量提供。

## 日常使用

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
$db = 'output\my-agent\state.db'

.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watches
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watch <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db check <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "我关心的是这条产线能否贡献收入，不是投产就提醒" --watch <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db change <change_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db undo <change_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db inbox
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db stop <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db resume <watch_id>
```

多目标变更等需要确认的操作会返回预览和完整确认命令；疑问、引用和否定不会授权执行。
`stop` 停止关注并保留历史，`resume` 恢复。成功更正、撤销或恢复后，沿输出的 `serve` 命令
继续办理到期任务与队列；命令返回不会驻留调度。

## 状态与调度

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db status
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db trace <watch_id>
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db memory --query "一期项目 投产"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db memory --history
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db serve --seconds 900 --heartbeat output\my-agent\heartbeat.json
```

`serve --until 00:05` 按本地时区运行到指定时间；`--stop-file 路径` 支持文件触发退出；不带
期限则运行到 Ctrl+C。停止先阻止新工作并等待已开始的有界查证收尾，再关库。

`check` 正常退出不等于查证完整成功：查看 `status/source_status`、`unread_documents` 与
`trace`。`failed/incomplete` 保留合法进度，自动补查须让同一配置的 `serve` 继续运行至重试
到期。普通 `ask` 创建关注后不会驻留调度，需沿回复中的 `serve` 命令继续。

## 测试

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

测试全部使用临时数据库、受控语料与接口替身，不调用真实模型、不发起外部网络请求。当前
快照共 1158 项：在有完整框架依赖的独立环境中运行结果为 1155 通过、3 项跳过——跳过的三项
需要可选的真实公告缓存（`TestSavedDisclosures`）；提供缓存后可执行这三项测试。

## 运行数据

- 业务状态保存在指定的 SQLite 数据库；`trial` 的数据库、记忆和公告缓存保存在体验目录。
- `.gitignore` 排除运行产物；提交前通过 `git status` 核对待提交文件。
- 新增公告跟踪对象时，在 `agent/data/announcements/registry.json` 登记证券代码与项目。

## 第三方依赖

运行依赖与固定版本见 `agent/requirements*.txt`。这些第三方包按各自上游许可证分发。
