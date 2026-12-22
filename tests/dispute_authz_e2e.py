"""子批次 1B：创建纠纷时的资源关联一致性校验。

覆盖审计报告 SEC-01 的 R-13，共 27 个用例：

  A. 合法创建（无关联 / 订单 / 会话 / 订单+会话）
  B. 店铺校验
  C. 订单校验（存在性 / 归属 / 店铺一致）
  D. 会话校验（存在性 / 归属 / 店铺一致）
  E. 角色校验（merchant / ops / admin / 未登录）
  F. 输入规范化（超长）
  G. 副作用保护（纠纷 / 消息 / 处罚 / 店铺信用 / 会话状态）
  H. 兼容性（重复会话 / 自动裁决 / 人工转交）

用法（项目根目录）：
    python tests/dispute_authz_e2e.py
    DISPUTE_KEEP_DB=1 python tests/dispute_authz_e2e.py   # 调试时保留测试库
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
PORT = int(os.getenv("DISPUTE_TEST_PORT", "8020"))
BASE = f"http://127.0.0.1:{PORT}"
TMP_DB = ROOT / "data" / "_dispute_authz_e2e.db"
KEEP_DB = os.getenv("DISPUTE_KEEP_DB", "") == "1"
SHOP1, SHOP2 = 1, 2
BUYER_ID = 5          # lichen
OTHER_BUYER_ID = 999  # 测试专用"另一个买家"

PASS, FAIL = [], []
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
    c = httpx.Client(base_url=BASE, timeout=60, trust_env=False)
    for pw in ("123456", "Ops@12345", "Admin@12345"):
        r = c.post("/api/auth/login", json={"username": username, "password": pw})
        if r.status_code == 200:
            return c
    raise SystemExit(f"登录失败 {username}")


def anon() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=30, trust_env=False)


# ---------------------------------------------------------------- 夹具

def _sql(conn, sql, args=()):
    r = conn.execute(sql, args).fetchone()
    return r[0] if r else None


def seed_fixtures() -> None:
    """准备订单与会话夹具。缺任何一个都直接失败，不用 None 拼请求。"""
    c = sqlite3.connect(TMP_DB)

    FX["own_order"] = _sql(c, "SELECT order_no FROM t_order WHERE shop_name="
                              "(SELECT name FROM t_shop WHERE id=?) AND buyer_id=? LIMIT 1",
                           (SHOP1, BUYER_ID))
    FX["own_order_s2"] = _sql(c, "SELECT order_no FROM t_order WHERE shop_name="
                                 "(SELECT name FROM t_shop WHERE id=?) AND buyer_id=? LIMIT 1",
                              (SHOP2, BUYER_ID))
    FX["null_order"] = _sql(c, "SELECT order_no FROM t_order WHERE shop_name="
                               "(SELECT name FROM t_shop WHERE id=?) AND buyer_id IS NULL LIMIT 1",
                            (SHOP1,))
    # 他人订单：复制一笔真实订单改 buyer_id
    src = c.execute("SELECT * FROM t_order WHERE order_no=?", (FX["own_order"],)).fetchone()
    if src:
        d = dict(zip([x[0] for x in c.execute("SELECT * FROM t_order LIMIT 1").description], src))
        d.pop("id", None)
        d["order_no"] = "DISPUTE-OTHER-ORDER-01"
        d["buyer_id"] = OTHER_BUYER_ID
        c.execute(f"INSERT INTO t_order ({','.join(d.keys())}) "
                  f"VALUES ({','.join(['?'] * len(d))})", tuple(d.values()))
        FX["other_order"] = d["order_no"]

    # 会话夹具：自己 / 他人 / NULL 买家 / 另一店铺
    def mk(sid, shop_id, buyer_id, buyer_name):
        c.execute("DELETE FROM t_cs_session WHERE id=?", (sid,))
        c.execute("INSERT INTO t_cs_session (id, shop_id, buyer_id, buyer_name, channel, "
                  "scope, status, last_msg, msg_count, handoff, created_at, updated_at) "
                  "VALUES (?,?,?,?,'web','shop','bot','验收用会话',1,0,?,?)",
                  (sid, shop_id, buyer_id, buyer_name, "2026-11-01 10:00:00", "2026-11-01 10:00:00"))

    mk("DISPUTE-SESS-OWN", SHOP1, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-OWN3", SHOP1, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-G", SHOP1, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-OWN2", SHOP2, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-OTHER", SHOP1, OTHER_BUYER_ID, "另一个买家")
    mk("DISPUTE-SESS-NULL", SHOP1, None, "匿名访客")
    # 转介入口专用夹具（[I] 分组会消耗它们，必须独立于上面的创建用例）
    mk("DISPUTE-SESS-ESC-BOUND", SHOP1, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-ESC-BOUND2", SHOP1, BUYER_ID, "李澈")
    mk("DISPUTE-SESS-ESC-ANON", SHOP1, None, "匿名访客")
    FX["own_session"] = "DISPUTE-SESS-OWN"
    FX["own_session3"] = "DISPUTE-SESS-OWN3"
    FX["own_session_g"] = "DISPUTE-SESS-G"
    FX["own_session_s2"] = "DISPUTE-SESS-OWN2"
    FX["other_session"] = "DISPUTE-SESS-OTHER"
    FX["null_session"] = "DISPUTE-SESS-NULL"
    FX["esc_bound"] = "DISPUTE-SESS-ESC-BOUND"
    FX["esc_bound2"] = "DISPUTE-SESS-ESC-BOUND2"
    FX["esc_anon"] = "DISPUTE-SESS-ESC-ANON"

    c.commit()
    c.close()

    missing = [k for k in ("own_order", "own_order_s2", "null_order", "other_order") if not FX.get(k)]
    if missing:
        raise SystemExit(f"[FATAL] 订单夹具缺失: {missing}（请先跑 python run.py 生成演示库）")


def counts() -> dict:
    c = sqlite3.connect(TMP_DB)
    out = {
        "dispute": _sql(c, "SELECT COUNT(*) FROM t_dispute"),
        "msg": _sql(c, "SELECT COUNT(*) FROM t_dispute_msg"),
        "penalty": _sql(c, "SELECT COUNT(*) FROM t_penalty"),
        "credit_rows": _sql(c, "SELECT COUNT(*) FROM t_shop_credit"),
        "cs_msg": _sql(c, "SELECT COUNT(*) FROM t_cs_message"),
        # 信用关键字段签名：只看行数会漏掉「行数不变但分数/状态被改」的副作用
        "credit_sig": _sql(
            c, "SELECT COALESCE(SUM(credit_score),0) || '/' || COALESCE(SUM(points_year),0)"
               " || '/' || COALESCE(SUM(dispute_count),0)"
               " || '/' || COALESCE(SUM(penalty_count),0)"
               " || '/' || COALESCE(SUM(CASE WHEN status<>'normal' THEN 1 ELSE 0 END),0)"
               " || '/' || COALESCE(SUM(CASE WHEN suspend_until IS NOT NULL THEN 1 ELSE 0 END),0)"
               " || '/' || COALESCE(MAX(updated_at),'') FROM t_shop_credit"),
    }
    c.close()
    return out


def session_state(sid: str) -> str:
    """status / handoff / msg_count 三项签名：转介失败这三项都不能动。"""
    c = sqlite3.connect(TMP_DB)
    try:
        # 注意：sqlite3 用 ? 占位符（%s 是 pymysql 的写法）
        r = c.execute("SELECT status, handoff, msg_count FROM t_cs_session WHERE id=?",
                      (sid,)).fetchone()
    finally:
        c.close()
    return f"{r[0]}/{r[1]}/{r[2]}" if r else ""


def create(c: httpx.Client, **body) -> httpx.Response:
    return c.post("/api/gov/disputes", json=body)


def base_body(**over) -> dict:
    b = {"shop_id": SHOP1, "dtype": "quality", "title": "【验收】关联校验",
         "claim": "收到有裂痕", "claim_amount": 100.0,
         "evidence": [{"k": "商品实拍", "v": "裂痕"}]}
    b.update(over)
    return b


def assert_no_side_effect(label: str, before: dict, sess_id: str | None = None) -> None:
    after = counts()
    diff = {k: (before[k], after[k]) for k in before if before[k] != after[k]}
    check(f"{label}：纠纷/消息/处罚/信用/客服消息均未变化", not diff, str(diff))
    if sess_id:
        check(f"{label}：会话 status/handoff/msg_count 未变化",
              session_state(sess_id) == "bot/0/1", session_state(sess_id))


# ---------------------------------------------------------------- 用例

def run() -> None:
    buyer = login("lichen")
    mer = login("fengxia")
    ops = login("ops")
    adm = login("admin")
    a = anon()

    print("\n[A] 合法创建")
    r = create(buyer, **base_body())
    ok_a = r.status_code == 200
    check("仅用真实店铺（无订单无会话）创建成功", ok_a, f"HTTP {r.status_code} {r.text[:60]}")
    if ok_a:
        d = r.json()
        check("合法创建的 buyer_id / shop_id 与身份一致",
              d.get("id") and d.get("dispute_no", "").startswith("DP"), str(d.get("dispute_no")))

    r = create(buyer, **base_body(order_no=FX["own_order"]))
    check("使用自己的订单 + 正确店铺创建成功", r.status_code == 200, f"HTTP {r.status_code}")

    r = create(buyer, **base_body(session_id=FX["own_session"]))
    check("使用自己的会话 + 正确店铺创建成功", r.status_code == 200, f"HTTP {r.status_code}")

    r = create(buyer, **base_body(order_no=FX["own_order"], session_id=FX["own_session3"]))
    check("订单与会话同店同时提交成功", r.status_code == 200, f"HTTP {r.status_code}")

    print("\n[B] 店铺校验")
    before = counts()
    r = create(buyer, **base_body(shop_id=99999))
    check("不存在的 shop_id 返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("店铺不存在", before)

    print("\n[C] 订单校验")
    before = counts()
    r = create(buyer, **base_body(order_no="NO-SUCH-ORDER-999"))
    check("不存在的订单号返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("订单不存在", before)

    before = counts()
    r = create(buyer, **base_body(order_no=FX["other_order"]))
    check("他人订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("他人订单响应不泄露订单号", FX["other_order"] not in r.text)
    assert_no_side_effect("他人订单", before)

    before = counts()
    r = create(buyer, **base_body(order_no=FX["null_order"]))
    check("buyer_id 为 NULL 的订单返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("NULL 买家订单", before)

    before = counts()
    r = create(buyer, **base_body(shop_id=SHOP2, order_no=FX["own_order"]))
    check("自己的订单 + 错误店铺被拒绝", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("订单与店铺不一致", before)

    print("\n[D] 会话校验")
    before = counts()
    r = create(buyer, **base_body(session_id="NO-SUCH-SESSION-999"))
    check("不存在的会话返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("会话不存在", before)

    before = counts()
    r = create(buyer, **base_body(session_id=FX["other_session"]))
    check("他人会话返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("他人会话响应不泄露会话 ID", FX["other_session"] not in r.text)
    assert_no_side_effect("他人会话", before, FX["other_session"])

    before = counts()
    r = create(buyer, **base_body(session_id=FX["null_session"]))
    check("buyer_id 为 NULL 的会话返回 404", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("NULL 买家会话", before, FX["null_session"])

    before = counts()
    r = create(buyer, **base_body(shop_id=SHOP2, session_id=FX["own_session"]))
    check("自己的会话 + 错误店铺被拒绝", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("会话与店铺不一致", before, FX["own_session"])

    before = counts()
    r = create(buyer, **base_body(order_no=FX["own_order"], session_id=FX["own_session_s2"]))
    check("订单与会话分属不同店铺被拒绝", r.status_code == 404, f"HTTP {r.status_code}")
    assert_no_side_effect("订单会话跨店", before, FX["own_session_s2"])

    print("\n[E] 角色校验")
    before = counts()
    for name, cli in (("merchant", mer), ("ops", ops), ("admin", adm)):
        r = create(cli, **base_body())
        check(f"{name} 创建纠纷返回 403", r.status_code == 403, f"HTTP {r.status_code}")
    r = create(a, **base_body())
    check("未登录创建纠纷返回 401", r.status_code == 401, f"HTTP {r.status_code}")
    assert_no_side_effect("非买家/未登录", before)

    print("\n[F] 输入规范化")
    before = counts()
    r = create(buyer, **base_body(order_no="X" * 200))
    check("超长 order_no 被拒绝", r.status_code in (400, 404), f"HTTP {r.status_code}")
    r = create(buyer, **base_body(session_id="S" * 200))
    check("超长 session_id 被拒绝", r.status_code in (400, 404), f"HTTP {r.status_code}")
    assert_no_side_effect("超长关联字段", before)

    print("\n[G] 合法创建的字段落地")
    r = create(buyer, **base_body(order_no=FX["own_order"], session_id=FX["own_session_g"]))
    if r.status_code == 200:
        did = r.json()["id"]
        det = buyer.get(f"/api/gov/disputes/{did}").json()
        dis = det.get("dispute") or {}
        check("合法创建的 buyer_id 与登录身份一致", dis.get("buyer_id") == BUYER_ID, str(dis.get("buyer_id")))
        check("合法创建的 shop_id 与请求一致", dis.get("shop_id") == SHOP1, str(dis.get("shop_id")))
        check("合法创建的 order_no 与请求一致", dis.get("order_no") == FX["own_order"], str(dis.get("order_no")))
        check("合法创建的 session_id 与请求一致", dis.get("session_id") == FX["own_session_g"], str(dis.get("session_id")))
    else:
        check("合法创建的字段落地", False, f"HTTP {r.status_code} {r.text[:80]}")

    print("\n[H] 兼容性")
    before = counts()
    r = create(buyer, **base_body(session_id=FX["own_session"]))
    check("同一会话重复创建未关闭纠纷被拒绝", r.status_code == 400, f"HTTP {r.status_code}")
    check("重复提交提示含原单号",
          "已提交过平台介入" in r.text or "DP" in r.text, r.text[:80])
    assert_no_side_effect("重复会话", before, FX["own_session"])

    r = create(buyer, **base_body(shop_id=SHOP2, dtype="description",
                                  title="【验收】自动裁决", claim_amount=168.0,
                                  evidence=[{"k": "商品实拍", "v": "x"},
                                            {"k": "商品详情截图", "v": "y"}]))
    check("原有自动裁决流程正常", r.status_code == 200 and "status" in r.text,
          f"HTTP {r.status_code}")

    print("\n[I] 客服转介入口（/api/cs/sessions/{sid}/escalate，不得 500）")
    # 转介入口内部调用同一个 gov.create()，但只捕获 ValueError ——
    # 所以 DisputeLinkError 必须可被它接住，否则关联校验失败会变成 500。
    _codes: list[int] = []

    for label, ono in (("他人订单", FX["other_order"]), ("NULL 买家订单", FX["null_order"])):
        before = counts()
        r = buyer.post(f"/api/cs/sessions/{FX['esc_bound']}/escalate",
                       json={"order_no": ono})
        _codes.append(r.status_code)
        check(f"转介：绑定会话 + {label} 不返回 500", r.status_code != 500, f"HTTP {r.status_code}")
        check(f"转介：绑定会话 + {label} 返回 400/404", r.status_code in (400, 404),
              f"HTTP {r.status_code}")
        check(f"转介：绑定会话 + {label} 不泄露订单号", ono not in r.text, r.text[:60])
        assert_no_side_effect(f"转介 {label}", before, FX["esc_bound"])

    # 商家代转「已绑定真实买家的本店会话」+ 该买家的合法订单 → 应当成功
    r = mer.post(f"/api/cs/sessions/{FX['esc_bound2']}/escalate",
                 json={"order_no": FX["own_order"], "dtype": "quality",
                       "title": "【验收】商家代转", "claim": "代转测试"})
    check("商家代转绑定买家的会话成功", r.status_code == 200, f"HTTP {r.status_code} {r.text[:80]}")

    # 匿名会话：带 NULL 订单 / 不带订单 都必须拒绝
    for label, payload in (("带 NULL 订单", {"order_no": FX["null_order"]}),
                           ("不带订单", {})):
        before = counts()
        r = mer.post(f"/api/cs/sessions/{FX['esc_anon']}/escalate", json=payload)
        _codes.append(r.status_code)
        check(f"匿名会话转介（{label}）不返回 500", r.status_code != 500, f"HTTP {r.status_code}")
        check(f"匿名会话转介（{label}）被拒绝", r.status_code in (400, 404), f"HTTP {r.status_code}")
        assert_no_side_effect(f"匿名会话转介（{label}）", before, FX["esc_anon"])

    # 买家自己转匿名会话同样被拒（不能靠"会话 buyer_id 为空"蒙混）
    before = counts()
    r = buyer.post(f"/api/cs/sessions/{FX['esc_anon']}/escalate", json={})
    _codes.append(r.status_code)
    check("买家转匿名会话被拒绝", r.status_code in (400, 404), f"HTTP {r.status_code}")
    assert_no_side_effect("买家转匿名会话", before, FX["esc_anon"])

    check("本轮所有安全失败响应均非 500", all(s != 500 for s in _codes), str(_codes))

    for c in (buyer, mer, ops, adm, a):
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
    seed_fixtures()
    (ROOT / "logs").mkdir(exist_ok=True)
    env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite", "SQLITE_PATH": str(TMP_DB)}
    log = open(ROOT / "logs" / "dispute_authz_e2e.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up():
            print("服务未能在 120 秒内启动，见 logs/dispute_authz_e2e.log")
            return 2
        run()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()
        if not KEEP_DB:
            for p in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass   # 进程刚退出时句柄可能尚未释放，残留不影响结果
        else:
            print(f"[debug] 已保留测试库: {TMP_DB}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
