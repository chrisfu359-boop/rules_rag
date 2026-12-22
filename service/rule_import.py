"""规则文件上传 → 解析预览 → 发布 / 预约生效 / 回滚。

设计边界（与 change_pipeline 的分工）：
  · change_pipeline 是"开发期扫描本地文件目录"的离线流水线，靠 subprocess 跑参数化脚本；
  · 本模块是**运行期**、由管理员在页面驱动的导入流程，所有动作在进程内完成，
    不拼接 shell 命令、不接受任意路径。

一条不能破的线：**上传和解析绝不改动线上规则**。
解析结果全部落在 t_rule_import_clause 暂存表里，只有发布（或预约到点激活）才碰
t_rule_doc / t_clause / t_clause_version / t_clause_history / 规则版本 / 检索索引。
"""
from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

import common
from api import schema
import pipeline.clause_splitter as splitter

ROOT = Path(__file__).resolve().parent.parent

MAX_BYTES = int(float(os.getenv("RULE_UPLOAD_MAX_MB", "10")) * 1024 * 1024)
UPLOAD_DIR = Path(os.getenv("RULE_UPLOAD_DIR", str(ROOT / "data" / "rule_uploads")))
ALLOWED_EXT = {".txt", ".md", ".html", ".htm", ".docx", ".pdf"}
TEXT_EXT = {".txt", ".md"}
DOCX_MAX_ENTRIES = int(os.getenv("RULE_DOCX_MAX_ENTRIES", "2000"))
DOCX_MAX_UNZIP = int(os.getenv("RULE_DOCX_MAX_UNZIP_MB", "100")) * 1024 * 1024
CHUNK = 64 * 1024
MIN_CONTENT_LEN = 10
STALE_PUBLISH_SEC = int(os.getenv("RULE_PUBLISH_STALE_SEC", "600"))

STATUS_TEXT = {
    "uploaded": "已上传", "parsed": "已解析", "needs_review": "待确认",
    "ready": "待发布", "publishing": "发布中", "scheduled": "待生效",
    "published": "已发布", "noop": "无变化", "failed": "失败",
    "rolled_back": "已回滚", "cancelled": "已取消",
}
EDITABLE_SOURCE = {"uploaded", "parsed", "needs_review", "ready"}
ROLLBACKABLE = {"published"}


