# -*- coding: utf-8 -*-
"""data.db 自动备份到私有 GitHub 仓库（免费持久化方案）。

- 启动时：从仓库拉回 data.db 覆盖本地（仓库没有就跳过，用新库）
- 运行中：每 5 分钟用 sqlite3 backup API 做一致性快照推回仓库
- 关闭前：尽力再推一次

环境变量：
  BACKUP_TOKEN  GitHub token（classic，勾 repo 即可）
  BACKUP_REPO   仓库名，默认 wanfeng3215/xianyu-backup
"""
import asyncio
import base64
import logging
import os
import sqlite3
import tempfile

import httpx

import db

log = logging.getLogger("backup")

REPO = os.environ.get("BACKUP_REPO", "wanfeng3215/xianyu-backup")
TOKEN = os.environ.get("BACKUP_TOKEN", "")
API = f"https://api.github.com/repos/{REPO}/contents/data.db"


def _headers() -> dict:
    return {"Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "xianyu-backup",
            "X-GitHub-Api-Version": "2022-11-28"}


def restore() -> bool:
    """启动时拉回备份覆盖本地库。成功返回 True。"""
    if not TOKEN:
        return False
    try:
        r = httpx.get(API, headers=_headers(), timeout=60)
        if r.status_code != 200:
            log.info("备份仓库还没有 data.db（首次部署）")
            return False
        j = r.json()
        if j.get("encoding") != "base64" or not j.get("content"):
            return False
        blob = base64.b64decode(j["content"])
        tmp = str(db.DB_PATH) + ".restore"
        with open(tmp, "wb") as f:
            f.write(blob)
        # 完整性校验，防止半截文件覆盖好数据
        c = sqlite3.connect(tmp)
        ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        c.close()
        if not ok:
            os.remove(tmp)
            log.warning("备份文件校验失败，保留本地库")
            return False
        os.replace(tmp, db.DB_PATH)
        log.info("已从 GitHub 备份恢复 data.db（%d 字节）", len(blob))
        return True
    except Exception:
        log.exception("恢复备份失败")
        return False


def _snapshot(tmp_path: str):
    """用 sqlite backup API 做一致性快照（不怕 worker 同时在写）。"""
    src = sqlite3.connect(db.DB_PATH)
    dst = sqlite3.connect(tmp_path)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()


def push() -> bool:
    """把当前库快照推到仓库。成功返回 True。"""
    if not TOKEN:
        return False
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        _snapshot(tmp)
        with open(tmp, "rb") as f:
            blob = f.read()
        h = _headers()
        body = {"message": "backup data.db", "content": base64.b64encode(blob).decode()}
        g = httpx.get(API, headers=h, timeout=60)
        if g.status_code == 200:
            body["sha"] = g.json().get("sha")
        r = httpx.put(API, headers=h, json=body, timeout=120)
        if r.status_code in (200, 201):
            log.info("备份推送成功（%d KB）", len(blob) // 1024)
            return True
        log.warning("备份推送失败 HTTP %s: %s", r.status_code, r.text[:200])
    except Exception:
        log.exception("备份推送出错")
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return False


async def run_backup_loop(interval: int = 300):
    while True:
        await asyncio.sleep(interval)
        push()