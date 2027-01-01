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


def _owner_accounts(c) -> list:
    """[(owner_id, cookie), ...]：管理员(0) 用全局 Cookie，用户用各自绑定的。"""
    accounts = []
    admin_cookie = db.get_setting("cookie")
    if admin_cookie:
        accounts.append((0, admin_cookie))
    for u in c.execute("SELECT id, xy_cookie FROM users WHERE xy_cookie<>'' AND status='active'").fetchall():
        accounts.append((u["id"], u["xy_cookie"]))
    return accounts


def tick():
    app_key = db.get_setting("app_key", "")
    c = db.connect()
    accounts = _owner_accounts(c)
    c.close()
    for owner_id, cookie in accounts:
        client = XianyuClient(cookie, app_key)
        try:
            resp = client.sold_orders()
        except Exception:
            log.exception("拉单出错 owner=%s", owner_id)
            continue
        if resp.get("ret") and not any("SUCCESS" in r for r in resp.get("ret", [])):
            log.warning("owner=%s 拉单返回异常: %s", owner_id, resp.get("ret"))
            continue
        orders = xianyu.parse_order_list(resp)
        log.info("owner=%s 拉到 %s 条订单", owner_id, len(orders))
        for o in orders:
            try:
                process_order(client, o, owner_id)
            except Exception:
                log.exception("处理订单 %s 出错", o.get("order_no"))


def process_order(client: XianyuClient, o: dict, owner_id: int):
    order_no = o["order_no"]
    if not order_no:
        return
    c = db.connect()
    seen = c.execute("SELECT id FROM orders WHERE order_no=?", (order_no,)).fetchone()
    if seen:
        c.close()
        return  # 已入库，不管状态（重发走网页）
    product = match_product(c, o, owner_id)
    pid = product["id"] if product else None
    c.execute(
        "INSERT INTO orders(order_no,buyer_nick,item_title,price,product_id,status,raw) "
        "VALUES(?,?,?,?,?,'new',?)",
        (order_no, o["buyer_nick"], o["item_title"], o["price"], pid, o["raw"]))
    c.commit()
    row = c.execute("SELECT id FROM orders WHERE order_no=?", (order_no,)).fetchone()
    order_id = row["id"]
    c.close()
    log.info("新订单 %s (%s)，owner=%s，匹配商品: %s", order_no, o["item_title"], owner_id,
             product["title"] if product else "无")
    if product:
        ship(client, order_id, product, o)


def match_product(c, o: dict, owner_id: int):
    """只匹配这个归属人的商品：先按商品ID精确，再按标题关键词模糊。"""
    if o.get("item_id"):
        row = c.execute(
            "SELECT * FROM products WHERE enabled=1 AND item_id=? AND item_id<>'' AND owner_id=?",
            (o["item_id"], owner_id)).fetchone()
        if row:
            return row
    title = o.get("item_title") or ""
    if title:
        return c.execute(
            "SELECT * FROM products WHERE enabled=1 AND owner_id=? AND keyword<>'' "
            "AND ? LIKE '%'||keyword||'%'",
            (owner_id, title)).fetchone()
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

    # 确认发货：把闲鱼「待发货」自动确认成「已发货」（虚拟发货/无需物流）
    _confirm_ship(client, order_id, o["order_no"])


def _confirm_ship(client: XianyuClient, order_id: int, order_no: str):
    c = db.connect()
    try:
        resp = client.confirm_ship(order_no)
        ok = any("SUCCESS" in r for r in (resp.get("ret") or []))
        if ok:
            c.execute("UPDATE orders SET shipped=1 WHERE id=?", (order_id,))
            log.info("订单 %s 闲鱼发货确认成功", order_no)
        else:
            log.warning("订单 %s 确认发货返回异常: %s", order_no, resp.get("ret"))
    except Exception:
        log.exception("订单 %s 确认发货出错", order_no)
    finally:
        c.commit(); c.close()