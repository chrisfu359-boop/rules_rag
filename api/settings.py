"""个人设置：资料、偏好、店铺信息。"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import common
from api import schema, security as sec

router = APIRouter(prefix="/api/settings", tags=["settings"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SCENES = {"", "after_sale", "logistics", "ad_compliance", "product_info", "penalty"}


class ProfileIn(BaseModel):
    display_name: str
    email: str


class PrefIn(BaseModel):
    theme: str | None = "auto"
    default_scene: str | None = ""
    answer_style: str | None = "business"


class ShopIn(BaseModel):
    name: str
    platform: str | None = "淘宝"
    category: str | None = ""
    contact_phone: str | None = ""


@router.get("")
def get_all(user: dict = Depends(sec.current_user)):
    pref = common.fetch_all("SELECT * FROM t_user_pref WHERE user_id=%s", (user["id"],))
    shop = None
    if user.get("shop_id"):
        rows = common.fetch_all("SELECT * FROM t_shop WHERE id=%s", (user["shop_id"],))
        shop = rows[0] if rows else None
    return {
        "user": sec.public_user(user),
        "pref": pref[0] if pref else {"theme": "auto", "default_scene": "", "answer_style": "business"},
        "shop": shop,
        "scenes": [
            {"key": "", "label": "自动识别"},
            {"key": "after_sale", "label": "售后/退换"},
            {"key": "logistics", "label": "物流/发货"},
            {"key": "ad_compliance", "label": "广告合规"},
            {"key": "product_info", "label": "商品信息"},
            {"key": "penalty", "label": "违规/处罚"},
        ],
    }


@router.put("/profile")
def update_profile(body: ProfileIn, user: dict = Depends(sec.current_user)):
    name = (body.display_name or "").strip()
    email = (body.email or "").strip().lower()
    if not name:
        raise HTTPException(400, "昵称不能为空")
    if len(name) > 60:
        raise HTTPException(400, "昵称最多 60 字")
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "邮箱格式不正确")
    dup = common.fetch_all("SELECT id FROM t_user WHERE email=%s AND id<>%s", (email, user["id"]))
    if dup:
        raise HTTPException(400, "该邮箱已被其他账号使用")
    common.execute("UPDATE t_user SET display_name=%s, email=%s WHERE id=%s",
                   (name, email, user["id"]))
    schema.audit(user["id"], "update_profile", user["username"])
    return {"ok": True}


@router.put("/pref")
def update_pref(body: PrefIn, user: dict = Depends(sec.current_user)):
    theme = body.theme if body.theme in ("auto", "light", "dark") else "auto"
    scene = body.default_scene if body.default_scene in SCENES else ""
    style = body.answer_style if body.answer_style in ("business", "strict", "brief") else "business"
    if common.fetch_all("SELECT user_id FROM t_user_pref WHERE user_id=%s", (user["id"],)):
        common.execute(
            """UPDATE t_user_pref SET theme=%s, default_scene=%s, answer_style=%s,
                   updated_at=%s WHERE user_id=%s""",
            (theme, scene, style, schema.now(), user["id"]))
    else:
        common.execute(
            """INSERT INTO t_user_pref (user_id, theme, default_scene, answer_style, updated_at)
               VALUES (%s,%s,%s,%s,%s)""", (user["id"], theme, scene, style, schema.now()))
    return {"ok": True, "pref": {"theme": theme, "default_scene": scene, "answer_style": style}}


@router.put("/shop")
def update_shop(body: ShopIn, user: dict = Depends(sec.current_user)):
    """修改**自己**店铺的资料。仅已绑定真实店铺的商家可调用。

    安全边界（R-06）：
      · 目标店铺只从登录身份读取（user["shop_id"]），不接受客户端传 shop_id ——
        否则等于给了"改别家店资料"的口子；
      · 本接口不建店、不改绑定：未绑定店铺的商家返回 403，不再"顺手建一个"；
      · 绑定指向不存在的店铺（脏数据）保守拒绝 404，不回写 t_user；
      · 店铺名暂不允许修改：历史订单（t_order.shop_name）与纠纷关联校验都按
        **店铺名称**关联，改名会让老订单在「我的订单」「订单选择器」「纠纷关联」
        三处同时失配。要支持改名必须先把归属改成 shop_id 外键，那是独立迁移，
        不在本轮范围。
    """
    if user["role"] != "merchant":
        raise HTTPException(403, "只有商家可以修改店铺资料")
    sid = user.get("shop_id")
    if not sid:
        raise HTTPException(403, "当前账号未绑定店铺，无法修改店铺资料")

    rows = common.fetch_all("SELECT id, name, platform, category, contact_phone "
                            "FROM t_shop WHERE id=%s", (sid,))
    if not rows:
        raise HTTPException(404, "店铺不存在")
    cur = rows[0]

    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "店铺名称不能为空")
    if name != (cur.get("name") or ""):
        raise HTTPException(400, "暂不支持修改店铺名称（历史订单与纠纷按店铺名称关联）")

    new_vals = {
        "platform": (body.platform or "淘宝")[:30],
        "category": (body.category or "")[:60],
        "contact_phone": (body.contact_phone or "")[:30],
    }
    changed = [k for k, v in new_vals.items() if (cur.get(k) or "") != v]
    # 业务写入 + 成功审计放在**同一个事务**：任一失败整笔回滚。
    # 只用 audit_strict() 是"业务提交后才发现审计写不进去"，回滚不了，不满足合同。
    try:
        with common.tx() as t:
            t.execute(
                "UPDATE t_shop SET platform=%s, category=%s, contact_phone=%s WHERE id=%s",
                (new_vals["platform"], new_vals["category"], new_vals["contact_phone"], sid))
            # 审计只记字段名，不记联系人电话等业务内容
            schema.audit_tx(t, user["id"], "update_shop", f"shop:{sid}",
                            detail=f"changed={','.join(changed) or 'none'}")
    except Exception:
        raise HTTPException(503, "店铺资料保存失败，整笔已回滚（业务写入或审计写入出错）")
    return {"ok": True, "shop_id": int(sid), "name_locked": True, "changed": changed}
