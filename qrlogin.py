# -*- coding: utf-8 -*-
"""淘宝/闲鱼扫码登录：生成二维码 → 轮询 → 换取 Cookie。

流程（对照 havana-nlogin 官方登录页 JS）:
  1. POST login.taobao.com/newlogin/qrcode/generate.do
       → data.t, data.ck, data.codeContent(二维码内容)
  2. 每 2 秒 POST login.taobao.com/newlogin/qrcode/query.do  (t, ck)
       → data.qrCodeStatus: 无值=未扫 / SCANED=已扫 / CONFIRMED=已确认 / EXPIRED=过期
  3. CONFIRMED 后：跟着结果里的 redirect/asyncUrls/miniVsts 走一遍（拿登录 Cookie），
     再访问一次 mtop 接口拿 _m_h5_tk，拼出完整 Cookie 串。

全程用同一个 httpx.Client，Cookie 自动留在 jar 里。
"""
import time
from urllib.parse import urlparse

import httpx
import segno

from xianyu import MTOP_BASE, DEFAULT_APPKEY

LOGIN_BASE = "https://login.taobao.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 多会话状态：{scope: {...}}，scope = "admin" 或 "u<uid>"
_states = {}


def start(scope: str) -> dict:
    """生成二维码。返回 {svg, code_content}。"""
    client = httpx.Client(timeout=20, headers={
        "User-Agent": UA,
        "Referer": LOGIN_BASE + "/",
        "Origin": LOGIN_BASE,
    })
    r = client.post(LOGIN_BASE + "/newlogin/qrcode/generate.do", data={
        "appName": "taobao",
        "appEntrance": "taobao",
        "returnUrl": "https://www.goofish.com/",
    })
    body = r.json()
    d = body["content"]["data"]
    svg = segno.make(d["codeContent"], error="M").svg_inline(scale=7)
    _states[scope] = {
        "client": client, "t": d["t"], "ck": d["ck"],
        "code_content": d["codeContent"], "started": time.time(),
    }
    return {"svg": svg, "code_content": d["codeContent"]}


def poll(scope: str) -> dict:
    """轮询一次。返回 {status: waiting|scaned|confirmed|expired|error, ...}。

    confirmed 时自动完成 Cookie 交换，Cookie 放在结果的 cookie 字段里，
    由调用方决定存哪（管理员→settings，用户→users.xy_cookie）。
    """
    st = _states.get(scope)
    if not st:
        return {"status": "idle"}
    client, t, ck = st["client"], st["t"], st["ck"]
    if time.time() - st["started"] > 300:
        _states.pop(scope, None)
        return {"status": "expired"}
    r = client.post(LOGIN_BASE + "/newlogin/qrcode/query.do",
                    data={"t": t, "ck": ck, "appName": "taobao", "appEntrance": "taobao"})
    try:
        body = r.json()
    except Exception:
        return {"status": "error", "message": "query 返回非 JSON"}
    if body.get("hasError"):
        return {"status": "error", "message": str(body)[:200]}
    d = (body.get("content") or {}).get("data") or {}
    status = d.get("qrCodeStatus", "")
    if status == "CONFIRMED":
        cookie = _exchange(client, d)
        _states.pop(scope, None)
        if cookie:
            return {"status": "confirmed", "cookie": cookie}
        return {"status": "error", "message": "确认后没换到 Cookie，看服务端日志"}
    if status in ("EXPIRED", "CANCELED"):
        _states.pop(scope, None)
        return {"status": "expired"}
    if status == "SCANED":
        return {"status": "scaned"}
    return {"status": "waiting"}


def _exchange(client: httpx.Client, d: dict) -> str:
    """扫码确认后换取 Cookie。"""
    # 1) 结果里可能带的落地像素/脚本 URL（跨域种 Cookie 用）
    for field in ("asyncUrls", "miniVsts", "miniLogouts"):
        val = d.get(field)
        urls = []
        if isinstance(val, dict):
            urls = [v for v in val.values() if isinstance(v, str) and v.startswith("http")]
        elif isinstance(val, list):
            urls = [v for v in val if isinstance(v, str) and v.startswith("http")]
        for u in urls:
            try:
                client.get(u)
            except Exception:
                pass
    # 2) 跳转链
    for key in ("redirect", "parentRedirect", "iframeRedirect", "redirectUrl"):
        url = d.get(key)
        if isinstance(url, str) and url.startswith("http"):
            try:
                client.get(url, follow_redirects=True)
            except Exception:
                pass
            break
    # 3) 访问闲鱼主页，让 jar 里集齐 goofish 域 Cookie
    try:
        client.get("https://www.goofish.com/", follow_redirects=True)
    except Exception:
        pass
    # 4) 打一次 mtop 拿 _m_h5_tk（第一次返回 TOKEN 错误也会下发 Cookie）
    jar = client.cookies
    for _ in range(2):
        tk = ""
        m = jar.get("_m_h5_tk", domain=".goofish.com")
        if m:
            tk = m.value.split("_")[0]
        import hashlib, json
        t_ms = str(int(time.time() * 1000))
        data_str = json.dumps({"pageIndex": 1, "pageSize": 1, "orderStatus": "all"},
                              separators=(",", ":"))
        sign = hashlib.md5(f"{tk}&{t_ms}&{DEFAULT_APPKEY}&{data_str}".encode()).hexdigest()
        try:
            client.get(MTOP_BASE.format(api="mtop.taobao.idle.trade.orderlist.h5", ver="1.0"),
                       params={"jsv": "2.6.1", "appKey": DEFAULT_APPKEY, "t": t_ms,
                               "sign": sign, "api": "mtop.taobao.idle.trade.orderlist.h5",
                               "v": "1.0", "type": "originaljson", "dataType": "json",
                               "data": data_str},
                       headers={"Referer": "https://www.goofish.com/"})
        except Exception:
            break
        if jar.get("_m_h5_tk", domain=".goofish.com"):
            break
    # 5) 拼 Cookie 串
    parts = []
    for c in jar.jar:
        if any(dom in (c.domain or "") for dom in ("taobao.com", "goofish.com")):
            parts.append(f"{c.name}={c.value}")
    cookie = "; ".join(parts)
    if "_m_h5_tk" not in cookie:
        return ""
    return cookie