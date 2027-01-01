# -*- coding: utf-8 -*-
"""SQLite 数据层"""
import os
import sqlite3
from pathlib import Path

# HF Spaces 等平台上 /data 是持久盘，数据库放那里才不会被重启清掉
DB_DIR = Path(os.environ.get("DATA_DIR", str(Path(__file__).resolve().parent)))
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS products (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  title      TEXT NOT NULL DEFAULT '',       -- 商品备注名（自己认的）
  item_id    TEXT NOT NULL DEFAULT '',       -- 闲鱼商品ID（精确匹配，优先）
  keyword    TEXT NOT NULL DEFAULT '',       -- 标题关键词（模糊匹配）
  ptype      TEXT NOT NULL DEFAULT 'kami',   -- kami=卡密 | fixed=固定内容
  content    TEXT NOT NULL DEFAULT '',       -- 固定内容时发的文字
  enabled    INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS kamis (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL,
  code       TEXT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'unused', -- unused | sent
  order_no   TEXT,
  sent_at    TEXT
);
CREATE TABLE IF NOT EXISTS orders (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  order_no     TEXT UNIQUE,
  buyer_nick   TEXT,
  item_title   TEXT,
  price        REAL,
  product_id   INTEGER,
  content_sent TEXT,
  status       TEXT NOT NULL DEFAULT 'new',  -- new | sent | manual | failed
  shipped      INTEGER NOT NULL DEFAULT 0,   -- 闲鱼订单已确认发货
  raw          TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at   TEXT
);
CREATE TABLE IF NOT EXISTS users (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  username    TEXT UNIQUE NOT NULL,
  pass_hash   TEXT NOT NULL,
  device_code TEXT NOT NULL DEFAULT '',      -- 注册时绑定的设备码
  card_code   TEXT NOT NULL DEFAULT '',      -- 注册用的激活卡密
  status      TEXT NOT NULL DEFAULT 'active',-- active | disabled
  expire_at   TEXT,                          -- NULL=永久
  xy_cookie   TEXT NOT NULL DEFAULT '',      -- 用户自己绑定的闲鱼 Cookie
  created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS cards (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  code      TEXT UNIQUE NOT NULL,
  days      INTEGER NOT NULL DEFAULT 0,      -- 0=永久
  note      TEXT NOT NULL DEFAULT '',
  status    TEXT NOT NULL DEFAULT 'unused',  -- unused | used | revoked
  used_by   INTEGER,
  used_at   TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""

def connect():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c

def init():
    c = connect()
    c.executescript(SCHEMA)
    # 老库迁移：products 加 owner_id（0=管理员自己）
    cols = [r["name"] for r in c.execute("PRAGMA table_info(products)").fetchall()]
    if "owner_id" not in cols:
        c.execute("ALTER TABLE products ADD COLUMN owner_id INTEGER NOT NULL DEFAULT 0")
    # 老库迁移：users 加 xy_cookie（用户自己扫码绑定的闲鱼账号）
    ucols = [r["name"] for r in c.execute("PRAGMA table_info(users)").fetchall()]
    if "xy_cookie" not in ucols:
        c.execute("ALTER TABLE users ADD COLUMN xy_cookie TEXT NOT NULL DEFAULT ''")
    # 老库迁移：orders 加 shipped（闲鱼订单是否已确认发货）
    ocols = [r["name"] for r in c.execute("PRAGMA table_info(orders)").fetchall()]
    if "shipped" not in ocols:
        c.execute("ALTER TABLE orders ADD COLUMN shipped INTEGER NOT NULL DEFAULT 0")
    c.commit()
    c.close()

def get_setting(key, default=""):
    c = connect()
    row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    c.close()
    return row["value"] if row is not None else default

def set_setting(key, value):
    c = connect()
    c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, str(value)))
    c.commit()
    c.close()