"""订单类资源的归属校验与安全序列化（子批次 1A）。

只做本批次需要的事：角色确认、订单归属、对外序列化。
不构建通用权限框架，不重构服务层 —— 纠纷、Demo、店铺设置由后续批次各自处理。

统一口径（新旧订单接口共用，避免以后规则漂移）：
  · 角色不对            → 403
  · 资源不存在          → 404
  · buyer_id 为 NULL    → 404（不属于任何买家，不是"无主可查"）
  · 资源不属于当前用户  → 404（不泄露资源是否存在）

字段策略：
  · 不用 `SELECT *`，显式列出读取字段；
  · `buyer_id` / `id` 参与归属判断，但**绝不出现在对外响应中**；
  · 新旧订单详情接口共用 `public_order()` 序列化，避免一份数据两种形状。
"""
from __future__ import annotations

from fastapi import HTTPException

import common

BUYER = "buyer"

# 对外可见的订单字段：覆盖买家正常需要的订单信息 + 物流 + 售后
PUBLIC_ORDER_FIELDS = (
    "order_no", "shop_name", "category", "amount", "status",
    "item_title", "sku", "qty", "unit_price",
    "paid_at", "shipped_at", "picked_at", "received_at",
    "carrier", "tracking_no",
    "aftersale_type", "aftersale_applied_at", "remarks",
)

# 仅用于归属校验、不对外返回的内部字段
INTERNAL_ORDER_FIELDS = ("id", "buyer_id")

_SELECT_ORDER_SQL = (
    "SELECT " + ", ".join(PUBLIC_ORDER_FIELDS + INTERNAL_ORDER_FIELDS)
    + " FROM t_order WHERE order_no=%s"
)


def require_buyer(user: dict) -> dict:
    """买家订单中心只服务买家；其他角色一律 403。"""
    if user.get("role") != BUYER:
        raise HTTPException(403, "仅买家账号可访问订单中心")
    return user


def load_buyer_order(order_no: str, user: dict) -> dict:
    """加载并校验「当前买家自己的订单」。

    顾客订单中心（`/api/orders/*`）与旧版 `/api/order/{order_no}` 共用此函数，
    保证两条路以后不会各自演化出不同的归属规则。

    返回的是含 `id` / `buyer_id` 的原始行 —— **只给校验用**，
    对外响应必须再过一层 `public_order()`。
    """
    require_buyer(user)
    rows = common.fetch_all(_SELECT_ORDER_SQL, (order_no,))
    if not rows:
        raise HTTPException(404, "订单不存在")
    o = rows[0]
    # None != int：未绑定买家的历史订单天然被这一行排除，不需要额外分支
    if o.get("buyer_id") != user["id"]:
        raise HTTPException(404, "订单不存在")
    return o


def public_order(o: dict) -> dict:
    """订单对外序列化：显式白名单，剔除主键与归属字段。"""
    return {k: o.get(k) for k in PUBLIC_ORDER_FIELDS}