class RuleImportError(Exception):
    """带 HTTP 语义的业务异常。API 层直接映射 code。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return schema.now()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_filename(name: str) -> str:
    """原始文件名只作为**显示字段**：去掉路径成分与控制字符，绝不参与拼路径。"""
    base = os.path.basename((name or "").replace("\\", "/").strip())
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    base = base.replace("..", "_").lstrip(".")
    return (base or "rule-file")[:180]


BIZ_TZ_OFFSET = 8 * 3600          # Asia/Shanghai（无夏令时）
DATE_FMT = "%Y-%m-%d"
DT_FMT = "%Y-%m-%d %H:%M:%S"


def parse_when(value: str, *, allow_past: bool = False) -> str:
    """严格解析业务时区（Asia/Shanghai）的时间，返回可比较的 `YYYY-MM-DD HH:MM:SS`。

    只接受两种写法：`YYYY-MM-DD`（视作当天 00:00:00）与 `YYYY-MM-DD HH:MM:SS`。
    `not-a-date`、`2026-13-45`、模糊写法一律 400；默认拒绝过去时间。
    数据库里统一存这个可比较字符串，避免"本地时间/UTC 混用"。
    """
    s = (value or "").strip()
    if not s:
        raise RuleImportError(400, "时间不能为空")
    fmt = DT_FMT if len(s) > 10 else DATE_FMT
    try:
        dt = datetime.datetime.strptime(s, fmt)
    except ValueError:
        raise RuleImportError(400, f"时间格式非法：{s[:32]}；只支持 YYYY-MM-DD 或 "
                                   f"YYYY-MM-DD HH:MM:SS")
    out = dt.strftime(DT_FMT)
    if not allow_past:
        now_local = datetime.datetime.now(
            datetime.timezone(datetime.timedelta(seconds=BIZ_TZ_OFFSET)))
        if out <= now_local.strftime(DT_FMT):
            raise RuleImportError(400, "预约生效时间必须晚于当前时间（Asia/Shanghai）")
    return out


def ensure_upload_dir() -> Path:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return UPLOAD_DIR


# ---------------------------------------------------------------- 1. 保存与识别

def save_upload(stream: io.IOBase, orig_name: str) -> dict:
    """流式落盘 + 计算大小与 SHA-256（不把整份文件读进内存）。

    服务端生成随机存储名，用户文件名只做显示；目录不可被静态 Web 访问。
    """
    clean = _clean_filename(orig_name)
    ext = Path(clean).suffix.lower()
    if ext not in ALLOWED_EXT:
        raise RuleImportError(400, f"不支持的文件类型 {ext or '(无扩展名)'}；"
                                   f"仅支持 {'、'.join(sorted(ALLOWED_EXT))}")

    d = ensure_upload_dir()
    stored = f"{int(time.time())}_{secrets.token_hex(16)}{ext}"
    tmp = d / (stored + ".part")
    h = hashlib.sha256()
    size = 0
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = stream.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuleImportError(
                        413, f"文件超过大小上限 {MAX_BYTES // (1024 * 1024)}MB")
                h.update(chunk)
                f.write(chunk)
        if size == 0:
            raise RuleImportError(400, "文件为空")
        _sniff(tmp, ext)
        final = d / stored
        os.replace(tmp, final)          # 同目录原子替换，杜绝半截文件被读到
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {"stored_name": stored, "file_ext": ext, "file_size": size,
            "file_hash": h.hexdigest(), "orig_filename": clean}


def _sniff(path: Path, ext: str) -> None:
    """内容特征校验：扩展名说了不算，文件头也要对得上。"""
    head = path.open("rb").read(512)
    if ext == ".pdf":
        if not head.startswith(b"%PDF-"):
            raise RuleImportError(400, "文件内容不是有效 PDF（扩展名与内容不符）")
    elif ext == ".docx":
        if not head.startswith(b"PK\x03\x04"):
            raise RuleImportError(400, "文件内容不是有效 DOCX（扩展名与内容不符）")
        _check_docx_zip(path)
    else:
        if b"\x00" in head[:256]:
            raise RuleImportError(400, "文件内容含二进制数据，与文本类扩展名不符")


def _check_docx_zip(path: Path) -> None:
    """DOCX 本质是 zip：限制条目数与解压后总大小，防压缩炸弹。"""
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if len(infos) > DOCX_MAX_ENTRIES:
                raise RuleImportError(400, f"DOCX 内部条目过多（> {DOCX_MAX_ENTRIES}）")
            total = sum(i.file_size for i in infos)
            if total > DOCX_MAX_UNZIP:
                raise RuleImportError(400, "DOCX 解压后体积过大，疑似压缩炸弹")
            if "word/document.xml" not in z.namelist():
                raise RuleImportError(400, "DOCX 缺少 word/document.xml，不是有效文档")
    except zipfile.BadZipFile:
        raise RuleImportError(400, "DOCX 压缩包损坏")


def stored_path(stored_name: str) -> Path:
    """只接受服务端生成的随机名，并固定在上传目录内（防路径穿越/符号链接逃逸）。"""
    if not stored_name or "/" in stored_name or "\\" in stored_name or ".." in stored_name:
        raise RuleImportError(400, "存储名非法")
    p = (ensure_upload_dir() / stored_name).resolve()
    base = UPLOAD_DIR.resolve()
    if base != p.parent:
        raise RuleImportError(400, "存储路径越界")
    if p.is_symlink():
        raise RuleImportError(400, "存储路径非法")
    return p


# ---------------------------------------------------------------- 2. 抽取段落

def extract_paragraphs(path: Path, ext: str) -> list[str]:
    if ext in TEXT_EXT:
        return splitter.paragraphs_from_text(path)
    if ext in (".html", ".htm"):
        return splitter.paragraphs_from_html(path)
    if ext == ".docx":
        return splitter.paragraphs_from_docx(path)
    if ext == ".pdf":
        return _pdf_paragraphs(path)
    raise RuleImportError(400, f"未支持的扩展名 {ext}")


def _pdf_paragraphs(path: Path) -> list[str]:
    try:
        from pypdf import PdfReader
    except Exception:                                   # pragma: no cover
        raise RuleImportError(500, "服务端缺少 pypdf，无法解析 PDF")
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                raise RuleImportError(400, "PDF 已加密，无法提取文本")
        chunks = []
        for page in reader.pages[:500]:
            chunks.append((page.extract_text() or "").strip())
    except RuleImportError:
        raise
    except Exception:
        raise RuleImportError(400, "PDF 解析失败，文件可能已损坏")

    text = "\n".join(c for c in chunks if c)
    # 可提取文本太少 → 明确提示走 OCR，绝不"猜"条款
    if len(re.sub(r"\s", "", text)) < 50:
        raise RuleImportError(
            400, "该文件可能是扫描件（可提取文本过少），需要 OCR 后重新上传；"
                 "本系统不会从图片内容推测条款")
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p and p.strip()]
    return paras


# ---------------------------------------------------------------- 3. 解析与校验

def parse_paragraphs(paragraphs: list[str], doc_name: str) -> list[dict]:
    """复用 clause_splitter，不在这里另写一套切分逻辑。

    `split_clauses` / `split_platform` 在"一条都没切出来"时会**抛异常**，
    这里统一吞成空列表 —— 由调用方按"未解析出任何有效条款 → 批次失败"处理，
    异常类型不外泄到 API 层。
    """
    def _try(fn):
        try:
            return fn(paragraphs, doc_name) or []
        except Exception:
            return []

    cn = _try(splitter.split_clauses)
    plat = _try(splitter.split_platform)
    return plat if len(plat) > len(cn) else cn


def normalize_clauses(raw: list[dict], doc_name: str) -> tuple[list[dict], list[str]]:
    """清洗 + 校验。返回 (clauses, blocking_errors)。

    校验不通过**默认阻止发布**，并把原因带到前端，而不是悄悄丢掉坏条款。
    """
    out, errs = [], []
    seen: dict[str, int] = {}
    for i, c in enumerate(raw):
        no = str(c.get("clause_no") or "").strip()
        content = re.sub(r"[ \t]+", " ", str(c.get("content") or "")).strip()
        content = re.sub(r"\n{3,}", "\n\n", content)
        if not no:
            errs.append(f"第 {i + 1} 段没有识别出条款号（可能跨条合并或格式不规范）")
            continue
        if no in seen:
            errs.append(f"条款号重复：{no}（第 {seen[no] + 1} 段与第 {i + 1} 段）")
            continue
        seen[no] = i
        if len(content) < MIN_CONTENT_LEN:
            errs.append(f"{no} 正文过短（{len(content)} 字，少于 {MIN_CONTENT_LEN}）")
            continue
        warn = ""
        scene = (c.get("scene") or "").strip()
        risk = (c.get("risk_level") or "").strip()
        if not scene or not risk:
            # 判断不可靠时标记待复核，不编造
            warn = "场景/风险等级未能可靠判断，需人工复核"
        out.append({
            "clause_no": no,
            "clause_num": int(c.get("clause_num") or 0),
            "order_index": int(c.get("order_index") if c.get("order_index") is not None else i),
            "clause_path": str(c.get("clause_path") or "")[:300],
            "chapter": str(c.get("chapter") or "")[:200],
            "section": str(c.get("section") or "")[:200],
            "content": content,
            "content_hash": _sha256_bytes(content.encode("utf-8")),
            "scene": scene[:30],
            "risk_level": risk[:10],
            "category": str(c.get("category") or "")[:40],
            "warn": warn[:400],
        })
    return out, errs


# ---------------------------------------------------------------- 4. 变更预览

def find_target_doc(doc_name: str) -> dict | None:
    rows = common.fetch_all("SELECT * FROM t_rule_doc WHERE doc_name=%s", (doc_name,))
    if len(rows) > 1:
        raise RuleImportError(409, "存在多个同名文档，请在上传时明确选择目标文档")
    return rows[0] if rows else None


def active_clauses(doc_id: int) -> list[dict]:
    return common.fetch_all(
        """SELECT c.id, c.clause_no, c.content, c.content_hash, c.order_index,
                  c.clause_path, c.scene, c.risk_level, c.category
             FROM t_clause c
            WHERE c.doc_id=%s AND EXISTS (
                  SELECT 1 FROM t_clause_version v
                   WHERE v.clause_id=c.id AND v.status='active')""", (doc_id,))


def compute_diff(batch: dict, clauses: list[dict]) -> list[dict]:
    """给每条暂存条款打上 add/mod/same/del 动作（del 由旧库侧补齐）。"""
    target = None
    if batch.get("target_doc_id"):
        target = common.fetch_all("SELECT * FROM t_rule_doc WHERE id=%s",
                                  (batch["target_doc_id"],))
        target = target[0] if target else None
    old = {c["clause_no"]: c for c in active_clauses(target["id"])} if target else {}

    by_no = {c["clause_no"]: c for c in clauses}
    for c in clauses:
        prev = old.get(c["clause_no"])
        if prev is None:
            c["diff_action"] = "add"
            c["target_clause_id"] = None
        elif (prev.get("content_hash") or "") == c["content_hash"]:
            c["diff_action"] = "same"
            c["target_clause_id"] = int(prev["id"])
        else:
            c["diff_action"] = "mod"
            c["target_clause_id"] = int(prev["id"])

    dels = []
    if batch.get("import_mode") == "replace":
        for no, prev in old.items():
            if no not in by_no:
                dels.append({"clause_no": no, "clause_num": 0, "order_index": int(prev["order_index"]),
                             "clause_path": prev.get("clause_path") or "", "chapter": "",
                             "section": "", "content": prev["content"],
                             "content_hash": prev.get("content_hash") or "",
                             "scene": prev.get("scene") or "", "risk_level": prev.get("risk_level") or "",
                             "category": prev.get("category") or "", "warn": "",
                             "diff_action": "del", "target_clause_id": int(prev["id"])})
    return clauses + dels


def gate(batch: dict, clauses: list[dict]) -> tuple[bool, str]:
    """发布门禁：结构完整性 + 条款唯一性 + 目标文档可定位。不跑评测脚本。"""
    if not clauses:
        return False, "没有任何可发布的条款"
    bad = [c for c in clauses if not c.get("valid", 1)]
    if bad:
        return False, f"{len(bad)} 条条款校验未通过：{bad[0].get('warn') or '格式/内容异常'}"
    nos = [c["clause_no"] for c in clauses if c.get("diff_action") != "del"]
    if len(nos) != len(set(nos)):
        return False, "条款号在文档内重复"
    if not (batch.get("source_url") or "").startswith(("http://", "https://")):
        return False, "官方来源 URL 缺失或不是 http/https"
    if batch.get("needs_review"):
        return False, "该批次存在待确认元数据，需人工确认后才能发布"
    adds = sum(1 for c in clauses if c["diff_action"] == "add")
    mods = sum(1 for c in clauses if c["diff_action"] == "mod")
    dels = sum(1 for c in clauses if c["diff_action"] == "del")
    return True, f"通过：新增 {adds} / 修改 {mods} / 下线 {dels}"


# ---------------------------------------------------------------- 5. 批次读写

def new_batch_id() -> str:
    return "RB" + time.strftime("%Y%m%d") + secrets.token_hex(8).upper()


def get_batch(batch_id: str) -> dict:
    rows = common.fetch_all("SELECT * FROM t_rule_import_batch WHERE batch_id=%s", (batch_id,))
    if not rows:
        raise RuleImportError(404, "批次不存在")
    return rows[0]


def create_batch(meta: dict, file_info: dict, user: dict) -> dict:
    """建立上传批次，并固化文档身份基线（doc_key / base_revision / base_file_hash）。

    本轮只**保存**这些基线字段，不接入发布乐观锁（那是 1-D）。
    """
    key = schema.rule_doc_key(meta["doc_type"], meta["doc_name"])
    if meta.get("target_doc_id"):
        rows = common.fetch_all(
            "SELECT id, doc_name, doc_type, doc_key, revision, file_hash "
            "FROM t_rule_doc WHERE id=%s", (meta["target_doc_id"],))
        # 目标文档必须真实存在：否则会发布出 doc_id 指向不存在文档的孤儿条款
        if not rows:
            raise RuleImportError(404, "目标文档不存在")
        target = rows[0]
        if target["doc_name"] != meta["doc_name"]:
            raise RuleImportError(409, "目标文档名称与上传填写的文档名称不一致")
        if (target.get("doc_type") or "") != meta["doc_type"]:
            raise RuleImportError(409, "目标文档类型与上传填写的文档类型不一致")
        key = target.get("doc_key") or key
        base_rev = int(target.get("revision") or 1)
        base_hash = target.get("file_hash") or ""
    else:
        # 没指定目标文档，但身份已存在 → 必须先明确选择，不能误建同名文档
        exists = common.fetch_all(
            "SELECT id, doc_name FROM t_rule_doc WHERE doc_key=%s", (key,))
        if exists:
            raise RuleImportError(
                409, f"已存在同身份文档 id={exists[0]['id']}（{exists[0]['doc_name']}），"
                     f"请明确指定 target_doc_id 后再上传")
        base_rev, base_hash = 0, ""

    bid = new_batch_id()
    needs_review = 0 if (meta.get("doc_name") and meta.get("source_url")) else 1
    common.execute(
        """INSERT INTO t_rule_import_batch
           (batch_id, doc_name, doc_type, platform, source_url, effective_from,
            update_note, import_mode, target_doc_id, orig_filename, stored_name,
            file_ext, file_hash, file_size, status, needs_review, created_by,
            created_at, updated_at, doc_key, base_revision, base_file_hash)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'uploaded',%s,%s,%s,%s,
                   %s,%s,%s)""",
        (bid, meta["doc_name"][:160], meta["doc_type"], (meta.get("platform") or "")[:60],
         meta["source_url"][:500], meta.get("effective_from") or None,
         (meta.get("update_note") or "")[:1000], meta["import_mode"],
         meta.get("target_doc_id"), file_info["orig_filename"], file_info["stored_name"],
         file_info["file_ext"], file_info["file_hash"], file_info["file_size"],
         needs_review, user["id"], _now(), _now(), key, base_rev, base_hash))
    schema.audit(user["id"], "rule_import_upload", f"batch:{bid}",
                 detail=f"doc={meta['doc_name'][:60]} size={file_info['file_size']} "
                        f"mode={meta['import_mode']}")
    return get_batch(bid)


def _validate_identity(batch: dict, fetch, *, lock: bool = False) -> dict | None:
    key = batch.get("doc_key")
    target = batch.get("target_doc_id")
    fields = "SELECT doc_key, doc_type, doc_name, revision, file_hash, platform, "
    fields += "source_url, effective_from FROM t_rule_doc "
    suffix = " FOR UPDATE" if lock else ""
    rows = fetch(fields + "WHERE id=%s" + suffix, (target,)) if target else []
    if target and not rows:
        raise RuleImportError(404, "目标文档不存在")
    if not key or key != schema.rule_doc_key(batch["doc_type"], batch["doc_name"]):
        raise RuleImportError(409, "批次缺少有效文档身份，请重新上传")
    if target:
        doc = rows[0]
        if (doc["doc_key"] != key or doc["doc_type"] != batch["doc_type"]
                or schema.rule_doc_key(doc["doc_type"], doc["doc_name"]) != key):
            raise RuleImportError(409, "目标文档身份已变化")
        return doc
    elif fetch(fields + "WHERE doc_key=%s", (key,)):
        raise RuleImportError(409, "已存在同身份文档，请重新上传并指定目标")
    return None


def _duplicate_doc_key(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return str(exc) == "UNIQUE constraint failed: t_rule_doc.doc_key"
    return (len(exc.args) >= 2 and exc.args[0] == 1062
            and "uq_rule_doc_key" in str(exc.args[1]))


def parse_batch(batch_id: str, user: dict) -> dict:
    b = get_batch(batch_id)
    if b["status"] not in EDITABLE_SOURCE:
        raise RuleImportError(409, f"批次状态为「{STATUS_TEXT.get(b['status'], b['status'])}」，"
                                   f"不能重新解析")
    _validate_identity(b, common.fetch_all)
    path = stored_path(b["stored_name"])
    if not path.exists():
        raise RuleImportError(410, "原始文件已清理，请重新上传")

    try:
        paragraphs = extract_paragraphs(path, b["file_ext"])
    except RuleImportError:
        _mark_failed(batch_id, "文件解析失败")
        raise

    raw = parse_paragraphs(paragraphs, b["doc_name"])
    clauses, errs = normalize_clauses(raw, b["doc_name"])
    if not clauses:
        _mark_failed(batch_id, errs[0] if errs else "文档未解析出任何有效条款")
        raise RuleImportError(422, errs[0] if errs else "文档未解析出任何有效条款")

    target = _validate_identity(b, common.fetch_all)
    base_revision = target["revision"] if target else 0
    base_hash = (target.get("file_hash") or "") if target else ""
    tdoc_id = b.get("target_doc_id")

    work = dict(b)
    work["target_doc_id"] = tdoc_id
    diffed = compute_diff(work, clauses)

    # 完全相同 → noop（不增加条款、不增加版本）
    noop = bool(tdoc_id and not errs and all(c["diff_action"] == "same" for c in diffed))

    n_add = sum(1 for c in diffed if c["diff_action"] == "add")
    n_mod = sum(1 for c in diffed if c["diff_action"] == "mod")
    n_del = sum(1 for c in diffed if c["diff_action"] == "del")
    n_same = sum(1 for c in diffed if c["diff_action"] == "same")
    n_warn = sum(1 for c in diffed if c["warn"])
    needs_review = bool(errs or n_warn or n_del or not b.get("source_url"))
    status = "noop" if noop else ("needs_review" if needs_review else "ready")
    err_text = "；".join(errs)[:1000]

    try:
        with common.tx() as t:
            claimed = t.execute(
                "UPDATE t_rule_import_batch SET status=%s, n_add=%s, n_mod=%s, "
                "n_del=%s, n_same=%s, n_warn=%s, error=%s, updated_at=%s, "
                "base_revision=%s, base_file_hash=%s, needs_review=%s, gate_ok=0 "
                "WHERE batch_id=%s AND status=%s",
                (status, n_add, n_mod, n_del, n_same, n_warn, err_text, _now(),
                 base_revision, base_hash, int(needs_review and not noop), batch_id, b["status"]))
            if claimed != 1:
                raise RuleImportError(409, "批次状态已变化，请刷新后重试")
            t.execute("DELETE FROM t_rule_import_clause WHERE batch_id=%s", (batch_id,))
            for c in diffed:
                t.execute(
                    """INSERT INTO t_rule_import_clause
                       (batch_id, clause_no, clause_num, order_index, clause_path, chapter,
                        section, content, content_hash, scene, risk_level, category,
                        diff_action, target_clause_id, valid, warn, created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (batch_id, c["clause_no"], c["clause_num"], c["order_index"],
                     c["clause_path"], c["chapter"], c["section"], c["content"],
                     c["content_hash"], c["scene"], c["risk_level"], c["category"],
                     c["diff_action"], c.get("target_clause_id"), 1 if not errs else 0,
                     c["warn"], _now()))
            schema.audit_tx(t, user["id"], "rule_import_parse", f"batch:{batch_id}",
                            detail=f"add={n_add} mod={n_mod} del={n_del} same={n_same} "
                                   f"status={status}")
    except RuleImportError:
        raise
    except Exception:
        raise RuleImportError(503, "解析结果保存失败，已回滚")
    return get_batch(batch_id)


