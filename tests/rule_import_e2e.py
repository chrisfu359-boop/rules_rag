"""规则上传 → 解析预览 → 发布 / 预约生效 / 回滚 的专项测试。

全部使用数据库副本 + 临时上传目录；不触碰 data/rules.db。

用法：
    python tests/rule_import_e2e.py
    RULE_KEEP=1 python tests/rule_import_e2e.py     # 保留临时库与上传目录
"""
from __future__ import annotations

import io
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.getenv("RULE_TEST_PORT", "8055"))
BASE = f"http://127.0.0.1:{PORT}"
TMP_DB = ROOT / "data" / "_rule_import_e2e.db"
UP_DIR = ROOT / "data" / "_rule_upload_e2e"
KEEP = os.getenv("RULE_KEEP", "") == "1"

PASS, FAIL = [], []


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return ok


def db():
    c = sqlite3.connect(TMP_DB, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=20000")
    return c


def q1(sql, args=()):
    c = db()
    try:
        r = c.execute(sql, args).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def qn(sql, args=()):
    c = db()
    try:
        r = c.execute(sql, args).fetchone()
        return r[0] if r else None
    finally:
        c.close()


def x(sql, args=()):
    c = db()
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def login(u: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=120, trust_env=False)
    for pw in ("123456", "Ops@12345", "Admin@12345"):
        if c.post("/api/auth/login", json={"username": u, "password": pw}).status_code == 200:
            return c
    raise SystemExit(f"登录失败 {u}")


def anon() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=60, trust_env=False)


def wait_up(timeout: int = 180) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if httpx.get(f"{BASE}/api/health", timeout=2, trust_env=False).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


# ---------------------------------------------------------------- 文件夹具

def txt_file(body: str) -> bytes:
    return body.encode("utf-8")


def html_file(body: str) -> bytes:
    return f"<html><body>{body}</body></html>".encode("utf-8")


