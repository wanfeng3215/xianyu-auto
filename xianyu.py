# -*- coding: utf-8 -*-
"""闲鱼接口层：通过浏览器 Cookie 调用 mtop (H5) 接口。

用法：在浏览器登录 www.goofish.com → F12 → Application → Cookies，
把整串 Cookie 复制粘贴到「设置」页。

签名算法（mtop 标准 H5 签名）:
    sign = md5(token + "&" + t + "&" + appKey + "&" + data)
    token 取自 _m_h5_tk cookie 的前半段
"""
import hashlib
import json
import re
import time

import httpx

MTOP_BASE = "https://h5api.m.goofish.com/h5/{api}/{ver}/"
DEFAULT_APPKEY = "12574478"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class XianyuError(Exception):
    pass


class XianyuClient:
    def __init__(self, cookie: str, app_key: str = DEFAULT_APPKEY):
        self.cookie = (cookie or "").strip()
        if not self.cookie:
            raise XianyuError("没有配置 Cookie")
        self.app_key = (app_key or "").strip() or DEFAULT_APPKEY

    # ---- 签名 ----
    def _token(self) -> str:
        m = re.search(r"_m_h5_tk=([^;]+)", self.cookie)
        if not m:
            raise XianyuError("Cookie 里缺少 _m_h5_tk，请重新从浏览器复制完整 Cookie")
        return m.group(1).split("_")[0]

    def _sign(self, t: str, data_str: str) -> str:
        raw = f"{self._token()}&{t}&{self.app_key}&{data_str}"
        return hashlib.md5(raw.encode()).hexdigest()

    # ---- 通用 mtop 调用 ----
    def call(self, api: str, ver: str, data: dict) -> dict:
        t = str(int(time.time() * 1000))
        data_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        params = {
            "jsv": "2.6.1",
            "appKey": self.app_key,
            "t": t,
            "sign": self._sign(t, data_str),
            "api": api,
            "v": ver,
            "type": "originaljson",
            "dataType": "json",
            "data": data_str,
        }
        headers = {
            "Cookie": self.cookie,
            "Referer": "https://www.goofish.com/",
            "Origin": "https://www.goofish.com",
            "User-Agent": UA,
        }
        url = MTOP_BASE.format(api=api, ver=ver)
        with httpx.Client(timeout=20) as client:
            r = client.get(url, params=params, headers=headers)
        try:
            return r.json()
        except Exception:
            raise XianyuError(f"接口返回非 JSON (HTTP {r.status_code}): {r.text[:500]}")

    # ---- 已买到订单列表 ----
    def sold_orders(self, page: int = 1, page_size: int = 20) -> list[dict]:
        """拉取「已卖出的订单」列表，返回解析后的订单 dict 列表。"""
        resp = self.call("mtop.taobao.idle.trade.orderlist.h5", "1.0", {
            "pageIndex": page,
            "pageSize": page_size,
            "orderStatus": "all",
        })
        return parse_order_list(resp)

    # ---- 发聊天消息（发货） ----
    def send_message(self, buyer_id, text: str) -> dict:
        """给买家发一条聊天消息，把卡密/内容发过去。"""
        data = {
            "bizExt": json.dumps({"sceneId": "autoDelivery"}),
            "conversationId": str(buyer_id),
            "sessionType": "single",
            "senderNick": "",
            "content": json.dumps({
                "extension": {},
                "text": {"text": text},
                "type": 1,
            }, ensure_ascii=False),
        }
        return self.call("mtop.taobao.idle.message.send", "1.0", data)

    # ---- 我发布的商品列表 ----
    def my_items(self, page_size: int = 50, page: int = 1) -> list[dict]:
        resp = self.call("mtop.idle.web.xyh.item.list", "1.0",
                         {"pageSize": page_size, "pageNumber": page})
        return parse_item_list(resp)

    # ---- 确认发货（无需物流） ----
    def confirm_ship(self, order_id: str) -> dict:
        """把「待发货」订单确认成「已发货」（虚拟发货/无需物流）。"""
        data = {
            "orderId": str(order_id),
            "tradeText": "",
            "picList": [],
            "newUnconsign": True,
        }
        return self.call("mtop.taobao.idle.logistic.consign.dummy", "1.0", data)


# ---------- 解析辅助（字段做宽松兼容，接口改版时只改这里） ----------
def _pick(d: dict, *keys, default=None):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return default


def parse_order_list(resp: dict) -> list[dict]:
    """从 mtop 返回里尽力抠出订单列表。结构: data.result.list / data.list ..."""
    data = resp.get("data") or {}
    result = data.get("result") or {}
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except Exception:
            result = {}
    orders = _pick(result, "list", "orderList") or _pick(data, "list", "orderList") or []
    parsed = []
    for o in orders:
        if not isinstance(o, dict):
            continue
        parsed.append({
            "order_no": str(_pick(o, "orderNo", "bizOrderId", "tradeId", default="")),
            "buyer_id": str(_pick(o, "buyerId", "sellerId", "peerUserId", default="")),
            "buyer_nick": _pick(o, "buyerNick", "buyerName", default=""),
            "item_id": str(_pick(o, "itemId", "auctionId", "productId", default="")),
            "item_title": _pick(o, "title", "itemTitle", "auctionTitle", default=""),
            "price": _pick(o, "totalPrice", "price", "actualPrice", "priceInt", default=0),
            "status": _pick(o, "status", "orderStatus", default=""),
            "raw": json.dumps(o, ensure_ascii=False),
        })
    return parsed


def parse_orders(resp: dict) -> list[dict]:
    return parse_order_list(resp)


def parse_item_list(resp: dict) -> list[dict]:
    """解析「我发布的商品」：data.itemList / data.list，宽松兼容。"""
    data = resp.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    items = _pick(data, "itemList", "list") or []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        out.append({
            "item_id": str(_pick(it, "itemId", "id", default="")),
            "title": _pick(it, "title", default=""),
            "price": _pick(it, "price", "priceInt", default=""),
        })
    return out