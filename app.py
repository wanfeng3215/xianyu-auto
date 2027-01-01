# -*- coding: utf-8 -*-
"""闲鱼自动发货 — 网站入口 + 管理后台"""
import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates

import db
import worker
from xianyu import XianyuClient

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
templates = Jinja2Templates(directory="templates")
SALT = "xianyu-auto-salt"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    task = asyncio.create_task(worker.run_worker())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


# ---------- 登录 ----------
def password() -> str:
    return db.get_setting("password", "")


def session_ok(request: Request) -> bool:
    pw = password()
    if not pw:
        return True
    sid = request.cookies.get("sid", "")
    good = hmac.new((pw + SALT).encode(), b"sid", hashlib.sha256).hexdigest()
    return hmac.compare_digest(sid, good)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    p = request.url.path
    if not (p.startswith("/login") or p == "/healthz") and not session_ok(request):
        return RedirectResponse("/login")
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    """给保活服务探测用，不要登录。"""
    return JSONResponse({"ok": True})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"request": request})


@app.post("/login")
async def login(request: Request, pw: str = Form(...)):
    if not hmac.compare_digest(pw, password()):
        return templates.TemplateResponse(
                                          request, "login.html",
                                          {"request": request, "error": "密码不对"}, status_code=401)
    sid = hmac.new((pw + SALT).encode(), b"sid", hashlib.sha256).hexdigest()
    resp = RedirectResponse("/")
    resp.set_cookie("sid", sid, httponly=True)
    return resp


# ---------- 订单 ----------
@app.get("/", response_class=HTMLResponse)
async def orders(request: Request):
    c = db.connect()
    rows = c.execute(
        "SELECT o.*, p.title AS product_title FROM orders o "
        "LEFT JOIN products p ON p.id=o.product_id ORDER BY o.id DESC LIMIT 200").fetchall()
    c.close()
    return templates.TemplateResponse(request, "orders.html", {"request": request, "orders": rows})


@app.post("/orders/{order_id}/resend")
async def resend(request: Request, order_id: int):
    """手动重发（用订单里存的 content_sent）。"""
    c = db.connect()
    o = c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    c.close()
    if not o:
        raise HTTPException(404)
    client = XianyuClient(db.get_setting("cookie"), db.get_setting("app_key"))
    raw = __import__("json").loads(o["raw"] or "{}")
    resp = client.send_message(str(raw.get("buyer_id") or raw.get("buyerId") or ""),
                               o["content_sent"] or "")
    ok = any("SUCCESS" in r for r in (resp.get("ret") or []))
    c = db.connect()
    c.execute("UPDATE orders SET status=?, updated_at=datetime('now','localtime') WHERE id=?",
              ("sent" if ok else "manual", order_id))
    c.commit(); c.close()
    return RedirectResponse("/", status_code=303)


@app.post("/orders/{order_id}/mark")
async def mark_manual(request: Request, order_id: int):
    c = db.connect()
    c.execute("UPDATE orders SET status='manual' WHERE id=?", (order_id,))
    c.commit(); c.close()
    return RedirectResponse("/", status_code=303)


# ---------- 商品 ----------
@app.get("/products", response_class=HTMLResponse)
async def products(request: Request):
    c = db.connect()
    rows = c.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM kamis k WHERE k.product_id=p.id AND k.status='unused') AS stock "
        "FROM products p ORDER BY p.id DESC").fetchall()
    c.close()
    return templates.TemplateResponse(request, "products.html", {"request": request, "products": rows})


def _product_form(request_product=None):
    return {"request": None, "product": request_product}


@app.get("/products/new", response_class=HTMLResponse)
async def product_new(request: Request):
    return templates.TemplateResponse(request, "product_edit.html", {"request": request, "product": None})


