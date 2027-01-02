# -*- coding: utf-8 -*-
"""闲鱼自动发货 — 网站入口 + 管理后台 + 卡密账号体系"""
import asyncio
import hashlib
import hmac
import logging
import secrets
import string
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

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

ADMIN_USERNAME = "63127841"
ADMIN_PASSWORD = "zhouchenhao3"
PRICES = "0.5元/天 · 3元/月 · 8元/年 · 20元永久"


# ---------- 账号体系 ----------
def hash_pw(pw: str) -> str:
    return hashlib.sha256((SALT + pw).encode()).hexdigest()


def _sid_sig(uid: int) -> str:
    return hmac.new(SALT.encode(), str(uid).encode(), hashlib.sha256).hexdigest()[:32]


def make_sid(uid: int) -> str:
    return f"{uid}.{_sid_sig(uid)}"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


ADMIN_ME = {"uid": 0, "username": ADMIN_USERNAME, "is_admin": True,
            "status": "active", "expire_at": None, "days_left": None}


def _days_left(expire_at) -> int | None:
    if not expire_at:
        return None
    try:
        return (datetime.strptime(expire_at, "%Y-%m-%d %H:%M:%S") - datetime.now()).days
    except ValueError:
        return None


def current_user(request: Request):
    """返回当前登录者（管理员 uid=0 或用户行），没有则 None。"""
    sid = request.cookies.get("sid", "")
    if "." not in sid:
        return None
    uid_s, sig = sid.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sid_sig(int(uid_s) if uid_s.isdigit() else -1)):
        return None
    uid = int(uid_s)
    if uid == 0:
        return ADMIN_ME
    c = db.connect()
    u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    if not u or u["status"] != "active":
        return None
    if u["expire_at"] and u["expire_at"] < _now():
        return None
    return {"uid": u["id"], "username": u["username"], "is_admin": False,
            "status": u["status"], "expire_at": u["expire_at"],
            "days_left": _days_left(u["expire_at"])}


def me_of(request: Request):
    return current_user(request) or ADMIN_ME


def C(request: Request, **kw):
    """模板上下文：自动带上 me。"""
    kw["request"] = request
    kw["me"] = me_of(request)
    return {"request": request, **kw}


def set_sid(resp: RedirectResponse, uid: int):
    resp.set_cookie("sid", make_sid(uid), httponly=True, max_age=30 * 86400)
    return resp


def gen_card_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    body = "".join(secrets.choice(alphabet) for _ in range(10))
    return body[:5] + "-" + body[5:]


# ---------- 应用 & 中间件 ----------
@asynccontextmanager
async def lifespan(app: FastAPI):
    import backup
    backup.restore()          # 先拉回 GitHub 备份，再建表
    db.init()
    task = asyncio.create_task(worker.run_worker())
    btask = asyncio.create_task(backup.run_backup_loop(300))
    yield
    task.cancel()
    btask.cancel()
    try:
        await btask
    except (asyncio.CancelledError, Exception):
        pass
    backup.push()             # 关停前尽力推一次


app = FastAPI(lifespan=lifespan)

PUBLIC_PREFIXES = ("/login", "/register", "/logout", "/healthz")


def _sid_block_reason(request: Request) -> str:
    """sid 签名有效但被拦截时的原因：expired / disabled / ""。"""
    sid = request.cookies.get("sid", "")
    if "." not in sid:
        return ""
    uid_s, sig = sid.rsplit(".", 1)
    if not uid_s.isdigit() or not hmac.compare_digest(sig, _sid_sig(int(uid_s))):
        return ""
    uid = int(uid_s)
    if uid == 0:
        return ""
    c = db.connect()
    u = c.execute("SELECT status, expire_at FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    if not u:
        return ""
    if u["status"] != "active":
        return "disabled"
    if u["expire_at"] and u["expire_at"] < _now():
        return "expired"
    return ""


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    p = request.url.path
    if p.startswith(PUBLIC_PREFIXES) or p == "/healthz":
        return await call_next(request)
    if current_user(request):
        return await call_next(request)
    reason = _sid_block_reason(request)
    target = "/login?expired=1" if reason == "expired" else "/login"
    return RedirectResponse(target)


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True})


