# 仓库协作说明

## 模块分工

| 模块 | 职责 |
|---|---|
| `config.py`、`app.py` | 配置与资源装配 |
| `cli.py` | 命令、体验目录与输出 |
| `understand.py`、`orchestrator.py`、`services.py` | 需求理解、确认与变更 |
| `checks.py`、`rules.py` | 查证执行与业务判断 |
| `extraction.py`、`income_assertions.py` | 原文分块、检查点与收入断言 |
| `framework.py`、`react.py` | QwenPaw 工具循环 |
| `runtime.py` | 调度、心跳与恢复 |
| `memory.py`、`memory_reme.py` | 记忆版本与检索 |
| `announcement_source.py`、`announcements.py`、`cninfo.py`、`announcement_listing.py` | 公告取证与分页续接 |
| `storage.py` | SQLite 事务与迁移 |

## 业务约定

- 所有读取与写入按用户、事项和来源确定作用范围。
- 提交前核对当前规则版本、租约代次和持有者。
- 业务提交使用短事务，异常与中断执行回滚。
- 模型和工具调用使用剩余预算，线程退出时释放容量。
- 运行记录分别保存 `failed`、`incomplete`、`no_material`、`stale` 的结果与原因。
- 游标按连续完成的材料推进，部分读取保存检查点并安排接续。
- 正常正文接续使用短冷却，取数失败采用故障退避。
- 事实核验绑定同一原文断言中的项目、期间、指标、金额与肯否。
- 证据、提醒、理由及条件按版本保存；更正与撤销遵循各自的租约处理规则。
- 旧数据库先补齐迁移字段，再创建对应索引。

## 运行检查

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'agent'
.venv-agent\Scripts\python.exe -m zhiyunbox.cli doctor
.venv-agent\Scripts\python.exe -m zhiyunbox.cli demo
```

修改逻辑或依赖后检查相关业务流程；文档修改核对命令、配置和链接。

新增公告主体时，在 `agent/data/announcements/registry.json` 维护证券代码与项目映射。依赖维护时确认许可证并固定版本。提交前通过 `git status` 核对文件，运行数据由 `.gitignore` 管理。