def _mark_failed(batch_id: str, reason: str) -> None:
    common.execute(
        "UPDATE t_rule_import_batch SET status='failed', error=%s, updated_at=%s "
        "WHERE batch_id=%s", (reason[:1000], _now(), batch_id))


def staged_clauses(batch_id: str) -> list[dict]:
    return common.fetch_all(
        "SELECT * FROM t_rule_import_clause WHERE batch_id=%s ORDER BY order_index, id",
        (batch_id,))


def confirm_review(batch_id: str, user: dict) -> dict:
    with common.tx() as t:
        claimed = t.execute(
            "UPDATE t_rule_import_batch SET status='ready', needs_review=0, updated_at=%s "
            "WHERE batch_id=%s AND status='needs_review'", (_now(), batch_id))
        if claimed != 1:
            raise RuleImportError(409, "当前批次不在待复核状态")
        batch = t.fetch_all("SELECT * FROM t_rule_import_batch WHERE batch_id=%s", (batch_id,))[0]
        clauses = t.fetch_all("SELECT * FROM t_rule_import_clause WHERE batch_id=%s", (batch_id,))
        if batch.get("error"):
            raise RuleImportError(422, "存在解析错误，请修正原文件后重新上传")
        ok, detail = gate(batch, clauses)
        if not ok:
            raise RuleImportError(422, detail)
        schema.audit_tx(t, user["id"], "rule_import_review", f"batch:{batch_id}",
                        detail=f"warn={batch['n_warn']} del={batch['n_del']}")
    return get_batch(batch_id)