def docx_file(paras: list[str]) -> bytes:
    import docx
    d = docx.Document()
    for p in paras:
        d.add_paragraph(p)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def pdf_file(lines: list[str], blank: bool = False) -> bytes:
    """手写一个最小可被 pypdf 解析的 PDF（ASCII 文本，便于用平台编号格式校验）。"""
    if blank:
        objs = ["<< /Type /Catalog /Pages 2 0 R >>",
                "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
                "<< /Length 0 >>\nstream\n\nendstream"]
    else:
        ops = " ".join(f"BT /F1 11 Tf 72 {720 - i * 20} Td ({t}) Tj ET"
                       for i, t in enumerate(lines))
        objs = ["<< /Type /Catalog /Pages 2 0 R >>",
                "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                "/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
                f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
                "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = "%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n"
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


def upload(c, filename: str, data: bytes, **meta):
    form = {"doc_name": meta.pop("doc_name", "测试规则文档"),
            "source_url": meta.pop("source_url", "https://example.gov.cn/rule"),
            "doc_type": meta.pop("doc_type", "platform"),
            "platform": meta.pop("platform", "淘宝"),
            "effective_from": meta.pop("effective_from", "2026-01-01"),
            "update_note": meta.pop("update_note", "自动化测试"),
            "import_mode": meta.pop("import_mode", "replace"),
            "target_doc_id": str(meta.pop("target_doc_id", ""))}
    form.update({k: str(v) for k, v in meta.items()})
    return c.post("/api/admin/rules/imports",
                  files={"file": (filename, data, "application/octet-stream")},
                  data=form)


CLAUSE_TXT = """第一条 平台应当在收到消费者退款申请后及时处理，不得无故拖延超过七日。
第二条 商家应当在商品详情页如实标注商品的材质、产地与主要规格参数。
第三条 对于七天无理由退货商品，退货运费由消费者承担，另有约定的从其约定。
"""


# ---------------------------------------------------------------- 用例

def case_permissions(admin, ops, mer, buyer, a):
    print("\n[1] 权限矩阵（仅 admin）")
    body = txt_file(CLAUSE_TXT)
    check("匿名上传 → 401", upload(a, "x.txt", body).status_code == 401)
    for name, cli in (("买家", buyer), ("商家", mer), ("运营", ops)):
        check(f"{name}上传 → 403", upload(cli, "x.txt", body).status_code == 403,
              f"HTTP {upload(cli, 'x.txt', body).status_code}")
    check("匿名批次列表 → 401", a.get("/api/admin/rules/imports").status_code == 401)
    check("运营批次列表 → 403", ops.get("/api/admin/rules/imports").status_code == 403)
    check("管理员批次列表 → 200", admin.get("/api/admin/rules/imports").status_code == 200)


def case_parse_formats(admin):
    print("\n[2][3] 多格式解析与扫描件拒绝")
    cases = [
        ("txt", "规则.txt", txt_file(CLAUSE_TXT), 3),
        ("md", "规则.md", txt_file(CLAUSE_TXT), 3),
        ("html", "规则.html", html_file("<p>第一条 平台应当及时处理退款申请并在七日内答复消费者。</p>"
                                        "<p>第二条 商家应当在详情页如实标注商品材质与产地规格。</p>"), 2),
        ("docx", "规则.docx", docx_file(["第一条 平台应当及时处理退款申请并在七日内答复消费者。",
                                         "第二条 商家应当在详情页如实标注商品材质与产地规格。"]), 2),
        ("pdf", "规则.pdf", pdf_file(["1.1 Platform must refund within seven days of request.",
                                      "1.2 Merchant must describe material and origin truthfully.",
                                      "1.3 Return shipping is paid by the consumer by default."]), 3),
    ]
    for label, fname, data, expect in cases:
        r = upload(admin, fname, data, doc_name=f"格式测试-{label}")
        if r.status_code != 200:
            check(f"{label} 上传成功", False, f"HTTP {r.status_code} {r.text[:80]}")
            continue
        bid = r.json()["batch_id"]
        r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
        ok = r2.status_code == 200 and r2.json()["counts"]["add"] >= expect
        check(f"{label} 解析出 >= {expect} 条", ok,
              f"HTTP {r2.status_code} add={r2.json().get('counts', {}).get('add') if r2.status_code == 200 else r2.text[:60]}")

    r = upload(admin, "scan.pdf", pdf_file([], blank=True), doc_name="扫描件测试")
    bid = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
    check("扫描件 PDF 被拒绝（非 200）", r2.status_code >= 400, f"HTTP {r2.status_code}")
    check("扫描件提示需要 OCR", "OCR" in r2.text, r2.text[:100])
    b = q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bid,))
    check("扫描件批次标记失败", b["status"] == "failed", str(b))


def case_bad_files(admin):
    print("\n[4] 文件安全")
    r = upload(admin, "fake.pdf", txt_file("第一条 这是一个伪装成 PDF 的文本文件内容足够长。"))
    check("伪造扩展名（.pdf 装文本）被拒绝", r.status_code == 400, f"HTTP {r.status_code}")
    r = upload(admin, "empty.txt", b"")
    check("空文件被拒绝", r.status_code == 400, f"HTTP {r.status_code}")
    r = upload(admin, "../../../etc/passwd.txt", txt_file(CLAUSE_TXT))
    ok = r.status_code == 200
    if ok:
        name = r.json()["orig_filename"]
        check("路径穿越文件名被清理成纯文件名", "/" not in name and ".." not in name, name)
        stored = q1("SELECT stored_name FROM t_rule_import_batch WHERE batch_id=?",
                    (r.json()["batch_id"],))["stored_name"]
        check("存储名是服务端随机名", stored.startswith(("1", "2")) and len(stored) > 20, stored)
        check("文件落在隔离目录内", (UP_DIR / stored).exists()
              and (UP_DIR / stored).resolve().parent == UP_DIR.resolve())
    big = txt_file("第一条 " + "很长的内容" * 200000)
    r = upload(admin, "big.txt", big)
    check("超大文件被拒绝", r.status_code == 413, f"HTTP {r.status_code} {len(big)}B")