# ---------- 登录 / 注册 / 登出 ----------
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, msg: str = ""):
    return templates.TemplateResponse(request, "login.html",
                                      C(request, chrome=False,
                                        error=request.query_params.get("error", ""),
                                        msg=msg,
                                        expired=request.query_params.get("expired", "")))


@app.post("/login")
async def login(request: Request, username: str = Form(""), pw: str = Form(""),
                device: str = Form("")):
    username = username.strip()
    # 管理员
    if username == ADMIN_USERNAME and pw == ADMIN_PASSWORD:
        resp = RedirectResponse("/", status_code=303)
        return set_sid(resp, 0)
    c = db.connect()
    u = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    c.close()
    if not u or not hmac.compare_digest(u["pass_hash"], hash_pw(pw)):
        return templates.TemplateResponse(request, "login.html",
                                          C(request, chrome=False, error="用户名或密码不对"), status_code=401)
    if u["status"] != "active":
        return templates.TemplateResponse(request, "login.html",
                                          C(request, chrome=False, error="账号已被禁用"), status_code=401)
    if u["expire_at"] and u["expire_at"] < _now():
        return templates.TemplateResponse(request, "login.html",
                                          C(request, chrome=False, expired=True),
                                          status_code=401)
    # 设备绑定：登录设备必须和注册时一致（空则自动绑定）
    if u["device_code"] and device and u["device_code"] != device:
        return templates.TemplateResponse(request, "login.html",
                                          C(request, chrome=False,
                                            error="设备码不匹配 —— 请用注册时的设备登录，"
                                                  "或让管理员在「用户」页解绑"), status_code=401)
    if not u["device_code"] and device:
        c = db.connect()
        c.execute("UPDATE users SET device_code=? WHERE id=?", (device, u["id"]))
        c.commit(); c.close()
    resp = RedirectResponse("/", status_code=303)
    return set_sid(resp, u["id"])


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse(request, "register.html", C(request, chrome=False))


@app.post("/register")
async def register(request: Request, username: str = Form(""), pw: str = Form(""),
                   card: str = Form(""), device: str = Form(""), pw2: str = Form("")):
    username = username.strip()
    card = card.strip().upper()
    err = ""
    if not username or not pw:
        err = "用户名和密码必填"
    elif pw != pw2:
        err = "两次密码不一致"
    elif len(pw) < 4:
        err = "密码至少 4 位"
    c = db.connect()
    if not err:
        if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            err = "用户名已存在"
    if not err and not card:
        err = "请填写卡密"
    row = None
    if not err:
        row = c.execute("SELECT * FROM cards WHERE code=?", (card,)).fetchone()
        if not row:
            err = "卡密不存在"
        elif row["status"] != "unused":
            err = "卡密已被使用或已作废"
    if err:
        c.close()
        return templates.TemplateResponse(request, "register.html",
                                          C(request, chrome=False, error=err), status_code=400)
    expire_at = None
    if row["days"] > 0:
        expire_at = (datetime.now() + timedelta(days=row["days"])).strftime("%Y-%m-%d %H:%M:%S")
    cur = c.execute(
        "INSERT INTO users(username,pass_hash,device_code,card_code,expire_at) VALUES(?,?,?,?,?)",
        (username, hash_pw(pw), device, card, expire_at))
    uid = cur.lastrowid
    c.execute("UPDATE cards SET status='used', used_by=?, used_at=? WHERE id=?",
              (uid, _now(), row["id"]))
    c.commit(); c.close()
    return RedirectResponse("/login?msg=注册成功，去登录", status_code=303)


@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("sid")
    return resp


