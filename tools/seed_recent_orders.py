"""补齐最近日期的样例订单：让商家看板的「本周/本月/近 14 日」有实时数据。

历史样例订单只到 2026-11-01，日期一到 12 月，看板的周/月/近 14 日就会全部
显示 0。本脚本按各店日常单量，从每店最后一笔订单的次日起补到今天，数据与
既有样例保持同一套商品、价格和状态分布。

用法：
    python tools/seed_recent_orders.py            # 只补本地 SQLite
    python tools/seed_recent_orders.py --mysql    # 同时补当前完整版的 MySQL
"""
from __future__ import annotations

import argparse
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SQLITE_DB = ROOT / "data" / "rules.db"
KEY_FILE = ROOT / ".fm_state" / "local.key"

SHOPS = {
    "霞光家居旗舰店": 12,
    "梦境数码专营店": 10,
    "无名小店": 6,
    "鲜达生鲜直营店": 9,
    "美妆小站旗舰店": 8,
    "潮流服饰工厂店": 9,
    "母婴优选馆": 7,
    "运动装备仓": 8,
}
GOODS = {
    "霞光家居旗舰店": [("实木餐桌 1.6m", 1899.0, "家具"), ("乳胶床垫 1.8m", 2599.0, "家具"),
                       ("四件套纯棉", 399.0, "家纺"), ("落地灯", 469.0, "灯具"),
                       ("收纳柜", 899.0, "家具"), ("餐椅两把装", 799.0, "家具")],
    "梦境数码专营店": [("无线降噪耳机", 599.0, "数码"), ("机械键盘", 349.0, "电脑外设"),
                       ("移动电源", 159.0, "数码"), ("显示器 27 寸", 1299.0, "电脑外设")],
    "无名小店": [("帆布袋", 59.0, "百货"), ("水杯", 39.0, "百货"), ("笔记本", 29.0, "文具")],
    "鲜达生鲜直营店": [("有机牛奶 24 盒", 138.0, "食品生鲜"), ("车厘子 2kg", 199.0, "食品生鲜"),
                       ("五常大米 10kg", 139.0, "食品生鲜")],
    "美妆小站旗舰店": [("口红礼盒", 329.0, "美妆"), ("精华液", 459.0, "美妆"),
                       ("面膜 20 片", 129.0, "美妆")],
    "潮流服饰工厂店": [("卫衣", 239.0, "服饰"), ("牛仔裤", 299.0, "服饰"), ("羽绒服", 899.0, "服饰")],
    "母婴优选馆": [("纸尿裤 3 包", 199.0, "母婴"), ("奶粉 2 罐", 398.0, "母婴")],
    "运动装备仓": [("瑜伽垫", 89.0, "运动户外"), ("跑鞋", 559.0, "运动户外"), ("哑铃 20kg", 299.0, "运动户外")],
}
CARRIERS = ["顺丰速运", "中通快递", "圆通速递", "韵达快递", "京东物流"]


def fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def last_dates(cur, placeholder: str) -> dict[str, str | None]:
    out = {}
    for shop in SHOPS:
        cur.execute("SELECT MAX(substr(paid_at,1,10)) FROM t_order WHERE shop_name=" + placeholder,
                    (shop,))
        row = cur.fetchone()
        out[shop] = (row[0] if row else None)
    return out