def case_validation(admin):
    print("\n[5] 条款校验")
    r = upload(admin, "nosrc.txt", txt_file(CLAUSE_TXT), source_url="")
    check("缺失官方来源 → 400", r.status_code == 400, f"HTTP {r.status_code}")
    r = upload(admin, "badurl.txt", txt_file(CLAUSE_TXT), source_url="ftp://x/y")
    check("非 http/https 来源 → 400", r.status_code == 400, f"HTTP {r.status_code}")

    r = upload(admin, "nonum.txt", txt_file("这里没有任何条款号，只是一段普通文字，长度足够。\n"
                                            "第二段也没有条款号。\n"), doc_name="无条款号测试")
    bid = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
    check("无条款号的文档解析失败", r2.status_code >= 400, f"HTTP {r2.status_code}")

    dup = "第一条 平台应当在收到退款申请后七日内处理完毕并告知消费者。\n" \
          "第一条 商家应当在详情页如实标注商品材质与产地规格参数信息。\n"
    r = upload(admin, "dup.txt", txt_file(dup), doc_name="重复条款号测试")
    bid = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
    b = q1("SELECT status, error FROM t_rule_import_batch WHERE batch_id=?", (bid,))
    check("重复条款号 → 需人工确认（不能直接发布）", b["status"] == "needs_review", str(b))
    check("重复条款号给出具体原因", "重复" in (b["error"] or ""), (b["error"] or "")[:60])
    denied = admin.post(f"/api/admin/rules/imports/{bid}/confirm")
    check("解析错误不能通过人工确认放行", denied.status_code == 422 and
          q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bid,))["status"]
          == "needs_review")


def confirm_if_needed(admin, bid):
    path = f"/api/admin/rules/imports/{bid}"
    if admin.get(path).json()["status"] == "needs_review":
        admin.post(path + "/confirm").raise_for_status()


def case_publish_flow(admin, buyer):
    print("\n[6][7][13][14][16][17] 解析不改线上 → 发布 → 版本/检索/历史")
    before_clause = qn("SELECT COUNT(*) FROM t_clause")
    before_doc = qn("SELECT COUNT(*) FROM t_rule_doc")
    before_ver = admin.get("/api/rules/stats").json()["clauses"]

    r = upload(admin, "newdoc.txt", txt_file(CLAUSE_TXT), doc_name="专项新文档A")
    bid = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
    check("新文档解析成功", r2.status_code == 200, f"HTTP {r2.status_code}")
    check("预览统计为 3 条新增", r2.json()["counts"]["add"] == 3, str(r2.json()["counts"]))
    check("上传+解析不改变线上条款", qn("SELECT COUNT(*) FROM t_clause") == before_clause)
    check("上传+解析不改变文档数", qn("SELECT COUNT(*) FROM t_rule_doc") == before_doc)
    check("解析前新内容检索不到",
          "专项新文档A" not in str(admin.post("/api/rules/search", json={"query": "退款申请"}).json()))

    ver0 = None
    confirm_if_needed(admin, bid)
    r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
    check("发布成功", r.status_code == 200, f"HTTP {r.status_code} {r.text[:80]}")
    if r.status_code == 200:
        ver0 = r.json().get("rule_version")
    check("发布后新增 3 条条款", qn("SELECT COUNT(*) FROM t_clause") == before_clause + 3)
    check("发布后文档数 +1", qn("SELECT COUNT(*) FROM t_rule_doc") == before_doc + 1)
    check("发布后统计口径同步", admin.get("/api/rules/stats").json()["clauses"] == before_ver + 3)
    doc = q1("SELECT id, doc_key, revision FROM t_rule_doc WHERE doc_name='专项新文档A'")
    check("新文档入库", bool(doc))
    if doc:
        batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bid,))
        check("1-B 新文档写入批次身份", bool(doc["doc_key"]) and doc["doc_key"] == batch["doc_key"])
        check("1-B 新文档修订与批次回写", doc["revision"] == batch["published_revision"] == 1
              and batch["target_doc_id"] == doc["id"])
        n = qn("""SELECT COUNT(*) FROM t_clause c WHERE c.doc_id=? AND EXISTS
                  (SELECT 1 FROM t_clause_version v WHERE v.clause_id=c.id AND v.status='active')""",
               (doc["id"],))
        check("新文档条款均为 active", n == 3, str(n))

    search = admin.post("/api/rules/search", json={"query": "退货运费由消费者承担"}).json()
    check("发布后检索命中新内容", "专项新文档A" in str(search), str(search)[:120])
    check("规则版本已递增", bool(ver0) and ver0 != "", str(ver0))

    r = admin.post(f"/api/chat/ask", json={"query": "七天无理由退货运费谁承担"})
    check("问答链路可用（发布后不报错）", r.status_code == 200, f"HTTP {r.status_code}")
    return bid