@app.post("/products/new")
async def product_create(request: Request, title: str = Form(""), item_id: str = Form(""),
                         keyword: str = Form(""), ptype: str = Form("kami"),
                         content: str = Form("")):
    c = db.connect()
    c.execute("INSERT INTO products(title,item_id,keyword,ptype,content) VALUES(?,?,?,?,?)",
              (title, item_id, keyword, ptype, content))
    c.commit(); c.close()
    return RedirectResponse("/products", status_code=303)


@app.get("/products/{pid}/edit", response_class=HTMLResponse)
async def product_edit(request: Request, pid: int):
    c = db.connect()
    p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    c.close()
    if not p:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "product_edit.html", {"request": request, "product": p})


@app.post("/products/{pid}/edit")
async def product_update(request: Request, pid: int, title: str = Form(""), item_id: str = Form(""),
                         keyword: str = Form(""), ptype: str = Form("kami"),
                         content: str = Form(""), enabled: int = Form(1)):
    c = db.connect()
    c.execute("UPDATE products SET title=?,item_id=?,keyword=?,ptype=?,content=?,enabled=? WHERE id=?",
              (title, item_id, keyword, ptype, content, enabled, pid))
    c.commit(); c.close()
    return RedirectResponse("/products", status_code=303)


@app.post("/products/{pid}/delete")
async def product_delete(request: Request, pid: int):
    c = db.connect()
    c.execute("DELETE FROM products WHERE id=?", (pid,))
    c.execute("DELETE FROM kamis WHERE product_id=?", (pid,))
    c.commit(); c.close()
    return RedirectResponse("/products", status_code=303)


# ---------- 卡密 ----------
@app.get("/products/{pid}/kamis", response_class=HTMLResponse)
async def kami_list(request: Request, pid: int):
    c = db.connect()
    p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    rows = c.execute("SELECT * FROM kamis WHERE product_id=? ORDER BY id DESC LIMIT 500",
                     (pid,)).fetchall()
    c.close()
    if not p:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "kamis.html",
                                      {"request": request, "product": p, "kamis": rows})


@app.post("/products/{pid}/kamis/import")
async def kami_import(request: Request, pid: int, codes: str = Form("")):
    lines = [x.strip() for x in codes.splitlines() if x.strip()]
    c = db.connect()
    c.executemany("INSERT INTO kamis(product_id,code) VALUES(?,?)",
                  [(pid, x) for x in lines])
    c.commit(); c.close()
    return RedirectResponse(f"/products/{pid}/kamis", status_code=303)


# ---------- 设置 ----------
@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    keys = ["cookie", "app_key", "password", "poll_interval"]
    vals = {k: db.get_setting(k) for k in keys}
    return templates.TemplateResponse(request, "settings.html", {"request": request, "s": vals})


@app.post("/settings")
async def settings_save(request: Request, cookie: str = Form(""), app_key: str = Form(""),
                        password_: str = Form(""), poll_interval: str = Form("60")):
    db.set_setting("cookie", cookie.strip())
    db.set_setting("app_key", app_key.strip())
    if password_.strip():
        db.set_setting("password", password_.strip())
    db.set_setting("poll_interval", poll_interval.strip() or "60")
    return RedirectResponse("/settings", status_code=303)


@app.post("/api/test")
async def test_connection():
    """测试 Cookie 是否有效：拉一页订单看原始返回。"""
    client = XianyuClient(db.get_setting("cookie"), db.get_setting("app_key"))
    try:
        resp = client.call("mtop.taobao.idle.trade.orderlist.h5", "1.0",
                           {"pageIndex": 1, "pageSize": 5, "orderStatus": "all"})
        return JSONResponse(resp)
    except Exception as e:
        return JSONResponse({"error": str(e)})


# ---------- 扫码登录 ----------
@app.post("/api/qr/start")
async def qr_start():
    import qrlogin
    try:
        r = qrlogin.start()
        return JSONResponse(r)
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/api/qr/poll")
async def qr_poll():
    import qrlogin
    try:
        return JSONResponse(qrlogin.poll())
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8888)