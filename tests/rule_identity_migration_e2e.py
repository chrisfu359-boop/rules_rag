"""1-A 专项：规则文档稳定身份（doc_key）、revision 与解析基线字段。

只测数据层：身份算法、老库迁移回填、唯一约束与冲突检测、批次基线字段。
不覆盖发布/预约/回滚（1-B~1-F）与语义门禁、索引补偿（第 2 轮）。

用法：
    python tests/rule_identity_migration_e2e.py
    RULE_ID_KEEP=1 python tests/rule_identity_migration_e2e.py    # 保留临时库

主进程只做编排与断言；真正碰数据库的每个场景都跑在**独立子进程**里，
因为 common 的 backend/连接是进程级的，同进程反复切换 SQLITE_PATH 不可靠。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))   # 子进程以脚本路径启动时也能 import api/service
DATA = ROOT / "data"
KEEP = os.getenv("RULE_ID_KEEP", "") == "1"
PASS, FAIL = [], []

OLD_DDL = """
CREATE TABLE t_rule_doc (
  id INTEGER PRIMARY KEY AUTOINCREMENT, doc_name TEXT NOT NULL, doc_type TEXT DEFAULT '',
  platform TEXT DEFAULT '', category TEXT DEFAULT '', publish_date TEXT,
  effective_from TEXT, effective_to TEXT, source_url TEXT DEFAULT '',
  verified INT DEFAULT 0, file_hash TEXT DEFAULT '');
CREATE TABLE t_rule_import_batch (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, doc_name TEXT DEFAULT '',
  status TEXT DEFAULT 'uploaded', target_doc_id INT, created_at TEXT, updated_at TEXT);
CREATE TABLE t_rule_import_clause (
  id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT);
CREATE TABLE t_clause (
  id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INT, clause_no TEXT,
  content TEXT, content_hash TEXT);
CREATE TABLE t_clause_version (
  id INTEGER PRIMARY KEY AUTOINCREMENT, clause_id INT, status TEXT, version INT);
