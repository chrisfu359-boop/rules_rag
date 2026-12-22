"""买家订单中心：我的订单 / 历史订单 / 申请退货退款。

**只服务买家**：`/api/orders/*` 三个接口都要求 role=buyer，
商家侧走 `/api/gov/orders`（按 shop 收口），运营走同一接口（平台视野），
管理员不参与业务订单。

归属靠 `t_order.buyer_id`：
  · buyer_id 为空（历史数据）→ 不属于任何买家，买家不可见
  · buyer_id ≠ 当前用户       → 404，不泄露订单是否存在
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import common
from api import authz, security as sec

router = APIRouter(prefix="/api/orders", tags=["orders"])

# 商品状态口径，与 t_order.status 一致
LIVE = ("待付款", "待发货", "已发货", "售后中")
DONE = ("已完成", "已关闭")
AFTERSALE_KINDS = ("仅退款", "退货退款", "换货")


class RefundIn(BaseModel):
    kind: str = "退货退款"
    reason: str = ""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


@router.get("/mine")
def mine(status: str = "", user: dict = Depends(sec.current_user)):
    """我的订单：默认全部；status 可筛（待发货/已发货/已完成/售后中…）。

    只服务买家；商家/运营请用各自的工作台接口。
    """
    authz.require_buyer(user)
    where, args = ["buyer_id=%s"], [user["id"]]
    if status:
        where.append("status=%s")
        args.append(status)
    rows = common.fetch_all(
        "SELECT order_no, shop_name, item_title, sku, qty, unit_price, amount, status, "
        "paid_at, shipped_at, received_at, carrier, tracking_no, aftersale_type, "
        "aftersale_applied_at FROM t_order WHERE " + " AND ".join(where) +
        " ORDER BY paid_at DESC, order_no DESC", tuple(args))
    counts = {r["status"]: r["n"] for r in common.fetch_all(
        "SELECT status, COUNT(*) AS n FROM t_order WHERE buyer_id=%s GROUP BY status",
        (user["id"],))}
    return {
        "items": rows,
        "counts": counts,
        "total": sum(counts.values()),
        "live": sum(counts.get(s, 0) for s in LIVE),
        "done": sum(counts.get(s, 0) for s in DONE),
    }


@router.get("/{order_no}")
def detail(order_no: str, user: dict = Depends(sec.current_user)):
    """订单详情：仅订单买家本人（商家/运营/管理员 403；他人订单 404）。

    响应保持 `{order, items}` 结构；order 走白名单序列化，不含 id / buyer_id。
    """
    o = authz.load_buyer_order(order_no, user)
    items = common.fetch_all(
        "SELECT line_no, title, sku, qty, unit_price FROM t_order_item "
        "WHERE order_no=%s ORDER BY line_no", (order_no,))
    return {"order": authz.public_order(o), "items": items}


@router.post("/{order_no}/refund")
def apply_refund(order_no: str, body: RefundIn, user: dict = Depends(sec.current_user)):
    """买家申请退货退款/换货：订单置「售后中」，记录类型、原因与申请时间。

    只允许订单买家本人调用；越权失败在改库之前就返回，不会留下任何副作用。
    """
    o = authz.load_buyer_order(order_no, user)
    if o["status"] in ("待付款", "已关闭"):
        raise HTTPException(400, "该订单当前不可申请售后")
    if o["status"] == "售后中":
        raise HTTPException(400, "该订单已在售后处理中")
    kind = (body.kind or "退货退款").strip()
    if kind not in AFTERSALE_KINDS:
        kind = "退货退款"
    ts = _now()
    with common.tx() as t:
        count=t.execute(
            "UPDATE t_order SET status='售后中', aftersale_type=%s, aftersale_applied_at=%s, "
            "remarks=%s WHERE order_no=%s AND buyer_id=%s AND status=%s",
            (kind, ts, (body.reason or "")[:200], order_no, user["id"], o["status"]))
        if count!=1:
            raise HTTPException(409,"订单状态已更新，请刷新后查看")
        from api.schema import audit_tx
        audit_tx(t,user["id"],"refund_apply",str(o["id"]),detail=kind)
    return {"ok": True, "order_no": order_no, "aftersale_type": kind, "applied_at": ts}
