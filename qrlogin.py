# -*- coding: utf-8 -*-
"""闲鱼扫码登录 — passport.goofish.com 专属流程（闲鱼 App 可扫）。

对照 FishAgent 开源实现：
  1. 拿 _m_h5_tk：h5api.m.goofish.com 的 gaia 接口（appKey 34839810）
  2. GET passport.goofish.com/mini_login.htm → window.viewData.loginFormData → qrParams
  3. GET newlogin/qrcode/generate.do?qrParams → codeContent（闲鱼专属二维码）
  4. POST newlogin/qrcode/query.do → qrCodeStatus 轮询
  5. CONFIRMED → 访问 www.goofish.com/im 完成登录 → 收 Cookie → 种 _m_h5_tk

多会话：_states[scope]，scope = "admin" 或 "u<uid>"。
"""
import base64
import hashlib
import json
import random
import re
import shutil
import threading
import time

import httpx
import segno

PASSPORT = "https://passport.goofish.com"
FACE_CHECK_API = PASSPORT + "/iv/photoVerify/check.do"
APPKEY = "34839810"
GAIA_API = "https://h5api.m.goofish.com/h5/mtop.gaia.nodejs.gaia.idle.data.gw.v2.index.get/1.0/"
VERIFY_TARGET = "https://www.goofish.com/im"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# {scope: {client, qr, started}}
_states = {}


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def _cookie_val(client: httpx.Client, name: str) -> str:
    for c in client.cookies.jar:
        if c.name == name and "goofish" in (c.domain or ""):
            return c.value
    return ""


def _seed_h5tk(client: httpx.Client) -> bool:
    """调 gaia 接口拿到 _m_h5_tk（第一次无 token 调用也会下发 Cookie）。"""
    data = '{"bizScene":"home"}'
    for _ in range(3):
        tk = _cookie_val(client, "_m_h5_tk").split("_")[0]
        t = str(int(time.time() * 1000))
        params = {
            "jsv": "2.7.2", "appKey": APPKEY, "t": t,
            "sign": _md5(f"{tk}&{t}&{APPKEY}&{data}"),
            "v": "1.0", "type": "originaljson", "dataType": "json",
            "timeout": "20000",
            "api": "mtop.gaia.nodejs.gaia.idle.data.gw.v2.index.get", "data": data,
        }
        try:
            client.get(GAIA_API, params=params,
                       headers={"Referer": "https://www.goofish.com/"})
        except Exception:
            pass
        if _cookie_val(client, "_m_h5_tk"):
            return True
    return False


def _passport_headers() -> dict:
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Origin": PASSPORT,
        "Referer": PASSPORT + "/",
    }


def _extract_json(html: str, marker: str) -> dict:
    """从 HTML 里抠 window.viewData = {...} 这种赋值。"""
    i = html.find(marker)
    if i < 0:
        raise ValueError(f"没找到 {marker}")
    start = html.find("{", i)
    depth = 0
    for j in range(start, len(html)):
        if html[j] == "{":
            depth += 1
        elif html[j] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start:j + 1])
    raise ValueError("viewData 括号不闭合")


def _login_params(client: httpx.Client) -> dict:
    params = {
        "lang": "zh_cn", "appName": "xianyu", "appEntrance": "web",
        "styleType": "vertical", "bizParams": "", "notLoadSsoView": "false",
        "notKeepLogin": "false", "isMobile": "false", "qrCodeFirst": "false",
        "stie": "77", "rnd": str(random.random()),
    }
    r = client.get(PASSPORT + "/mini_login.htm", params=params,
                   headers={**_passport_headers(), "Accept": "text/html",
                            "Referer": "https://www.goofish.com/"})
    view = _extract_json(r.text, "window.viewData")
    form = view.get("loginFormData")
    if not form:
        raise ValueError("mini_login 没返回 loginFormData")
    qr = {k: ("" if v is None else str(v)) for k, v in form.items()}
    qr["umidTag"] = "SERVER"
    return qr


