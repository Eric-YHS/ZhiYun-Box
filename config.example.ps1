# 智云盒 Agent：自部署模型的配置示例
# 复制为 config.local.ps1，填写后在当前 PowerShell 窗口运行：. .\config.local.ps1

# 用户与数据库
$env:ZHIYUNBOX_OWNER = 'my-user'
$env:ZHIYUNBOX_DB = Join-Path (Get-Location) 'output\my-agent\state.db'

# OpenAI 兼容模型接口
$env:ZHIYUNBOX_MODEL_PROVIDER = 'openai_compat'
$env:ZHIYUNBOX_MODEL_BASE_URL = 'http://localhost:8000/v1'
$env:ZHIYUNBOX_MODEL = 'your-model-name'
$env:ZHIYUNBOX_API_KEY = '' # 填写服务密钥；无鉴权的本地服务可填 local
$env:ZHIYUNBOX_MODEL_PROFILE = ''

# QwenPaw 工具循环
$env:ZHIYUNBOX_FRAMEWORK = 'qwenpaw'
$env:ZHIYUNBOX_FRAMEWORK_MODEL = 'bridge'

# 资料来源与记忆
# 来源选项：corpus、announcements、cninfo
$env:ZHIYUNBOX_SOURCE = 'corpus'
$env:ZHIYUNBOX_MEMORY = '1'
$env:ZHIYUNBOX_MEMORY_BACKEND = 'reme'
$env:ZHIYUNBOX_MEMORY_DIR = Join-Path (Get-Location) 'output\my-agent\memory'

# 模块路径
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'

# 查看配置
# .venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