def generate(last_by_shop: dict[str, str | None], now: datetime):
    """从每店最后一天之后生成到今天。随机种子固定，SQLite/MySQL 结果一致。"""
    random.seed(20261222)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    seq = 0
    orders, items = [], []
    for shop, rate in SHOPS.items():
        last = last_by_shop.get(shop)
        start = today
        if last:
            start = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)
            start = datetime.combine(start, datetime.min.time())
        day = start
        while day <= today:
            n = max(1, random.randint(rate - 3, rate + 3))
            for _ in range(n):
                title, price, cat = random.choice(GOODS[shop])
                qty = random.choices([1, 1, 1, 2], k=1)[0]
                amount = round(price * qty, 2)
                seq += 1
                ono = f"SO{day.strftime('%Y%m%d')}{seq:06d}"
                ts = day + timedelta(hours=random.randint(8, 21), minutes=random.randint(0, 59))
                if ts > now - timedelta(minutes=5):
                    ts = max(day + timedelta(hours=7, minutes=30),
                             now - timedelta(minutes=random.randint(20, 180)))
                paid = ts - timedelta(minutes=random.randint(1, 30))
                age = (now - ts).total_seconds() / 86400
                if age > 5:
                    status = random.choices(["已完成", "已发货", "售后中", "已关闭"],
                                            [93, 2, 3, 2])[0]
                elif age > 2:
                    status = random.choices(["已完成", "已发货", "待发货", "售后中", "已关闭"],
                                            [70, 18, 6, 4, 2])[0]
                elif age > 1:
                    status = random.choices(["已完成", "已发货", "待发货", "售后中", "已关闭"],
                                            [35, 40, 16, 4, 5])[0]
                else:
                    status = random.choices(["已完成", "已发货", "待发货", "待付款", "售后中", "已关闭"],
                                            [25, 35, 25, 6, 5, 4])[0]
                shipped = received = None
                tracking = ""
                if status in ("已发货", "已完成", "售后中"):
                    ship_dt = ts + timedelta(hours=random.randint(2, 20))
                    if ship_dt >= now - timedelta(minutes=15):
                        status, shipped = "待发货", None
                    else:
                        shipped = fmt(ship_dt)
                        tracking = f"{random.choice(['SF', 'ZT', 'YT', 'YD'])}{random.randint(10**11, 10**12 - 1)}"
                        if status == "已完成":
                            recv_dt = ship_dt + timedelta(days=2, hours=random.randint(1, 12))
                            if recv_dt >= now - timedelta(minutes=5):
                                status = "已发货"
                            else:
                                received = fmt(recv_dt)
                orders.append((ono, shop, cat, amount, status, fmt(paid), shipped, received,
                               title, "默认规格", qty, price,
                               random.choice(CARRIERS) if shipped else "", tracking,
                               5 if random.random() < 0.12 else None))
                items.append((ono, 1, title, "默认规格", qty, price, 0, 0, cat, fmt(paid)))
            day += timedelta(days=1)
    return orders, items


def seed_sqlite(orders, items) -> int:
    c = sqlite3.connect(SQLITE_DB)
    c.executemany(
        "INSERT INTO t_order (order_no, shop_name, category, amount, status, paid_at, "
        "shipped_at, received_at, item_title, sku, qty, unit_price, carrier, tracking_no, buyer_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", orders)
    c.executemany(
        "INSERT INTO t_order_item (order_no, line_no, title, sku, qty, unit_price, "
        "refund_qty, refund_amount, category, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", items)
    c.commit()
    total = c.execute("SELECT COUNT(*) FROM t_order").fetchone()[0]
    c.close()
    return total


def seed_mysql(orders, items) -> int:
    import pymysql
    pw = KEY_FILE.read_text(encoding="ascii").strip() if KEY_FILE.exists() else "123456"
    conn = pymysql.connect(host="127.0.0.1", port=23307, user="root", password=pw,
                           database="rules_rag", charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO t_order (order_no, shop_name, category, amount, status, paid_at, "
                "shipped_at, received_at, item_title, sku, qty, unit_price, carrier, tracking_no, buyer_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", orders)
            cur.executemany(
                "INSERT INTO t_order_item (order_no, line_no, title, sku, qty, unit_price, "
                "refund_qty, refund_amount, category, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                items)
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM t_order")
            total = int(cur.fetchone()[0])
    finally:
        conn.close()
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mysql", action="store_true", help="同时写入完整版 MySQL")
    args = ap.parse_args()
    now = datetime.now().replace(microsecond=0)
    today = now.strftime("%Y-%m-%d")

    sc = sqlite3.connect(SQLITE_DB)
    last = last_dates(sc.cursor(), "?")
    sc.close()
    if any(v is None or v < today for v in last.values()):
        orders, items = generate(last, now)
        total = seed_sqlite(orders, items)
        print(f"[seed] SQLite 新增 {len(orders)} 笔订单，总数 {total}")
    else:
        print("[seed] SQLite 已是最新，无需补单")

    if args.mysql:
        try:
            import pymysql
            pw = KEY_FILE.read_text(encoding="ascii").strip() if KEY_FILE.exists() else "123456"
            conn = pymysql.connect(host="127.0.0.1", port=23307, user="root", password=pw,
                                   database="rules_rag", charset="utf8mb4")
            with conn.cursor() as cur:
                cur.execute("SELECT shop_name, MAX(substr(paid_at,1,10)) FROM t_order GROUP BY shop_name")
                mysql_last = {r[0]: r[1] for r in cur.fetchall()}
            conn.close()
        except Exception as exc:
            print("[seed] 无法连接 MySQL：", exc)
            return 1
        if any(v is None or v < today for v in mysql_last.values()):
            m_orders, m_items = generate(mysql_last, now)
            total = seed_mysql(m_orders, m_items)
            print(f"[seed] MySQL 新增 {len(m_orders)} 笔订单，总数 {total}")
        else:
            print("[seed] MySQL 已是最新，无需补单")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
