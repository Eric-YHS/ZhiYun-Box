# 智云盒 Agent：企业自部署模型配置示例
# 用法：复制本文件内容的设置块到当前 PowerShell 窗口，按企业实际部署填写后再运行命令。
# 不要把填好的密钥提交进仓库，也不要写进任何会提交的文件。

# --- 身份与数据库（按需） ---------------------------------------------------
$env:ZHIYUNBOX_OWNER = 'my-user'
$env:ZHIYUNBOX_DB    = (Join-Path (Get-Location) 'output\my-agent\state.db')

# --- 企业自部署模型（OpenAI 兼容接口） --------------------------------------
# openai_compat：只走真实模型；配置不全时明确报错，不会静默退回离线模型。
$env:ZHIYUNBOX_MODEL_PROVIDER = 'openai_compat'
$env:ZHIYUNBOX_MODEL_BASE_URL = 'http://localhost:8000/v1'   # 换成企业实际地址
$env:ZHIYUNBOX_MODEL          = 'your-model-name'            # 换成企业实际模型名
$env:ZHIYUNBOX_API_KEY        = ''                           # 由企业填写，勿提交
# 外部模型档案：企业部署保持为空，避免读取任何本机个人配置。
$env:ZHIYUNBOX_MODEL_PROFILE  = ''

# QwenPaw 工具循环 + 真实模型桥接；没有完整框架依赖时改用 builtin/offline 跑离线链路。
$env:ZHIYUNBOX_FRAMEWORK       = 'qwenpaw'
$env:ZHIYUNBOX_FRAMEWORK_MODEL = 'bridge'

# --- 来源与记忆（按需） -----------------------------------------------------
$env:ZHIYUNBOX_SOURCE = 'corpus'        # corpus / announcements（深交所）/ cninfo（巨潮）
$env:ZHIYUNBOX_MEMORY = '1'
$env:ZHIYUNBOX_MEMORY_BACKEND = 'reme'
$env:ZHIYUNBOX_MEMORY_DIR = (Join-Path (Get-Location) 'output\my-agent\memory')

# --- 路径 -------------------------------------------------------------------
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')

# 校验：输出应是实际启用的模型与来源；缺配置会直接报错。
# .venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