# ---------- 订单 ----------
@app.get("/", response_class=HTMLResponse)
async def orders(request: Request):
    me = me_of(request)
    c = db.connect()
    if me["is_admin"]:
        rows = c.execute(
            "SELECT o.*, p.title AS product_title, COALESCE(p.owner_id,0) AS owner_id "
            "FROM orders o LEFT JOIN products p ON p.id=o.product_id "
            "ORDER BY o.id DESC LIMIT 200").fetchall()
    else:
        rows = c.execute(
            "SELECT o.*, p.title AS product_title, p.owner_id "
            "FROM orders o JOIN products p ON p.id=o.product_id "
            "WHERE p.owner_id=? ORDER BY o.id DESC LIMIT 200", (me["uid"],)).fetchall()
    c.close()
    return templates.TemplateResponse(request, "orders.html", C(request, orders=rows, me=me))


def _order_visible(me, order_row) -> bool:
    if me["is_admin"]:
        return True
    return order_row["product_id"] is not None and order_row["owner_id"] == me["uid"]


@app.post("/orders/{order_id}/resend")
async def resend(request: Request, order_id: int):
    me = me_of(request)
    c = db.connect()
    o = c.execute("SELECT o.*, COALESCE(p.owner_id,0) AS owner_id FROM orders o "
                  "LEFT JOIN products p ON p.id=o.product_id WHERE o.id=?", (order_id,)).fetchone()
    c.close()
    if not o or not _order_visible(me, o):
        raise HTTPException(404)
    client = XianyuClient(_owner_cookie(o["owner_id"] or 0), db.get_setting("app_key"))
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
    me = me_of(request)
    c = db.connect()
    o = c.execute("SELECT o.*, COALESCE(p.owner_id,0) AS owner_id FROM orders o "
                  "LEFT JOIN products p ON p.id=o.product_id WHERE o.id=?", (order_id,)).fetchone()
    if o and _order_visible(me, o):
        c.execute("UPDATE orders SET status='manual' WHERE id=?", (order_id,))
    c.commit(); c.close()
    return RedirectResponse("/", status_code=303)


@app.post("/orders/{order_id}/ship")
async def order_confirm_ship(request: Request, order_id: int):
    """手动确认发货：把闲鱼「待发货」订单确认成「已发货」。"""
    me = me_of(request)
    c = db.connect()
    o = c.execute("SELECT o.*, COALESCE(p.owner_id,0) AS owner_id FROM orders o "
                  "LEFT JOIN products p ON p.id=o.product_id WHERE o.id=?", (order_id,)).fetchone()
    c.close()
    if not o or not _order_visible(me, o):
        raise HTTPException(404)
    ok = False
    try:
        client = XianyuClient(_owner_cookie(o["owner_id"] or 0), db.get_setting("app_key"))
        resp = client.confirm_ship(o["order_no"])
        ok = any("SUCCESS" in r for r in (resp.get("ret") or []))
    except Exception:
        ok = False
    if ok:
        c = db.connect()
        c.execute("UPDATE orders SET shipped=1 WHERE id=?", (order_id,))
        c.commit(); c.close()
    return RedirectResponse("/", status_code=303)


# ---------- 商品 ----------
@app.get("/products", response_class=HTMLResponse)
async def products(request: Request):
    me = me_of(request)
    c = db.connect()
    where = "" if me["is_admin"] else "WHERE p.owner_id=?"
    args = () if me["is_admin"] else (me["uid"],)
    rows = c.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM kamis k WHERE k.product_id=p.id AND k.status='unused') AS stock "
        f"FROM products p {where} ORDER BY p.id DESC", args).fetchall()
    c.close()
    return templates.TemplateResponse(request, "products.html", C(request, products=rows, me=me))


def _product_ok(me, p) -> bool:
    return me["is_admin"] or p["owner_id"] == me["uid"]


@app.get("/products/new", response_class=HTMLResponse)
async def product_new(request: Request):
    me = me_of(request)
    c = db.connect()
    users = c.execute("SELECT id, username FROM users ORDER BY username").fetchall()
    c.close()
    return templates.TemplateResponse(request, "product_edit.html",
                                      C(request, product=None, users=users, me=me))


