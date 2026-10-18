# 安装与依赖

使用 Windows、PowerShell 5.1及以上、Python 3.13。在仓库根目录执行以下命令。

## 完整安装

```powershell
py -3.13 -m venv .venv-agent
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
.venv-agent\Scripts\python.exe -m pip check
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli trial --dir output\first-trial --source corpus --seconds 15
```

完整安装提供 QwenPaw 工具循环、ReMe 本地 BM25、公告处理和调度能力。默认体验使用离线模型；连接模型服务时填写 [配置示例](../../config.example.ps1)，再运行 `trial --real-model`。

## 核心安装

核心依赖提供离线演示、SQLite 状态存储、内置工具循环、调度与资料处理。

```powershell
py -3.13 -m venv .venv-agent
.venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements.txt
.venv-agent\Scripts\python.exe -m pip check
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

后续升级至完整环境时，在现有虚拟环境安装 `agent/requirements-framework.txt`。

## 依赖文件

| 文件 | 内容 |
|---|---|
| `requirements.txt` | Pydantic、APScheduler、jsonschema、httpx、pypdf、tzdata |
| `requirements-framework.txt` | 核心依赖、QwenPaw 2.2.1、AgentScope 2.0.7.post1、ReMe 0.4.1.11、google-genai 2.31.0 |
| `requirements-runtime-constraints.txt` | 关键传递依赖的版本约束 |

依赖从 PyPI 在线安装。使用其他包镜像时，将 `--index-url` 替换为对应地址。QwenPaw 支持 Python `>=3.11,<3.14`。

## 检查环境

```powershell
.venv-agent\Scripts\python.exe -m pip check
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
```

`doctor` 展示当前数据库、用户、模型、来源和记忆配置。

## Windows 长路径处理

遇到 WinError 206 时，将仓库放到较短路径，如 `C:\zyb`，并使用当前目录下的临时文件夹安装：

```powershell
$buildTemp = Join-Path (Get-Location) 'output\pip-temp'
New-Item -ItemType Directory -Path $buildTemp -Force | Out-Null
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
try {
    $env:TEMP = $buildTemp
    $env:TMP = $buildTemp
    .venv-agent\Scripts\python.exe -m pip --isolated install --index-url https://pypi.org/simple -r agent\requirements-framework.txt
} finally {
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
}
```

## 运行测试

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

测试采用临时数据库、演示资料和接口替身。`TestSavedDisclosures` 中3项读取本地真实公告缓存，提供缓存后可运行。