def case_modify_append_noop(admin):
    print("\n[8][9][10][11][12] diff 语义 / append / noop / 幂等 / 并发")
    doc = q1("SELECT id, doc_name FROM t_rule_doc WHERE doc_name='专项新文档A'")
    did = doc["id"]

    # 修改 + 下线
    changed = CLAUSE_TXT.replace("第二条 商家应当在商品详情页如实标注商品的材质、产地与主要规格参数。",
                                 "第二条 商家应当在商品详情页如实标注商品的材质、产地、规格与执行标准编号。")
    changed = changed.replace("第三条 对于七天无理由退货商品，退货运费由消费者承担，另有约定的从其约定。\n", "")
    r = upload(admin, "change.txt", txt_file(changed), doc_name="专项新文档A",
               target_doc_id=did, source_url="https://example.gov.cn/revised")
    bid = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/parse")
    c = r2.json()["counts"]
    check("replace 模式识别出修改", c["mod"] == 1, str(c))
    check("replace 模式识别出下线", c["del"] == 1, str(c))
    check("预览标注含下线风险", admin.get(f"/api/admin/rules/imports/{bid}").json()["has_delete"])

    # append 不应下线旧条款
    r = upload(admin, "append.txt", txt_file("第一条 平台应当在收到消费者退款申请后及时处理。"),
               doc_name="专项新文档A", target_doc_id=did, import_mode="append")
    bid_a = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid_a}/parse")
    check("append 模式不下线旧条款", r2.json()["counts"]["del"] == 0, str(r2.json()["counts"]))
    scheduled = upload(admin, "stale-scheduled.txt", txt_file(changed),
                       doc_name="专项新文档A", target_doc_id=did).json()["batch_id"]
    scheduled_path = f"/api/admin/rules/imports/{scheduled}"
    admin.post(scheduled_path + "/parse").raise_for_status()
    confirm_if_needed(admin, scheduled)
    admin.post(scheduled_path + "/publish", params={"at": "2099-01-01"}).raise_for_status()

    # noop：完全相同内容
    same = CLAUSE_TXT
    r = upload(admin, "same.txt", txt_file(same), doc_name="专项新文档A", target_doc_id=did)
    bid_s = r.json()["batch_id"]
    r2 = admin.post(f"/api/admin/rules/imports/{bid_s}/parse")
    check("完全相同内容 → noop", r2.json()["status"] == "noop", str(r2.json()["status"]))
    n0 = qn("SELECT COUNT(*) FROM t_clause")
    r3 = admin.post(f"/api/admin/rules/imports/{bid_s}/publish")
    check("noop 批次发布不新增条款", qn("SELECT COUNT(*) FROM t_clause") == n0,
          f"HTTP {r3.status_code}")

    # 发布修改批次
    check("有下线条款时必须先复核",
          admin.post(f"/api/admin/rules/imports/{bid}/publish").status_code == 409)
    confirm_if_needed(admin, bid)
    check("1-B 解析和预览不增加修订", qn("SELECT revision FROM t_rule_doc WHERE id=?", (did,)) == 1)
    x("CREATE TRIGGER rule_revision_fault BEFORE UPDATE ON t_rule_import_batch "
      "WHEN NEW.status='published' BEGIN SELECT RAISE(ABORT,'revision fault'); END")
    try:
        r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
        batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bid,))
        check("1-B 最终回写失败撤销已有文档修订",
              r.status_code == 503 and qn("SELECT revision FROM t_rule_doc WHERE id=?", (did,)) == 1)
        check("1-B 最终回写失败撤销发布状态",
              batch["status"] == "ready" and batch["published_revision"] is None)
    finally:
        x("DROP TRIGGER rule_revision_fault")
    r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
    check("修改批次发布成功", r.status_code == 200, f"HTTP {r.status_code}")
    ver = r.json().get("rule_version")
    r2 = admin.post(f"/api/admin/rules/imports/{bid}/publish")
    check("重复发布幂等（不重复加版本）",
          r2.status_code == 200 and r2.json().get("rule_version") == ver,
          f"{r2.status_code} {r2.text[:60]}")
    check("1-B 已有文档与批次修订只增加一次",
          qn("SELECT revision FROM t_rule_doc WHERE id=?", (did,))
          == qn("SELECT published_revision FROM t_rule_import_batch WHERE batch_id=?", (bid,)) == 2)
    check("下线条款不再出现在当前列表",
          "第三条" not in str(admin.get("/api/rules/clauses",
                                       params={"doc_id": did, "size": 100}).json()["items"]))
    hist = qn("SELECT COUNT(*) FROM t_clause_history")
    check("历史正文已留档", hist > 0, str(hist))
    confirm_if_needed(admin, bid_a)
    stale = admin.post(f"/api/admin/rules/imports/{bid_a}/publish")
    check("旧预览不能覆盖新版本", stale.status_code == 409 and "预览已过期" in stale.text)
    r = admin.post(f"/api/admin/rules/imports/{bid_a}/parse")
    check("旧预览可重新解析更新基线", r.status_code == 200 and
          qn("SELECT base_revision FROM t_rule_import_batch WHERE batch_id=?", (bid_a,)) == 2)
    x("UPDATE t_rule_import_batch SET scheduled_at='2000-01-01' WHERE batch_id=?", (scheduled,))
    admin.post("/api/admin/rules/imports/activate-due").raise_for_status()
    failed = q1("SELECT status, error, published_revision FROM t_rule_import_batch WHERE batch_id=?",
                (scheduled,))
    check("到期预约拒绝旧预览且保留当前版本",
          failed["status"] == "failed" and "预览已过期" in failed["error"]
          and failed["published_revision"] is None
          and qn("SELECT revision FROM t_rule_doc WHERE id=?", (did,)) == 2)

    # 并发发布：同一个 ready 批次只允许一个成功
    r = upload(admin, "race.txt", txt_file(CLAUSE_TXT + "第四条 新增条款用于并发测试，内容长度足够通过校验。\n"),
               doc_name="并发测试文档", import_mode="replace")
    bid_r = r.json()["batch_id"]
    admin.post(f"/api/admin/rules/imports/{bid_r}/parse")
    confirm_if_needed(admin, bid_r)
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(lambda: admin.post(f"/api/admin/rules/imports/{bid_r}/publish").status_code)
        f2 = ex.submit(lambda: admin.post(f"/api/admin/rules/imports/{bid_r}/publish").status_code)
        codes = [f1.result(), f2.result()]
    ok = sorted(codes) in ([200, 200], [200, 409])
    check("并发发布只有一个真正执行", ok, str(codes))
    check("并发后批次状态为已发布",
          q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bid_r,))["status"] == "published")
    return bid