@app.post("/products/new")
async def product_create(request: Request, title: str = Form(""), item_id: str = Form(""),
                         keyword: str = Form(""), ptype: str = Form("kami"),
                         content: str = Form(""), owner_id: str = Form("")):
    me = me_of(request)
    owner = me["uid"]
    if me["is_admin"] and owner_id.strip().isdigit():
        owner = int(owner_id)
    c = db.connect()
    c.execute("INSERT INTO products(title,item_id,keyword,ptype,content,owner_id) VALUES(?,?,?,?,?,?)",
              (title, item_id, keyword, ptype, content, owner))
    c.commit(); c.close()
    return RedirectResponse("/products", status_code=303)


@app.get("/products/{pid}/edit", response_class=HTMLResponse)
async def product_edit(request: Request, pid: int):
    me = me_of(request)
    c = db.connect()
    p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    users = c.execute("SELECT id, username FROM users ORDER BY username").fetchall()
    c.close()
    if not p:
        raise HTTPException(404)
    if not _product_ok(me, p):
        raise HTTPException(403)
    return templates.TemplateResponse(request, "product_edit.html",
                                      C(request, product=p, users=users, me=me))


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


# ---------- 商品卡密 ----------
@app.get("/products/{pid}/kamis", response_class=HTMLResponse)
async def kami_list(request: Request, pid: int):
    me = me_of(request)
    c = db.connect()
    p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    rows = c.execute("SELECT * FROM kamis WHERE product_id=? ORDER BY id DESC LIMIT 500",
                     (pid,)).fetchall()
    c.close()
    if not p:
        raise HTTPException(404)
    if not _product_ok(me, p):
        raise HTTPException(403)
    return templates.TemplateResponse(request, "kamis.html",
                                      C(request, product=p, kamis=rows, me=me))


@app.post("/products/{pid}/kamis/import")
async def kami_import(request: Request, pid: int, codes: str = Form("")):
    lines = [x.strip() for x in codes.splitlines() if x.strip()]
    c = db.connect()
    c.executemany("INSERT INTO kamis(product_id,code) VALUES(?,?)",
                  [(pid, x) for x in lines])
    c.commit(); c.close()
    return RedirectResponse(f"/products/{pid}/kamis", status_code=303)


# ---------- 管理：卡密（激活码） ----------
@app.get("/cards", response_class=HTMLResponse)
async def cards_page(request: Request):
    me = me_of(request)
    if not me["is_admin"]:
        return RedirectResponse("/")
    c = db.connect()
    rows = c.execute(
        "SELECT cd.*, u.username AS used_username FROM cards cd "
        "LEFT JOIN users u ON u.id=cd.used_by ORDER BY cd.id DESC LIMIT 500").fetchall()
    stats = c.execute("SELECT status, COUNT(*) n FROM cards GROUP BY status").fetchall()
    c.close()
    stat = {s["status"]: s["n"] for s in stats}
    return templates.TemplateResponse(request, "cards.html",
                                      C(request, cards=rows, stat=stat, me=me))


@app.post("/cards/generate")
async def cards_generate(request: Request, count: str = Form("10"),
                         days: str = Form("0"), note: str = Form("")):
    n = max(1, min(500, int(count or 1)))
    days = max(0, min(3650, int(days or 0)))
    c = db.connect()
    made = []
    for _ in range(n):
        code = gen_card_code()
        while c.execute("SELECT 1 FROM cards WHERE code=?", (code,)).fetchone():
            code = gen_card_code()
        c.execute("INSERT INTO cards(code,days,note) VALUES(?,?,?)", (code, days, note))
        made.append(code)
    c.commit(); c.close()
    return RedirectResponse("/cards?new=" + ",".join(made[:50]), status_code=303)


