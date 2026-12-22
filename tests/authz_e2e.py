"""子批次 1A：订单 / 售后 / 订单选择器的数据隔离测试。

覆盖审计报告 SEC-01 的 R-01 / R-02 / R-03，共 40 个用例：

  A. 买家订单详情（/api/orders/{no}）—— 含字段脱敏断言
  B. 买家申请售后（/api/orders/{no}/refund）—— 含真实查库断言
  C. 旧版订单详情（/api/order/{no}）—— 与新接口同一套规则与序列化
  D. 店铺订单选择器（/api/gov/orders?shop_id=）
  E. 未登录 / 越权响应内容

用法（项目根目录）：
    python tests/authz_e2e.py
    AUTHZ_KEEP_DB=1 python tests/authz_e2e.py   # 失败调试时保留测试库
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.getenv("AUTHZ_TEST_PORT", "8019"))
BASE = f"http://127.0.0.1:{PORT}"
TMP_DB = ROOT / "data" / "_authz_e2e.db"
KEEP_DB = os.getenv("AUTHZ_KEEP_DB", "") == "1"   # 调试开关：保留测试库
SHOP1, SHOP2 = 1, 2          # 霞光家居旗舰店 / 梦境数码专营店
BUYER_ID = 5                 # lichen
OTHER_BUYER_ID = 999         # 测试专用"另一个买家"

PASS, FAIL = [], []

# 夹具：由 seed_orders() 填充；缺失即致命失败
FX: dict = {}


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return ok


def wait_up(timeout: int = 120) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if httpx.get(f"{BASE}/api/health", timeout=2, trust_env=False).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def login(username: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=40, trust_env=False)
    for pw in ("123456", "Ops@12345", "Admin@12345"):
        r = c.post("/api/auth/login", json={"username": username, "password": pw})
        if r.status_code == 200:
            return c
    raise SystemExit(f"登录失败 {username}")


def anon() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=20, trust_env=False)


# ---------------------------------------------------------------- 夹具

def seed_orders() -> None:
    """在快照库里挑好测试订单，并造一笔"另一个买家"的订单。

    直接写 SQLite 是为了让用例与数据量无关：不依赖"第几行"这种易碎断言。
    任何关键夹具缺失都直接 SystemExit —— 不能用 None 拼 URL 跑出假结果。
    """
    c = sqlite3.connect(TMP_DB)
    c.row_factory = sqlite3.Row

    def one(sql, args):
        r = c.execute(sql, args).fetchone()
        return r["order_no"] if r else None

    FX["own_s1"] = one(
        "SELECT order_no FROM t_order WHERE shop_name=(SELECT name FROM t_shop WHERE id=?) "
        "AND buyer_id=? AND status='已完成' LIMIT 1", (SHOP1, BUYER_ID))
    FX["own_s2"] = one(
        "SELECT order_no FROM t_order WHERE shop_name=(SELECT name FROM t_shop WHERE id=?) "
        "AND buyer_id=? LIMIT 1", (SHOP2, BUYER_ID))
    FX["null_s1"] = one(
        "SELECT order_no FROM t_order WHERE shop_name=(SELECT name FROM t_shop WHERE id=?) "
        "AND buyer_id IS NULL LIMIT 1", (SHOP1,))

    # "另一个买家"的订单：复制一笔真实订单改 buyer_id，避免依赖是否存在其他买家账号
    src = c.execute(
        "SELECT * FROM t_order WHERE shop_name=(SELECT name FROM t_shop WHERE id=?) "
        "AND buyer_id=? LIMIT 1", (SHOP1, BUYER_ID)).fetchone()
    if src:
        d = dict(src)
        d.pop("id", None)
        d["order_no"] = "AUTHZ-OTHER-BUYER-001"
        d["buyer_id"] = OTHER_BUYER_ID
        cols = ",".join(d.keys())
        ph = ",".join(["?"] * len(d))
        c.execute(f"INSERT INTO t_order ({cols}) VALUES ({ph})", tuple(d.values()))
        FX["other"] = d["order_no"]
    c.commit()
    c.close()

    missing = [k for k in ("own_s1", "own_s2", "null_s1", "other") if not FX.get(k)]
    if missing:
        raise SystemExit(
            f"[FATAL] 测试夹具缺失: {missing}\n"
            f"        需要 data/rules.db 里同时存在：\n"
            f"          · {SHOP1} 号店 lichen 的已完成订单\n"
            f"          · {SHOP2} 号店 lichen 的订单\n"
            f"          · {SHOP1} 号店 buyer_id 为 NULL 的订单\n"
            f"        请先跑一次 python run.py 生成演示库。"
        )


def order_row(order_no: str) -> dict:
    """真实查库：确认写操作产生的字段变化（不只看 HTTP 200）。"""
    c = sqlite3.connect(TMP_DB)
    c.row_factory = sqlite3.Row
    r = c.execute(
        "SELECT status, aftersale_type, remarks FROM t_order WHERE order_no=?",
        (order_no,)).fetchone()
    c.close()
    return dict(r) if r else {}


# ---------------------------------------------------------------- 用例

def run() -> None:
    buyer = login("lichen")
    mer = login("fengxia")        # shop 1
    mer2 = login("xumeng")        # shop 2
    ops = login("ops")
    adm = login("admin")
    a = anon()

    print("\n[A] 买家订单详情 GET /api/orders/{order_no}")
    r = buyer.get(f"/api/orders/{FX['own_s1']}")
    check("买家查看自己的订单成功", r.status_code == 200, f"HTTP {r.status_code}")
    body = r.json() if r.status_code == 200 else {}
    order_obj = body.get("order") or {}
    check("结构保持 {order, items}",
          isinstance(body.get("order"), dict) and isinstance(body.get("items"), list))
    check("新接口详情不返回 id / buyer_id",
          "id" not in order_obj and "buyer_id" not in order_obj,
          str(sorted(order_obj.keys())))
    check("保留物流与售后字段",
          {"carrier", "tracking_no", "paid_at", "shipped_at",
           "aftersale_type", "aftersale_applied_at"}.issubset(set(order_obj.keys())),
          str(sorted(order_obj.keys())))

    r = buyer.get(f"/api/orders/{FX['other']}")
    check("买家查看他人订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("越权响应不含他人订单信息",
          FX["other"] not in r.text and "tracking_no" not in r.text)

    r = buyer.get(f"/api/orders/{FX['null_s1']}")
    check("买家查看 buyer_id 为 NULL 的订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")

    for name, cli in (("商家", mer), ("运营", ops), ("管理员", adm)):
        r = cli.get(f"/api/orders/{FX['own_s1']}")
        check(f"{name}访问买家订单详情返回 403", r.status_code == 403, f"HTTP {r.status_code}")

    print("\n[B] 买家申请售后 POST /api/orders/{order_no}/refund")
    before = order_row(FX["null_s1"])
    r = buyer.post(f"/api/orders/{FX['null_s1']}/refund", json={"kind": "退货退款"})
    check("买家申请 NULL 买家订单售后返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("越权售后失败后订单状态未变化",
          order_row(FX["null_s1"]).get("status") == before.get("status"),
          f"{before.get('status')} -> {order_row(FX['null_s1']).get('status')}")

    before = order_row(FX["other"])
    r = buyer.post(f"/api/orders/{FX['other']}/refund", json={"kind": "退货退款"})
    check("买家申请他人订单售后返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("他人订单状态未被修改",
          order_row(FX["other"]).get("status") == before.get("status"),
          f"{before.get('status')} -> {order_row(FX['other']).get('status')}")

    for name, cli in (("商家", mer), ("运营", ops), ("管理员", adm)):
        r = cli.post(f"/api/orders/{FX['own_s1']}/refund", json={"kind": "退货退款"})
        check(f"{name}申请售后返回 403", r.status_code == 403, f"HTTP {r.status_code}")

    r = buyer.post(f"/api/orders/{FX['own_s1']}/refund",
                   json={"kind": "退货退款", "reason": "AUTHZ-TEST-REASON"})
    check("买家申请自己的订单售后成功", r.status_code == 200, f"HTTP {r.status_code}")
    row = order_row(FX["own_s1"])
    check("售后写入 status=售后中", row.get("status") == "售后中", str(row.get("status")))
    check("售后写入 aftersale_type=退货退款",
          row.get("aftersale_type") == "退货退款", str(row.get("aftersale_type")))
    check("售后写入 remarks=AUTHZ-TEST-REASON",
          "AUTHZ-TEST-REASON" in (row.get("remarks") or ""), str(row.get("remarks"))[:40])

    print("\n[C] 旧版订单详情 GET /api/order/{order_no}（与新接口同规则）")
    r = buyer.get(f"/api/order/{FX['own_s1']}")
    check("买家查自己订单成功", r.status_code == 200, f"HTTP {r.status_code}")
    legacy = r.json() if r.status_code == 200 else {}
    check("旧接口保持订单对象结构", isinstance(legacy, dict) and "order_no" in legacy)
    check("旧接口详情不返回 id / buyer_id",
          "id" not in legacy and "buyer_id" not in legacy, str(sorted(legacy.keys())))
    check("旧接口与新接口字段集一致",
          set(legacy.keys()) == set(order_obj.keys()),
          f"{len(set(legacy.keys()))} vs {len(set(order_obj.keys()))}")

    r = buyer.get(f"/api/order/{FX['other']}")
    check("买家查他人订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    r = buyer.get(f"/api/order/{FX['null_s1']}")
    check("买家查 NULL 买家订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    for name, cli in (("商家", mer), ("运营", ops), ("管理员", adm)):
        r = cli.get(f"/api/order/{FX['own_s1']}")
        check(f"{name}查旧版订单接口返回 403", r.status_code == 403, f"HTTP {r.status_code}")

    print("\n[D] 店铺订单选择器 GET /api/gov/orders?shop_id=")
    r = buyer.get("/api/gov/orders", params={"shop_id": SHOP1})
    check("买家查询店铺订单成功", r.status_code == 200, f"HTTP {r.status_code}")
    items = r.json().get("items", []) if r.status_code == 200 else []
    own = buyer.get("/api/orders/mine").json().get("items", [])
    own_nos = {o["order_no"] for o in own if o.get("shop_name") == "霞光家居旗舰店"}
    check("买家只看到自己在该店铺的订单",
          bool(items) and all(i["order_no"] in own_nos for i in items),
          f"{len(items)} 条 / 自己店单 {len(own_nos)}")
    check("买家响应字段最小化（无运单号/收货时间/个人信息）",
          all(set(i.keys()) == {"order_no", "amount", "status", "item_title", "paid_at"}
              for i in items),
          str(sorted(items[0].keys())) if items else "空")
    check("买家看不到他人订单（含 NULL 买家）",
          all(i["order_no"] != FX.get("other") and i["order_no"] != FX["null_s1"]
              for i in items))

    r = buyer.get("/api/gov/orders", params={"shop_id": SHOP2})
    items2 = r.json().get("items", []) if r.status_code == 200 else []
    own2_nos = {o["order_no"] for o in own if o.get("shop_name") == "梦境数码专营店"}
    check("买家查另一店铺也只看到自己的单",
          bool(items2) and all(i["order_no"] in own2_nos for i in items2), f"{len(items2)} 条")

    r = mer.get("/api/gov/orders", params={"shop_id": SHOP1})
    check("商家查询自己店铺成功",
          r.status_code == 200 and len(r.json().get("items", [])) > 0, f"HTTP {r.status_code}")
    r = mer.get("/api/gov/orders", params={"shop_id": SHOP2})
    check("商家查询其他店铺返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    r = ops.get("/api/gov/orders", params={"shop_id": SHOP1})
    check("运营查询指定店铺成功",
          r.status_code == 200 and len(r.json().get("items", [])) > 0, f"HTTP {r.status_code}")
    r = adm.get("/api/gov/orders", params={"shop_id": SHOP1})
    check("管理员调用店铺订单选择器返回 403", r.status_code == 403, f"HTTP {r.status_code}")

    print("\n[E] 未登录访问内部接口")
    for name, method, url, payload in (
        ("订单详情", "GET", f"/api/orders/{FX['own_s1']}", None),
        ("申请售后", "POST", f"/api/orders/{FX['own_s1']}/refund", {"kind": "退货退款"}),
        ("旧版订单", "GET", f"/api/order/{FX['own_s1']}", None),
        ("店铺订单选择器", "GET", f"/api/gov/orders?shop_id={SHOP1}", None),
    ):
        r = a.request(method, url, json=payload)
        check(f"未登录访问{name}返回 401", r.status_code == 401, f"HTTP {r.status_code}")

    for c in (buyer, mer, mer2, ops, adm, a):
        c.close()


def main() -> int:
    src = ROOT / "data" / "rules.db"
    if not src.exists():
        print("缺少 data/rules.db，先跑一次 python run.py 生成基础库")
        return 2
    for p in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
        if p.exists():
            p.unlink()
    shutil.copy2(src, TMP_DB)
    seed_orders()
    (ROOT / "logs").mkdir(exist_ok=True)
    env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite", "SQLITE_PATH": str(TMP_DB)}
    log = open(ROOT / "logs" / "authz_e2e.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up():
            print("服务未能在 120 秒内启动，见 logs/authz_e2e.log")
            return 2
        run()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()
        # 默认清理测试库；失败调试时用 AUTHZ_KEEP_DB=1 保留
        if not KEEP_DB:
            for p in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
                if p.exists():
                    p.unlink()
        else:
            print(f"[debug] 已保留测试库: {TMP_DB}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
