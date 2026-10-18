# 仓库协作说明

本文件描述本仓库的代码分层、必须保持的业务不变量和验证方式，供参与维护的同事与自动化
工具参考。

## 分层

| 模块 | 职责 |
|---|---|
| `config.py`、`app.py` | 配置装配、资源创建与关闭 |
| `cli.py` | 命令行入口、体验目录隔离、输出 |
| `understand.py`、`orchestrator.py`、`services.py` | 需求理解、确认、纠正、撤销、编排 |
| `checks.py`、`rules.py` | 查证执行、事实核验与业务判定 |
| `extraction.py`、`income_assertions.py` | 原文分块、续读检查点、期间与金额绑定 |
| `framework.py`、`react.py` | QwenPaw 工具循环、只读取证工具 |
| `runtime.py` | APScheduler、心跳、恢复与退出 |
| `memory.py`、`memory_reme.py` | 记忆投影、生命周期、ReMe BM25 检索 |
| `announcement_source.py`、`announcements.py`、`cninfo.py`、`announcement_listing.py` | 公告来源、逐页取证与跨进程续列 |
| `storage.py` | SQLite 状态、事务与迁移 |

## 必须保持的不变量

- 用户、事项与来源隔离：查询与写入都带 owner 与作用范围，不跨用户借用。
- 版本、租约代次与持有者准入：只有当前代次、当前持有者能落终态。
- 短事务与中断回滚：异常（含中断）不得留下半提交状态。
- 超时与晚回：超过截止时间的模型或工具结果没有写入权；线程真正退出后才释放容量。
- 状态区分：`failed` / `incomplete` / `no_material` / `stale` 不混用，失败不能冒充查无材料。
- 游标只推进连续成功前缀；部分读取保留合法进度并安排补查。
- 正常正文续读的短冷却与故障退避分开，退避只由取数失败触发。
- 事实必须绑定同一条来源断言（项目、期间、指标、金额与肯否），公司整体口径、对照期金额、
  试生产或计划投产不能代替目标事实。
- 原证据、历史提醒和理由出处不改写；更正与撤销对租约代次的处理不同。
- 旧库先补迁移列，再创建依赖这些列的索引。

## 修改与验证

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'agent')
.venv-agent\Scripts\python.exe -m unittest discover -s agent\tests -v
```

- 全部测试使用临时数据库、受控语料与接口替身，不联网、不调用真实模型。
- 改生产逻辑或依赖后必须重跑完整测试；只改文档时注明所继承的测试结果与对应的源码快照。
- 新增公开公告主体时，只登记公开公司与项目标识，并在 `agent/data/announcements/registry.json`
  中显式维护，不按名称相似自动归属。
- 不把数据库、密钥、公告原件/缓存、记忆目录、日志或运行时产物提交进仓库。

## 边界

本仓库只包含 Agent 后端。三端交互原型、数据采集管线和企业内部资料不在本仓库范围；新增
外部依赖前先确认许可证与版本固定方式。
