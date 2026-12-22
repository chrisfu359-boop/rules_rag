# 数据与版本

`data/raw/` 存放规则源文件，`data/processed/clauses.json` 保存可用于初始化的条款。`data/faq_*.json` 保存常见问题，`data/eval/` 存放回归题集。

首次安装时通过 `pipeline/init_sample.py` 初始化 SQLite。运行 `python -m pipeline.init_sample`。已有业务数据应先备份，再在独立副本验证升级。

| 业务 | 主要表 | 核对方式 |
| --- | --- | --- |
| 身份与订单 | `t_user`、`t_order` | 核对买家 ID、订单号和售后状态 |
| 规则 | `t_rule_doc`、`t_clause`、`t_clause_version` | 从条款追溯文档和版本 |
| 规则变更 | `t_rule_import_batch` | 按批次检查解析、确认和发布时间 |
| 客服 | `t_cs_session`、`t_cs_message` | 按会话核对消息与发送方 |
| 监管 | `t_dispute`、`t_penalty`、`t_appeal` | 核对纠纷、处罚和申诉的关联 |

运行库、密钥、向量索引和生成报告留在本机。更换规则后，启用本地向量检索的环境应重建索引，再抽查新条款和失效条款。切换数据库后需独立核对数据版本，两个库不会自动同步。
