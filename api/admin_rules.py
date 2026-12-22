"""规则文件导入 / 发布 / 回滚的管理接口。

权限：**仅 admin**。ops / merchant / buyer 一律 403，未登录 401。
前端隐藏入口不算数 —— 每个端点在服务端都用 `sec.require("admin")` 再挡一次。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile

import service.rule_import as ri
from api import security as sec

router = APIRouter(prefix="/api/admin/rules", tags=["admin-rules"])

_ADMIN = Depends(sec.require("admin"))
MAX_PAGE = 200


def _wrap(fn, *args, **kwargs):
    """把 RuleImportError 映射成对应 HTTP 码；其它异常一律 500，且不返回堆栈。"""
    try:
        return fn(*args, **kwargs)
    except ri.RuleImportError as e:
        raise HTTPException(e.code, e.message)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(500, "规则导入操作失败，请查看服务端日志")


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise HTTPException(400, "官方来源 URL 必填")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "官方来源 URL 必须是 http/https")
    return url[:500]


@router.post("/imports")
async def upload(
    file: UploadFile = File(...),
    doc_name: str = Form(...),
    source_url: str = Form(...),
    doc_type: str = Form("platform"),
    platform: str = Form(""),
    effective_from: str = Form(""),
    update_note: str = Form(""),
    import_mode: str = Form("replace"),
    target_doc_id: str = Form(""),
    user: dict = _ADMIN,
):
    """上传规则文件 + 元数据。**只落隔离目录，不改线上规则。**"""
    name = (doc_name or "").strip()
    if not name:
        raise HTTPException(400, "文档名称必填")
    if doc_type not in ("regulation", "platform"):
        raise HTTPException(400, "文档类型只能是 regulation（法规）或 platform（平台规则）")
    if import_mode not in ("replace", "append"):
        raise HTTPException(400, "更新模式只能是 replace（完整替换）或 append（仅新增）")
    tgt = None
    if (target_doc_id or "").strip():
        try:
            tgt = int(target_doc_id.strip())
        except ValueError:
            raise HTTPException(400, "target_doc_id 必须是数字")
    eff = (effective_from or "").strip() or None
    if eff and len(eff) < 10:
        raise HTTPException(400, "生效时间格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS")

    meta = {"doc_name": name[:160], "doc_type": doc_type,
            "platform": (platform or "").strip()[:60],
            "source_url": _check_url(source_url),
            "effective_from": eff, "update_note": (update_note or "").strip()[:1000],
            "import_mode": import_mode, "target_doc_id": tgt}
    info = _wrap(ri.save_upload, file.file, file.filename or "")
    batch = _wrap(ri.create_batch, meta, info, user)
    return _wrap(_public, batch)


@router.post("/imports/{batch_id}/parse")
def parse(batch_id: str, user: dict = _ADMIN):
    b = _wrap(ri.parse_batch, batch_id, user)
    return _public(b, with_clauses=False)


@router.get("/imports")
def list_imports(status: str = "", limit: int = Query(50, le=MAX_PAGE),
                 user: dict = _ADMIN):
    where, args = ["1=1"], []
    if status:
        where.append("status=%s")
        args.append(status)
    import common
    rows = common.fetch_all(
        f"""SELECT * FROM t_rule_import_batch WHERE {' AND '.join(where)}
            ORDER BY id DESC LIMIT %s""", tuple(args + [limit]))
    return {"items": [_public(r) for r in rows], "status_text": ri.STATUS_TEXT}


@router.post("/imports/{batch_id}/confirm")
def confirm(batch_id: str, user: dict = _ADMIN):
    return _public(_wrap(ri.confirm_review, batch_id, user))


@router.get("/imports/{batch_id}")
def batch_detail(batch_id: str, user: dict = _ADMIN):
    b = _wrap(ri.get_batch, batch_id)
    clauses = ri.staged_clauses(batch_id)
    return {**_public(b), "clauses": [_clause(c) for c in clauses],
            "has_delete": any(c["diff_action"] == "del" for c in clauses),
            "status_text": ri.STATUS_TEXT}


@router.get("/imports/{batch_id}/diff")
def batch_diff(batch_id: str, action: str = "", page: int = 1,
               size: int = Query(50, le=MAX_PAGE), user: dict = _ADMIN):
    b = _wrap(ri.get_batch, batch_id)
    rows = ri.staged_clauses(batch_id)
    if action:
        rows = [r for r in rows if r["diff_action"] == action]
    page = max(1, page)
    total = len(rows)
    start = (page - 1) * size
    return {"batch_id": batch_id, "total": total, "page": page, "size": size,
            "items": [_clause(c) for c in rows[start:start + size]]}


@router.post("/imports/{batch_id}/publish")
def publish_batch(batch_id: str, effective_at: str = Query("", alias="at"),
                  user: dict = _ADMIN):
    """立即发布；带 `?at=YYYY-MM-DD HH:MM:SS` 时预约生效（到点由后台巡检激活）。"""
    # 时间解析与"必须晚于现在"的校验交给服务层（同一套规则，避免两处判断漂移）
    when = (effective_at or "").strip() or None
    return _wrap(ri.publish, batch_id, user, when)


@router.post("/imports/activate-due")
def activate_due(user: dict = _ADMIN):
    """手动触发一次"到期激活"（后台巡检也会做同样的事）。

    放在这里是给运维在巡检间隔内需要立刻生效时用的；幂等，多实例下靠
    `WHERE status='scheduled'` 条件更新抢，只会激活一次。
    """
    n = _wrap(ri.activate_due)
    return {"ok": True, "activated": n}


@router.post("/imports/{batch_id}/rollback")
def rollback_batch(batch_id: str, note: str = "", user: dict = _ADMIN):
    return _wrap(ri.rollback, batch_id, user, note)


@router.post("/imports/{batch_id}/cancel")
def cancel_batch(batch_id: str, user: dict = _ADMIN):
    return _wrap(ri.cancel, batch_id, user)


# ---------------------------------------------------------------- 序列化

def _public(b: dict, with_clauses: bool = False) -> dict:
    """对外只暴露元数据与统计；不含服务器存储路径、堆栈或原始正文。"""
    return {
        "batch_id": b["batch_id"],
        "doc_name": b["doc_name"],
        "doc_type": b["doc_type"],
        "platform": b.get("platform") or "",
        "source_url": b.get("source_url") or "",
        "effective_from": str(b.get("effective_from") or ""),
        "update_note": b.get("update_note") or "",
        "import_mode": b.get("import_mode") or "replace",
        "target_doc_id": b.get("target_doc_id"),
        "orig_filename": b.get("orig_filename") or "",
        "file_ext": b.get("file_ext") or "",
        "file_hash": b.get("file_hash") or "",
        "file_size": int(b.get("file_size") or 0),
        "status": b["status"],
        "status_text": ri.STATUS_TEXT.get(b["status"], b["status"]),
        "needs_review": bool(b.get("needs_review")),
        "counts": {"add": int(b.get("n_add") or 0), "mod": int(b.get("n_mod") or 0),
                   "del": int(b.get("n_del") or 0), "same": int(b.get("n_same") or 0),
                   "warn": int(b.get("n_warn") or 0)},
        "gate_ok": bool(b.get("gate_ok")),
        "gate_detail": b.get("gate_detail") or "",
        "error": b.get("error") or "",
        "rule_version_before": b.get("rule_version_before") or "",
        "rule_version_after": b.get("rule_version_after") or "",
        "scheduled_at": str(b.get("scheduled_at") or ""),
        "published_at": str(b.get("published_at") or ""),
        "rolled_back_at": str(b.get("rolled_back_at") or ""),
        "created_at": str(b.get("created_at") or ""),
    }


def _clause(c: dict) -> dict:
    return {
        "clause_no": c["clause_no"],
        "order_index": int(c.get("order_index") or 0),
        "clause_path": c.get("clause_path") or "",
        "action": c["diff_action"],
        "target_clause_id": c.get("target_clause_id"),
        "content": c["content"],
        "content_len": len(c["content"] or ""),
        "scene": c.get("scene") or "",
        "risk_level": c.get("risk_level") or "",
        "warn": c.get("warn") or "",
    }