@app.post("/cards/{cid}/revoke")
async def card_revoke(request: Request, cid: int):
    c = db.connect()
    c.execute("UPDATE cards SET status='revoked' WHERE id=? AND status='unused'", (cid,))
    c.commit(); c.close()
    return RedirectResponse("/cards", status_code=303)


@app.post("/cards/{cid}/delete")
async def card_delete(request: Request, cid: int):
    c = db.connect()
    c.execute("DELETE FROM cards WHERE id=?", (cid,))
    c.commit(); c.close()
    return RedirectResponse("/cards", status_code=303)


# ---------- 管理：用户 ----------
@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    me = me_of(request)
    if not me["is_admin"]:
        return RedirectResponse("/")
    c = db.connect()
    rows = c.execute("SELECT * FROM users ORDER BY id DESC").fetchall()
    c.close()
    now = _now()
    ulist = [dict(r, expired=bool(r["expire_at"] and r["expire_at"] < now),
                  days_left=_days_left(r["expire_at"])) for r in rows]
    return templates.TemplateResponse(request, "users.html", C(request, users=ulist, me=me))


@app.post("/users/{uid}/toggle")
async def user_toggle(request: Request, uid: int):
    c = db.connect()
    u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if u:
        c.execute("UPDATE users SET status=? WHERE id=?",
                  ("disabled" if u["status"] == "active" else "active", uid))
    c.commit(); c.close()
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/unbind")
async def user_unbind(request: Request, uid: int):
    """解绑设备码：用户下次登录时自动绑定新设备。"""
    c = db.connect()
    c.execute("UPDATE users SET device_code='' WHERE id=?", (uid,))
    c.commit(); c.close()
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/extend")
async def user_extend(request: Request, uid: int, days: str = Form("30")):
    days = max(1, min(3650, int(days or 30)))
    c = db.connect()
    u = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if u:
        base = datetime.now()
        if u["expire_at"] and u["expire_at"] > _now():
            base = datetime.strptime(u["expire_at"], "%Y-%m-%d %H:%M:%S")
        new_exp = (base + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("UPDATE users SET expire_at=?, status='active' WHERE id=?", (new_exp, uid))
    c.commit(); c.close()
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/delete")
async def user_delete(request: Request, uid: int):
    c = db.connect()
    # 级联清理：他的商品 + 商品卡密（订单保留，显示为「未匹配」）
    pids = [r["id"] for r in c.execute("SELECT id FROM products WHERE owner_id=?", (uid,)).fetchall()]
    for pid in pids:
        c.execute("DELETE FROM kamis WHERE product_id=?", (pid,))
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    c.execute("DELETE FROM users WHERE id=?", (uid,))
    c.commit(); c.close()
    return RedirectResponse("/users", status_code=303)


# ---------- 管理：设置 ----------
@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    me = me_of(request)
    if not me["is_admin"]:
        return RedirectResponse("/")
    keys = ["cookie", "app_key", "poll_interval"]
    vals = {k: db.get_setting(k) for k in keys}
    return templates.TemplateResponse(request, "settings.html", C(request, s=vals, me=me))


@app.post("/settings")
async def settings_save(request: Request, cookie: str = Form(""), app_key: str = Form(""),
                        poll_interval: str = Form("60")):
    db.set_setting("cookie", cookie.strip())
    db.set_setting("app_key", app_key.strip())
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


# ---------- 管理：扫码登录（管理员+用户共用，按登录者分 scope） ----------
def _qr_scope(me) -> str:
    return "admin" if me["is_admin"] else "u%d" % me["uid"]


@app.post("/api/qr/start")
async def qr_start(request: Request):
    import qrlogin
    me = me_of(request)
    try:
        r = qrlogin.start(_qr_scope(me))
        return JSONResponse(r)
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/api/qr/poll")
async def qr_poll(request: Request):
    import qrlogin
    me = me_of(request)
    scope = _qr_scope(me)
    try:
        r = qrlogin.poll(scope)
        # 管理员：直接存进全局 settings（用户由前端把 cookie 提交到 /account/cookie）
        if r.get("status") == "confirmed" and r.get("cookie"):
            if me["is_admin"]:
                db.set_setting("cookie", r["cookie"])
                r["cookie"] = ""
        return JSONResponse(r)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)})