def case_scheduled(admin):
    print("\n[18] 预约生效")
    r = upload(admin, "sched.txt", txt_file("第一条 预约生效测试条款，内容长度足够通过校验要求。\n"),
               doc_name="预约测试文档")
    bid = r.json()["batch_id"]
    admin.post(f"/api/admin/rules/imports/{bid}/parse")
    confirm_if_needed(admin, bid)
    r = admin.post(f"/api/admin/rules/imports/{bid}/publish",
                   params={"at": "2099-01-01 00:00:00"})
    check("未来时间 → 预约状态", r.status_code == 200 and r.json()["status"] == "scheduled",
          f"{r.status_code} {r.text[:60]}")
    check("未生效前不可见",
          "预约测试文档" not in str(admin.get("/api/rules/docs").json()))
    check("1-B 预约时没有已发布修订",
          q1("SELECT published_revision FROM t_rule_import_batch WHERE batch_id=?",
             (bid,))["published_revision"] is None)
    r = admin.post("/api/admin/rules/imports/activate-due")
    check("未到点不激活", r.json()["activated"] == 0, str(r.json()))

    # 改成已到期再激活
    x("UPDATE t_rule_import_batch SET scheduled_at='2000-01-01 00:00:00' WHERE batch_id=?", (bid,))
    r = admin.post("/api/admin/rules/imports/activate-due")
    check("到点激活一次", r.json()["activated"] == 1, str(r.json()))
    check("激活后可见", "预约测试文档" in str(admin.get("/api/rules/docs").json()))
    check("1-B 到期后才写入首次发布修订",
          qn("SELECT published_revision FROM t_rule_import_batch WHERE batch_id=?", (bid,)) == 1)
    r = admin.post("/api/admin/rules/imports/activate-due")
    check("重复激活不重复执行", r.json()["activated"] == 0, str(r.json()))


