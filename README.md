# 智云盒 Agent

用一句话交代项目跟踪需求，智云盒会保存关注理由和提醒条件，按计划查阅资料，整理变化及依据，在条件满足时提醒。

## 功能

- 建立关注：记录公司、项目、关注理由、提醒条件和检查计划。
- 查证资料：通过 QwenPaw 调用取证工具，读取公告并核对原文。
- 持续跟进：APScheduler 定时检查，Outbox 管理提醒和重试任务。
- 保存记忆：ReMe 本地 BM25 检索用户偏好、事项背景和已确认条件。
- 调整关注：支持修改、确认、撤销、停止和恢复，相关任务与提醒同步更新。
- 查看依据：每条判断关联来源资料，支持回看查证过程和历史版本。

## 环境

- Windows 10/11，PowerShell 5.1 及以上。
- Python 3.13。QwenPaw 支持 Python `>=3.11,<3.14`。
- SQLite 保存业务状态。

## 安装

在仓库根目录执行。首次安装创建虚拟环境，后续使用现有环境。

```powershell
py -3.13 -m venv .venv-agent
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
.venv-agent\Scripts\python.exe -m pip check
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
```

完整依赖提供 QwenPaw、ReMe 及公告处理能力。离线演示可选用核心依赖 `agent/requirements.txt`。

更多安装选项见 [安装说明](agent/docs/INSTALLATION.md)。

## 快速体验

运行七步演示，查看建立关注、跨进程恢复、定时复核、条件更正和撤销：

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

运行 QwenPaw 与 ReMe 组合体验：

```powershell
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\first-trial --source corpus --seconds 15
```

`demo` 和默认 `trial` 使用离线模型及演示资料。`trial` 将数据库、记忆和心跳保存在指定目录，并输出继续操作的命令。

## 交互演示

用浏览器直接打开 `demo/` 下的页面：

- [三端联动体验](demo/智云盒_三端联动体验.html)：电脑工作台、墨水屏和 3D 桌宠同步显示同一条变化。在墨水屏或桌宠机身三键上直接标为已看、延后 30 分钟或停止，电脑端同步更新并可撤销；左上角“体验重置”恢复初始关注与待看。
- [项目跟进工作台](demo/智云盒_项目跟进工作台.html)：电脑端单独页面，包含动态、我的关注、稍后提醒、关注偏好和资料库。

演示记录保存在浏览器本地存储。

## 连接自部署模型

模型接口采用 OpenAI 兼容的 Chat Completions 协议。复制 [配置示例](config.example.ps1) 到 `config.local.ps1`，填写服务地址、模型名和密钥，在当前 PowerShell 窗口加载配置：

```powershell
. .\config.local.ps1
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --real-model --dir output\model-trial --source corpus --seconds 15
```

| 配置 | 用途 |
|---|---|
| `ZHIYUNBOX_MODEL_PROVIDER` | 设置为 `openai_compat` |
| `ZHIYUNBOX_MODEL_BASE_URL` | 服务地址，如 `http://localhost:8000/v1` |
| `ZHIYUNBOX_MODEL` | 服务提供的模型名 |
| `ZHIYUNBOX_API_KEY` | 服务密钥；无鉴权的本地服务可填 `local` |
| `ZHIYUNBOX_FRAMEWORK` | 设置为 `qwenpaw` |
| `ZHIYUNBOX_FRAMEWORK_MODEL` | 设置为 `bridge` |
| `ZHIYUNBOX_MODEL_PROFILE` | 使用上述配置时留空 |

客户端通过 `Authorization: Bearer <key>` 发送密钥。配置由当前 shell 的环境变量提供。

## 日常操作

```powershell
$db = 'output\my-agent\state.db'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "帮我盯住华曦新材料的一期项目，正式投产的时候提醒我"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watches
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db inbox
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db serve --seconds 900
```

将返回的事项标识填入 `$watchId`，查看详情或调整条件：

```powershell
$watchId = '返回的watch_id'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db watch $watchId
.venv-agent\Scripts\python.exe -m zhiyunbox.cli --db $db ask "提醒条件改为项目收入证据" --watch $watchId
```

修改后的回复会给出确认、撤销和继续调度命令。`serve` 运行期间处理定时检查及队列任务。

## 公告来源

`trial` 通过 `--source announcements` 读取深交所公告，通过 `--source cninfo` 读取巨潮公告。

新增关注对象时，在 `agent/data/announcements/registry.json` 登记证券代码、公司与项目的对应关系。公告查询和下载需要联网。

## 工程目录

| 路径 | 内容 |
|---|---|
| `agent/zhiyunbox/` | Agent 运行源码 |
| `agent/data/corpus/` | 13篇演示资料及索引 |
| `agent/data/announcements/registry.json` | 公告主体与项目映射 |
| `demo/` | 三端联动与电脑工作台交互演示 |
| `agent/requirements*.txt` | 依赖版本及约束 |
| `config.example.ps1` | 自部署模型的配置示例 |

详细操作见 [使用说明](agent/README.md)，模块职责见 [仓库协作说明](AGENTS.md)。

运行数据保存在所选数据库与体验目录，`.gitignore` 管理运行产物。第三方依赖按各自上游许可证分发。