# ---------- 用户：我的闲鱼账号 ----------
def _owner_cookie(owner_id: int) -> str:
    if owner_id == 0:
        return db.get_setting("cookie")
    c = db.connect()
    u = c.execute("SELECT xy_cookie FROM users WHERE id=?", (owner_id,)).fetchone()
    c.close()
    return u["xy_cookie"] if u else ""


@app.get("/account", response_class=HTMLResponse)
async def account_page(request: Request):
    me = me_of(request)
    if me["is_admin"]:
        cookie = db.get_setting("cookie")
    else:
        c = db.connect()
        u = c.execute("SELECT xy_cookie FROM users WHERE id=?", (me["uid"],)).fetchone()
        c.close()
        cookie = u["xy_cookie"] if u else ""
    return templates.TemplateResponse(request, "account.html",
                                      C(request, cookie=cookie, me=me))


@app.post("/account/cookie")
async def account_cookie_save(request: Request, cookie: str = Form("")):
    me = me_of(request)
    cookie = cookie.strip()
    if me["is_admin"]:
        db.set_setting("cookie", cookie)
    else:
        c = db.connect()
        c.execute("UPDATE users SET xy_cookie=? WHERE id=?", (cookie, me["uid"]))
        c.commit(); c.close()
    return RedirectResponse("/account", status_code=303)


@app.get("/account/clear")
async def account_clear(request: Request):
    me = me_of(request)
    if me["is_admin"]:
        db.set_setting("cookie", "")
    else:
        c = db.connect()
        c.execute("UPDATE users SET xy_cookie='' WHERE id=?", (me["uid"],))
        c.commit(); c.close()
    return RedirectResponse("/account", status_code=303)


@app.post("/account/test")
async def account_test(request: Request):
    """用当前登录者的 Cookie 拉一页订单验证是否有效。"""
    me = me_of(request)
    cookie = db.get_setting("cookie") if me["is_admin"] else _owner_cookie(me["uid"])
    client = XianyuClient(cookie, db.get_setting("app_key"))
    try:
        resp = client.call("mtop.taobao.idle.trade.orderlist.h5", "1.0",
                           {"pageIndex": 1, "pageSize": 5, "orderStatus": "all"})
        return JSONResponse(resp)
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.get("/account/items")
async def account_items(request: Request):
    """拉当前登录者闲鱼账号「我发布的」商品列表。"""
    me = me_of(request)
    cookie = db.get_setting("cookie") if me["is_admin"] else _owner_cookie(me["uid"])
    try:
        client = XianyuClient(cookie, db.get_setting("app_key"))
        items = client.my_items()
        return JSONResponse({"items": items})
    except Exception as e:
        return JSONResponse({"error": str(e)})


@app.post("/account/items/bind")
async def account_item_bind(request: Request, item_id: str = Form(""), title: str = Form("")):
    """把闲鱼商品绑定为平台的自动发货商品（同商品已绑过就直接跳过去）。"""
    me = me_of(request)
    if not item_id:
        raise HTTPException(400)
    c = db.connect()
    existing = c.execute("SELECT id FROM products WHERE owner_id=? AND item_id=?",
                         (me["uid"], item_id)).fetchone()
    if existing:
        pid = existing["id"]
    else:
        cur = c.execute(
            "INSERT INTO products(title,item_id,keyword,ptype,content,owner_id) "
            "VALUES(?,?,?,?,?,?)",
            (title[:60] or f"商品{item_id}", item_id, "", "kami", "", me["uid"]))
        pid = cur.lastrowid
    c.commit(); c.close()
    return RedirectResponse(f"/products/{pid}/kamis", status_code=303)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8888)