# 安装与依赖

已验证环境：Windows、Python 3.13.14。QwenPaw 2.2.1 声明支持 Python `>=3.11,<3.14`。以下
命令从仓库根目录（包含 `agent/`）执行。

## 安装完整框架

需要 QwenPaw 工具循环与 ReMe 记忆时使用本节的完整依赖：

```powershell
py -3.13 -m venv .venv-agent
if ($LASTEXITCODE -ne 0) { throw 'Python环境创建失败，请保留日志并诊断' }
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请保留日志并诊断' }
.venv-agent\Scripts\python.exe -m pip check
if ($LASTEXITCODE -ne 0) { throw '依赖检查失败，请保留日志并诊断' }
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')

.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\first-trial --source corpus --seconds 15
```

`demo` 固定使用 builtin 工具循环与离线解析；`trial` 默认用离线模型驱动真实 QwenPaw，并启用
ReMe 本地 BM25 和有界调度，无需模型或 embedding 凭据。公开公告另需网络；真实模型按 README
配置后显式加 `--real-model`。输出中的实际组件和状态是本次启用结果。

## 只安装核心依赖

只需要核心离线 demo 时，把安装文件换成 `agent/requirements.txt`：

```powershell
py -3.13 -m venv .venv-agent
if ($LASTEXITCODE -ne 0) { throw 'Python环境创建失败，请保留日志并诊断' }
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements.txt
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请保留日志并诊断' }
.venv-agent\Scripts\python.exe -m pip check
if ($LASTEXITCODE -ne 0) { throw '依赖检查失败，请保留日志并诊断' }
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

核心依赖只覆盖内置工具循环、本地投影记忆、调度、HTTP 与 PDF 提取；`trial` 的 QwenPaw/ReMe
路径需要完整框架依赖，缺框架时程序会明确降级并说明原因。

| 文件 | 内容 |
| --- | --- |
| `requirements.txt` | Pydantic、APScheduler、jsonschema、httpx、pypdf、tzdata 六项固定版本 |
| `requirements-framework.txt` | 包含核心，再安装 QwenPaw 2.2.1、AgentScope 2.0.7.post1、ReMe 0.4.1.11 及导入链依赖 google-genai 2.31.0 |
| `requirements-runtime-constraints.txt` | 自动引用的 33 项关键传递依赖约束 |

其余上游依赖由 pip 正常解析，不使用 `--no-deps`。约束文件不是完整哈希锁，也不是离线 wheel
库；无法访问 PyPI 的环境需要企业自建镜像。

## 依赖健康检查

安装后建议按顺序核对，任一失败都先保留日志再诊断：

```powershell
.venv-agent\Scripts\python.exe -m pip check
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -c "import zhiyunbox.framework as f; print(f.availability())"
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

`doctor` 会给出实际启用的模型、记忆后端与来源；`framework.availability()` 返回 QwenPaw 是否
可导入及原因。两者与命令输出不一致时，以输出为准。

## Windows 构建路径过长

若 pip 构建报 WinError 206，先把源码解压或克隆到较短且可写的目录（例如 `C:\zyb`），再从该
目录执行下方命令，为本次安装使用短临时目录。若工作目录本身很深，在其下面创建临时目录仍会
遇到长路径问题。无需改变系统策略：

```powershell
$buildTemp = Join-Path (Get-Location) 'output\pip-temp'
New-Item -ItemType Directory -Path $buildTemp -Force | Out-Null
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
try {
    $env:TEMP = $buildTemp
    $env:TMP = $buildTemp
    .venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
    if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请保留日志并诊断' }
} finally {
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
}
```

## 运行回归

安装完整依赖后执行：

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

测试源码随仓库提供，使用临时数据库、受控语料和接口替身，不调用真实模型、不发起外部网络
请求。三个 `TestSavedDisclosures` 用例需要可选的真实公告缓存，未提供缓存时会明确跳过；
跳过不计为实际通过。

## 仓库内容

- `agent/zhiyunbox/*.py`：运行源码。
- `agent/tests/*.py`：测试源码。
- `agent/requirements*.txt`、README 和本说明。
- `agent/data/corpus/index.json` 及其中列出的 13 篇受控演示语料（虚构公司）。
- `agent/data/announcements/registry.json`：公开公司与项目的显式映射。

仓库不包含虚拟环境、数据库及 WAL/SHM、密钥、模型厂商个人配置、记忆目录、公告原件与
缓存、日志、心跳、数据采集管线或三端演示。运行这些入口时产生的文件由 `.gitignore` 排除。