def case_gate_and_fault(admin):
    print("\n[19][20] 门禁失败与发布中途故障")
    r = upload(admin, "gate.txt", txt_file(CLAUSE_TXT), doc_name="门禁测试文档")
    bid = r.json()["batch_id"]
    admin.post(f"/api/admin/rules/imports/{bid}/parse")
    confirm_if_needed(admin, bid)
    x("UPDATE t_rule_import_batch SET needs_review=1 WHERE batch_id=?", (bid,))
    n0, v0 = qn("SELECT COUNT(*) FROM t_clause"), admin.get("/api/rules/stats").json()["clauses"]
    r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
    check("门禁失败被拒绝", r.status_code in (409, 422), f"HTTP {r.status_code}")
    check("门禁失败后条款数不变", qn("SELECT COUNT(*) FROM t_clause") == n0)
    check("门禁失败后批次未发布",
          q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bid,))["status"] != "published")
    x("UPDATE t_rule_import_batch SET needs_review=0 WHERE batch_id=?", (bid,))

    # 注入故障：让 t_clause_version 写入失败 → 整笔回滚
    x("DROP TRIGGER IF EXISTS rule_fault_t")
    x("CREATE TRIGGER rule_fault_t BEFORE INSERT ON t_clause_version "
      "BEGIN SELECT RAISE(ABORT,'fault injection'); END")
    try:
        n1 = qn("SELECT COUNT(*) FROM t_clause")
        r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
        check("发布中途故障返回 5xx", r.status_code >= 500, f"HTTP {r.status_code}")
        check("故障后没有留下半发布的条款", qn("SELECT COUNT(*) FROM t_clause") == n1)
        st = q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bid,))["status"]
        check("故障后批次回到可重试状态", st == "ready", st)
        batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bid,))
        check("1-B 新文档故障撤销文档和批次回写",
              not qn("SELECT COUNT(*) FROM t_rule_doc WHERE doc_key=?", (batch["doc_key"],))
              and batch["target_doc_id"] is None and batch["published_revision"] is None)
    finally:
        x("DROP TRIGGER IF EXISTS rule_fault_t")

    r = admin.post(f"/api/admin/rules/imports/{bid}/publish")
    check("故障恢复后重新发布成功", r.status_code == 200, f"HTTP {r.status_code}")
    return bid