def _check_preview(batch: dict, target: dict | None) -> None:
    if target and (batch.get("base_revision") != target["revision"]
                   or (batch.get("base_file_hash") or "") != (target.get("file_hash") or "")):
        raise RuleImportError(409, "预览已过期，请重新解析并确认变更")


# ---------------------------------------------------------------- 6. 发布

def publish(batch_id: str, user: dict, when: str | None = None) -> dict:
    b = get_batch(batch_id)
    if b["status"] == "noop":
        return {"ok": True, "noop": True, "status": "noop", "message": "内容无变化，未产生新版本"}
    if b["status"] == "published":
        return {"ok": True, "idempotent": True, "status": "published",
                "rule_version": b.get("rule_version_after") or cache_version()}
    if b["status"] not in ("ready",):
        raise RuleImportError(409, f"批次状态为「{STATUS_TEXT.get(b['status'], b['status'])}」，"
                                   f"不能发布")
    if not b.get("gate_ok"):
        ok, detail = gate(b, staged_clauses(batch_id))
        if not ok:
            raise RuleImportError(422, f"门禁未通过：{detail}")

    if when:
        return _schedule(b, user, when)
    return _apply(b, user, prev_status="ready")


def _schedule(b: dict, user: dict, when: str) -> dict:
    when = parse_when(when)          # 严格解析 + 必须晚于现在
    _check_preview(b, _validate_identity(b, common.fetch_all))
    n = common.execute_rc(
        "UPDATE t_rule_import_batch SET status='scheduled', scheduled_at=%s, updated_at=%s "
        "WHERE batch_id=%s AND status='ready'", (when, _now(), b["batch_id"]))
    if n != 1:
        raise RuleImportError(409, "批次已被其它请求处理，请刷新后重试")
    schema.audit(user["id"], "rule_schedule", f"batch:{b['batch_id']}", detail=f"at={when}")
    return {"ok": True, "status": "scheduled", "scheduled_at": when}


