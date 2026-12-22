"""安全收尾板块专项测试：R-06 / R-07 / R-08 / R-09 / R-10。

覆盖：
  A. 店铺设置 PUT /api/settings/shop（角色矩阵、未绑定、幽灵店铺、禁用账号、
     只能改本店、不能建店/改绑定、改名兼容性、失败无副作用、成功审计）
  B. 知识库可见范围（买家/商家/运营、受众、状态、他店、详情/搜索/调试一致）
  C. 评测与平台统计授权（/api/eval、/api/stats、本店统计兼容、替代入口）
  D. 关键操作审计（成功写入、失败不写、敏感详情读取、审计失败不返回数据）
  E. 前端入口与后端权限一致（静态检查）

用法（项目根目录）：
    python tests/security_closeout_e2e.py
    SECCLOSE_KEEP_DB=1 python tests/security_closeout_e2e.py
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
PORT = int(os.getenv("SECCLOSE_TEST_PORT", "8042"))
BASE = f"http://127.0.0.1:{PORT}"
TMP_DB = ROOT / "data" / "_secclose_e2e.db"
TMP_DB_B = ROOT / "data" / "_secclose_e2e_noaudit.db"   # 审计表不可写的故障注入副本
KEEP_DB = os.getenv("SECCLOSE_KEEP_DB", "") == "1"

PASS, FAIL = [], []
FX: dict = {}


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return ok


def db(path: Path = TMP_DB):
    c = sqlite3.connect(path, timeout=20)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA busy_timeout=20000")
    except sqlite3.Error:
        pass
    return c


def q1(sql, args=(), path: Path = TMP_DB):
    c = db(path)
    try:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def qn(sql, args=(), path: Path = TMP_DB):
    c = db(path)
    try:
        r = c.execute(sql, args).fetchone()
        return r[0] if r else None
    finally:
        c.close()


def x(sql, args=(), path: Path = TMP_DB):
    c = db(path)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


PASSWORDS = ("123456", "Ops@12345", "Admin@12345")


def login(username: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=60, trust_env=False)
    for pw in PASSWORDS:
        r = c.post("/api/auth/login", json={"username": username, "password": pw})
        if r.status_code == 200:
            return c
    raise SystemExit(f"登录失败 {username}: {r.status_code} {r.text[:80]}")


def anon() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=30, trust_env=False)


def wait_up(port: int = PORT, timeout: int = 150) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=2,
                         trust_env=False).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def start_server(db_path: Path, port: int) -> subprocess.Popen:
    env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite",
           "SQLITE_PATH": str(db_path), "PYTHONIOENCODING": "utf-8"}
    env.pop("APP_ENV", None)          # 默认 production，与线上口径一致
    (ROOT / "logs").mkdir(exist_ok=True)
    log = open(ROOT / "logs" / f"secclose_{port}.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    proc._secclose_log = log
    return proc


def stop_server(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
    finally:
        proc._secclose_log.close()


# ---------------------------------------------------------------- 夹具

def seed() -> None:
    """造三个临时商家账号 + 若干知识库条目（不影响真实库）。"""
    src_hash = q1("SELECT password_hash, email FROM t_user WHERE username='fengxia'")
    if not src_hash:
        raise SystemExit("[FATAL] 缺少种子商家 fengxia")
    for uname, shop_id, status in (("secunbound", None, "active"),
                                   ("secghost", 99999, "active"),
                                   ("secdis", 1, "active")):
        x("DELETE FROM t_user WHERE username=?", (uname,))
        x("""INSERT INTO t_user (username, email, password_hash, display_name, role,
                shop_id, status, avatar_color, created_at)
             VALUES (?,?,?,?, 'merchant', ?, ?, '#888888', '2026-01-01 00:00:00')""",
          (uname, f"{uname}@test.local", src_hash["password_hash"], uname,
           shop_id, status))

    # 知识库夹具：状态 × 归属 × 受众 的组合
    fixtures = [
        ("SECCLOSE-GLOBAL-ENABLED", "buyer", None, "enabled"),
        ("SECCLOSE-GLOBAL-PENDING", "buyer", None, "pending"),
        ("SECCLOSE-GLOBAL-DISABLED", "buyer", None, "disabled"),
        ("SECCLOSE-SHOP1-ENABLED", "buyer", 1, "enabled"),
        ("SECCLOSE-SHOP1-PENDING", "buyer", 1, "pending"),
        ("SECCLOSE-SHOP2-ENABLED", "buyer", 2, "enabled"),
        ("SECCLOSE-RULE-ENABLED", "merchant", None, "enabled"),
        ("SECCLOSE-OPS-ENABLED", "ops", None, "enabled"),
    ]
    for qn_, aud, sid, st in fixtures:
        x("DELETE FROM t_faq WHERE question=?", (qn_,))
        x("""INSERT INTO t_faq (question, answer, category, audience, shop_id, cat_scope,
                keywords, aliases, priority, status, hit_count, source, created_by,
                created_at, updated_at)
             VALUES (?,?,?,?,?,'','', '', 0, ?, 0, 'manual', 1, ?, ?)""",
          (qn_, f"{qn_} 的标准答案", "通用", aud, sid, st,
           "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
    FX["faq"] = {q_: q1("SELECT id FROM t_faq WHERE question=?", (q_,))
                 for q_ in [f[0] for f in fixtures]}
    missing_faq = [k for k, v in FX["faq"].items() if not v]
    if missing_faq:
        raise SystemExit(f"[FATAL] 知识库夹具缺失: {missing_faq}")

    d = q1("SELECT MAX(id) AS i FROM t_dispute")
    FX["dispute_id"] = d["i"] if d else None
    s = q1("SELECT id FROM t_cs_session WHERE scope='shop' ORDER BY id LIMIT 1")
    FX["session_id"] = s["id"] if s else None
    o = q1("""SELECT order_no FROM t_order WHERE shop_name=
                (SELECT name FROM t_shop WHERE id=1) LIMIT 1""")
    FX["order_no"] = o["order_no"] if o else None
    o2 = q1("""SELECT order_no FROM t_order WHERE shop_name=
                 (SELECT name FROM t_shop WHERE id=1) AND buyer_id=5 LIMIT 1""")
    FX["own_order"] = o2["order_no"] if o2 else None

    missing = [k for k in ("dispute_id", "session_id", "order_no", "own_order")
               if not FX.get(k)]
    if missing:
        raise SystemExit(f"[FATAL] 夹具缺失: {missing}")


def audit_actions() -> list[str]:
    c = db()
    try:
        return [r["action"] for r in c.execute("SELECT action FROM t_audit_log ORDER BY id")]
    finally:
        c.close()


def audit_rows(action: str, path: Path = TMP_DB) -> list[dict]:
    c = db(path)
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM t_audit_log WHERE action=? ORDER BY id", (action,))]
    finally:
        c.close()


def faq_questions(client: httpx.Client, **params) -> set[str]:
    params.setdefault("limit", 300)
    r = client.get("/api/cs/faq", params=params)
    if r.status_code != 200:
        return set()
    return {i["question"] for i in r.json().get("items", [])}


# ---------------------------------------------------------------- 用例

def case_shop_settings(buyer, mer, mer2, ops, adm, a) -> None:
    print("\n[A] 店铺设置 PUT /api/settings/shop")
    body = {"name": "霞光家居旗舰店", "platform": "天猫", "category": "家居/家纺",
            "contact_phone": "13800001111"}

    check("未登录修改店铺 → 401",
          a.put("/api/settings/shop", json=body).status_code == 401)
    for name, cli in (("买家", buyer), ("运营", ops), ("管理员", adm)):
        r = cli.put("/api/settings/shop", json=body)
        check(f"{name}修改店铺 → 403", r.status_code == 403, f"HTTP {r.status_code}")

    mer_unbound = login("secunbound")
    mer_ghost = login("secghost")
    mer_dis = login("secdis")
    x("UPDATE t_user SET status='disabled' WHERE username='secdis'")

    before = {"shops": qn("SELECT COUNT(*) FROM t_shop"),
              "users": qn("SELECT COUNT(*) FROM t_user")}
    r = mer_unbound.put("/api/settings/shop", json=body)
    check("未绑定店铺的商家修改 → 403", r.status_code == 403, f"HTTP {r.status_code}")
    check("未绑定商家没有被偷偷建店/绑定",
          qn("SELECT COUNT(*) FROM t_shop") == before["shops"]
          and q1("SELECT shop_id FROM t_user WHERE username='secunbound'")["shop_id"] is None)

    r = mer_ghost.put("/api/settings/shop", json=body)
    check("绑定到不存在店铺的商家 → 404", r.status_code == 404, f"HTTP {r.status_code}")
    check("幽灵店铺没有回写用户绑定",
          q1("SELECT shop_id FROM t_user WHERE username='secghost'")["shop_id"] == 99999)

    r = mer_dis.put("/api/settings/shop", json=body)
    check("停用账号修改店铺 → 403", r.status_code == 403, f"HTTP {r.status_code}")

    # 正常商家改自己店
    shop_before = q1("SELECT * FROM t_shop WHERE id=1")
    other_before = q1("SELECT * FROM t_shop WHERE id=2")
    r = mer.put("/api/settings/shop", json=body)
    check("商家修改本店资料 → 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:80]}")
    shop_after = q1("SELECT * FROM t_shop WHERE id=1")
    check("本店 platform/category/contact_phone 已更新",
          shop_after["platform"] == "天猫" and shop_after["category"] == "家居/家纺"
          and shop_after["contact_phone"] == "13800001111")
    check("店铺名称未被改动（改名本轮禁止）", shop_after["name"] == shop_before["name"],
          shop_after["name"])
    check("别家店铺未被改动", q1("SELECT * FROM t_shop WHERE id=2") == other_before)
    check("账号绑定未被改动", q1("SELECT shop_id FROM t_user WHERE username='fengxia'")["shop_id"] == 1)

    # 改名被拒
    r = mer.put("/api/settings/shop", json={**body, "name": "霞光家居改名测试"})
    check("商家改店铺名称 → 400", r.status_code == 400, f"HTTP {r.status_code}")
    check("改名失败后店铺名称仍是原值",
          q1("SELECT name FROM t_shop WHERE id=1")["name"] == shop_before["name"])

    # 兼容性：店铺资料变更后，按 shop_name 关联的历史订单与纠纷写入仍然可用
    n_orders = qn("SELECT COUNT(*) FROM t_order WHERE shop_name=?", (shop_before["name"],))
    check("历史订单按店铺名仍可查到（改名被禁 → 关联不破坏）", n_orders > 0, str(n_orders))
    before_disputes = qn("SELECT COUNT(*) FROM t_dispute")
    r = buyer.post("/api/gov/disputes", json={
        "shop_id": 1, "dtype": "quality", "title": "【安全收尾】店铺改名兼容性",
        "claim": "店铺资料变更后订单关联仍可用", "claim_amount": 10.0,
        "order_no": FX["own_order"], "evidence": [{"k": "商品实拍", "v": "x"}]})
    check("店铺资料变更后纠纷关联校验仍正常",
          r.status_code == 200, f"HTTP {r.status_code} {r.text[:60]}")
    row = q1("SELECT dispute_no, shop_id, order_no FROM t_dispute "
             "WHERE order_no=? ORDER BY id DESC LIMIT 1", (FX["own_order"],))
    check("纠纷落库的店铺与订单一致",
          bool(row) and row["shop_id"] == 1 and row["order_no"] == FX["own_order"],
          str(row))
    check("纠纷确实新增了一笔", qn("SELECT COUNT(*) FROM t_dispute") > before_disputes)

    # 审计
    rows = [r for r in audit_rows("update_shop")]
    check("店铺修改写入审计", bool(rows), str(len(rows)))
    if rows:
        last = rows[-1]
        check("审计记录了操作者", last["user_id"] == 3, str(last["user_id"]))
        check("审计目标是店铺标识", last["target"] == "shop:1", last["target"])
        check("审计记录了变更字段名", "changed=" in (last["detail"] or ""), last["detail"])
        check("审计不含联系电话等业务内容",
              "13800001111" not in (last["detail"] or ""))

    for c in (mer_unbound, mer_ghost, mer_dis):
        c.close()


def case_faq_visibility(buyer, mer, mer2, ops, adm) -> None:
    print("\n[B] 知识库可见范围")
    F = FX["faq"]

    def has(c, text, **kw):
        return text in faq_questions(c, **kw)

    before_faq = qn("SELECT COUNT(*) FROM t_faq")

    # 买家：仅 enabled + 平台通用（未选店）
    bq = faq_questions(buyer)
    check("买家可见平台通用已生效条目", "SECCLOSE-GLOBAL-ENABLED" in bq)
    check("买家看不到待审条目", "SECCLOSE-GLOBAL-PENDING" not in bq)
    check("买家看不到已下架条目", "SECCLOSE-GLOBAL-DISABLED" not in bq)
    check("买家未选店时看不到店铺专属条目", "SECCLOSE-SHOP1-ENABLED" not in bq)

    # 买家选店
    b1 = faq_questions(buyer, shop_id=1)
    check("买家选择真实店铺后可见该店条目", "SECCLOSE-SHOP1-ENABLED" in b1)
    check("买家选了店铺也看不到别家条目", "SECCLOSE-SHOP2-ENABLED" not in b1)
    check("买家选了店铺仍看不到该店待审条目", "SECCLOSE-SHOP1-PENDING" not in b1)
    r = buyer.get("/api/cs/faq", params={"shop_id": 99999})
    check("买家指定不存在的店铺 → 404", r.status_code == 404, f"HTTP {r.status_code}")

    # 商家：平台通用 + 本店（含本店待审），不含他店
    mq = faq_questions(mer)
    check("商家可见平台通用已生效条目", "SECCLOSE-GLOBAL-ENABLED" in mq)
    check("商家可见本店待审条目（自查需要）", "SECCLOSE-SHOP1-PENDING" in mq)
    check("商家看不到平台待审条目", "SECCLOSE-GLOBAL-PENDING" not in mq)
    check("商家看不到平台已下架条目", "SECCLOSE-GLOBAL-DISABLED" not in mq)
    check("商家看不到他店专属条目", "SECCLOSE-SHOP2-ENABLED" not in mq)
    mx = faq_questions(mer, shop_id=2)
    check("商家传别家 shop_id 也不能越界", "SECCLOSE-SHOP2-ENABLED" not in mx)
    m2q = faq_questions(mer2)
    check("二号商家看不到一号店的条目", "SECCLOSE-SHOP1-ENABLED" not in m2q)
    check("二号商家能看到自己的条目", "SECCLOSE-SHOP2-ENABLED" in m2q)

    # 运营/管理员：管理视图可见全部状态
    oq = faq_questions(ops)
    check("运营可见待审条目", "SECCLOSE-GLOBAL-PENDING" in oq)
    check("运营可见已下架条目", "SECCLOSE-GLOBAL-DISABLED" in oq)

    # 搜索入口与列表同口径
    r = buyer.get("/api/cs/faq", params={"q": "SECCLOSE", "limit": 300})
    got = {i["question"] for i in r.json()["items"]}
    check("买家搜索不越界（无待审/下架/他店）",
          not (got & {"SECCLOSE-GLOBAL-PENDING", "SECCLOSE-GLOBAL-DISABLED",
                      "SECCLOSE-SHOP2-ENABLED"}), str(sorted(got)))

    # 调试接口与列表同口径
    r = buyer.post("/api/cs/faq/probe", json={"query": "SECCLOSE", "top_k": 10})
    check("买家调试接口可用", r.status_code == 200, f"HTTP {r.status_code}")
    cand_q = {c["question"] for c in (r.json().get("candidates") or [])}
    check("调试候选里没有待审/下架条目",
          not (cand_q & {"SECCLOSE-GLOBAL-PENDING", "SECCLOSE-GLOBAL-DISABLED"}),
          str(sorted(cand_q)))
    r = buyer.post("/api/cs/faq/probe", json={"query": "SECCLOSE", "shop_id": 99999})
    check("买家调试指定不存在店铺 → 404", r.status_code == 404, f"HTTP {r.status_code}")
    r = mer.post("/api/cs/faq/probe", json={"query": "SECCLOSE", "shop_id": 2})
    cand_q = {c["question"] for c in (r.json().get("candidates") or [])}
    check("商家调试传别家店铺也不会看到别家条目",
          "SECCLOSE-SHOP2-ENABLED" not in cand_q, str(sorted(cand_q)))

    # 响应字段收敛
    sizes = buyer.get("/api/cs/faq").json()["sizes"]
    check("买家响应只给自己的知识域计数", set(sizes.keys()) == {"buyer"}, str(sizes))

    # 越权读取不产生数据变化
    check("越权读取不会改动知识库",
          qn("SELECT COUNT(*) FROM t_faq") == before_faq)

    # 详情：不存在独立详情接口，列表/PATCH 已覆盖；这里确认 PATCH 越权被拒
    r = mer.patch(f"/api/cs/faq/{F['SECCLOSE-GLOBAL-ENABLED']['id']}",
                  json={"answer": "改平台基线"})
    check("商家改平台条目 → 403", r.status_code == 403, f"HTTP {r.status_code}")
    r = buyer.patch(f"/api/cs/faq/{F['SECCLOSE-SHOP1-ENABLED']['id']}",
                    json={"answer": "买家想改"})
    check("买家改知识库 → 403", r.status_code == 403, f"HTTP {r.status_code}")


def case_eval_stats(buyer, mer, ops, adm, a) -> None:
    print("\n[C] 评测与平台统计授权")
    for path in ("/api/stats", "/api/eval"):
        check(f"未登录 {path} → 401", a.get(path).status_code == 401)
    for path in ("/api/stats", "/api/eval"):
        for name, cli in (("买家", buyer), ("商家", mer)):
            r = cli.get(path)
            check(f"{name} {path} → 403", r.status_code == 403, f"HTTP {r.status_code}")

    r = ops.get("/api/stats")
    check("运营可读平台统计", r.status_code == 200, f"HTTP {r.status_code}")
    check("平台统计含真实内容", "orders" in (r.json() if r.status_code == 200 else {}))
    r = ops.get("/api/eval")
    check("运营读评测报告 → 403", r.status_code == 403, f"HTTP {r.status_code}")
    r = adm.get("/api/eval")
    check("管理员可读评测报告", r.status_code == 200, f"HTTP {r.status_code}")
    r = adm.get("/api/stats")
    check("管理员可读平台统计", r.status_code == 200, f"HTTP {r.status_code}")

    r = mer.get("/api/stats/merchant")
    check("商家本店统计仍可用（未误伤）", r.status_code == 200, f"HTTP {r.status_code}")
    check("商家只拿到本店口径",
          r.status_code == 200 and r.json().get("shop") == "霞光家居旗舰店",
          str(r.json().get("shop")) if r.status_code == 200 else "")
    r = buyer.get("/api/stats/merchant")
    check("买家拿不到商家统计", r.status_code in (400, 403), f"HTTP {r.status_code}")


def case_audit(buyer, mer, ops, adm) -> None:
    print("\n[D] 关键操作审计")
    F = FX["faq"]

    # FAQ 新增（商家 → pending）
    n0 = len(audit_actions())
    r = mer.post("/api/cs/faq", json={"question": "SECCLOSE-审计新增用例",
                                      "answer": "答案", "category": "通用"})
    check("商家新增知识条目成功", r.status_code == 200, f"HTTP {r.status_code}")
    new_id = r.json().get("id")
    rows = [x for x in audit_rows("faq_create") if str(new_id) in (x["target"] or "")]
    check("知识库新增写入审计", bool(rows))
    check("新增审计记录操作者", bool(rows) and rows[-1]["user_id"] == 3)
    check("新增审计不含答案正文",
          bool(rows) and "答案" not in (rows[-1]["detail"] or ""))

    # FAQ 修改（商家改自己刚建的 pending 条目）
    mer.patch(f"/api/cs/faq/{new_id}", json={"answer": "改了答案"})
    rows = [x for x in audit_rows("faq_update") if str(new_id) in (x["target"] or "")]
    check("知识库修改写入审计", bool(rows))
    check("修改审计记录了变更字段名", bool(rows) and "changed=" in (rows[-1]["detail"] or ""),
          rows[-1]["detail"] if rows else "")

    # FAQ 审核（运营）
    r = ops.post(f"/api/cs/faq/{new_id}/review", json={"approve": True, "note": "ok"})
    check("运营审核知识条目", r.status_code == 200, f"HTTP {r.status_code}")
    rows = [x for x in audit_rows("faq_review") if str(new_id) in (x["target"] or "")]
    check("审核写入审计", bool(rows))
    check("审核审计记录结论与状态",
          bool(rows) and "approve=True" in (rows[-1]["detail"] or ""),
          rows[-1]["detail"] if rows else "")

    # FAQ 下架（运营）
    ops.delete(f"/api/cs/faq/{new_id}")
    rows = [x for x in audit_rows("faq_disable") if str(new_id) in (x["target"] or "")]
    check("下架写入审计", bool(rows))

    # 失败操作不产生成功审计
    before = len(audit_actions())
    mer.patch(f"/api/cs/faq/{F['SECCLOSE-GLOBAL-ENABLED']['id']}", json={"answer": "越权改"})
    check("越权修改失败后审计条目不增加", len(audit_actions()) == before,
          f"{before} → {len(audit_actions())}")

    # 管理员读敏感详情
    r = adm.get(f"/api/gov/disputes/{FX['dispute_id']}")
    check("管理员可读纠纷详情", r.status_code == 200, f"HTTP {r.status_code}")
    rows = [x for x in audit_rows("read_dispute")
            if (x["target"] or "") == f"dispute:{FX['dispute_id']}"]
    check("管理员读纠纷详情写入审计", bool(rows))
    check("敏感读取审计记录操作者与目标",
          bool(rows) and rows[-1]["user_id"] == 1 and rows[-1]["target"].startswith("dispute:"))

    r = adm.get(f"/api/cs/sessions/{FX['session_id']}")
    check("管理员可读客服会话详情", r.status_code == 200, f"HTTP {r.status_code}")
    rows = [x for x in audit_rows("read_cs_session")
            if (x["target"] or "") == f"session:{FX['session_id']}"]
    check("管理员读会话详情写入审计", bool(rows))

    # 非管理员读取不产生管理员审计
    n_admin_audit = len(audit_rows("read_dispute"))
    buyer.get(f"/api/gov/disputes/{FX['dispute_id']}")
    check("非管理员读取不产生管理员审计", len(audit_rows("read_dispute")) == n_admin_audit)

    # 审计失败场景（敏感读取精确 503 + 关键写操作整笔回滚）在 [F] 用独立故障实例验证。
    # 审计内容不含敏感标记
    c = db()
    try:
        blob = " ".join(f"{r['action']}|{r['target']}|{r['detail'] or ''}"
                        for r in c.execute("SELECT * FROM t_audit_log"))
    finally:
        c.close()
    for marker in ("TEST_ONLY_ENVISO_KEY_1C", "rr_token", "123456", "password"):
        check(f"审计不含敏感标记 {marker}", marker not in blob)


def case_faq_read_unified(buyer, mer, ops, adm) -> None:
    print("\n[G] FAQ 读取权限统一（列表 / 搜索 / 调试 / 分类同口径）")
    before = qn("SELECT COUNT(*) FROM t_faq")
    leaks = {"SECCLOSE-OPS-ENABLED", "SECCLOSE-RULE-ENABLED"}

    # 买家传 audience=ops/merchant 必须被收回 buyer 域
    for aud in ("ops", "merchant"):
        r = buyer.get("/api/cs/faq", params={"audience": aud, "limit": 300})
        check(f"买家 audience={aud} 列表被收回 buyer 域",
              r.json().get("audience") == "buyer", str(r.json().get("audience")))
        got = {i["question"] for i in r.json()["items"]}
        check(f"买家 audience={aud} 列表不含该域条目", not (got & leaks), str(sorted(got & leaks)))

        r = buyer.post("/api/cs/faq/probe",
                       json={"query": "SECCLOSE", "audience": aud, "top_k": 10})
        check(f"买家 audience={aud} 调试被收回 buyer 域",
              r.status_code == 200 and r.json().get("audience") == "buyer",
              str(r.json().get("audience")) if r.status_code == 200 else f"HTTP {r.status_code}")
        cand = {c["question"] for c in (r.json().get("candidates") or [])}
        check(f"买家 audience={aud} 调试候选不含该域条目", not (cand & leaks), str(sorted(cand)))

        r = buyer.get("/api/cs/categories", params={"audience": aud})
        check(f"买家 audience={aud} 分类只返回 buyer 域",
              r.status_code == 200 and r.json().get("audience") == "buyer",
              str(r.json().get("audience")) if r.status_code == 200 else f"HTTP {r.status_code}")

    # 商家同样不能读 ops 域
    r = mer.post("/api/cs/faq/probe", json={"query": "SECCLOSE", "audience": "ops", "top_k": 10})
    check("商家 audience=ops 调试被收回 buyer 域",
          r.status_code == 200 and r.json().get("audience") == "buyer", str(r.json().get("audience")))
    r = mer.get("/api/cs/categories", params={"audience": "ops"})
    check("商家 audience=ops 分类被收回 buyer 域",
          r.json().get("audience") == "buyer", str(r.json().get("audience")))

    # 分类计数只统计可见范围
    plain = sum(c["n"] for c in buyer.get("/api/cs/categories").json()["items"])
    with_shop = sum(c["n"] for c in
                    buyer.get("/api/cs/categories", params={"shop_id": 1}).json()["items"])
    check("买家选店后分类计数包含该店条目", with_shop > plain, f"{plain} → {with_shop}")
    mcat = mer.get("/api/cs/categories").json()
    check("商家分类计数只含本店可见范围", mcat.get("shop_id") == 1, str(mcat.get("shop_id")))
    mcat2 = mer.get("/api/cs/categories", params={"shop_id": 2}).json()
    check("商家传别家 shop_id 分类计数不变", mcat2.get("shop_id") == 1, str(mcat2.get("shop_id")))
    check("买家分类指定不存在店铺 → 404",
          buyer.get("/api/cs/categories", params={"shop_id": 99999}).status_code == 404)

    # 运营/管理员保留平台管理读取范围
    r = ops.post("/api/cs/faq/probe", json={"query": "SECCLOSE", "audience": "ops", "top_k": 10})
    check("运营可以读 ops 域", r.status_code == 200 and r.json().get("audience") == "ops",
          str(r.json().get("audience")))
    r = adm.get("/api/cs/categories", params={"audience": "ops"})
    check("管理员可以读 ops 域分类",
          r.status_code == 200 and r.json().get("audience") == "ops", str(r.json().get("audience")))

    # scope 组合不能绕过
    got = {i["question"] for i in
           buyer.get("/api/cs/faq", params={"scope": "own", "shop_id": 2,
                                            "limit": 300}).json()["items"]}
    check("买家 scope=own + shop_id=2 只得到该店条目",
          "SECCLOSE-SHOP2-ENABLED" in got and "SECCLOSE-SHOP1-ENABLED" not in got,
          str(sorted(got)))
    got = {i["question"] for i in
           mer.get("/api/cs/faq", params={"scope": "global", "shop_id": 2,
                                          "limit": 300}).json()["items"]}
    check("商家 scope=global 只得到平台通用条目",
          "SECCLOSE-GLOBAL-ENABLED" in got and "SECCLOSE-SHOP2-ENABLED" not in got,
          str(sorted(got)))

    check("读取权限相关调用未改动知识库", qn("SELECT COUNT(*) FROM t_faq") == before)


def case_merchant_bound_write() -> None:
    print("\n[H] 未绑定 / 幽灵店铺商家禁止写 FAQ")
    unbound = login("secunbound")
    ghost = login("secghost")
    fx_id = FX["faq"]["SECCLOSE-GLOBAL-ENABLED"]["id"]

    before = {"faq": qn("SELECT COUNT(*) FROM t_faq"),
              "b1": q1("SELECT shop_id FROM t_user WHERE username='secunbound'")["shop_id"],
              "b2": q1("SELECT shop_id FROM t_user WHERE username='secghost'")["shop_id"]}
    audit_before = len(audit_actions())
    body = {"question": "SECCLOSE-未绑定写入", "answer": "答案", "category": "通用"}

    check("未绑定商家新增 FAQ → 403",
          unbound.post("/api/cs/faq", json=body).status_code == 403)
    check("未绑定商家修改 FAQ → 403",
          unbound.patch(f"/api/cs/faq/{fx_id}", json={"answer": "改"}).status_code == 403)
    check("未绑定商家下架 FAQ → 403",
          unbound.delete(f"/api/cs/faq/{fx_id}").status_code == 403)

    check("幽灵店铺商家新增 FAQ → 404",
          ghost.post("/api/cs/faq", json=body).status_code == 404)
    check("幽灵店铺商家修改 FAQ → 404",
          ghost.patch(f"/api/cs/faq/{fx_id}", json={"answer": "改"}).status_code == 404)
    check("幽灵店铺商家下架 FAQ → 404",
          ghost.delete(f"/api/cs/faq/{fx_id}").status_code == 404)

    check("失败后 FAQ 数量未变", qn("SELECT COUNT(*) FROM t_faq") == before["faq"])
    check("失败后用户绑定未变",
          q1("SELECT shop_id FROM t_user WHERE username='secunbound'")["shop_id"] == before["b1"]
          and q1("SELECT shop_id FROM t_user WHERE username='secghost'")["shop_id"] == before["b2"])
    check("失败后没有产生成功审计", len(audit_actions()) == audit_before,
          f"{audit_before} → {len(audit_actions())}")
    check("未绑定商家仍可读平台通用话术", unbound.get("/api/cs/faq").status_code == 200)
    unbound.close()
    ghost.close()

    # 已绑定商家不能通过客户端 shop_id 指定别家
    mer = login("fengxia")
    r = mer.post("/api/cs/faq", json={**body, "question": "SECCLOSE-指定他店", "shop_id": 2})
    check("已绑定商家写入成功", r.status_code == 200, f"HTTP {r.status_code}")
    row = q1("SELECT shop_id, audience, status FROM t_faq WHERE question='SECCLOSE-指定他店'")
    check("客户端 shop_id 被忽略，落本店", bool(row) and row["shop_id"] == 1, str(row))
    check("商家新建条目仍为待审", bool(row) and row["status"] == "pending", str(row))
    mer.close()


def case_tx_rollback() -> None:
    """审计写入失败时，关键写操作必须整笔回滚（不是"提交后再补审计"）。"""
    print("\n[F] 事务一致性：审计写不进去 → 业务整笔回滚")
    proc = start_server(TMP_DB_B, 8043)
    try:
        if not wait_up(8043, timeout=150):
            check("审计故障实例可启动", False)
            return
        base = "http://127.0.0.1:8043"
        cb = httpx.Client(base_url=base, timeout=60, trust_env=False)
        cba = httpx.Client(base_url=base, timeout=60, trust_env=False)
        cbo = httpx.Client(base_url=base, timeout=60, trust_env=False)
        for cli, u, p in ((cb, "fengxia", "123456"),
                          (cba, "admin", "Admin@12345"),
                          (cbo, "ops", "Ops@12345")):
            r = cli.post("/api/auth/login", json={"username": u, "password": p})
            check(f"审计故障实例登录可用：{u}", r.status_code == 200, f"HTTP {r.status_code}")

        # ① 店铺资料修改
        shop_before = q1("SELECT platform, category, contact_phone FROM t_shop WHERE id=1",
                         path=TMP_DB_B)
        r = cb.put("/api/settings/shop", json={"name": "霞光家居旗舰店", "platform": "拼多多",
                                               "category": "家居/家纺",
                                               "contact_phone": "13900002222"})
        check("审计失败时店铺修改精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("审计失败时店铺资料未提交（整笔回滚）",
              q1("SELECT platform, category, contact_phone FROM t_shop WHERE id=1",
                 path=TMP_DB_B) == shop_before,
              str(q1("SELECT platform FROM t_shop WHERE id=1", path=TMP_DB_B)))
        check("审计失败时没有 update_shop 审计",
              not audit_rows("update_shop", TMP_DB_B))

        # ② 知识库新增
        n_before = qn("SELECT COUNT(*) FROM t_faq", path=TMP_DB_B)
        r = cb.post("/api/cs/faq", json={"question": "SECCLOSE-回滚新增",
                                         "answer": "答案", "category": "通用"})
        check("审计失败时 FAQ 新增精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("审计失败时 FAQ 未新增",
              qn("SELECT COUNT(*) FROM t_faq", path=TMP_DB_B) == n_before)
        check("审计失败时没有 faq_create 审计", not audit_rows("faq_create", TMP_DB_B))

        # ③ 知识库修改
        fid = FX["faq"]["SECCLOSE-SHOP1-PENDING"]["id"]
        ans_before = q1("SELECT answer FROM t_faq WHERE id=?", (fid,), path=TMP_DB_B)
        r = cb.patch(f"/api/cs/faq/{fid}", json={"answer": "被回滚的答案"})
        check("审计失败时 FAQ 修改精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("审计失败时 FAQ 内容未变",
              q1("SELECT answer FROM t_faq WHERE id=?", (fid,), path=TMP_DB_B)["answer"]
              == ans_before["answer"],
              str(q1("SELECT answer FROM t_faq WHERE id=?", (fid,), path=TMP_DB_B)))

        # ④ 知识库下架
        fid2 = FX["faq"]["SECCLOSE-SHOP1-ENABLED"]["id"]
        st_before = q1("SELECT status FROM t_faq WHERE id=?", (fid2,), path=TMP_DB_B)["status"]
        r = cb.delete(f"/api/cs/faq/{fid2}")
        check("审计失败时 FAQ 下架精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("审计失败时 FAQ 状态未变",
              q1("SELECT status FROM t_faq WHERE id=?", (fid2,), path=TMP_DB_B)["status"]
              == st_before, st_before)

        # ⑤ 知识库审核
        fid3 = FX["faq"]["SECCLOSE-GLOBAL-PENDING"]["id"]
        st3 = q1("SELECT status FROM t_faq WHERE id=?", (fid3,), path=TMP_DB_B)["status"]
        r = cbo.post(f"/api/cs/faq/{fid3}/review", json={"approve": True, "note": "ok"})
        check("审计失败时 FAQ 审核精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("审计失败时 FAQ 仍为待审",
              q1("SELECT status FROM t_faq WHERE id=?", (fid3,), path=TMP_DB_B)["status"] == st3,
              st3)
        check("审计失败时没有 faq_review 审计", not audit_rows("faq_review", TMP_DB_B))

        # ⑥ 敏感读取：精确 503，且不返回正文
        r = cba.get(f"/api/gov/disputes/{FX['dispute_id']}")
        check("敏感读取审计失败精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("敏感读取失败响应不含纠纷正文",
              "dispute_no" not in r.text and "ai_reasoning" not in r.text)
        r = cba.get(f"/api/cs/sessions/{FX['session_id']}")
        check("会话详情审计失败精确返回 503", r.status_code == 503, f"HTTP {r.status_code}")
        check("会话详情失败响应不含聊天正文", "messages" not in r.text)

        for c in (cb, cba, cbo):
            c.close()
    finally:
        stop_server(proc)


def case_frontend(buyer, mer, ops, adm) -> None:
    print("\n[E] 前端入口与后端权限一致")
    app_html = (ROOT / "web" / "app.html").read_text(encoding="utf-8")
    check("首页不再对所有角色请求 /api/stats",
          'me.role === "ops" || me.role === "admin"' in app_html
          and "/api/stats" in app_html)
    set_html = (ROOT / "web" / "settings.html").read_text(encoding="utf-8")
    check("设置页按身份禁用店铺表单", "canEditShop" in set_html)
    check("设置页说明店铺名称不可改", "店铺名称暂不支持修改" in set_html)
    check("设置页对非商家给出说明", "只有商家可以修改店铺资料" in set_html)
    legacy = (ROOT / "web" / "legacy.html").read_text(encoding="utf-8")
    check("旧版页面仍调用 /api/stats（只在 demo/test 注册，不影响生产）",
          "/api/stats" in legacy)


def run() -> None:
    buyer = login("lichen")
    mer = login("fengxia")
    mer2 = login("xumeng")
    ops = login("ops")
    adm = login("admin")
    a = anon()

    case_shop_settings(buyer, mer, mer2, ops, adm, a)
    case_faq_visibility(buyer, mer, mer2, ops, adm)
    case_faq_read_unified(buyer, mer, ops, adm)
    case_merchant_bound_write()
    case_eval_stats(buyer, mer, ops, adm, a)
    case_audit(buyer, mer, ops, adm)
    case_tx_rollback()
    case_frontend(buyer, mer, ops, adm)

    for c in (buyer, mer, mer2, ops, adm, a):
        c.close()


def main() -> int:
    src = ROOT / "data" / "rules.db"
    if not src.exists():
        print("缺少 data/rules.db，先跑一次 python run.py 生成基础库")
        return 2
    for db_path in (TMP_DB, TMP_DB_B):
        for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
    shutil.copy2(src, TMP_DB)
    seed()

    # 故障注入副本：早于业务进程启动时造好。
    # 注意不能用「把表改名」—— 启动时的建表逻辑会把它重新建出来，注入就失效了。
    # 用 BEFORE INSERT 触发器让写入必然失败，且不受建表影响。
    shutil.copy2(TMP_DB, TMP_DB_B)
    cb = sqlite3.connect(TMP_DB_B, timeout=20)
    try:
        cb.execute("DROP TRIGGER IF EXISTS secclose_block_audit")
        cb.execute("CREATE TRIGGER secclose_block_audit BEFORE INSERT ON t_audit_log "
                   "BEGIN SELECT RAISE(ABORT, 'audit disabled for test'); END")
        cb.commit()
    finally:
        cb.close()

    proc = start_server(TMP_DB, PORT)
    try:
        if not wait_up(PORT):
            print("服务未能在 150 秒内启动，见 logs/secclose_%d.log" % PORT)
            return 2
        run()
    finally:
        stop_server(proc)
        if not KEEP_DB:
            for db_path in (TMP_DB, TMP_DB_B):
                for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
        else:
            print(f"[debug] 保留测试库: {TMP_DB} / {TMP_DB_B}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
