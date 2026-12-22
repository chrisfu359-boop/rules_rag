# 接口与权限

本地服务启动后可打开 [OpenAPI 交互文档](http://127.0.0.1:8000/docs)。登录请求发送 JSON，后续请求沿用服务端设置的 Cookie。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/ready` | 查看运行模式、就绪状态和异常原因 |
| GET | `/api/health` | 检查服务状态 |
| POST | `/api/auth/login` | 提交 `username` 和 `password` |
| GET | `/api/orders/mine` | 买家查看本人订单，可按 `status` 筛选 |
| POST | `/api/orders/{order_no}/refund` | 申请售后，提交 `kind` 和 `reason` |
| POST | `/api/chat/ask` | 提交 `query`，追问时带回 `session_id` |
| POST | `/api/admin/retrieval-probe` | 管理员检查检索通道及排序结果 |
| POST | `/api/admin/rules/imports` | 管理员上传规则文件并创建批次 |

## 规则批次

在 `/api/admin/rules/imports/{batch_id}` 后追加 `/parse`、`/confirm`、`/publish` 或 `/rollback`，通过 POST 请求执行对应操作。确认前用 GET 请求 `/diff` 核对差异。

排查访问失败时，先核对当前登录账号与有效会话，再核对角色、订单或店铺归属。未登录请求受保护接口通常返回 401，角色不符返回 403，部分不可见资源返回 404。