def start(scope: str) -> dict:
    """生成二维码。返回 {svg, code_content}。"""
    client = httpx.Client(timeout=20, headers={
        "User-Agent": UA,
        "Referer": "https://www.goofish.com/",
        "Origin": "https://www.goofish.com",
    })
    if not _seed_h5tk(client):
        raise RuntimeError("初始化 _m_h5_tk 失败")
    qr = _login_params(client)
    r = client.get(PASSPORT + "/newlogin/qrcode/generate.do", params=qr,
                   headers=_passport_headers())
    payload = r.json()
    data = (payload.get("content") or {}).get("data") or {}
    if not data.get("codeContent"):
        raise RuntimeError(f"二维码生成失败: {str(payload)[:200]}")
    svg = segno.make(data["codeContent"], error="M").svg_inline(scale=7)
    qr["t"] = str(data.get("t", ""))
    qr["ck"] = str(data.get("ck", ""))
    _states[scope] = {"client": client, "qr": qr, "started": time.time()}
    return {"svg": svg, "code_content": data["codeContent"]}


def poll(scope: str) -> dict:
    """轮询一次。confirmed 时换 Cookie，放在结果 cookie 字段。"""
    st = _states.get(scope)
    if not st:
        return {"status": "idle"}
    client, qr = st["client"], st["qr"]
    if time.time() - st["started"] > 300:
        _states.pop(scope, None)
        return {"status": "expired"}

    # ---- 风控验证走无头浏览器：读线程结果 ----
    if st.get("pw_started"):
        pwst = st.get("pw") or {}
        if pwst.get("cookie"):
            _states.pop(scope, None)
            return {"status": "confirmed", "cookie": pwst["cookie"]}
        if pwst.get("err"):
            _states.pop(scope, None)
            return {"status": "error", "message": "风控验证: " + pwst["err"]}
        if pwst.get("png"):
            return {"status": "face", "png": pwst["png"],
                    "probe": pwst.get("probe", ""),
                    "text": pwst.get("text", ""), "purl": pwst.get("url", "")}
        return {"status": "face", "png": None,
                "stage": pwst.get("stage", "starting"),
                "shots": pwst.get("shots", 0),
                "cap_err": pwst.get("cap_err", "")}

    # ---- 风控人脸验证进行中（纯 HTTP 链）：轮询 check.do ----
    face = st.get("face")
    if face:
        return _face_poll(scope, st)

    form = {**qr, "ua": "", "navlanguage": "zh-CN", "navUserAgent": UA,
            "navPlatform": "web", "isIframe": "true",
            "documentReferer": VERIFY_TARGET, "defaultView": "qrcode"}
    try:
        r = client.post(PASSPORT + "/newlogin/qrcode/query.do", data=form,
                        headers={**_passport_headers(),
                                 "Content-Type": "application/x-www-form-urlencoded"})
        body = r.json()
    except Exception:
        return {"status": "error", "message": "query 返回非 JSON"}
    # CONFIRMED 时 unb 等身份 cookie 在响应的 Set-Cookie 里，手动捞出来
    resp_cookies = {}
    try:
        for c in r.cookies.jar:
            resp_cookies[c.name] = c.value
    except Exception:
        pass
    if body.get("hasError"):
        return {"status": "error", "message": str(body)[:200]}
    d = (body.get("content") or {}).get("data") or {}
    status = d.get("qrCodeStatus", "")
    if status == "CONFIRMED":
        # iframeRedirect=true：平台要求人脸/风控验证，先走验证链拿人脸二维码
        iframe_url = d.get("iframeRedirectUrl")
        if d.get("iframeRedirect") and isinstance(iframe_url, str) and iframe_url.startswith("http"):
            try:
                face = _face_start(client, iframe_url)
                st["face"] = face
                return {"status": "face", "svg": face["svg"]}
            except Exception as e:
                st["face_err"] = str(e)[:200]
            # 纯 HTTP 抠不动（页面是 JS 渲染的）→ 无头浏览器打开验证页
            if not st.get("pw_started"):
                st["pw_started"] = True
                st["pw"] = {"stage": "starting", "png": None, "cookie": None, "err": None}
                _face_browser(scope, st, iframe_url)
                return {"status": "face", "png": None}
        # 把确认响应的 cookie 合并进 client jar（httpx 的 jar 有时收不全）
        for name, val in resp_cookies.items():
            try:
                client.cookies.set(name, val, domain=".goofish.com", path="/")
            except Exception:
                pass
        cookie, dbg = _complete(client, d, resp_cookies)
        _states.pop(scope, None)
        if cookie:
            return {"status": "confirmed", "cookie": cookie}
        face_err = st.get("face_err", "")
        msg = "确认后没换到 Cookie，重试一次。诊断 → " + dbg
        if face_err:
            msg += " | face → " + face_err
        return {"status": "error", "message": msg}
    if status in ("EXPIRED", "CANCELED"):
        _states.pop(scope, None)
        return {"status": "expired"}
    if status in ("SCANED", "SCANNED"):
        return {"status": "scaned"}
    return {"status": "waiting"}