"""


def check(name: str, ok: bool, detail: str = "") -> bool:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    return ok


def worker(mode: str, db: Path, extra: str = "") -> tuple[int, dict | str]:
    """在子进程里跑一个场景，返回 (退出码, 解析后的结果)。"""
    env = {**os.environ, "DB_BACKEND": "sqlite", "SQLITE_PATH": str(db),
           "LLM": "off", "RERANK": "off", "VECTOR_BACKEND": "npz",
           "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, str(Path(__file__)), "--worker", mode, str(db), extra],
                       cwd=str(ROOT), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300)
    body = ""
    for line in (r.stdout or "").splitlines():
        if line.startswith("@@RESULT@@"):
            body = line[len("@@RESULT@@"):]
    try:
        return r.returncode, json.loads(body) if body else (r.stderr or "")[-400:]
    except json.JSONDecodeError:
        return r.returncode, (r.stderr or "")[-400:]


# ---------------------------------------------------------------- 子进程侧

def make_old_db(db: Path, docs: list[tuple[str, str, str]]) -> None:
    c = sqlite3.connect(db)
    c.executescript(OLD_DDL)
    for i, (name, dtype, platform) in enumerate(docs, 1):
        c.execute("INSERT INTO t_rule_doc (doc_name, doc_type, platform, file_hash) "
                  "VALUES (?,?,?,?)", (name, dtype, platform, f"h{i}"))
        c.execute("INSERT INTO t_clause (doc_id, clause_no, content, content_hash) "
                  "VALUES (?,?,?,?)", (i, f"第{i}条", f"正文{i}", f"c{i}"))
        c.execute("INSERT INTO t_clause_version (clause_id, status, version) VALUES (?,?,1)",
                  (i, "active"))
    c.commit()
    c.close()


def run_worker(mode: str, db: Path, extra: str) -> int:
    import api.schema as schema
    import common
    import service.cache as cache

    def out(obj) -> None:
        print("@@RESULT@@" + json.dumps(obj, ensure_ascii=False))

    if mode == "identity":
        pairs = [("platform", "Test  DOC"), ("PLATFORM", " test doc "),
                 ("platform", "测试（全角）"), ("platform", "测试(全角)"),
                 ("platform", "完全是另一个文档"), ("regulation", "Test DOC"),
                 ("platform", "测试 全角"),
                 ("platform", "内 部 空 白"),
                 ("platform", "  内   部    空   白  ")]
        out({"keys": [[a, b, schema.rule_doc_key(a, b)] for a, b in pairs]})
        return 0

    schema.init_rule_import()

    if mode == "migrate":
        v_before = cache.rule_version()
        cl_before = common.fetch_all("SELECT COUNT(*) AS n FROM t_clause")[0]["n"]
        ver_states = [r["status"] for r in common.fetch_all(
            "SELECT status FROM t_clause_version ORDER BY id")]
        try:
            schema._migrate_rule_identity()
        except Exception as e:
            out({"error": f"{type(e).__name__}: {e}"})
            return 3
        rows = common.fetch_all(
            "SELECT id, doc_name, doc_key, revision FROM t_rule_doc ORDER BY id")
        out({
            "v_before": v_before, "v_after": cache.rule_version(),
            "cl_before": cl_before,
            "cl_after": common.fetch_all("SELECT COUNT(*) AS n FROM t_clause")[0]["n"],
            "ver_states": ver_states,
            "ver_states_after": [r["status"] for r in common.fetch_all(
                "SELECT status FROM t_clause_version ORDER BY id")],
            "docs": [{"id": r["id"], "name": r["doc_name"], "key": r["doc_key"],
                      "rev": int(r["revision"] or 0)} for r in rows],
            "cols": [r["name"] for r in common.fetch_all("PRAGMA table_info(t_rule_doc)")],
            "batch_cols": [r["name"] for r in common.fetch_all(
                "PRAGMA table_info(t_rule_import_batch)")],
            "unique_idx": [r["name"] for r in common.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='uq_rule_doc_key'")],
        })
        return 0

    if mode == "migrate2":
        # 第二次运行：先改 platform（不应影响 doc_key），再迁移一次
        schema._migrate_rule_identity()
        first = common.fetch_all("SELECT id, doc_key FROM t_rule_doc ORDER BY id")
        common.execute("UPDATE t_rule_doc SET platform='拼多多' WHERE id=1")
        schema._migrate_rule_identity()
        second = common.fetch_all("SELECT id, doc_key FROM t_rule_doc ORDER BY id")
        out({"first": [dict(r) for r in first], "second": [dict(r) for r in second]})
        return 0

    if mode == "conflict":
        try:
            schema._migrate_rule_identity()
        except Exception as e:
            n = common.fetch_all("SELECT COUNT(*) AS n FROM t_rule_doc")[0]["n"]
            names = common.fetch_all("SELECT doc_name FROM t_rule_doc ORDER BY id")
            out({"error": f"{type(e).__name__}: {e}", "rows": n,
                 "names": [r["doc_name"] for r in names],
                 "unique_idx": [r["name"] for r in common.fetch_all(
                     "SELECT name FROM sqlite_master WHERE type='index' "
                     "AND name='uq_rule_doc_key'")]})
            return 0
        out({"error": None})
        return 1

    if mode == "batch":
        import service.rule_import as ri
        schema._migrate_rule_identity()
        docs = common.fetch_all(
            "SELECT id, doc_name, doc_type, doc_key, revision, file_hash "
            "FROM t_rule_doc ORDER BY id")
        d = docs[0]
        info = {"stored_name": "x.txt", "file_ext": ".txt", "file_size": 10,
                "file_hash": "ABC123", "orig_filename": "x.txt"}
        res = {}

        def attempt(label, **meta):
            base = {"doc_name": d["doc_name"], "doc_type": d["doc_type"],
                    "platform": d["platform"] if "platform" in d else "淘宝",
                    "source_url": "https://e.cn/x", "effective_from": None,
                    "update_note": "", "import_mode": "replace", "target_doc_id": d["id"]}
            base.update(meta)
            n0 = common.fetch_all("SELECT COUNT(*) AS n FROM t_rule_import_batch")[0]["n"]
            try:
                b = ri.create_batch(base, info, {"id": 1})
                res[label] = {"code": 200, "batch": {
                    "doc_key": b["doc_key"], "base_revision": b["base_revision"],
                    "base_file_hash": b["base_file_hash"],
                    "target_doc_id": b["target_doc_id"],
                    "published_revision": b["published_revision"]}}
            except ri.RuleImportError as e:
                res[label] = {"code": e.code, "msg": e.message}
            n1 = common.fetch_all("SELECT COUNT(*) AS n FROM t_rule_import_batch")[0]["n"]
            res[label]["batch_created"] = n1 - n0

        attempt("valid")
        attempt("missing_target", target_doc_id=999999)
        attempt("name_mismatch", doc_name=d["doc_name"] + "-不一致")
        attempt("type_mismatch", doc_type="regulation"
                if d["doc_type"] != "regulation" else "platform")
        attempt("new_doc", doc_name="全新的规则文档-唯一", target_doc_id=None)
        attempt("dup_without_target", doc_name=d["doc_name"], target_doc_id=None)
        common.execute("UPDATE t_rule_import_batch SET published_revision=7, status='published' "
                       "WHERE doc_key=%s", (d["doc_key"],))
        schema._migrate_rule_identity()
        res["published_revision_after_migration"] = common.fetch_all(
            "SELECT published_revision FROM t_rule_import_batch WHERE doc_key=%s",
            (d["doc_key"],))[0]["published_revision"]
        res["expected_key"] = schema.rule_doc_key(d["doc_type"], d["doc_name"])
        res["expected_base_rev"] = int(d["revision"] or 1)
        res["expected_base_hash"] = d["file_hash"] or ""
        out(res)
        return 0

    out({"error": f"unknown mode {mode}"})
    return 2


# ---------------------------------------------------------------- 主进程侧

def main() -> int:
    tmp = DATA / "_ruleid_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    db_old = tmp / "old.db"
    db_two = tmp / "two.db"
    db_conf = tmp / "conflict.db"
    db_batch = tmp / "batch.db"
    for p in tmp.iterdir():
        p.unlink()
    try:
        # ---- 6/7/8/9 身份算法 ----
        print("\n[身份算法] doc_key 稳定性")
        rc, ident = worker("identity", db_old)
        keys = {(a, b): k for a, b, k in ident["keys"]}
        k1 = keys[("platform", "Test  DOC")]
        check("大小写 + 多余空白得到同一身份", k1 == keys[("PLATFORM", " test doc ")])
        check("全角/半角经 NFKC 后得到同一身份",
              keys[("platform", "测试（全角）")] == keys[("platform", "测试(全角)")])
        check("不同文档名称得到不同 doc_key", k1 != keys[("platform", "完全是另一个文档")])
        check("doc_type 变化形成不同身份", k1 != keys[("regulation", "Test DOC")])
        check("首尾空白与内部连续空白都被合并",
              keys[("platform", "内 部 空 白")] == keys[("platform", "  内   部    空   白  ")])
        check("doc_key 是 64 位十六进制", len(k1) == 64 and all(
            c in "0123456789abcdef" for c in k1), k1[:16])
        check("相同输入两次计算结果一致", k1 == keys[("platform", "Test  DOC")])

        # ---- 1~4, 17, 18 老库升级 ----
        print("\n[迁移] 老库（缺列）升级")
        make_old_db(db_old, [("规则文档甲", "platform", "淘宝"),
                             ("规则文档乙", "regulation", "国务院")])
        before = sqlite3.connect(db_old)
        cols_before = [r[1] for r in before.execute("PRAGMA table_info(t_rule_doc)")]
        before.close()
        check("升级前确实没有 doc_key/revision",
              "doc_key" not in cols_before and "revision" not in cols_before)
        rc, m1 = worker("migrate", db_old)
        check("老库升级成功（退出码 0）", rc == 0, str(m1)[:120])
        if rc == 0:
            check("新增列 doc_key 与 revision",
                  "doc_key" in m1["cols"] and "revision" in m1["cols"])
            check("批次表新增三列",
                  {"doc_key", "base_revision", "base_file_hash"} <= set(m1["batch_cols"]))
            check("每个现有文档都得到非空 doc_key",
                  all(d["key"] for d in m1["docs"]), str(len(m1["docs"])))
            check("所有 doc_key 唯一",
                  len({d["key"] for d in m1["docs"]}) == len(m1["docs"]))
            check("revision 全部 >= 1", all(d["rev"] >= 1 for d in m1["docs"]))
            check("唯一索引已建立", m1["unique_idx"] == ["uq_rule_doc_key"])
            check("迁移不改变条款数量", m1["cl_before"] == m1["cl_after"],
                  f"{m1['cl_before']}→{m1['cl_after']}")
            check("迁移不改变条款版本状态", m1["ver_states"] == m1["ver_states_after"],
                  str(m1["ver_states"]))
            check("迁移不递增全局规则版本", m1["v_before"] == m1["v_after"],
                  f"{m1['v_before']}→{m1['v_after']}")

        # ---- 5 幂等 & platform 不影响身份 ----
        print("\n[迁移] 连续运行幂等 + platform 不影响 doc_key")
        rc, m2 = worker("migrate2", db_old)
        check("连续运行迁移结果一致（退出码 0）", rc == 0, str(m2)[:120])
        if rc == 0:
            check("二次迁移后 doc_key 完全不变", m2["first"] == m2["second"],
                  json.dumps(m2["second"], ensure_ascii=False)[:120])
            check("改 platform 不改变 doc_key",
                  [r["doc_key"] for r in m2["first"]] == [r["doc_key"] for r in m2["second"]])

        # ---- 10 身份冲突 ----
        print("\n[迁移] 身份冲突必须明确失败")
        make_old_db(db_conf, [("冲突 文档", "platform", "淘宝"),
                              ("  冲突   文档 ", "PLATFORM", "拼多多")])
        rc, cf = worker("conflict", db_conf)
        check("冲突时迁移抛出异常", cf.get("error") is not None, str(cf)[:120])
        check("错误信息包含文档 ID 与名称",
              "id=" in (cf.get("error") or "") and "冲突" in (cf.get("error") or ""),
              (cf.get("error") or "")[:120])
        check("冲突时未建立唯一索引", cf.get("unique_idx") == [])
        check("冲突时原始数据未被合并或删除", cf.get("rows") == 2, str(cf.get("rows")))
        check("冲突时两条文档名称都还在（未被随便选一条）",
              sorted(cf.get("names") or []) == ["  冲突   文档 ", "冲突 文档"],
              str(cf.get("names")))

        # ---- 11~16 批次基线字段 ----
        print("\n[批次] doc_key / base_revision / base_file_hash")
        shutil.copy2(DATA / "rules.db", db_batch)
        rc, bt = worker("batch", db_batch)
        check("批次场景执行成功（退出码 0）", rc == 0, str(bt)[:160])
        if rc == 0:
            v = bt["valid"]
            check("1-B 未发布批次的 published_revision 默认是 NULL",
                  v["code"] == 200 and v["batch"]["published_revision"] is None)
            check("1-B 重跑迁移保留已发布修订号", bt["published_revision_after_migration"] == 7)
            check("指定有效 target_doc_id → 成功建批次", v["code"] == 200, str(v)[:120])
            if v["code"] == 200:
                check("批次 doc_key 与目标文档一致",
                      v["batch"]["doc_key"] == bt["expected_key"])
                check("批次 base_revision 等于目标 revision",
                      int(v["batch"]["base_revision"]) == bt["expected_base_rev"])
                check("批次 base_file_hash 等于目标 file_hash",
                      (v["batch"]["base_file_hash"] or "") == bt["expected_base_hash"])
            check("target_doc_id 不存在 → 404 且不建批次",
                  bt["missing_target"]["code"] == 404
                  and bt["missing_target"]["batch_created"] == 0,
                  str(bt["missing_target"]))
            check("文档名不一致 → 409 且不建批次",
                  bt["name_mismatch"]["code"] == 409
                  and bt["name_mismatch"]["batch_created"] == 0)
            check("文档类型不一致 → 409 且不建批次",
                  bt["type_mismatch"]["code"] == 409
                  and bt["type_mismatch"]["batch_created"] == 0)
            check("新文档批次 base_revision=0",
                  bt["new_doc"]["code"] == 200
                  and int(bt["new_doc"]["batch"]["base_revision"]) == 0,
                  str(bt["new_doc"])[:120])
            check("doc_key 已存在但未指定 target_doc_id → 409",
                  bt["dup_without_target"]["code"] == 409
                  and bt["dup_without_target"]["batch_created"] == 0,
                  str(bt["dup_without_target"])[:120])
    finally:
        if not KEEP:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"[debug] 保留临时目录 {tmp}")

    total = len(PASS) + len(FAIL)
    print(f"\n{'=' * 56}\n通过 {len(PASS)}/{total}")
    if FAIL:
        print("失败：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        sys.exit(run_worker(sys.argv[2], Path(sys.argv[3]),
                            sys.argv[4] if len(sys.argv) > 4 else ""))
    sys.exit(main())
