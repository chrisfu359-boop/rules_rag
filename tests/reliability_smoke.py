"""模拟模型异常与并发售后，永不使用线上模型或在演示库写入。"""
import os
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_model():
    from generation.llm import LLMClient, redact_text
    from generation.answer import _checked_answer
    with patch("generation.llm._load_dotenv"), patch.dict(os.environ, FM_OFFLINE="0"):
        client = LLMClient()
        client._client = Mock()
        client.enabled = True
        client.base_url = "http://localhost.invalid"
        client.api_key = client.model = "mock"
        create = client._client.chat.completions.create
        create.side_effect = TimeoutError()
        for _ in range(5):
            assert client.chat([])[0] is None
        assert not client.available() and create.call_count == 5
        client.retry_at = 0
        client.consecutive_failures = 0
        exc = RuntimeError()
        exc.status_code = 429
        exc.response = Mock(headers={"retry-after": "9"})
        create.side_effect = exc
        assert client.chat([])[1]["error"] == "rate_limited"
        assert 7 < client.retry_at - time.monotonic() <= 9
        assert not client.available()
        assert not _checked_answer('{"conclusion":"x","handoff":"false"}')
        assert not _checked_answer("无效")
        assert _checked_answer('{"conclusion":"有效","handoff":false}')
        assert redact_text("abc@example.com 1234567890123") == "[邮箱] [编号]"


def check_refund():
    import common
    from api.orders import RefundIn, apply_refund
    from fastapi import HTTPException
    assert common.backend() == "sqlite" and Path(common.SQLITE_PATH) == copy
    rows = common.fetch_all("SELECT order_no,buyer_id FROM t_order WHERE buyer_id IS NOT NULL LIMIT 1")
    row = rows[0]
    common.execute("UPDATE t_order SET status='已完成' WHERE order_no=%s", (row["order_no"],))
    user = dict(id=row["buyer_id"], role="buyer")

    def apply(_):
        try:
            return int(apply_refund(row["order_no"], RefundIn(), user)["ok"])
        except HTTPException as exc:
            assert exc.status_code in (400, 409)
            return 0

    with patch("api.schema.audit_tx", side_effect=RuntimeError("injected")):
        try:
            apply(0)
        except RuntimeError as exc:
            assert str(exc) == "injected"
        else:
            raise AssertionError("未触发回滚")
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(apply, range(8))) == 1


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        copy = Path(folder) / "fixture.db"
        with closing(sqlite3.connect((ROOT/"data/rules.db").as_uri()+"?mode=ro", uri=True)) as src, closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
        os.environ.update(DB_BACKEND="sqlite", SQLITE_PATH=str(copy), LLM="off", FM_OFFLINE="1", REDIS_MODE="off")
        check_model()
        check_refund()
        print("PASS mock timeout/429/format/redaction + rollback + 8 concurrent requests, 1 accepted")