def _jar_debug(client: httpx.Client, resp_cookies: dict, d: dict) -> str:
    names = sorted({c.name for c in client.cookies.jar
                    if any(x in (c.domain or "") for x in ("taobao.com", "goofish.com"))})
    return (f"jar:{','.join(names[:24]) or '(空)'}"
            f" | resp:{','.join(sorted(resp_cookies)) or '(空)'}"
            f" | dkeys:{','.join(sorted(d.keys())[:16])}")


def _capture_qr_png(page):
    """截取验证页上最大的近似正方形 canvas/img/svg（带白边静区）→ data URL。
    找不到就退化为整屏截图。返回 (data_url, 诊断串)。"""
    best = None
    n_c = n_i = n_s = 0
    for h in page.query_selector_all("canvas, img, svg"):
        try:
            tag = (h.evaluate("el => el.tagName") or "").upper()
            if tag == "CANVAS":
                n_c += 1
            elif tag == "IMG":
                n_i += 1
            else:
                n_s += 1
            if not h.is_visible():
                continue
            box = h.bounding_box()
            if not box:
                continue
            w, hh = box["width"], box["height"]
            if w < 80 or hh < 80 or abs(w - hh) / max(w, hh) > 0.25:
                continue
            if best is None or w * hh > best[0]:
                best = (w * hh, box)
        except Exception:
            continue
    info = (f"canv={n_c} img={n_i} svg={n_s}"
            f" url={page.url[:60]}")
    if not best:
        shot = page.screenshot()
        return "data:image/png;base64," + base64.b64encode(shot).decode(), info
    b = best[1]
    vp = page.viewport_size or {"width": 540, "height": 960}
    pad = 16
    x = max(0, b["x"] - pad)
    y = max(0, b["y"] - pad)
    clip = {"x": x, "y": y,
            "width": min(b["width"] + 2 * pad, vp["width"] - x),
            "height": min(b["height"] + 2 * pad, vp["height"] - y)}
    shot = page.screenshot(clip=clip)
    return ("data:image/png;base64," + base64.b64encode(shot).decode(), info)