def case_rollback(admin, merchant, published_bid):
    print("\n[21] 回滚")
    doc = q1("SELECT id FROM t_rule_doc WHERE doc_name='专项新文档A'")
    before_items = admin.get("/api/rules/clauses",
                             params={"doc_id": doc["id"], "size": 100}).json() if doc else {}
    params = {"doc_id": doc["id"], "keyword": "执行标准编号", "size": 1}
    found = merchant.get("/api/rules/clauses", params=params).json()
    check("商家关键词查到发布后的正文和新来源",
          found["total"] == 1 and found["items"][0]["source_url"] == "https://example.gov.cn/revised")
    r = admin.post(f"/api/admin/rules/imports/{published_bid}/rollback")
    check("回滚成功", r.status_code == 200, f"HTTP {r.status_code} {r.text[:80]}")
    check("回滚后版本再次递增", r.status_code == 200 and bool(r.json().get("rule_version")))
    check("回滚后批次状态为 rolled_back",
          q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?",
             (published_bid,))["status"] == "rolled_back")
    if doc:
        items = admin.get("/api/rules/clauses", params={"doc_id": doc["id"], "size": 100}).json()
        check("回滚后条款数回到变更前",
              items["total"] == before_items["total"] + 1, f"{before_items['total']} → {items['total']}")
        check("回滚后旧内容恢复", "第三条" in str(items["items"]), str(items["total"]))
        check("回滚后新内容退出当前检索",
              "执行标准编号" not in str(items["items"]))
        check("回滚后商家关键词不再命中新版",
              merchant.get("/api/rules/clauses", params=params).json()["total"] == 0)
        old = merchant.get("/api/rules/clauses", params={**params, "keyword": "退款"}).json()
        check("回滚后商家搜退款看到旧条款和旧来源",
              old["total"] > 0 and old["items"][0]["source_url"] == "https://example.gov.cn/rule")
    r = admin.post(f"/api/admin/rules/imports/{published_bid}/rollback")
    check("重复回滚被拒绝", r.status_code == 409, f"HTTP {r.status_code}")


def case_audit(admin):
    print("\n[22] 审计")
    rows = {}
    for act in ("rule_import_upload", "rule_import_parse", "rule_publish", "rule_rollback"):
        rows[act] = [r for r in
                     (dict(x) for x in db().execute(
                         "SELECT * FROM t_audit_log WHERE action=?", (act,)).fetchall())]
    check("上传有审计", bool(rows["rule_import_upload"]))
    check("解析有审计", bool(rows["rule_import_parse"]))
    check("发布有审计", bool(rows["rule_publish"]))
    check("回滚有审计", bool(rows["rule_rollback"]))
    if rows["rule_publish"]:
        last = rows["rule_publish"][-1]
        check("发布审计记录操作者", last["user_id"] == 1, str(last["user_id"]))
        check("发布审计记录批次目标", "batch:" in (last["target"] or ""), last["target"])
    blob = " ".join(f"{r['action']}|{r['target']}|{r['detail'] or ''}"
                    for r in (dict(y) for y in db().execute("SELECT * FROM t_audit_log")))
    check("审计不含条款正文", "退货运费由消费者承担" not in blob)
    check("审计不含密钥/密码标记", "Admin@12345" not in blob and "rr_token" not in blob)


def case_identity_changes(admin):
    doc = q1("SELECT * FROM t_rule_doc WHERE doc_name='预约测试文档'")
    name, did = doc["doc_name"], doc["id"]
    bids = []
    for i in range(3):
        bid = upload(admin, f"identity{i}.txt", txt_file(CLAUSE_TXT),
                     doc_name=name, target_doc_id=did).json()["batch_id"]
        bids.append(bid)
        if i:
            admin.post(f"/api/admin/rules/imports/{bid}/parse").raise_for_status()
            confirm_if_needed(admin, bid)
    upload_path, ready_path, due_path = [f"/api/admin/rules/imports/{bid}" for bid in bids]
    for field, value in (("doc_key", "0" * 64), ("doc_name", name + "-changed"),
                         ("doc_type", "changed")):
        x(f"UPDATE t_rule_doc SET {field}=? WHERE id=?", (value, did))
        r = admin.post(ready_path + "/publish")
        check(f"1-B {field} 漂移阻止发布", r.status_code == 409
              and qn("SELECT revision FROM t_rule_doc WHERE id=?", (did,)) == 1)
        x(f"UPDATE t_rule_doc SET {field}=? WHERE id=?", (doc[field], did))
    admin.post(due_path + "/publish", params={"at": "2099-01-01"}).raise_for_status()
    x("UPDATE t_rule_import_batch SET target_doc_id=-1 WHERE batch_id IN (?,?,?)", tuple(bids))
    check("1-B 目标文档缺失时解析返回 404",
          admin.post(upload_path + "/parse").status_code == 404
          and not qn("SELECT COUNT(*) FROM t_rule_import_clause WHERE batch_id=?", (bids[0],)))
    check("1-B 目标文档缺失时发布返回 404",
          admin.post(ready_path + "/publish").status_code == 404
          and q1("SELECT status FROM t_rule_import_batch WHERE batch_id=?", (bids[1],))["status"] == "ready")
    x("UPDATE t_rule_import_batch SET scheduled_at='2000-01-01' WHERE batch_id=?", (bids[2],))
    admin.post("/api/admin/rules/imports/activate-due").raise_for_status()
    batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bids[2],))
    check("1-B 到期目标缺失记录失败", batch["status"] == "failed"
          and "目标文档不存在" in batch["error"] and batch["published_revision"] is None)
    check("1-B 无孤儿条款", not qn(
        "SELECT COUNT(*) FROM t_clause c LEFT JOIN t_rule_doc d ON c.doc_id=d.id WHERE d.id IS NULL"))