def _apply(b: dict, user: dict, prev_status: str) -> dict:
    """在**一个事务**里完成：抢状态 → 写文档/条款/历史/版本 → 批次状态 → 变更日志 → 审计。

    任何一步失败整笔回滚，批次回到 prev_status，不会留下"半发布"状态。
    版本号与索引刷新放在提交之后（不能把未提交的数据发布进检索）。
    """
    bid = b["batch_id"]
    prev_ver = cache_version()
    snapshot = []
    try:
        with common.tx() as t:
            due_filter = " AND scheduled_at<=%s" if prev_status == "scheduled" else ""
            args = (_now(), bid, prev_status)
            if due_filter:
                args += (_now(),)
            claimed = t.execute(
                "UPDATE t_rule_import_batch SET status='publishing', updated_at=%s "
                "WHERE batch_id=%s AND status=%s" + due_filter, args)
            if claimed != 1:
                got = t.fetch_all(
                    "SELECT status, rule_version_after FROM t_rule_import_batch WHERE batch_id=%s",
                    (bid,))
                if got and got[0]["status"] == "published":
                    return {"ok": True, "idempotent": True, "status": "published",
                            "rule_version": got[0]["rule_version_after"] or prev_ver}
                raise RuleImportError(409, "批次已被其它请求处理")
            b = t.fetch_all("SELECT * FROM t_rule_import_batch WHERE batch_id=%s", (bid,))[0]
            target = _validate_identity(b, t.fetch_all, lock=t.backend == "mysql")
            _check_preview(b, target)
            clauses = t.fetch_all(
                "SELECT * FROM t_rule_import_clause WHERE batch_id=%s ORDER BY order_index, id",
                (bid,))
            if not clauses:
                raise RuleImportError(409, "批次没有可发布的条款，请重新解析")
            if not b.get("gate_ok"):
                ok, detail = gate(b, clauses)
                if not ok:
                    raise RuleImportError(422, f"门禁未通过：{detail}")

            doc_id = b.get("target_doc_id")
            if doc_id:
                t.execute(
                    "UPDATE t_rule_doc SET doc_type=%s, platform=%s, source_url=%s, "
                    "effective_from=%s, file_hash=%s, revision=revision+1 WHERE id=%s",
                    (b["doc_type"], b.get("platform") or "", b["source_url"],
                     b.get("effective_from"), b.get("file_hash"), doc_id))
            else:
                try:
                    doc_id = t.insert(
                        """INSERT INTO t_rule_doc (doc_name, doc_type, platform, category,
                               publish_date, effective_from, source_url, verified, file_hash,
                               doc_key, revision)
                           VALUES (%s,%s,%s,'',%s,%s,%s,1,%s,%s,1)""",
                        (b["doc_name"], b["doc_type"], b.get("platform") or "",
                         _now()[:10], b.get("effective_from"), b["source_url"],
                         b.get("file_hash"), b["doc_key"]))
                except Exception as exc:
                    if _duplicate_doc_key(exc):
                        raise RuleImportError(409, "已存在同身份文档") from exc
                    raise

            ts = _now()
            for c in clauses:
                action = c["diff_action"]
                if action == "same":
                    continue
                if action == "del":
                    cid = int(c["target_clause_id"])
                    prevv = t.fetch_all(
                        "SELECT version, effective_from FROM t_clause_version "
                        "WHERE clause_id=%s AND status='active'", (cid,))
                    pv = _max_version(t, cid)
                    t.execute(
                        "INSERT INTO t_clause_history (clause_id, doc_name, clause_no, content, "
                        "content_hash, version, status, effective_from, effective_to, "
                        "superseded_at, reason, batch_id) VALUES (%s,%s,%s,%s,%s,%s,'expired',"
                        "%s,%s,%s,'下线',%s)",
                        (cid, b["doc_name"], c["clause_no"], c["content"], c["content_hash"],
                         pv, prevv[0]["effective_from"] if prevv else None, ts, ts, bid))
                    t.execute("UPDATE t_clause_version SET status='expired', effective_to=%s "
                              "WHERE clause_id=%s AND status='active'", (ts, cid))
                    snapshot.append({"clause_id": cid, "action": "del", "prev_version": pv})
                    continue

                if action == "mod":
                    cid = int(c["target_clause_id"])
                    prevv = t.fetch_all(
                        "SELECT version, effective_from FROM t_clause_version "
                        "WHERE clause_id=%s AND status='active'", (cid,))
                    pv = _max_version(t, cid)
                    old = t.fetch_all("SELECT content, content_hash, scene, risk_level, "
                                      "category, order_index, clause_path FROM t_clause "
                                      "WHERE id=%s", (cid,))[0]
                    t.execute(
                        "INSERT INTO t_clause_history (clause_id, doc_name, clause_no, content, "
                        "content_hash, version, status, effective_from, effective_to, "
                        "superseded_at, reason, batch_id) VALUES (%s,%s,%s,%s,%s,%s,'expired',"
                        "%s,%s,%s,'被新版本替换',%s)",
                        (cid, b["doc_name"], c["clause_no"], old["content"],
                         old["content_hash"], pv,
                         prevv[0]["effective_from"] if prevv else None, ts, ts, bid))
                    t.execute("UPDATE t_clause_version SET status='expired', effective_to=%s "
                              "WHERE clause_id=%s AND status='active'", (ts, cid))
                    t.execute(
                        "UPDATE t_clause SET content=%s, content_hash=%s, scene=%s, "
                        "risk_level=%s, category=%s, order_index=%s, clause_path=%s "
                        "WHERE id=%s",
                        (c["content"], c["content_hash"], c["scene"], c["risk_level"],
                         c["category"], c["order_index"], c["clause_path"], cid))
                    t.execute(
                        "INSERT INTO t_clause_version (clause_id, status, effective_from, "
                        "effective_to, version) VALUES (%s,'active',%s,NULL,%s)",
                        (cid, ts, pv + 1))
                    snapshot.append({"clause_id": cid, "action": "mod", "prev_version": pv,
                                     "prev": {k: old[k] for k in old}})
                    continue

                # add
                cid = t.insert(
                    """INSERT INTO t_clause (doc_id, clause_no, clause_num, order_index,
                           clause_path, chapter, section, content, scene, risk_level,
                           category, platform, content_hash)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (doc_id, c["clause_no"], c["clause_num"], c["order_index"],
                     c["clause_path"], c["chapter"], c["section"], c["content"],
                     c["scene"], c["risk_level"], c["category"],
                     b.get("platform") or "", c["content_hash"]))
                t.execute(
                    "INSERT INTO t_clause_version (clause_id, status, effective_from, "
                    "effective_to, version) VALUES (%s,'active',%s,NULL,1)", (cid, ts))
                snapshot.append({"clause_id": cid, "action": "add", "prev_version": 0})

            revision = t.fetch_all("SELECT revision FROM t_rule_doc WHERE id=%s", (doc_id,))[0]["revision"]
            t.execute(
                "UPDATE t_rule_import_batch SET status='published', published_at=%s, "
                "rule_version_before=%s, rollback_json=%s, updated_at=%s, "
                "target_doc_id=%s, published_revision=%s WHERE batch_id=%s",
                (ts, prev_ver, json.dumps({
                    "clauses": snapshot,
                    "document": {k: target[k] for k in ("platform", "source_url", "effective_from",
                                                        "file_hash")} if target else None,
                }, ensure_ascii=False, default=str), ts, doc_id, revision, bid))
            t.execute(
                """INSERT INTO t_change_log (batch_id, ts, stage, doc_name, clause_id,
                       clause_no, action, old_hash, new_hash, old_version, new_version,
                       rule_version_before, rule_version_after, gate_ok, rolled_back, note)
                   VALUES (%s,%s,'publish',%s,NULL,'',%s,'','',0,0,%s,'',1,0,%s)""",
                (bid, ts, b["doc_name"], "publish", prev_ver,
                 f"add={b['n_add']} mod={b['n_mod']} del={b['n_del']}"))
            schema.audit_tx(t, user["id"], "rule_publish", f"batch:{bid}",
                            detail=f"doc={b['doc_name'][:60]} add={b['n_add']} "
                                   f"mod={b['n_mod']} del={b['n_del']}")
    except RuleImportError:
        raise
    except Exception:
        raise RuleImportError(503, "发布失败，数据库已回滚；批次仍可重新发布")

    # ---- 提交之后：版本号 → 索引 → 缓存在版本变化时自然失效
    try:
        old, new = cache_bump("rule_publish")
        refresh_index()
        common.execute("UPDATE t_rule_import_batch SET rule_version_after=%s WHERE batch_id=%s",
                       (new, bid))
    except Exception:
        # 数据已提交，这条路只能告警；下一次发布/回滚会再次刷新索引
        print("[rule_import] 发布后刷新版本/索引失败，索引可能滞后")
        new = cache_version()
    return {"ok": True, "status": "published", "batch_id": bid,
            "rule_version": new, "add": b["n_add"], "mod": b["n_mod"], "del": b["n_del"]}


def _max_version(t, clause_id: int) -> int:
    """该条款历史最大版本号（含 expired 与历史快照）。

    修掉的问题：以前用"当前 active 版本的 version + 1"，回滚之后再发布就会
    复用已经存在的版本号，`(clause_id, version)` 因此可以重复。
    """
    rows = t.fetch_all("SELECT COALESCE(MAX(version),0) AS v FROM t_clause_version "
                       "WHERE clause_id=%s", (clause_id,))
    v = int(rows[0]["v"] or 0) if rows else 0
    h = t.fetch_all("SELECT COALESCE(MAX(version),0) AS v FROM t_clause_history "
                    "WHERE clause_id=%s", (clause_id,))
    return max(v, int(h[0]["v"] or 0) if h else 0, 1)


def _system_user() -> dict:
    return {"id": None, "role": "system", "username": "system"}


def activate_due() -> int:
    """预约到点激活。多实例下靠 `WHERE status='scheduled'` 条件更新抢占，只激活一次。"""
    now = _now()
    due = common.fetch_all(
        "SELECT * FROM t_rule_import_batch WHERE status='scheduled' AND scheduled_at<=%s "
        "ORDER BY scheduled_at LIMIT 5", (now,))
    done = 0
    for b in due:
        try:
            result = _apply(b, _system_user(), prev_status="scheduled")
            done += int(not result.get("idempotent"))
        except Exception as e:
            common.execute(
                "UPDATE t_rule_import_batch SET status='failed', error=%s, updated_at=%s "
                "WHERE batch_id=%s AND status='scheduled' AND scheduled_at<=%s",
                (f"预约激活失败：{str(e)[:200]}", _now(), b["batch_id"], now))
    return done


def recover_stale_publishing() -> int:
    """进程重启后 'publishing' 不能永久卡死：超时未完成一律标 failed 供人工重试。"""
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                           time.localtime(time.time() - STALE_PUBLISH_SEC))
    return common.execute_rc(
        "UPDATE t_rule_import_batch SET status='failed', "
        "error='发布中断（进程重启或超时），已标记失败可重试', updated_at=%s "
        "WHERE status='publishing' AND updated_at<%s", (_now(), cutoff))


# ---------------------------------------------------------------- 7. 回滚

def rollback(batch_id: str, user: dict, note: str = "") -> dict:
    b = get_batch(batch_id)
    if b["status"] != "published":
        raise RuleImportError(409, "只有已发布的批次可以回滚")
    saved = json.loads(b.get("rollback_json") or "[]")
    snapshot = saved if isinstance(saved, list) else saved["clauses"]
    previous_doc = saved.get("document") if isinstance(saved, dict) else None
    if not snapshot:
        raise RuleImportError(409, "该批次没有可回滚的快照")

    prev_ver = cache_version()
    ts = _now()
    try:
        with common.tx() as t:
            if t.execute("UPDATE t_rule_import_batch SET status='publishing', updated_at=%s "
                         "WHERE batch_id=%s AND status='published'", (ts, batch_id)) != 1:
                raise RuleImportError(409, "批次已被其他请求处理")
            doc_id = b.get("target_doc_id")
            _validate_identity(b, t.fetch_all, lock=t.backend == "mysql")
            later = t.fetch_all(
                "SELECT batch_id FROM t_rule_import_batch WHERE target_doc_id=%s "
                "AND status='published' AND batch_id<>%s AND "
                "(published_at>%s OR published_revision>%s)",
                (doc_id, batch_id, b.get("published_at") or "", b.get("published_revision") or 0))
            if later:
                raise RuleImportError(409, "该批次之后还有更新的发布，不能回滚")
            for item in snapshot:
                cid, act = int(item["clause_id"]), item["action"]
                if act == "add":
                    t.execute("UPDATE t_clause_version SET status='expired', effective_to=%s "
                              "WHERE clause_id=%s AND status='active'", (ts, cid))
                elif act == "del":
                    ver = _max_version(t, cid) + 1
                    t.execute("INSERT INTO t_clause_version (clause_id, status, "
                              "effective_from, effective_to, version) "
                              "VALUES (%s,'active',%s,NULL,%s)", (cid, ts, ver))
                elif act == "mod":
                    p = item["prev"]
                    t.execute("UPDATE t_clause SET content=%s, content_hash=%s, scene=%s, "
                              "risk_level=%s, category=%s, order_index=%s, clause_path=%s "
                              "WHERE id=%s",
                              (p["content"], p["content_hash"], p["scene"], p["risk_level"],
                               p["category"], p["order_index"], p["clause_path"], cid))
                    ver = _max_version(t, cid) + 1
                    t.execute("UPDATE t_clause_version SET status='expired', effective_to=%s "
                              "WHERE clause_id=%s AND status='active'", (ts, cid))
                    t.execute("INSERT INTO t_clause_version (clause_id, status, "
                              "effective_from, effective_to, version) "
                              "VALUES (%s,'active',%s,NULL,%s)", (cid, ts, ver))
            if previous_doc:
                t.execute("UPDATE t_rule_doc SET platform=%s, source_url=%s, effective_from=%s, "
                          "file_hash=%s, revision=revision+1 WHERE id=%s",
                          (previous_doc["platform"], previous_doc["source_url"],
                           previous_doc["effective_from"], previous_doc["file_hash"], doc_id))
            else:
                t.execute("UPDATE t_rule_doc SET revision=revision+1 WHERE id=%s", (doc_id,))
            t.execute("UPDATE t_rule_import_batch SET status='rolled_back', "
                      "rolled_back_at=%s, rule_version_before=%s, updated_at=%s "
                      "WHERE batch_id=%s", (ts, prev_ver, ts, batch_id))
            t.execute(
                """INSERT INTO t_change_log (batch_id, ts, stage, doc_name, clause_id,
                       clause_no, action, old_hash, new_hash, old_version, new_version,
                       rule_version_before, rule_version_after, gate_ok, rolled_back, note)
                   VALUES (%s,%s,'rollback',%s,NULL,'','rollback','','',0,0,%s,'',1,1,%s)""",
                (batch_id, ts, b["doc_name"], prev_ver, (note or "")[:200]))
            schema.audit_tx(t, user["id"], "rule_rollback", f"batch:{batch_id}",
                            detail=f"doc={b['doc_name'][:60]} items={len(snapshot)}")
    except RuleImportError:
        raise
    except Exception:
        raise RuleImportError(503, "回滚失败，数据库已回滚；批次状态未变")

    try:
        _old, new = cache_bump("rule_rollback")
        refresh_index()
        common.execute("UPDATE t_rule_import_batch SET rule_version_after=%s WHERE batch_id=%s",
                       (new, batch_id))
    except Exception:
        print("[rule_import] 回滚后刷新版本/索引失败")
        new = cache_version()
    return {"ok": True, "status": "rolled_back", "rule_version": new}


def cancel(batch_id: str, user: dict) -> dict:
    b = get_batch(batch_id)
    if b["status"] not in EDITABLE_SOURCE:
        raise RuleImportError(409, "只有未发布的批次可以取消")
    n = common.execute_rc(
        "UPDATE t_rule_import_batch SET status='cancelled', updated_at=%s "
        "WHERE batch_id=%s AND status=%s", (_now(), batch_id, b["status"]))
    if n != 1:
        raise RuleImportError(409, "批次状态已被其它请求改变")
    schema.audit(user["id"], "rule_import_cancel", f"batch:{batch_id}")
    return {"ok": True, "status": "cancelled"}


# ---------------------------------------------------------------- 8. 版本 / 索引

def cache_version() -> str:
    import service.cache as cache
    return cache.rule_version()


def cache_bump(reason: str) -> tuple[str, str]:
    import service.cache as cache
    return cache.bump_rule_version(reason)


def refresh_index() -> int:
    """重建 BM25 与运行时条款列表；向量库/精排器复用，避免每次发布重建模型。"""
    import app as app_mod
    return app_mod.reload_rules()


def cleanup_file(batch: dict) -> None:
    """取消/失败批次可以清理原始文件；审计记录保留。"""
    try:
        p = stored_path(batch.get("stored_name") or "")
        if p.exists():
            p.unlink()
    except Exception:
        pass