def _face_browser(scope: str, st: dict, iframe_url: str) -> None:
    """无头 Chromium 打开风控验证页：页面自己渲染人脸码 → 手机刷脸 →
    页面自己写 unb → 线程收 Cookie。轻量内存参数（Render 免费档 512MB）。"""
    def run():
        pwst = st.get("pw") or {}
        browser = ctx = p = None
        try:
            pwst["stage"] = "launching"
            from playwright.sync_api import sync_playwright
            p = sync_playwright().start()
            exe = shutil.which("chromium") or shutil.which("chromium-browser") \
                or "/usr/bin/chromium"
            browser = p.chromium.launch(
                headless=True, executable_path=exe,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                      "--disable-features=IsolateOrigins,site-per-process",
                      "--renderer-process-limit=2", "--disable-extensions",
                      "--disable-background-networking", "--mute-audio",
                      "--js-flags=--max-old-space-size=256", "--lang=zh-CN"])
            pwst["stage"] = "opening"
            ctx = browser.new_context(viewport={"width": 540, "height": 960},
                                      locale="zh-CN", user_agent=UA)
            seed = []
            for c in st["client"].cookies.jar:
                dom = (c.domain or "").lstrip(".")
                if any(x in dom for x in ("taobao.com", "goofish.com")):
                    seed.append({"name": c.name, "value": c.value,
                                 "domain": dom, "path": "/"})
            if seed:
                try:
                    ctx.add_cookies(seed)
                except Exception:
                    pass
            page = ctx.new_page()
            page.goto(iframe_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
            try:
                txt = (page.evaluate("document.body.innerText") or "").strip()
            except Exception:
                txt = ""
            pwst["stage"] = "waiting"
            pwst["text"] = re.sub(r"\s+", " ", txt)[:150]
            pwst["url"] = page.url[:110]
            # 打开后立刻来一帧，别让前端干等
            try:
                png, info = _capture_qr_png(page)
                pwst["png"] = png
                pwst["probe"] = info
            except Exception:
                pass
            deadline = time.time() + 280
            last_shot = 0.0
            shots = 0
            while time.time() < deadline:
                cookies = ctx.cookies()
                if any(c["name"] == "unb" and c["value"] for c in cookies):
                    try:   # 补收 goofish 域会话 cookie
                        probe = ctx.new_page()
                        probe.goto("https://www.goofish.com/im",
                                   wait_until="domcontentloaded", timeout=30000)
                        probe.wait_for_timeout(3000)
                        probe.close()
                    except Exception:
                        pass
                    cookies = ctx.cookies()
                    parts = [f"{c['name']}={c['value']}" for c in cookies
                             if any(x in (c.get("domain") or "")
                                    for x in ("taobao.com", "goofish.com"))]
                    cookie = "; ".join(parts)
                    if "unb" in cookie:
                        pwst["cookie"] = cookie
                    else:
                        pwst["err"] = "unb appeared but jar merge lost it"
                    break
                if time.time() - last_shot > 4:
                    last_shot = time.time()
                    try:
                        png, info = _capture_qr_png(page)
                        pwst["png"] = png
                        pwst["probe"] = info
                        shots += 1
                        pwst["shots"] = shots
                    except Exception as e:
                        pwst["cap_err"] = str(e)[:100]
                time.sleep(1.5)
            else:
                pwst["err"] = "验证页 280 秒内没等到 unb"
        except Exception as e:
            pwst["err"] = f"{type(e).__name__}: {str(e)[:180]}"
        finally:
            try:
                if browser:
                    browser.close()
            except Exception:
                pass
            try:
                if p:
                    p.stop()
            except Exception:
                pass

    threading.Thread(target=run, daemon=True).start()


def _face_start(client: httpx.Client, iframe_url: str) -> dict:
    """风控验证链 步骤1-4：iframe_url → normal_validate → verify_modes →
    identity_verify.htm → 抠出人脸验证二维码内容。返回 {htoken, svg, check_headers}。"""
    r = client.get(iframe_url)          # 302 链自动跟随，cookie2 是身份锚点
    html = r.text
    m = re.search(r"htoken=([A-Za-z0-9_\-]+)", html)
    if not m:
        raise ValueError(f"face@1htoken url={r.url} | {html[:180]}")
    htoken = m.group(1)
    m2 = re.search(
        r'window\.location\.href\s*=\s*"(https://[^"]*?/iv/mini/verify_modes\.htm\?[^"]*)"',
        html)
    if not m2:
        # 宽松一点的备选
        m2 = re.search(r'(https://[^"\'\s]+?/iv/mini/verify_modes\.htm\?[^"\'\s]+)', html)
    if not m2:
        raise ValueError(f"face@2modes htoken={htoken[:12]} | {html[:180]}")
    vm_url = m2.group(1)
    if vm_url.endswith("_umidfg="):
        vm_url += "1"
    r2 = client.get(vm_url)             # 302 落到 identity_verify.htm
    id_html = r2.text
    # 人脸二维码内容：兼容多种页面写法
    face_qr = None
    for pat in (r'new\s+Qrcode\(\{\s*text:\s*"([^"]+)"',
                r"new\s+Qrcode\(\{\s*text:\s*'([^']+)'",
                r'text:\s*"([^"]{20,})"',
                r'faceQr[^:]*:\s*"([^"]+)"',
                r'(https://[^"\'\s]+(?:qrCode|qrcode|face)[^"\'\s]*)'):
        mm = re.search(pat, id_html, re.IGNORECASE)
        if mm:
            face_qr = mm.group(1)
            break
    if not face_qr:
        raise ValueError(f"face@3qr url={r2.url} | {id_html[:200]}")
    svg = segno.make(face_qr, error="M").svg_inline(scale=6)
    check_headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{PASSPORT}/iv/mini/identity_verify.htm?htoken={htoken}",
    }
    return {"htoken": htoken, "svg": svg, "check_headers": check_headers}


