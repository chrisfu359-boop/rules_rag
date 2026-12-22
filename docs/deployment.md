# 运行配置

在项目根目录执行命令。Windows 启动脚本使用 `.venv\Scripts\python.exe`。先按[首页](../README.md)创建虚拟环境和样例库。已有数据库请先备份，初始化命令检测到 `data/rules.db` 时直接退出。

| 入口 | 模式 |
| --- | --- |
| `start.bat` 或 `start-full.bat` | 启动完整服务，使用 MySQL、Redis、Milvus |
| `start-offline.bat` | 使用 SQLite 和本地检索，关闭外部大模型 |
| `python run.py --mode local` | 使用 SQLite 和本地检索，按配置启用外部大模型 |

## 完整版前置条件

1. 在虚拟环境中执行 `python -m pip install -r requirements-ai.txt`。设置 `BGE_M3_PATH` 和 `BGE_RERANKER_PATH`，分别指向本机 BGE-M3 和 bge-reranker-large 权重目录。
2. 启动 Docker Desktop，确保 Docker Compose 可用。`compose.vector.yml` 管理向量服务，Milvus 使用本机端口 29530。
3. 按 `service/infrastructure.py` 配置 `FM_EXTENSIONS`，其下应有 `MySQL8.0.12/bin/mysqld.exe` 和 `redis3.0.504/redis-server.exe`。专用端口分别为 23307、26379。首次空库从本地 SQLite 导入，不覆盖已有业务库。
4. 外部模型参数参考 `.env.example`，密钥仅写在本机 `.env`。确认允许发送的数据范围后再启用外部调用。

运行 `check.bat` 核对状态。模式共用 8000 端口，切换前使用 `stop.bat` 停止应用。需要关闭配套数据服务时再运行 `stop-data.bat`。保留 `.fm_state`，其中包含本机数据库和服务配置。

样例账号限本地隔离环境使用。对外部署前更换账号和密钥，检查 HTTPS、Cookie 安全选项和备份策略。
