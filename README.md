# 丰贸电商平台

围绕订单和平台规则处理售后问题。买家可以查订单、咨询规则和申请售后，商家可以接待咨询，平台运营处理纠纷和申诉，管理员维护规则库。

## 启动

已配置完整环境的 Windows 主机直接双击 `start.bat`，浏览器打开[登录页](http://127.0.0.1:8000/login)。服务使用 MySQL、Redis 和 Milvus。外部模型按本机配置启用。

新环境请先阅读[运行配置](docs/deployment.md)。只想在本机验证订单、客服和规则查询时，可在项目根目录运行以下 PowerShell 命令，使用 Python 3.10 x64 和 SQLite，不调用外部大模型。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pipeline.init_sample
.\start-offline.bat
```

| 本地角色 | 用户名 | 初始密码 | 主要入口 |
| --- | --- | --- | --- |
| 买家 | `lichen` | `123456` | `/orders` |
| 商家 | `fengxia` | `123456` | `/cs` |
| 平台运营 | `ops` | `Ops@12345` | `/platform` |
| 管理员 | `admin` | `Admin@12345` | `/rule-admin` |

样例订单为合成数据。以上账号仅供隔离的本地环境使用。请勿将样例库直接暴露到公网。

## 开发导航

| 任务 | 代码入口 | 说明 |
| --- | --- | --- |
| 了解请求如何流转 | `app.py`、`web/` | [系统架构](docs/architecture.md) |
| 修改客服、售后和纠纷处理 | `service/` | [业务流程](docs/workflows.md) |
| 对接页面与接口 | `api/` | [接口与权限](docs/api.md) |
| 维护规则和样例数据 | `pipeline/`、`data/` | [数据与版本](docs/database.md) |
| 管理运行环境 | `run.py`、`service/infrastructure.py` | [运行配置](docs/deployment.md) |
| 验证修改 | `tests/`、`eval/` | [测试与评测](docs/evaluation.md) |