def _face_poll(scope: str, st: dict) -> dict:
    """风控验证链 步骤5-6：轮询 check.do；code=3 通过后走 ivCheckLogin 收 Cookie。"""
    client = st["client"]
    face = st["face"]
    if time.time() - st["started"] > 300:
        _states.pop(scope, None)
        return {"status": "expired"}
    try:
        resp = client.get(FACE_CHECK_API, params={"htoken": face["htoken"]},
                          headers=face["check_headers"])
        body = resp.json()
    except Exception:
        return {"status": "face", "svg": face["svg"]}
    content = body.get("content") or {}
    code = str(content.get("code", ""))
    if code == "3":
        # 验证通过 → 走 ivCheckLogin.htm 收登录 Cookie
        iv_url = content.get("url")
        if iv_url:
            try:
                client.get(iv_url, headers=face["check_headers"])
            except Exception:
                pass
        _states.pop(scope, None)
        cookie, dbg = _complete(client, {}, {})
        if cookie:
            return {"status": "confirmed", "cookie": cookie}
        return {"status": "error", "message": "人脸验证通过但没换到 Cookie。诊断 → " + dbg}
    if code == "0":
        return {"status": "face", "svg": face["svg"]}
    return {"status": "error",
            "message": f"人脸验证 check 返回 code={code}: {resp.text[:150]}"}


def _complete(client: httpx.Client, d: dict, resp_cookies: dict):
    """确认扫码后换 Cookie。返回 (cookie, 诊断串)。"""
    # 1) 确认结果里带的跨域种 Cookie 的 URL（对照旧淘宝流程）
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
    for key in ("redirect", "parentRedirect", "iframeRedirect", "redirectUrl"):
        url = d.get(key)
        if isinstance(url, str) and url.startswith("http"):
            try:
                client.get(url, follow_redirects=True)
            except Exception:
                pass
            break
    # 2) 闲鱼 /im 落地（FishAgent 的做法）
    try:
        client.get(VERIFY_TARGET, follow_redirects=True,
                   headers={"User-Agent": UA, "Accept": "text/html",
                            "Referer": "https://www.goofish.com/"})
    except Exception:
        pass
    # 3) 闲鱼首页收齐域 Cookie
    try:
        client.get("https://www.goofish.com/", follow_redirects=True,
                   headers={"User-Agent": UA, "Accept": "text/html"})
    except Exception:
        pass
    # 4) 种 _m_h5_tk
    _seed_h5tk(client)
    # 拼 Cookie 串（unb 可能种在 .taobao.com 域或只在确认响应里，都不限域检查）
    parts = []
    seen = set()
    for c in client.cookies.jar:
        if any(dom in (c.domain or "") for dom in ("taobao.com", "goofish.com")):
            parts.append(f"{c.name}={c.value}")
            seen.add(c.name)
    for name, val in resp_cookies.items():
        if name not in seen:
            parts.append(f"{name}={val}")
    cookie = "; ".join(parts)
    all_names = seen | set(resp_cookies)
    if "_m_h5_tk" not in cookie or "unb" not in all_names:
        return "", _jar_debug(client, resp_cookies, d)
    return cookie, _jar_debug(client, resp_cookies, d)