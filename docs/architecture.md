# 系统架构

`run.py` 选择运行模式并启动 FastAPI。`app.py` 注册业务路由，提供 `web/` 的 HTML、脚本和样式。页面与接口同源，浏览器登录后沿用会话 Cookie。

## 规则问答

1. `api/chat.py` 接收提问，处理用户身份与会话。涉及订单时，先确认当前账号有权查看该订单。
2. `service/qa.py` 组织查询。`nlp/` 负责分类和路由，`retrieval/` 负责词法检索、可选向量召回与精排。
3. `generation/` 根据候选条款组织回答。排查问题时依次查看条款来源、召回通道、重排状态和回答生成方式。

## 业务操作

订单、客服和监管接口分别位于 `api/orders.py`、`cs.py` 和 `gov.py`。权限检查在服务端执行。修改订单状态或处罚记录时，应同时检查业务条件、事务范围和重复请求的处理。

数据库访问由 `common.py` 提供。规则导入见 `service/rule_import.py`，离线变更处理见 `pipeline/change_pipeline.py`。
