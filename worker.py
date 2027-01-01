# -*- coding: utf-8 -*-
"""后台监听循环：定期拉新订单 → 匹配商品 → 扣卡密/取固定内容 → 发消息发货。"""
import asyncio
import logging
import time

import db
import xianyu
from xianyu import XianyuClient, XianyuError

log = logging.getLogger("worker")


async def run_worker():
    while True:
        try:
            tick()
        except Exception:
            log.exception("轮询出错")
        interval = int(db.get_setting("poll_interval", "60") or 60)
        await asyncio.sleep(max(10, interval))


def tick():
    cookie = db.get_setting("cookie")
    if not cookie:
        return
    app_key = db.get_setting("app_key", "")
    client = XianyuClient(cookie, app_key)
    resp = client.sold_orders()
    if resp.get("ret") and not any("SUCCESS" in r for r in resp.get("ret", [])):
        log.warning("拉单返回异常: %s", resp.get("ret"))
        return
    orders = xianyu.parse_order_list(resp)
    log.info("拉到 %s 条订单", len(orders))
    for o in orders:
        try:
            process_order(client, o)
        except Exception:
            log.exception("处理订单 %s 出错", o.get("order_no"))


def process_order(client: XianyuClient, o: dict):
    order_no = o["order_no"]
    if not order_no:
        return
    c = db.connect()
    seen = c.execute("SELECT id FROM orders WHERE order_no=?", (order_no,)).fetchone()
    if seen:
        c.close()
        return  # 已入库，不管状态（重发走网页）
    product = match_product(c, o)
    pid = product["id"] if product else None
    c.execute(
        "INSERT INTO orders(order_no,buyer_nick,item_title,price,product_id,status,raw) "
        "VALUES(?,?,?,?,?,'new',?)",
        (order_no, o["buyer_nick"], o["item_title"], o["price"], pid, o["raw"]))
    c.commit()
    row = c.execute("SELECT id FROM orders WHERE order_no=?", (order_no,)).fetchone()
    order_id = row["id"]
    c.close()
    log.info("新订单 %s (%s)，匹配商品: %s", order_no, o["item_title"],
             product["title"] if product else "无")
    if product:
        ship(client, order_id, product, o)


def match_product(c, o: dict):
    """先按商品ID精确匹配，再按标题关键词模糊匹配。"""
    if o.get("item_id"):
        row = c.execute(
            "SELECT * FROM products WHERE enabled=1 AND item_id=? AND item_id<>''",
            (o["item_id"],)).fetchone()
        if row:
            return row
    title = o.get("item_title") or ""
    if title:
        return c.execute(
            "SELECT * FROM products WHERE enabled=1 AND keyword<>'' AND ? LIKE '%'||keyword||'%'",
            (title,)).fetchone()
    return None


def ship(client: XianyuClient, order_id: int, product, o: dict):
    """扣卡密或取固定内容，然后发聊天消息。失败则标记 manual 供手动发。"""
    c = db.connect()
    if product["ptype"] == "kami":
        kami = c.execute(
            "SELECT * FROM kamis WHERE product_id=? AND status='unused' "
            "ORDER BY id LIMIT 1", (product["id"],)).fetchone()
        if not kami:
            c.execute("UPDATE orders SET status='failed', updated_at=datetime('now','localtime') "
                      "WHERE id=?", (order_id,))
            c.commit(); c.close()
            log.warning("订单 %s 卡密缺货", product["title"])
            return
        content = kami["code"]
        c.execute("UPDATE kamis SET status='sent', order_no=?, sent_at=datetime('now','localtime') "
                  "WHERE id=?", (o["order_no"], kami["id"]))
    else:
        content = product["content"]

    c.execute("UPDATE orders SET content_sent=?, updated_at=datetime('now','localtime') WHERE id=?",
              (content, order_id))
    c.commit(); c.close()

    buyer_id = o.get("buyer_id") or ""
    try:
        resp = client.send_message(buyer_id, content)
        ok = any("SUCCESS" in r for r in (resp.get("ret") or []))
        status = "sent" if ok else "manual"
        if not ok:
            log.warning("发消息返回异常 %s，标记为手动", resp.get("ret"))
    except XianyuError as e:
        status = "manual"
        log.warning("发消息失败(%s)，标记为手动: %s", e, o["order_no"])

    c = db.connect()
    c.execute("UPDATE orders SET status=?, updated_at=datetime('now','localtime') WHERE id=?",
              (status, order_id))
    c.commit(); c.close()
    log.info("订单 %s → %s", o["order_no"], status)