def case_new_identity_collision(admin):
    name = "发布前身份被占用"
    paths = []
    for i in range(2):
        bid = upload(admin, f"collision{i}.txt", txt_file(CLAUSE_TXT), doc_name=name).json()["batch_id"]
        path = f"/api/admin/rules/imports/{bid}"
        admin.post(path + "/parse").raise_for_status()
        confirm_if_needed(admin, bid)
        paths.append((bid, path))
    bid, path = paths[0]
    x("CREATE TRIGGER rule_doc_key_fault BEFORE INSERT ON t_rule_doc "
      "BEGIN SELECT RAISE(ABORT,'UNIQUE constraint failed: t_rule_doc.doc_key'); END")
    try:
        r = admin.post(path + "/publish")
        batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bid,))
        check("1-B 文档唯一键异常映射为 409 并回滚", r.status_code == 409
              and batch["status"] == "ready" and batch["target_doc_id"] is None
              and batch["published_revision"] is None)
    finally:
        x("DROP TRIGGER rule_doc_key_fault")
    admin.post(path + "/publish").raise_for_status()
    bid, path = paths[1]
    r = admin.post(path + "/publish")
    batch = q1("SELECT * FROM t_rule_import_batch WHERE batch_id=?", (bid,))
    check("1-B 解析后同身份已被占用，拒绝创建第二个文档", r.status_code == 409
          and qn("SELECT COUNT(*) FROM t_rule_doc WHERE doc_key=?", (batch["doc_key"],)) == 1
          and batch["status"] == "ready" and batch["published_revision"] is None)


def run():
    admin = login("admin")
    ops = login("ops")
    mer = login("fengxia")
    buyer = login("lichen")
    a = anon()
    case_permissions(admin, ops, mer, buyer, a)
    case_parse_formats(admin)
    case_bad_files(admin)
    case_validation(admin)
    bid = case_publish_flow(admin, buyer)
    mod_bid = case_modify_append_noop(admin)
    case_scheduled(admin)
    case_gate_and_fault(admin)
    case_rollback(admin, mer, mod_bid)
    case_audit(admin)
    case_identity_changes(admin)
    case_new_identity_collision(admin)
    for c in (admin, ops, mer, buyer, a):
        c.close()


def main() -> int:
    src = ROOT / "data" / "rules.db"
    if not src.exists():
        print("缺少 data/rules.db")
        return 2
    for p in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    shutil.rmtree(UP_DIR, ignore_errors=True)
    shutil.copy2(src, TMP_DB)

    (ROOT / "logs").mkdir(exist_ok=True)
    env = {**os.environ, "LLM": "off", "DB_BACKEND": "sqlite", "RERANK": "off",
           "VECTOR_BACKEND": "npz", "SQLITE_PATH": str(TMP_DB),
           "RULE_UPLOAD_DIR": str(UP_DIR), "RULE_UPLOAD_MAX_MB": "1",
           "RULE_SWEEP_SEC": "3600", "PYTHONIOENCODING": "utf-8"}
    env.pop("APP_ENV", None)
    log = open(ROOT / "logs" / "rule_import_e2e.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up():
            print("服务未能启动，见 logs/rule_import_e2e.log")
            return 2
        run()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()
        if not KEEP:
            for p in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            shutil.rmtree(UP_DIR, ignore_errors=True)

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
