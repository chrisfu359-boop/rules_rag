"""在独立解释器中初始化本地数据，既不连接外部服务，也不改写存量订单。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def initialize():
    db = ROOT / "data/rules.db"
    os.environ.update(DB_BACKEND="sqlite", SQLITE_PATH=str(db), REDIS_MODE="off",
                      LLM="off", FM_OFFLINE="1", VECTOR_BACKEND="off", RERANK="off",
                      FM_MODE="local", APP_ENV="production")
    from pipeline import build_sqlite
    if db.exists():
        print("保留已有数据库")
        return
    build_sqlite.main()
    import common
    from api import schema
    schema.ensure_ready()
    from pipeline import change_pipeline
    change_pipeline.ensure_schema()
    # 只绑定生成器创建的合成订单，已有业务库不自动认领。
    common.execute("""
        UPDATE t_order SET buyer_id=(SELECT id FROM t_user WHERE username='lichen' AND role='buyer')
        WHERE id IN (SELECT id FROM t_order WHERE remarks='模拟数据，非真实交易'
                     ORDER BY paid_at DESC LIMIT 24) AND buyer_id IS NULL
    """)
    from api import cs, gov
    from service import cs as service
    cs.boot()
    service.seed_demo(common.fetch_all("SELECT MIN(id) AS id FROM t_shop")[0]["id"])
    gov.boot()
    print("本地样例库已就绪")


if __name__ == "__main__":
    initialize()
