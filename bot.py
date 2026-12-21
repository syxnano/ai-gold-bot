#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI Gold Bot (XAUUSD) - ไฟล์เดียวจบ ใช้แค่ไลบรารีมาตรฐานของ Python (ไม่ต้องติดตั้งอะไรเพิ่ม)

วิธีทำงาน (ทุก 5 นาทีบน GitHub Actions):
  ดึงราคา -> คำนวณอินดิเคเตอร์ -> โค้ดหาจังหวะ -> ให้ AI ตัดสินใจ -> Risk Guard ตรวจ -> ส่งออเดอร์ -> รายงาน Telegram

คำสั่ง:
  python bot.py            รันหนึ่งรอบ
  python bot.py selftest   ทดสอบตรรกะภายใน (ไม่ต้องใช้เน็ต)

คำเตือน: ไม่มีระบบไหนรับประกันกำไรหรือการไม่ขาดทุนได้ การเทรดทองมีความเสี่ยงสูง
"""
import os
import sys
import json
import math
import time
import sqlite3
import traceback
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone, timedelta

UTC = timezone.utc
BKK = timezone(timedelta(hours=7))

TFS = [("5m", 200), ("1h", 200), ("1d", 200), ("1mn", 60)]
TF_SEC = {"5m": 300, "1h": 3600, "1d": 86400}


# ----------------------------------------------------------------------------
# ตั้งค่า (อ่านจาก GitHub Secrets ผ่าน environment ไม่ต้องแก้โค้ด)
# ----------------------------------------------------------------------------
def env(name, default=None):
    v = os.environ.get(name)
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip()


def env_f(name, default):
    try:
        return float(env(name, default))
    except Exception:
        return float(default)


class Cfg:
    def __init__(self):
        self.mode = (env("MODE", "signal") or "signal").lower()  # signal | demo | live
        self.twelve_key = env("TWELVEDATA_API_KEY")
        self.signal_valid_min = int(env_f("SIGNAL_VALID_MIN", 10))
        self.live_ok = (env("LIVE_CONFIRMED", "") or "").lower() == "yes"
        self.token = env("METAAPI_TOKEN")
        self.account = env("METAAPI_ACCOUNT_ID_LIVE") if self.mode == "live" else env("METAAPI_ACCOUNT_ID_DEMO")
        self.region = env("METAAPI_REGION", "new-york")
        self.symbol = env("SYMBOL", "XAUUSDc")
        self.tg_token = env("TELEGRAM_TOKEN")
        self.tg_chat = env("TELEGRAM_CHAT_ID")
        self.gemini_key = env("GEMINI_API_KEY")
        self.gemini_model = env("GEMINI_MODEL", "gemini-2.0-flash")
        self.groq_key = env("GROQ_API_KEY")
        self.groq_model = env("GROQ_MODEL", "llama-3.3-70b-versatile")
        self.risk_pct = env_f("RISK_PCT", 1.0)
        self.daily_loss_pct = env_f("DAILY_LOSS_PCT", 3.0)
        self.weekly_loss_pct = env_f("WEEKLY_LOSS_PCT", 6.0)
        self.max_open = int(env_f("MAX_OPEN", 1))
        self.min_prob = env_f("MIN_PROB", 0.65)
        self.min_rr = env_f("MIN_RR", 1.5)
        self.max_spread = env_f("MAX_SPREAD", 0.8)
        self.news_window = env_f("NEWS_WINDOW_MIN", 30)
        self.report_mode = (env("REPORT_MODE", "every") or "every").lower()  # every | hourly
        self.close_weekend = (env("CLOSE_BEFORE_WEEKEND", "yes") or "yes").lower() == "yes"
        self.value_per_lot = env_f("VALUE_PER_LOT", 0) or None
        self.db_path = "data/%s.db" % self.mode


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
def http(method, url, headers=None, body=None, timeout=25, retries=2):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"User-Agent": "Mozilla/5.0 (aigoldbot)", "Accept": "application/json"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")[:300]
            last = "HTTP %s: %s" % (e.code, raw)
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # noqa
            last = repr(e)[:300]
        if i < retries:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(last)


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
class TG:
    def __init__(self, token, chat):
        self.token = token
        self.chat = chat
        self.base = "https://api.telegram.org/bot%s" % token if token else None

    def send(self, text):
        print("[TG]", text.replace("\n", " | ")[:300])
        if not self.base or not self.chat:
            return
        for i in range(0, len(text), 3800):
            try:
                http("POST", self.base + "/sendMessage",
                     body={"chat_id": self.chat, "text": text[i:i + 3800]}, retries=1)
            except Exception as e:
                print("ส่ง Telegram ไม่สำเร็จ:", str(e)[:200])

    def updates(self, offset):
        j = http("GET", self.base + "/getUpdates?timeout=0&offset=%d" % offset, retries=1)
        return j.get("result", [])


# ----------------------------------------------------------------------------
# MetaApi (เชื่อม MT5 ของ Exness)
# ----------------------------------------------------------------------------
class Meta:
    def __init__(self, token, account, region, symbol):
        self.h = {"auth-token": token}
        root = "https://mt-client-api-v1.%s.agiliumtrade.ai/users/current/accounts/%s" % (region, account)
        mroot = "https://mt-market-data-client-api-v1.%s.agiliumtrade.ai/users/current/accounts/%s" % (region, account)
        self.c = root
        self.m = mroot
        self.symbol = symbol
        self.sq = urllib.parse.quote(symbol, safe="")

    def _get(self, url):
        return http("GET", url, self.h, timeout=30)

    def account(self):
        return self._get(self.c + "/account-information")

    def positions(self):
        r = self._get(self.c + "/positions")
        return r if isinstance(r, list) else r.get("positions", [])

    def price(self):
        return self._get(self.c + "/symbols/%s/current-price" % self.sq)

    def spec(self):
        return self._get(self.c + "/symbols/%s/specification" % self.sq)

    def candles(self, tf, limit):
        url = self.m + "/historical-market-data/symbols/%s/timeframes/%s/candles?limit=%d" % (self.sq, tf, limit)
        r = self._get(url)
        out = r if isinstance(r, list) else r.get("candles", [])
        out = [c for c in out if c and "close" in c]
        out.sort(key=lambda c: c["time"])
        return out

    def trade(self, body):
        # ห้าม retry ตอนส่งออเดอร์ กันเปิดซ้ำ
        return http("POST", self.c + "/trade", self.h, body, timeout=30, retries=0)

    def deals_for_position(self, pid):
        r = self._get(self.c + "/history-deals/position/%s" % pid)
        return r if isinstance(r, list) else r.get("deals", [])


TRADE_OK = ("TRADE_RETCODE_DONE", "TRADE_RETCODE_PLACED", "TRADE_RETCODE_DONE_PARTIAL")


# ----------------------------------------------------------------------------
# ฐานข้อมูล SQLite
# ----------------------------------------------------------------------------
class DB:
    def __init__(self, path):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.con = sqlite3.connect(path)
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
        CREATE TABLE IF NOT EXISTS candles(tf TEXT,t TEXT,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(tf,t));
        CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, action TEXT,
            prob REAL, style TEXT, price REAL, entry REAL, sl REAL, tp REAL, reasoning TEXT, feeling TEXT, note TEXT);
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT, pos_id TEXT, ts_open TEXT, side TEXT,
            lots REAL, entry REAL, sl0 REAL, sl REAL, tp REAL, style TEXT, prob REAL, reasoning TEXT, status TEXT,
            ts_close TEXT, profit REAL, close_reason TEXT);
        CREATE TABLE IF NOT EXISTS chat(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, role TEXT, text TEXT);
        CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT);
        """)
        self.con.commit()

    def sget(self, k, d=None):
        r = self.con.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return r["v"] if r else d

    def sset(self, k, v):
        self.con.execute("INSERT OR REPLACE INTO state(k,v) VALUES(?,?)", (k, str(v)))
        self.con.commit()

    def save_candles(self, tf, cs):
        rows = [(tf, c["time"], c["open"], c["high"], c["low"], c["close"], c.get("tickVolume", 0)) for c in cs]
        self.con.executemany("INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?)", rows)
        self.con.commit()

    def load_candles(self, tf, limit):
        rows = self.con.execute("SELECT t,o,h,l,c,v FROM candles WHERE tf=? ORDER BY t DESC LIMIT ?", (tf, limit)).fetchall()
        return [{"time": r["t"], "open": r["o"], "high": r["h"], "low": r["l"], "close": r["c"], "tickVolume": r["v"]}
                for r in reversed(rows)]

    def prune(self):
        now = datetime.now(UTC)
        lim = {"5m": 30, "1h": 400, "1d": 4000, "1mn": 9000}
        for tf, days in lim.items():
            cut = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
            self.con.execute("DELETE FROM candles WHERE tf=? AND t<?", (tf, cut))
        self.con.commit()

    def add_decision(self, kind, action, now, price=None, prob=None, style=None, entry=None, sl=None, tp=None,
                     reasoning="", feeling="", note=""):
        self.con.execute(
            "INSERT INTO decisions(ts,kind,action,prob,style,price,entry,sl,tp,reasoning,feeling,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(), kind, action, prob, style, price, entry, sl, tp, reasoning, feeling, note))
        self.con.commit()

    def last_decisions(self, n=5, kinds=None):
        if kinds:
            q = "SELECT * FROM decisions WHERE kind IN (%s) ORDER BY id DESC LIMIT ?" % ",".join("?" * len(kinds))
            return self.con.execute(q, tuple(kinds) + (n,)).fetchall()
        return self.con.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (n,)).fetchall()

    def add_trade(self, **k):
        cols = ",".join(k.keys())
        self.con.execute("INSERT INTO trades(%s) VALUES(%s)" % (cols, ",".join("?" * len(k))), tuple(k.values()))
        self.con.commit()

    def open_trades(self):
        return self.con.execute("SELECT * FROM trades WHERE status='open'").fetchall()

    def close_trade(self, pos_id, ts, profit, reason):
        self.con.execute("UPDATE trades SET status='closed', ts_close=?, profit=?, close_reason=? WHERE pos_id=? AND status='open'",
                         (ts, profit, reason, str(pos_id)))
        self.con.commit()

    def update_trade_sl(self, pos_id, sl):
        self.con.execute("UPDATE trades SET sl=? WHERE pos_id=? AND status='open'", (sl, str(pos_id)))
        self.con.commit()

    def chat_add(self, role, text):
        self.con.execute("INSERT INTO chat(ts,role,text) VALUES(?,?,?)", (datetime.now(UTC).isoformat(), role, text[:2000]))
        self.con.commit()

    def closed_trades(self, since_iso=None):
        if since_iso:
            return self.con.execute("SELECT * FROM trades WHERE status='closed' AND ts_close>=?", (since_iso,)).fetchall()
        return self.con.execute("SELECT * FROM trades WHERE status='closed'").fetchall()

    def close(self):
        try:
            self.con.commit()
            self.con.close()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# อินดิเคเตอร์ (คำนวณเองทั้งหมด)
# ----------------------------------------------------------------------------
def ema(vals, n):
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    k = 2.0 / (n + 1)
    e = sum(vals[:n]) / n
    out[n - 1] = e
    for i in range(n, len(vals)):
        e = vals[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def atr(h, l, c, n=14):
    if len(c) < n + 1:
        return None
    trs = []
    for i in range(1, len(c)):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def macd_hist(closes):
    e12, e26 = ema(closes, 12), ema(closes, 26)
    line = [a - b for a, b in zip(e12, e26) if a is not None and b is not None]
    if len(line) < 12:
        return None, None
    sig = ema(line, 9)
    hist = [x - s for x, s in zip(line, sig) if s is not None]
    if len(hist) < 2:
        return None, None
    return hist[-1], hist[-2]


def analyze(cs):
    n = len(cs)
    if n < 30:
        return None
    o = [c["open"] for c in cs]
    h = [c["high"] for c in cs]
    l = [c["low"] for c in cs]
    c = [x["close"] for x in cs]
    e20 = ema(c, 20)[-1]
    e50 = ema(c, 50)[-1] if n >= 50 else None
    e200 = ema(c, 200)[-1] if n >= 200 else None
    ref = e50 if e50 is not None else e20
    if c[-1] > ref and e20 >= ref:
        trend = "UP"
    elif c[-1] < ref and e20 <= ref:
        trend = "DOWN"
    else:
        trend = "SIDE"
    mh, mp = macd_hist(c)
    r = lambda x: None if x is None else round(x, 2)
    return {
        "close": r(c[-1]), "ema20": r(e20), "ema50": r(e50), "ema200": r(e200),
        "rsi": r(rsi(c)), "atr": r(atr(h, l, c)), "macd_hist": r(mh), "macd_prev": r(mp),
        "trend": trend, "high20": r(max(h[-20:])), "low20": r(min(l[-20:])),
        "last": [[r(o[i]), r(h[i]), r(l[i]), r(c[i])] for i in range(-6, 0)],
    }


def find_setup(a, use_d1=True):
    """โค้ดหาจังหวะเข้าที่ 'น่าสนใจ' (AI เป็นคนตัดสินขั้นสุดท้าย และกลับทิศไม่ได้)"""
    m5, h1, d1 = a.get("5m"), a.get("1h"), a.get("1d")
    if not m5 or not h1:
        return None, "ข้อมูลราคาไม่พอวิเคราะห์"
    t = h1["trend"]
    if t == "SIDE":
        return None, "กราฟ 1 ชม. ไซด์เวย์ ยังไม่มีทิศทางชัด รอก่อน"
    if use_d1 and d1 and d1["trend"] not in ("SIDE", t):
        return None, "กราฟ 1 วัน (%s) สวนกับ 1 ชม. (%s) เสี่ยงเกินไป" % (d1["trend"], t)
    side = "BUY" if t == "UP" else "SELL"
    if m5["atr"] is None or m5["rsi"] is None or m5["macd_hist"] is None:
        return None, "อินดิเคเตอร์ 5 นาทียังไม่พร้อม"
    dist = abs(m5["close"] - m5["ema20"])
    if dist > 0.8 * m5["atr"]:
        return None, "เทรนด์ 1 ชม. %s แต่ราคายังห่าง EMA20 (5 นาที) %.2f รอให้ย่อ/เด้งก่อน ไม่ไล่ราคา" % (t, dist)
    rs = m5["rsi"]
    if side == "BUY" and not (35 <= rs <= 62):
        return None, "เทรนด์ขึ้น แต่ RSI 5 นาที %.0f ไม่อยู่โซนเหมาะสม" % rs
    if side == "SELL" and not (38 <= rs <= 65):
        return None, "เทรนด์ลง แต่ RSI 5 นาที %.0f ไม่อยู่โซนเหมาะสม" % rs
    if side == "BUY" and not (m5["macd_hist"] > m5["macd_prev"]):
        return None, "เทรนด์ขึ้น แต่โมเมนตัม 5 นาทียังไม่กลับมาเป็นขาขึ้น"
    if side == "SELL" and not (m5["macd_hist"] < m5["macd_prev"]):
        return None, "เทรนด์ลง แต่โมเมนตัม 5 นาทียังไม่กลับมาเป็นขาลง"
    return side, "เทรนด์ 1 ชม. %s ราคาย่อใกล้ EMA20 5 นาที RSI %.0f โมเมนตัมกลับทิศทางเดิม" % (t, rs)


# ----------------------------------------------------------------------------
# ตลาด / ข่าว
# ----------------------------------------------------------------------------
def market_state(now):
    """คืน (เปิดเทรดได้ไหม, คำอธิบาย) เวลา UTC แบบระวังไว้ก่อน"""
    wd = now.weekday()  # จันทร์=0
    mins = now.hour * 60 + now.minute
    if wd == 5:
        return False, "ตลาดทองปิด (วันเสาร์)"
    if wd == 6 and mins < 23 * 60 + 5:
        return False, "ตลาดทองยังไม่เปิด (วันอาทิตย์)"
    if wd == 4 and mins >= 20 * 60 + 55:
        return False, "ใกล้ตลาดปิดสัปดาห์ (ศุกร์ดึก)"
    if 20 * 60 + 55 <= mins < 23 * 60 + 5:
        return False, "ช่วงพักตลาดรายวัน/สเปรดกว้าง"
    if mins < 7 * 60:
        s = "เอเชีย"
    elif mins < 12 * 60:
        s = "ลอนดอน"
    elif mins < 16 * 60:
        s = "ลอนดอน+นิวยอร์ก (ผันผวนสุด)"
    else:
        s = "นิวยอร์ก"
    return True, "ช่วง" + s


def news_block(db, now, window_min):
    """คืนชื่อข่าวแรง USD ที่อยู่ใกล้เวลานี้ ถ้ามี ไม่มี = None"""
    try:
        ts = float(db.sget("news_ts", "0"))
        if time.time() - ts > 6 * 3600:
            data = http("GET", "https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=15, retries=1)
            db.sset("news_cache", json.dumps(data))
            db.sset("news_ts", str(time.time()))
    except Exception as e:
        print("ดึงปฏิทินข่าวไม่สำเร็จ:", str(e)[:120])
    try:
        data = json.loads(db.sget("news_cache", "[]"))
        for e in data:
            if e.get("country") == "USD" and e.get("impact") == "High":
                dt = datetime.fromisoformat(e["date"]).astimezone(UTC)
                if abs((now - dt).total_seconds()) <= window_min * 60:
                    return e.get("title", "ข่าวแรง")
    except Exception as e:
        print("อ่านข่าวไม่ได้:", str(e)[:120])
    return None


# ----------------------------------------------------------------------------
# ล็อต + Risk Guard (โค้ดตายตัว AI ข้ามไม่ได้)
# ----------------------------------------------------------------------------
def per_lot_value(cfg, spec, currency):
    """เงินในสกุลบัญชี ที่กำไร/ขาดทุนต่อราคาขยับ 1.00 ต่อ 1 ล็อต"""
    if cfg.value_per_lot:
        return cfg.value_per_lot
    cs = float(spec.get("contractSize", 100))
    factor = 100.0 if str(currency).upper() in ("USC", "USD_CENT", "CENT") else 1.0
    return cs * factor


def calc_lots(equity, risk_pct, sl_dist, spec, per_lot):
    step = float(spec.get("volumeStep", 0.01) or 0.01)
    vmin = float(spec.get("minVolume", 0.01) or 0.01)
    vmax = float(spec.get("maxVolume", 100) or 100)
    per1 = sl_dist * per_lot
    raw = (equity * risk_pct / 100.0) / per1
    lots = math.floor(raw / step + 1e-9) * step
    if lots < vmin:
        lots = vmin
    lots = round(min(lots, vmax), 4)
    actual = lots * per1 / equity * 100.0
    return lots, actual


def risk_guard(cfg, dec, bid, ask, equity, spec, per_lot, open_count, ctx):
    """คืน (ผ่านไหม, เหตุผล, ล็อต, %เสี่ยงจริง)"""
    if dec.get("action") not in ("BUY", "SELL"):
        return False, "AI เลือกไม่เข้า", 0, 0
    if ctx.get("paused"):
        return False, "ถูกสั่งหยุดด้วย /stop", 0, 0
    if not ctx.get("fresh", True):
        return False, "ข้อมูลราคาไม่สด", 0, 0
    if not ctx.get("market_ok", True):
        return False, "ตลาดไม่พร้อม: " + str(ctx.get("market_note", "")), 0, 0
    if ctx.get("news"):
        return False, "ใกล้ข่าวแรง: " + str(ctx["news"]), 0, 0
    if ctx.get("daily_loss", 0) >= cfg.daily_loss_pct:
        return False, "ขาดทุนวันนี้ถึงเพดาน %.1f%% หยุดเทรดทั้งวัน" % cfg.daily_loss_pct, 0, 0
    if ctx.get("weekly_loss", 0) >= cfg.weekly_loss_pct:
        return False, "ขาดทุนสัปดาห์นี้ถึงเพดาน %.1f%% หยุดเทรดทั้งสัปดาห์" % cfg.weekly_loss_pct, 0, 0
    if (ask - bid) > cfg.max_spread:
        return False, "สเปรดกว้าง %.2f (เพดาน %.2f)" % (ask - bid, cfg.max_spread), 0, 0
    if open_count >= cfg.max_open:
        return False, "มีไม้เปิดครบ %d ไม้แล้ว" % cfg.max_open, 0, 0
    sl, tp = dec.get("sl"), dec.get("tp")
    if sl is None or tp is None:
        return False, "ไม่มี SL/TP ห้ามส่งออเดอร์", 0, 0
    if equity is None or equity <= 0:
        return False, "อ่านยอดบัญชีไม่ได้", 0, 0
    if dec["action"] == "BUY":
        entry, risk, reward = ask, ask - sl, tp - ask
    else:
        entry, risk, reward = bid, sl - bid, bid - tp
    if risk <= 0 or reward <= 0:
        return False, "SL/TP อยู่ผิดฝั่งของราคา", 0, 0
    if reward / risk < cfg.min_rr:
        return False, "RR %.2f ต่ำกว่า %.2f" % (reward / risk, cfg.min_rr), 0, 0
    if dec.get("prob", 0) < cfg.min_prob:
        return False, "ความน่าจะเป็น %.0f%% ต่ำกว่าเกณฑ์ %.0f%%" % (dec.get("prob", 0) * 100, cfg.min_prob * 100), 0, 0
    lots, actual = calc_lots(equity, cfg.risk_pct, risk, spec, per_lot)
    if actual > cfg.risk_pct * 1.001:
        return False, "ล็อตต่ำสุด %.2f เสี่ยง %.1f%% ของพอร์ต เกินเพดาน %.1f%% จึงข้ามไม้นี้" % (lots, actual, cfg.risk_pct), lots, actual
    return True, "ผ่านทุกด่าน", lots, actual


# ----------------------------------------------------------------------------
# AI (Gemini หลัก, Groq สำรอง)
# ----------------------------------------------------------------------------
def call_gemini(cfg, prompt, json_mode):
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % cfg.gemini_model
    gc = {"temperature": 0.2 if json_mode else 0.6}
    if json_mode:
        gc["responseMimeType"] = "application/json"
    j = http("POST", url, {"x-goog-api-key": cfg.gemini_key},
             {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gc}, timeout=45, retries=1)
    return j["candidates"][0]["content"]["parts"][0]["text"]


def call_groq(cfg, prompt, json_mode):
    body = {"model": cfg.groq_model, "temperature": 0.2 if json_mode else 0.6,
            "messages": [{"role": "user", "content": prompt}]}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    j = http("POST", "https://api.groq.com/openai/v1/chat/completions",
             {"Authorization": "Bearer " + cfg.groq_key}, body, timeout=45, retries=1)
    return j["choices"][0]["message"]["content"]


def ask_ai(cfg, prompt, json_mode=True):
    errs = []
    if cfg.gemini_key:
        try:
            return call_gemini(cfg, prompt, json_mode), "gemini"
        except Exception as e:
            errs.append("gemini: " + str(e)[:150])
    if cfg.groq_key:
        try:
            return call_groq(cfg, prompt, json_mode), "groq"
        except Exception as e:
            errs.append("groq: " + str(e)[:150])
    raise RuntimeError("AI ใช้ไม่ได้ทุกตัว (%s)" % "; ".join(errs) if errs else "ยังไม่ได้ใส่ API key ของ AI")


def parse_json(text):
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < 0:
        raise ValueError("ไม่พบ JSON")
    return json.loads(t[i:j + 1])


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def validate_ai(obj, setup_side, bid, ask, atr5, atr1h, cfg):
    """ตรวจคำตอบ AI คืน dec เสมอ (action อาจถูกบังคับเป็น WAIT พร้อม reject)"""
    dec = {"action": "WAIT", "prob": 0.0, "style": "intraday", "entry": None, "sl": None, "tp": None,
           "reasoning": "", "feeling": "", "risks": "", "reject": ""}
    if not isinstance(obj, dict):
        dec["reject"] = "คำตอบ AI ผิดรูปแบบ"
        return dec
    dec["reasoning"] = str(obj.get("reasoning", ""))[:900]
    dec["feeling"] = str(obj.get("feeling", ""))[:300]
    dec["risks"] = str(obj.get("risks", ""))[:300]
    p = _num(obj.get("probability", obj.get("confidence")))
    if p is not None:
        dec["prob"] = max(0.0, min(1.0, p / 100.0 if p > 1 else p))
    st = str(obj.get("timeframe_style", "intraday")).lower()
    dec["style"] = st if st in ("scalp", "intraday", "swing", "position") else "intraday"
    act = str(obj.get("action", "WAIT")).upper()
    if act not in ("BUY", "SELL", "WAIT"):
        dec["reject"] = "action ไม่ถูกต้อง"
        return dec
    if act == "WAIT":
        return dec
    if act != setup_side:
        dec["reject"] = "AI ต้องการ %s สวนกับจังหวะที่โค้ดเจอ (%s) ไม่อนุญาตให้กลับทิศ" % (act, setup_side)
        return dec
    sl, tp, en = _num(obj.get("sl")), _num(obj.get("tp")), _num(obj.get("entry"))
    if sl is None or tp is None:
        dec["reject"] = "AI ไม่ได้ให้ SL/TP"
        return dec
    price = ask if act == "BUY" else bid
    if (act == "BUY" and not (sl < price < tp)) or (act == "SELL" and not (tp < price < sl)):
        dec["reject"] = "SL/TP ของ AI อยู่ผิดฝั่งของราคา"
        return dec
    sl_dist = abs(price - sl)
    if atr5 and sl_dist < 1.0 * atr5:
        dec["reject"] = "SL ใกล้เกินไป (%.2f < 1 ATR ของ 5 นาที %.2f) โดนสะบัดง่าย" % (sl_dist, atr5)
        return dec
    if atr1h and sl_dist > 2.5 * atr1h:
        dec["reject"] = "SL ไกลเกินไป (%.2f > 2.5 ATR ของ 1 ชม.)" % sl_dist
        return dec
    if en is not None and atr5 and abs(en - price) > 1.0 * atr5:
        dec["reject"] = "ราคาเข้าที่ AI คิดไว้ห่างจากราคาตลาดมาก"
        return dec
    dec.update({"action": act, "sl": sl, "tp": tp, "entry": en if en is not None else price})
    return dec


def build_prompt(side, why, a, bid, ask, sess, news_note, acct_line, open_count, recent):
    data = {"price": {"bid": bid, "ask": ask, "spread": round(ask - bid, 2)}, "session": sess, "news": news_note,
            "account": acct_line, "open_positions": open_count, "timeframes": a, "recent_decisions": recent}
    return (
        "คุณคือเทรดเดอร์ทองคำ XAUUSD ที่ระวังเงินต้นมาก เน้นกำไรน้อยแต่แน่นอน ไม่ชอบไล่ราคา และยอมไม่เข้าไม้ถ้าไม่สวยจริง\n"
        "โค้ดตรวจพบจังหวะ %s (เหตุผลของโค้ด: %s)\n"
        "หน้าที่ของคุณ: วิเคราะห์ 4 กรอบเวลา (5m, 1h, 1d, 1mn) แล้วตัดสินว่า 'เข้า %s จริง' หรือ 'WAIT' (ห้ามกลับทิศ)\n"
        "ข้อมูล (แท่งเทียน last = [open,high,low,close] ล่าสุดอยู่ท้ายสุด):\n%s\n\n"
        "กติกา:\n"
        "- probability = โอกาสที่ราคาไปถึง TP ก่อนโดน SL ตามความเห็นจริงของคุณ (0 ถึง 1) ตอบตรงไปตรงมา ไม่มั่นใจให้ WAIT\n"
        "- SL วางตามโครงสร้างราคา (เหนือ/ใต้ swing หรือแนวรับต้าน) ห่างอย่างน้อย 1 ATR ของ 5 นาที และไม่เกิน 2.5 ATR ของ 1 ชม.\n"
        "- TP ต้องให้ risk:reward อย่างน้อย %.1f\n"
        "- timeframe_style: scalp (ไม่กี่ชม.), intraday (ภายในวัน), swing (หลายวัน), position (หลายสัปดาห์ ใช้เมื่อทั้ง 4 กรอบเห็นตรงกันมากเท่านั้น)\n"
        "- reasoning และ feeling เขียนเป็นภาษาไทยสั้นๆ กระชับ (feeling = ความรู้สึก/ความมั่นใจของคุณต่อไม้นี้ เหมือนเทรดเดอร์คนหนึ่ง)\n\n"
        "ตอบเป็น JSON เท่านั้น รูปแบบ:\n"
        '{"action":"BUY|SELL|WAIT","probability":0.0,"timeframe_style":"scalp|intraday|swing|position",'
        '"entry":0.0,"sl":0.0,"tp":0.0,"reasoning":"...","feeling":"...","risks":"..."}'
        % (side, why, side, json.dumps(data, ensure_ascii=False), CFG_MIN_RR[0])
    )


CFG_MIN_RR = [1.5]


# ----------------------------------------------------------------------------
# เครื่องมือช่วย
# ----------------------------------------------------------------------------
def hhmm(now):
    return now.astimezone(BKK).strftime("%H:%M")


def pos_side(p):
    return "BUY" if "BUY" in str(p.get("type", "")) else "SELL"


def close_position(meta, pid):
    return meta.trade({"actionType": "POSITION_CLOSE_ID", "positionId": str(pid)})


def sync_closed(db, meta, tg, positions, now):
    live_ids = {str(p.get("id")) for p in positions}
    for t in db.open_trades():
        if str(t["pos_id"]) in live_ids:
            continue
        profit, reason = 0.0, "ปิดแล้ว"
        try:
            deals = meta.deals_for_position(t["pos_id"])
            profit = sum(float(d.get("profit", 0) or 0) + float(d.get("commission", 0) or 0) + float(d.get("swap", 0) or 0)
                         for d in deals)
            for d in deals:
                rs = str(d.get("reason", ""))
                if "SL" in rs:
                    reason = "ชน SL"
                elif "TP" in rs:
                    reason = "ถึง TP"
                elif "CLIENT" in rs or "EXPERT" in rs:
                    reason = "บอทสั่งปิด"
        except Exception as e:
            print("ดึงดีลไม่ได้:", str(e)[:150])
        db.close_trade(t["pos_id"], now.isoformat(), profit, reason)
        icon = "✅" if profit > 0 else ("➖" if profit == 0 else "❌")
        tg.send("[%s] %s ปิดไม้ %s %s | %s | กำไร/ขาดทุน %+.2f" % (hhmm(now), icon, t["side"], t["lots"], reason, profit))


def manage_positions(db, meta, tg, positions, a1h, bid, ask, now):
    """เลื่อน SL ตามกำไร: ถึง 1R -> ย้ายมาเหนือจุดคุ้มทุน, swing/position ถึง 2R -> ไล่ตาม 1.5 ATR(1 ชม.)"""
    atr1h = a1h["atr"] if a1h else None
    for p in positions:
        t = None
        for row in db.open_trades():
            if str(row["pos_id"]) == str(p.get("id")):
                t = row
        if not t:
            continue
        entry = float(t["entry"])
        R = abs(entry - float(t["sl0"]))
        if R <= 0:
            continue
        side = t["side"]
        price = bid if side == "BUY" else ask
        gain = (price - entry) if side == "BUY" else (entry - price)
        cur_sl = float(p.get("stopLoss") or t["sl"] or 0)
        new_sl = None
        if gain >= 1.0 * R:
            be = entry + 0.1 * R if side == "BUY" else entry - 0.1 * R
            new_sl = be
        if gain >= 2.0 * R and t["style"] in ("swing", "position") and atr1h:
            tr = price - 1.5 * atr1h if side == "BUY" else price + 1.5 * atr1h
            if new_sl is None or (side == "BUY" and tr > new_sl) or (side == "SELL" and tr < new_sl):
                new_sl = tr
        if new_sl is None:
            continue
        better = (side == "BUY" and new_sl > cur_sl + 0.05) or (side == "SELL" and (cur_sl == 0 or new_sl < cur_sl - 0.05))
        room = (price - new_sl) >= 0.2 * R if side == "BUY" else (new_sl - price) >= 0.2 * R
        if better and room:
            body = {"actionType": "POSITION_MODIFY", "positionId": str(p.get("id")), "stopLoss": round(new_sl, 2)}
            if p.get("takeProfit"):
                body["takeProfit"] = p["takeProfit"]
            try:
                res = meta.trade(body)
                if res.get("stringCode") in TRADE_OK:
                    db.update_trade_sl(p.get("id"), new_sl)
                    tg.send("[%s] 🛡️ เลื่อน SL ไม้ %s เป็น %.2f (กำไรลอยตัว %.2f = %.1fR) ล็อกกำไรไว้" % (hhmm(now), side, new_sl, gain, gain / R))
            except Exception as e:
                print("เลื่อน SL ไม่ได้:", str(e)[:150])


def baseline_loss(db, equity, balance, now):
    dk = now.strftime("%Y-%m-%d")
    iso = now.isocalendar()
    wk = "%d-%02d" % (iso[0], iso[1])
    if db.sget("day_key") != dk:
        db.sset("day_key", dk)
        db.sset("day_bal", balance)
    if db.sget("week_key") != wk:
        db.sset("week_key", wk)
        db.sset("week_bal", balance)
    d0, w0 = float(db.sget("day_bal", balance)), float(db.sget("week_bal", balance))
    dl = max(0.0, (d0 - equity) / d0 * 100) if d0 > 0 else 0.0
    wl = max(0.0, (w0 - equity) / w0 * 100) if w0 > 0 else 0.0
    return dl, wl


class Reporter:
    def __init__(self, cfg, db, tg):
        self.cfg, self.db, self.tg = cfg, db, tg

    def important(self, text):
        self.tg.send(text)

    def idle(self, now, text):
        if self.cfg.report_mode == "every":
            self.tg.send(text)
            return
        last = float(self.db.sget("last_idle_report", "0"))
        if time.time() - last >= 3600:
            self.db.sset("last_idle_report", str(time.time()))
            self.tg.send("🕐 สรุปรายชั่วโมง\n" + text)


# ----------------------------------------------------------------------------
# แชท Telegram
# ----------------------------------------------------------------------------
HELP = ("คำสั่ง:\n/status สถานะพอร์ต\n/why เหตุผลการตัดสินใจล่าสุด\n/stats สถิติ\n/stop หยุดเปิดไม้ใหม่\n"
        "/resume เปิดใหม่\n/closeall ปิดทุกไม้ (ต้อง /yes ยืนยัน)\n\nหรือพิมพ์คุยปกติได้เลย เช่น 'ทำไมไม้เมื่อวานแพ้' "
        "(บอทตอบรอบละครั้ง อาจช้าได้ถึง ~5 นาที)")


def status_text(cfg, db, meta, now):
    if meta is None:
        return paper_status(cfg, db)
    a = meta.account()
    pos = [p for p in meta.positions() if p.get("symbol") == cfg.symbol]
    lines = ["โหมด: %s | สัญลักษณ์: %s" % (cfg.mode.upper(), cfg.symbol),
             "Balance %.2f | Equity %.2f %s" % (float(a["balance"]), float(a["equity"]), a.get("currency", ""))]
    dl, wl = baseline_loss(db, float(a["equity"]), float(a["balance"]), now)
    lines.append("ขาดทุนวันนี้ %.2f%% / สัปดาห์ %.2f%% | หยุดเทรด: %s" % (dl, wl, "ใช่" if db.sget("paused") == "1" else "ไม่"))
    if pos:
        for p in pos:
            lines.append("ไม้เปิด: %s %s @ %s SL %s TP %s P/L %+.2f" % (
                pos_side(p), p.get("volume"), p.get("openPrice"), p.get("stopLoss"), p.get("takeProfit"), float(p.get("profit", 0))))
    else:
        lines.append("ไม่มีไม้เปิด")
    return "\n".join(lines)


def stats_text(db, mode="demo"):
    rows = db.closed_trades()
    if not rows:
        return "ยังไม่มีไม้ที่ปิดแล้ว"
    if mode == "signal":
        rs = [(r["profit"] or 0) / abs(r["entry"] - r["sl0"]) for r in rows if abs(r["entry"] - r["sl0"]) > 0]
        wins = [x for x in rs if x > 0]
        return "สัญญาณที่ปิดแล้ว %d | ชนะ %d (%.0f%%) | รวม %+.1fR | เฉลี่ย %+.2fR ต่อไม้ (1R = ระยะ SL)" % (
            len(rs), len(wins), len(wins) / max(len(rs), 1) * 100, sum(rs), sum(rs) / max(len(rs), 1))
    wins = [r for r in rows if (r["profit"] or 0) > 0]
    tot = sum(r["profit"] or 0 for r in rows)
    return "ไม้ที่ปิดแล้ว %d | ชนะ %d (%.0f%%) | กำไรสุทธิ %+.2f | เฉลี่ยต่อไม้ %+.2f" % (
        len(rows), len(wins), len(wins) / len(rows) * 100, tot, tot / len(rows))


def why_text(db):
    rows = db.last_decisions(1)
    if not rows:
        return "ยังไม่มีการตัดสินใจ"
    r = rows[0]
    s = "[%s] %s (%s)" % (r["ts"][11:16] + " UTC", r["action"], r["kind"])
    if r["prob"]:
        s += " ความน่าจะเป็น %.0f%%" % (r["prob"] * 100)
    if r["reasoning"]:
        s += "\nเหตุผล: " + r["reasoning"]
    if r["feeling"]:
        s += "\nความรู้สึก: " + r["feeling"]
    if r["note"]:
        s += "\nหมายเหตุ: " + r["note"]
    return s


def chat_answer(cfg, db, meta, text, now):
    try:
        ctx = status_text(cfg, db, meta, now)
    except Exception:
        ctx = "(อ่านสถานะพอร์ตไม่ได้)"
    decs = "\n".join("- %s %s %s %s" % (d["ts"][5:16], d["action"], d["kind"], (d["reasoning"] or d["note"] or "")[:150])
                     for d in db.last_decisions(6))
    trades = "\n".join("- %s %s ผล %+.2f (%s) เหตุผลเข้า: %s" % (t["ts_open"][5:16], t["side"], t["profit"] or 0, t["close_reason"], (t["reasoning"] or "")[:120])
                       for t in db.closed_trades()[-5:])
    prompt = ("คุณคือ AI เทรดเดอร์ทองคำของผู้ใช้ ตอบเป็นภาษาไทย สั้น กระชับ ตรงไปตรงมา ไม่ต้องรับประกันกำไร\n"
              "ข้อมูลล่าสุดของคุณ:\n%s\nการตัดสินใจล่าสุด:\n%s\nไม้ที่ปิดล่าสุด:\n%s\n\nผู้ใช้ถามว่า: %s" % (ctx, decs, trades, text))
    ans, who = ask_ai(cfg, prompt, json_mode=False)
    return ans.strip()


def handle_telegram(cfg, db, tg, meta, now):
    off = int(db.sget("tg_offset", "0"))
    try:
        ups = tg.updates(off)
    except Exception as e:
        print("อ่าน Telegram ไม่ได้:", str(e)[:150])
        return
    chats = 0
    for u in ups:
        off = max(off, u["update_id"] + 1)
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != str(cfg.tg_chat):
            continue
        text = (m.get("text") or "").strip()
        if not text:
            continue
        db.chat_add("user", text)
        cmd = text.split()[0].lower().split("@")[0]
        try:
            if cmd in ("/start", "/help"):
                reply = HELP
            elif cmd == "/status":
                reply = status_text(cfg, db, meta, now)
            elif cmd == "/why":
                reply = why_text(db)
            elif cmd == "/stats":
                reply = stats_text(db, cfg.mode)
            elif cmd == "/stop":
                db.sset("paused", "1")
                reply = "⏸️ หยุดเปิดไม้ใหม่แล้ว (ไม้ที่เปิดอยู่ยังมี SL/TP คุมอยู่) พิมพ์ /resume เพื่อเริ่มใหม่"
            elif cmd == "/resume":
                db.sset("paused", "0")
                reply = "▶️ กลับมาเทรดต่อแล้ว"
            elif cmd in ("/closeall", "/yes") and meta is None:
                reply = "โหมดสัญญาณไม่มีไม้จริงให้บอทปิด ไม้ที่คุณเข้าเองให้ปิดในแอป MT5 (บอทจะแจ้งเมื่อไม้ที่แนะนำถึง SL/TP)"
            elif cmd == "/closeall":
                db.sset("pending_closeall", str(time.time()))
                reply = "⚠️ จะปิดทุกไม้ทันที พิมพ์ /yes ภายใน 10 นาทีเพื่อยืนยัน"
            elif cmd == "/yes":
                ts = float(db.sget("pending_closeall", "0"))
                if time.time() - ts <= 600:
                    db.sset("pending_closeall", "0")
                    n = 0
                    for p in [p for p in meta.positions() if p.get("symbol") == cfg.symbol]:
                        res = close_position(meta, p.get("id"))
                        n += 1 if res.get("stringCode") in TRADE_OK else 0
                    reply = "ปิดไม้แล้ว %d ไม้" % n
                else:
                    reply = "ไม่มีคำสั่งรอยืนยัน"
            else:
                if chats >= 3:
                    reply = "วันนี้ตอบเยอะแล้วในรอบนี้ ถามใหม่ในรอบถัดไปนะ"
                else:
                    chats += 1
                    reply = chat_answer(cfg, db, meta, text, now)
        except Exception as e:
            reply = "ทำไม่สำเร็จ: " + str(e)[:200]
        db.chat_add("bot", reply)
        tg.send(reply)
    db.sset("tg_offset", off)


# ----------------------------------------------------------------------------
# รอบเทรดหลัก
# ----------------------------------------------------------------------------
def fetch_all(db, meta, now):
    out, bad = {}, []
    for tf, lim in TFS:
        try:
            cs = meta.candles(tf, lim)
            db.save_candles(tf, cs)
            if tf in TF_SEC and cs:
                last_t = datetime.fromisoformat(cs[-1]["time"].replace("Z", "+00:00"))
                if (now - last_t).total_seconds() < TF_SEC[tf]:
                    cs = cs[:-1]  # ตัดแท่งที่ยังไม่ปิด
            out[tf] = cs
        except Exception as e:
            bad.append("%s: %s" % (tf, str(e)[:80]))
            out[tf] = []
    return out, bad


def cycle(cfg, db, tg, meta, now):
    rep = Reporter(cfg, db, tg)
    acct = meta.account()
    equity, balance = float(acct["equity"]), float(acct["balance"])
    currency = acct.get("currency", "USD")
    positions = [p for p in meta.positions() if p.get("symbol") == cfg.symbol]
    sync_closed(db, meta, tg, positions, now)
    daily_loss, weekly_loss = baseline_loss(db, equity, balance, now)
    wd, mins = now.weekday(), now.hour * 60 + now.minute

    # ปิดก่อนสุดสัปดาห์ (กันช่องว่างราคา)
    if cfg.close_weekend and wd == 4 and mins >= 20 * 60 + 30 and positions:
        n = 0
        for p in positions:
            try:
                res = close_position(meta, p.get("id"))
                n += 1 if res.get("stringCode") in TRADE_OK else 0
            except Exception as e:
                print("ปิดไม่ได้:", str(e)[:150])
        rep.important("[%s] 🛑 ใกล้ปิดตลาดสุดสัปดาห์ ปิดไม้ %d ไม้เพื่อเลี่ยงความเสี่ยงราคากระโดด" % (hhmm(now), n))
        return

    market_ok, sess = market_state(now)
    if not market_ok:
        db.add_decision("idle", "WAIT", now, note=sess)
        rep.idle(now, "[%s] 😴 ไม่เข้า | %s" % (hhmm(now), sess))
        return

    pr = meta.price()
    bid, ask = float(pr["bid"]), float(pr["ask"])
    mid = (bid + ask) / 2
    spread = ask - bid
    spec = meta.spec()
    per_lot = per_lot_value(cfg, spec, currency)
    cs, bad = fetch_all(db, meta, now)
    a = {tf: analyze(cs[tf]) for tf in cs if cs[tf]}
    fresh = True
    if cs.get("5m"):
        lt = datetime.fromisoformat(cs["5m"][-1]["time"].replace("Z", "+00:00"))
        fresh = (now - lt).total_seconds() <= 20 * 60
    else:
        fresh = False
    if bad:
        print("ดึงข้อมูลไม่ครบ:", bad)

    if positions:
        manage_positions(db, meta, tg, positions, a.get("1h"), bid, ask, now)

    paused = db.sget("paused") == "1"
    news = news_block(db, now, cfg.news_window)
    blocks = []
    if paused:
        blocks.append("ถูกสั่งหยุดด้วย /stop")
    if not fresh:
        blocks.append("ข้อมูลราคาไม่สด/ดึงไม่ครบ")
    if news:
        blocks.append("ใกล้ข่าวแรง: %s" % news)
    if spread > cfg.max_spread:
        blocks.append("สเปรดกว้าง %.2f" % spread)
    if daily_loss >= cfg.daily_loss_pct:
        blocks.append("ขาดทุนวันนี้ถึงเพดาน")
    if weekly_loss >= cfg.weekly_loss_pct:
        blocks.append("ขาดทุนสัปดาห์นี้ถึงเพดาน")

    if len(positions) >= cfg.max_open:
        p = positions[0]
        rep.idle(now, "[%s] 📌 ถือไม้ %s อยู่ | ทอง %.2f | กำไรลอยตัว %+.2f | SL %s TP %s" % (
            hhmm(now), pos_side(p), mid, float(p.get("profit", 0)), p.get("stopLoss"), p.get("takeProfit")))
        return

    side, why = find_setup(a)
    if not side:
        db.add_decision("idle", "WAIT", now, price=mid, note=why)
        msg = "[%s] 🔍 ไม่เข้า | ทอง %.2f | %s" % (hhmm(now), mid, why)
        if blocks:
            msg += "\n(ข้อจำกัดตอนนี้: %s)" % ", ".join(blocks)
        rep.idle(now, msg)
        return

    if blocks:
        db.add_decision("blocked", "WAIT", now, price=mid, note=", ".join(blocks))
        rep.idle(now, "[%s] ⛔ เจอจังหวะ %s แต่ไม่เข้า | ทอง %.2f | %s" % (hhmm(now), side, mid, ", ".join(blocks)))
        return

    # ประเมินความเสี่ยงล็อตต่ำสุดก่อนเรียก AI (ประหยัดโควต้า)
    a5 = a["5m"]["atr"]
    a1h = a["1h"]["atr"] if a.get("1h") else None
    est_sl = max(1.0 * a5, 3 * spread)
    _, est_risk = calc_lots(equity, cfg.risk_pct, est_sl, spec, per_lot)
    if est_risk > cfg.risk_pct * 1.001:
        note = "ล็อตต่ำสุดเสี่ยงประมาณ %.1f%% ของพอร์ตแม้ SL แคบสุด (เพดาน %.1f%%) ข้ามไม้นี้" % (est_risk, cfg.risk_pct)
        db.add_decision("skip", "WAIT", now, price=mid, note=note)
        rep.idle(now, "[%s] 🛡️ เจอจังหวะ %s แต่ไม่เข้า | ทอง %.2f | %s" % (hhmm(now), side, mid, note))
        return

    # กันเรียก AI ซ้ำถ้าเพิ่งถามไป
    last_ai = float(db.sget("last_ai_ts", "0"))
    if time.time() - last_ai < 15 * 60 and db.sget("last_ai_side") == side and db.sget("last_ai_action") == "WAIT":
        rep.idle(now, "[%s] 🤔 ไม่เข้า | ทอง %.2f | เพิ่งให้ AI ดู %s ไปแล้วและตอบ WAIT รอสัญญาณที่เปลี่ยนไปก่อน" % (hhmm(now), mid, side))
        return

    CFG_MIN_RR[0] = cfg.min_rr
    acct_line = "equity %.2f %s" % (equity, currency)
    recent = [{"t": d["ts"][11:16], "action": d["action"], "note": (d["reasoning"] or d["note"] or "")[:100]}
              for d in db.last_decisions(3)]
    prompt = build_prompt(side, why, a, bid, ask, sess, "ไม่มีข่าวแรงใกล้ๆ", acct_line, len(positions), recent)
    try:
        text, who = ask_ai(cfg, prompt, True)
        obj = parse_json(text)
    except Exception as e:
        note = "AI ใช้ไม่ได้/ตอบผิดรูปแบบ จึงไม่เดา ไม่เข้า (%s)" % str(e)[:120]
        db.add_decision("ai_error", "WAIT", now, price=mid, note=note)
        rep.idle(now, "[%s] ⚠️ เจอจังหวะ %s แต่ไม่เข้า | %s" % (hhmm(now), side, note))
        return

    dec = validate_ai(obj, side, bid, ask, a5, a1h, cfg)
    db.sset("last_ai_ts", time.time())
    db.sset("last_ai_side", side)
    db.sset("last_ai_action", dec["action"])
    ctx = {"paused": paused, "fresh": fresh, "market_ok": market_ok, "market_note": sess, "news": news,
           "daily_loss": daily_loss, "weekly_loss": weekly_loss}
    ok, reason, lots, risk_actual = risk_guard(cfg, dec, bid, ask, equity, spec, per_lot, len(positions), ctx)

    if not ok:
        why_no = dec["reject"] or reason
        db.add_decision("ai_wait" if dec["action"] == "WAIT" else "guard", "WAIT", now, price=mid, prob=dec["prob"],
                        style=dec["style"], reasoning=dec["reasoning"], feeling=dec["feeling"], note=why_no)
        msg = "[%s] 🤔 ไม่เข้า (%s) | ทอง %.2f | %s" % (hhmm(now), who, mid, why_no)
        if dec["reasoning"]:
            msg += "\nAI คิดว่า: %s" % dec["reasoning"]
        if dec["feeling"]:
            msg += "\nรู้สึก: %s" % dec["feeling"]
        rep.idle(now, msg)
        return

    digits = int(spec.get("digits", 2) or 2)
    body = {"actionType": "ORDER_TYPE_BUY" if dec["action"] == "BUY" else "ORDER_TYPE_SELL", "symbol": cfg.symbol,
            "volume": lots, "stopLoss": round(dec["sl"], digits), "takeProfit": round(dec["tp"], digits), "comment": "AIBOT"}
    try:
        res = meta.trade(body)
    except Exception as e:
        rep.important("[%s] ❌ ส่งออเดอร์ไม่สำเร็จ: %s" % (hhmm(now), str(e)[:200]))
        db.add_decision("order_fail", "WAIT", now, price=mid, note=str(e)[:200])
        return
    if res.get("stringCode") not in TRADE_OK:
        rep.important("[%s] ❌ โบรกเกอร์ปฏิเสธออเดอร์: %s %s" % (hhmm(now), res.get("stringCode"), res.get("message", "")))
        db.add_decision("order_fail", "WAIT", now, price=mid, note=str(res)[:200])
        return

    pid = res.get("positionId") or res.get("orderId")
    entry_px = ask if dec["action"] == "BUY" else bid
    try:
        for p in meta.positions():
            if str(p.get("id")) == str(pid):
                entry_px = float(p.get("openPrice", entry_px))
    except Exception:
        pass
    db.add_trade(pos_id=str(pid), ts_open=now.isoformat(), side=dec["action"], lots=lots, entry=entry_px,
                 sl0=dec["sl"], sl=dec["sl"], tp=dec["tp"], style=dec["style"], prob=dec["prob"],
                 reasoning=dec["reasoning"], status="open")
    db.add_decision("entry", dec["action"], now, price=mid, prob=dec["prob"], style=dec["style"], entry=entry_px,
                    sl=dec["sl"], tp=dec["tp"], reasoning=dec["reasoning"], feeling=dec["feeling"])
    risk_d = abs(entry_px - dec["sl"])
    rep.important(
        "[%s] 🚀 เข้า %s %s ล็อต (%s) @ %.2f\nSL %.2f | TP %.2f | RR %.1f | เสี่ยง %.2f%% ของพอร์ต\n"
        "ความน่าจะเป็น %.0f%% | สไตล์ %s\nเหตุผล: %s\nรู้สึกตอนเข้า: %s\nความเสี่ยง: %s" % (
            hhmm(now), dec["action"], lots, who, entry_px, dec["sl"], dec["tp"],
            abs(dec["tp"] - entry_px) / risk_d if risk_d else 0, risk_actual, dec["prob"] * 100, dec["style"],
            dec["reasoning"], dec["feeling"], dec["risks"]))


# ----------------------------------------------------------------------------
# โหมดสัญญาณ (signal): ฟรี ไม่ต้องใช้โบรกเกอร์/MetaApi
# ดึงราคาจากฟีดฟรี -> AI วิเคราะห์ -> ส่งข้อความบอกจุดเข้า/SL/TP/เวลา -> บอททำไม้จำลองเพื่อวัดผล
# ----------------------------------------------------------------------------
TD_MAP = {"5m": "5min", "1h": "1h", "1d": "1day", "1mn": "1month"}
YF_MAP = {"5m": ("5m", "5d"), "1h": ("60m", "3mo"), "1d": ("1d", "2y"), "1mn": ("1mo", "10y")}
PAPER_SPEC = {"minVolume": 0.01, "volumeStep": 0.01, "maxVolume": 100, "contractSize": 100, "digits": 2}


def _pt(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


class Feed:
    """ฟีดราคาทองฟรี: Twelve Data (XAU/USD สปอต แนะนำ) ถ้าไม่มีคีย์ใช้ Yahoo (XAUUSD=X) สำรอง"""

    def __init__(self, key):
        self.key = key

    def candles(self, tf, limit):
        return self._td(tf, limit) if self.key else self._yf(tf, limit)

    def _td(self, tf, limit):
        url = ("https://api.twelvedata.com/time_series?symbol=XAU%%2FUSD&interval=%s&outputsize=%d&timezone=UTC&apikey=%s"
               % (TD_MAP[tf], limit, self.key))
        j = http("GET", url, timeout=30, retries=1)
        if isinstance(j, dict) and j.get("status") == "error":
            raise RuntimeError("TwelveData: " + str(j.get("message"))[:150])
        out = []
        for v in j.get("values", []):
            d = v["datetime"]
            if len(d) == 10:
                d += " 00:00:00"
            out.append({"time": d.replace(" ", "T") + "Z", "open": float(v["open"]), "high": float(v["high"]),
                        "low": float(v["low"]), "close": float(v["close"]), "tickVolume": 0})
        out.sort(key=lambda c: c["time"])
        return out

    def _yf(self, tf, limit):
        iv, rg = YF_MAP[tf]
        url = "https://query1.finance.yahoo.com/v8/finance/chart/XAUUSD%%3DX?interval=%s&range=%s" % (iv, rg)
        j = http("GET", url, timeout=30, retries=1)
        r = j["chart"]["result"][0]
        q = r["indicators"]["quote"][0]
        out = []
        for i, t in enumerate(r.get("timestamp") or []):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None in (o, h, l, c):
                continue
            out.append({"time": datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "open": o, "high": h, "low": l, "close": c, "tickVolume": 0})
        return out[-limit:]


def fetch_feed(db, feed, now):
    """5 นาทีดึงใหม่ทุกรอบ กรอบใหญ่ใช้ข้อมูลเก็บไว้ใน DB (ประหยัดโควต้าฟีดฟรี)"""
    ages = {"5m": 0, "1h": 1800, "1d": 6 * 3600, "1mn": 24 * 3600}
    out, bad, price = {}, [], None
    for tf, lim in TFS:
        cs = []
        try:
            last = float(db.sget("fts_" + tf, "0"))
            cached = db.load_candles(tf, lim)
            if time.time() - last >= ages[tf] or len(cached) < 30:
                cs = feed.candles(tf, lim)
                if cs:
                    db.save_candles(tf, cs)
                    db.sset("fts_" + tf, str(time.time()))
            else:
                cs = cached
        except Exception as e:
            bad.append("%s: %s" % (tf, str(e)[:100]))
            cs = db.load_candles(tf, lim) if tf != "5m" else []
        if tf == "5m" and cs:
            price = float(cs[-1]["close"])
        if tf in TF_SEC and cs:
            if (now - _pt(cs[-1]["time"])).total_seconds() < TF_SEC[tf]:
                cs = cs[:-1]  # ตัดแท่งที่ยังไม่ปิด
        out[tf] = cs
    return out, bad, price


def entry_plan(side, price, entry, atr5, style, valid_min):
    """วางแผนการเข้า: ราคาตลาดสูงสุดที่ยังเข้าได้, เวลาหมดอายุ, ออเดอร์รอ (limit/stop) ถ้ามี"""
    a = atr5 or 1.0
    chase = round(price + 0.3 * a, 2) if side == "BUY" else round(price - 0.3 * a, 2)
    vm = valid_min if style in ("scalp", "intraday") else valid_min * 3
    pending = None
    if entry is not None:
        if side == "BUY":
            if entry < price - 0.1 * a:
                pending = ("Buy Limit", entry)
            elif entry > price + 0.1 * a:
                pending = ("Buy Stop", entry)
        else:
            if entry > price + 0.1 * a:
                pending = ("Sell Limit", entry)
            elif entry < price - 0.1 * a:
                pending = ("Sell Stop", entry)
    return {"chase": chase, "valid_min": vm, "pending": pending}


def format_signal(now, dec, price, plan, risk_pct):
    side = dec["action"]
    until = now + timedelta(minutes=plan["valid_min"])
    sl_d, tp_d = abs(price - dec["sl"]), abs(dec["tp"] - price)
    L = ["[%s] 🔔 สัญญาณ %s %s ทอง XAUUSD | ความน่าจะเป็น %.0f%% | สไตล์ %s" % (
            hhmm(now), side, "⬆️" if side == "BUY" else "⬇️", dec["prob"] * 100, dec["style"]),
         "ราคาตอนนี้ (ฟีด) %.2f" % price,
         "▶️ เข้าตลาดทันที ได้ถ้าราคายัง%s %.2f และต้องเข้าก่อน %s น. (เวลาไทย)" % (
             "ไม่เกิน" if side == "BUY" else "ไม่ต่ำกว่า", plan["chase"], hhmm(until))]
    if plan["pending"]:
        name, px = plan["pending"]
        L.append("⏳ หรือตั้งออเดอร์รอ %s ที่ %.2f (ใส่ Expiration ไม่เกิน %s น.)" % (name, px, hhmm(until)))
    L += ["🛑 SL %.2f (ห่างจากราคาเข้า %.2f$)" % (dec["sl"], sl_d),
          "🎯 TP %.2f (ห่าง %.2f$ | RR %.1f)" % (dec["tp"], tp_d, tp_d / sl_d if sl_d else 0),
          "❗ เลยเวลา หรือราคาหลุดโซนข้างบน = ข้ามไม้นี้ ห้ามไล่ราคา",
          "ราคา Exness อาจต่างจากฟีดเล็กน้อย: ให้ยึดระยะห่าง SL/TP จากราคาที่คุณเข้าจริง",
          "💡 ล็อต: เลือกให้โดน SL แล้วเสียไม่เกิน %.1f%% ของพอร์ต ถ้าล็อตต่ำสุดยังเสี่ยงเกินให้ข้ามไม้" % risk_pct]
    if dec["reasoning"]:
        L.append("เหตุผล: " + dec["reasoning"])
    if dec["feeling"]:
        L.append("รู้สึกตอนเข้า: " + dec["feeling"])
    if dec["risks"]:
        L.append("ความเสี่ยง: " + dec["risks"])
    L.append("ผมจะแจ้งให้เลื่อน SL เมื่อกำไรถึง 1R และแจ้งเมื่อไม้นี้ถึง SL/TP")
    return "\n".join(L)


def sim_paper(db, send, cs5, a1h, now):
    """จำลองไม้ที่แจ้งสัญญาณไว้ด้วยแท่ง 5 นาที (ถ้า SL กับ TP ถูกแตะในแท่งเดียวกัน ถือว่า SL ก่อน)"""
    atr1h = a1h["atr"] if a1h else None
    for t in db.open_trades():
        pid = str(t["pos_id"])
        if not pid.startswith("P"):
            continue
        side, entry, sl0 = t["side"], float(t["entry"]), float(t["sl0"])
        sl, tp = float(t["sl"]), float(t["tp"])
        R = abs(entry - sl0)
        t_open = _pt(t["ts_open"])
        last = db.sget("sim_" + pid)
        last_dt = _pt(last) if last else None
        px, reason = None, ""
        for c in cs5:
            st = _pt(c["time"])
            if st < t_open or (last_dt and st <= last_dt):
                continue
            hi, lo = c["high"], c["low"]
            if (side == "BUY" and lo <= sl) or (side == "SELL" and hi >= sl):
                px = sl
                reason = "ชน SL" if abs(sl - sl0) < 1e-9 else "ชน SL ที่เลื่อนแล้ว (ล็อกกำไร)"
                break
            if (side == "BUY" and hi >= tp) or (side == "SELL" and lo <= tp):
                px, reason = tp, "ถึง TP"
                break
            gain = (hi - entry) if side == "BUY" else (entry - lo)
            new_sl = None
            if R > 0 and gain >= R:
                new_sl = entry + 0.1 * R if side == "BUY" else entry - 0.1 * R
            if R > 0 and gain >= 2 * R and t["style"] in ("swing", "position") and atr1h:
                tr = hi - 1.5 * atr1h if side == "BUY" else lo + 1.5 * atr1h
                if new_sl is None or (side == "BUY" and tr > new_sl) or (side == "SELL" and tr < new_sl):
                    new_sl = tr
            if new_sl is not None and ((side == "BUY" and new_sl > sl + 0.05) or (side == "SELL" and new_sl < sl - 0.05)):
                sl = new_sl
                db.update_trade_sl(pid, sl)
                send("[%s] 🛡️ ไม้ %s ที่แจ้งไว้: กำไรถึง %.1fR แล้ว ให้เลื่อน SL เป็น %.2f (ล็อกกำไรไว้)" % (
                    hhmm(now), side, gain / R, sl))
            db.sset("sim_" + pid, c["time"])
        if px is None and cs5 and (now - t_open) > timedelta(days=5):
            px, reason = float(cs5[-1]["close"]), "หมดเวลาถือ 5 วัน"
        if px is not None:
            profit = (px - entry) if side == "BUY" else (entry - px)
            db.close_trade(pid, now.isoformat(), profit, reason)
            r_mult = profit / R if R else 0
            send("[%s] %s ไม้ %s ที่แจ้งไว้ปิดแล้ว: %s @ %.2f | %+.2f$ (%+.1fR)\nถ้าคุณถือไม้นี้อยู่และ SL/TP ตั้งไว้ถูก มันควรปิดเองแล้ว เช็กในแอป MT5" % (
                hhmm(now), "✅" if profit > 0 else ("➖" if profit == 0 else "❌"), side, reason, px, profit, r_mult))


def paper_status(cfg, db):
    lines = ["โหมด: สัญญาณ (ฟรี ไม่ส่งออเดอร์จริง) | หยุดแจ้งสัญญาณ: %s" % ("ใช่" if db.sget("paused") == "1" else "ไม่")]
    for t in db.open_trades():
        lines.append("ไม้ที่แจ้งไว้ยังเปิด: %s เข้า %.2f SL %.2f TP %.2f (%s)" % (
            t["side"], t["entry"], t["sl"], t["tp"], t["style"]))
    if not db.open_trades():
        lines.append("ไม่มีไม้ที่แจ้งไว้ค้างอยู่")
    lines.append(stats_text(db, "signal"))
    return "\n".join(lines)


def cycle_signal(cfg, db, tg, feed, now):
    rep = Reporter(cfg, db, tg)
    market_ok, sess = market_state(now)
    if not market_ok:
        db.add_decision("idle", "WAIT", now, note=sess)
        rep.idle(now, "[%s] 😴 ไม่เข้า | %s" % (hhmm(now), sess))
        return
    cs, bad, price = fetch_feed(db, feed, now)
    if bad:
        print("ดึงข้อมูลไม่ครบ:", bad)
    a = {tf: analyze(cs[tf]) for tf in cs if cs[tf]}
    fresh = False
    if cs.get("5m") and price is not None:
        fresh = (now - _pt(cs["5m"][-1]["time"])).total_seconds() <= 20 * 60
    if not fresh:
        note = "ข้อมูลราคาไม่สด/ดึงฟีดไม่ได้ จึงไม่วิเคราะห์ " + "; ".join(bad)[:150]
        db.add_decision("idle", "WAIT", now, note=note)
        rep.idle(now, "[%s] ⚠️ ไม่เข้า | %s" % (hhmm(now), note))
        return

    sim_paper(db, tg.send, cs["5m"], a.get("1h"), now)
    open_tr = db.open_trades()

    def sum_r(rows):
        return sum((r["profit"] or 0) / abs(r["entry"] - r["sl0"]) for r in rows if abs(r["entry"] - r["sl0"]) > 0)

    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_loss = max(0.0, -sum_r(db.closed_trades(day0.isoformat()))) * cfg.risk_pct
    weekly_loss = max(0.0, -sum_r(db.closed_trades((day0 - timedelta(days=now.weekday())).isoformat()))) * cfg.risk_pct
    paused = db.sget("paused") == "1"
    news = news_block(db, now, cfg.news_window)
    blocks = []
    if paused:
        blocks.append("ถูกสั่งหยุดด้วย /stop")
    if news:
        blocks.append("ใกล้ข่าวแรง: %s" % news)
    if daily_loss >= cfg.daily_loss_pct:
        blocks.append("ไม้ที่แจ้งไว้แพ้สะสมวันนี้ถึงเพดาน หยุดแจ้งสัญญาณทั้งวัน")
    if weekly_loss >= cfg.weekly_loss_pct:
        blocks.append("แพ้สะสมสัปดาห์นี้ถึงเพดาน หยุดแจ้งสัญญาณทั้งสัปดาห์")

    if len(open_tr) >= cfg.max_open:
        t = open_tr[0]
        gain = (price - t["entry"]) if t["side"] == "BUY" else (t["entry"] - price)
        rep.idle(now, "[%s] 📌 รอผลไม้ %s ที่แจ้งไว้ | ทอง %.2f | ตอนนี้ %+.2f$ จากจุดเข้า | SL %.2f TP %.2f" % (
            hhmm(now), t["side"], price, gain, t["sl"], t["tp"]))
        return

    side, why = find_setup(a)
    if not side:
        db.add_decision("idle", "WAIT", now, price=price, note=why)
        msg = "[%s] 🔍 ไม่เข้า | ทอง %.2f | %s" % (hhmm(now), price, why)
        if blocks:
            msg += "\n(ข้อจำกัดตอนนี้: %s)" % ", ".join(blocks)
        rep.idle(now, msg)
        return
    if blocks:
        db.add_decision("blocked", "WAIT", now, price=price, note=", ".join(blocks))
        rep.idle(now, "[%s] ⛔ เจอจังหวะ %s แต่ไม่แจ้งเข้า | ทอง %.2f | %s" % (hhmm(now), side, price, ", ".join(blocks)))
        return

    last_ai = float(db.sget("last_ai_ts", "0"))
    if time.time() - last_ai < 15 * 60 and db.sget("last_ai_side") == side and db.sget("last_ai_action") == "WAIT":
        rep.idle(now, "[%s] 🤔 ไม่เข้า | ทอง %.2f | เพิ่งให้ AI ดู %s ไปแล้วและตอบ WAIT รอสัญญาณที่เปลี่ยนไปก่อน" % (hhmm(now), price, side))
        return

    CFG_MIN_RR[0] = cfg.min_rr
    a5 = a["5m"]["atr"]
    a1h = a["1h"]["atr"] if a.get("1h") else None
    recent = [{"t": d["ts"][11:16], "action": d["action"], "note": (d["reasoning"] or d["note"] or "")[:100]}
              for d in db.last_decisions(3)]
    prompt = build_prompt(side, why, a, price, price, sess, "ไม่มีข่าวแรงใกล้ๆ", "โหมดสัญญาณ (ผู้ใช้เข้าไม้เอง)", 0, recent)
    try:
        text, who = ask_ai(cfg, prompt, True)
        obj = parse_json(text)
    except Exception as e:
        note = "AI ใช้ไม่ได้/ตอบผิดรูปแบบ จึงไม่เดา ไม่เข้า (%s)" % str(e)[:120]
        db.add_decision("ai_error", "WAIT", now, price=price, note=note)
        rep.idle(now, "[%s] ⚠️ เจอจังหวะ %s แต่ไม่แจ้งเข้า | %s" % (hhmm(now), side, note))
        return

    dec = validate_ai(obj, side, price, price, a5, a1h, cfg)
    db.sset("last_ai_ts", time.time())
    db.sset("last_ai_side", side)
    db.sset("last_ai_action", dec["action"])
    ctx = {"paused": paused, "fresh": True, "market_ok": True, "market_note": sess, "news": news,
           "daily_loss": daily_loss, "weekly_loss": weekly_loss}
    ok, reason, _, _ = risk_guard(cfg, dec, price, price, 1000000.0, PAPER_SPEC, 100.0, len(open_tr), ctx)
    if not ok:
        why_no = dec["reject"] or reason
        db.add_decision("ai_wait" if dec["action"] == "WAIT" else "guard", "WAIT", now, price=price, prob=dec["prob"],
                        style=dec["style"], reasoning=dec["reasoning"], feeling=dec["feeling"], note=why_no)
        msg = "[%s] 🤔 ไม่เข้า (%s) | ทอง %.2f | %s" % (hhmm(now), who, price, why_no)
        if dec["reasoning"]:
            msg += "\nAI คิดว่า: %s" % dec["reasoning"]
        if dec["feeling"]:
            msg += "\nรู้สึก: %s" % dec["feeling"]
        rep.idle(now, msg)
        return

    plan = entry_plan(dec["action"], price, dec["entry"], a5, dec["style"], cfg.signal_valid_min)
    db.add_trade(pos_id="P%d" % int(time.time()), ts_open=now.isoformat(), side=dec["action"], lots=0.01, entry=price,
                 sl0=dec["sl"], sl=dec["sl"], tp=dec["tp"], style=dec["style"], prob=dec["prob"],
                 reasoning=dec["reasoning"], status="open")
    db.add_decision("entry", dec["action"], now, price=price, prob=dec["prob"], style=dec["style"], entry=price,
                    sl=dec["sl"], tp=dec["tp"], reasoning=dec["reasoning"], feeling=dec["feeling"])
    tg.send(format_signal(now, dec, price, plan, cfg.risk_pct))


def check_signal(cfg, db, tg, feed, now):
    L = ["✅ ทดสอบระบบ (โหมดสัญญาณ ฟรี ไม่ส่งออเดอร์จริง)"]
    try:
        c = feed.candles("5m", 5)
        L.append("ฟีดราคา (%s) ใช้ได้ | ล่าสุด %.2f เวลา %s UTC" % (
            "Twelve Data" if feed.key else "Yahoo สำรอง", c[-1]["close"], c[-1]["time"][11:16]))
        if not feed.key:
            L.append("💡 แนะนำใส่ TWELVEDATA_API_KEY (ฟรี) ราคาสปอตแม่นกว่า Yahoo")
    except Exception as e:
        L.append("❌ ฟีดราคามีปัญหา: %s" % str(e)[:250])
    try:
        text, who = ask_ai(cfg, "ตอบสั้นๆ ว่า OK", json_mode=False)
        L.append("AI ใช้ได้: %s" % who)
    except Exception as e:
        L.append("❌ AI มีปัญหา: %s" % str(e)[:250])
    ok, sess = market_state(now)
    L.append("ตลาดตอนนี้: %s" % ("เปิด " + sess if ok else sess))
    tg.send("\n".join(L))


# ----------------------------------------------------------------------------
# Backtest (ฟรี ไม่เรียก AI): python bot.py backtest [จำนวนวัน] [สเปรดสมมติ]
# ทดสอบเฉพาะ "กฎที่เป็นโค้ด" ย้อนหลัง ไม่รวมการกรองของ AI และข่าว
# ----------------------------------------------------------------------------
def td_history(key, tf, bars_needed, sleep_s=8.0, max_calls=14):
    """ดึงราคาย้อนหลังจาก Twelve Data หลายหน้า (แผนฟรี 8 ครั้ง/นาที จึงพักระหว่างหน้า)"""
    out, end, calls, waits = {}, None, 0, 0
    while len(out) < bars_needed and calls < max_calls:
        url = ("https://api.twelvedata.com/time_series?symbol=XAU%%2FUSD&interval=%s&outputsize=5000&timezone=UTC&apikey=%s"
               % (TD_MAP[tf], key))
        if end:
            url += "&end_date=" + urllib.parse.quote(end)
        try:
            j = http("GET", url, timeout=90, retries=1)
        except RuntimeError as e:
            if "429" in str(e) and waits < 3:
                waits += 1
                time.sleep(65 if sleep_s else 0)
                continue
            if out:
                break
            raise
        calls += 1
        if isinstance(j, dict) and j.get("status") == "error":
            msg = str(j.get("message", ""))
            if "minute" in msg.lower() and waits < 3:
                waits += 1
                calls -= 1
                time.sleep(65 if sleep_s else 0)
                continue
            if out:
                break
            raise RuntimeError("TwelveData: " + msg[:200])
        vals = j.get("values", []) if isinstance(j, dict) else []
        new = 0
        for v in vals:
            d = v["datetime"]
            if len(d) == 10:
                d += " 00:00:00"
            t = d.replace(" ", "T") + "Z"
            if t not in out:
                out[t] = {"time": t, "open": float(v["open"]), "high": float(v["high"]),
                          "low": float(v["low"]), "close": float(v["close"]), "tickVolume": 0}
                new += 1
        if new == 0:
            break
        oldest = min(out)
        end = oldest[:10] + " " + oldest[11:19]
        if sleep_s:
            time.sleep(sleep_s)
    return sorted(out.values(), key=lambda c: c["time"])


def bt_sim(side, entry, sl, tp, c5, j0, close5, close_weekend=True, max_bars=1380):
    """จำลองไม้ตั้งแต่แท่ง j0: ถ้าแตะ SL และ TP ในแท่งเดียวกันนับ SL ก่อน, กำไรถึง 1R เลื่อน SL มาเหนือจุดคุ้มทุน"""
    R = abs(entry - sl)
    cur = sl
    buy = side == "BUY"
    for j in range(j0, len(c5)):
        c = c5[j]
        hi, lo = c["high"], c["low"]
        if (buy and c["open"] <= cur) or ((not buy) and c["open"] >= cur):
            return j, c["open"], "SL (ราคากระโดด)"
        if (buy and lo <= cur) or ((not buy) and hi >= cur):
            return j, cur, ("SL" if abs(cur - sl) < 1e-9 else "SL ที่เลื่อนแล้ว")
        if (buy and hi >= tp) or ((not buy) and lo <= tp):
            return j, tp, "TP"
        gain = (hi - entry) if buy else (entry - lo)
        if gain >= R:
            new = entry + 0.1 * R if buy else entry - 0.1 * R
            if (buy and new > cur) or ((not buy) and new < cur):
                cur = new
        t = close5[j]
        if close_weekend and t.weekday() == 4 and t.hour * 60 + t.minute >= 20 * 60 + 30:
            return j, c["close"], "ปิดก่อนสุดสัปดาห์"
        if j - j0 >= max_bars:
            return j, c["close"], "หมดเวลา"
    return len(c5) - 1, c5[-1]["close"], "ข้อมูลหมด"


class BT:
    def __init__(self, c5, c1h, c1d):
        self.c5, self.c1h, self.c1d = c5, c1h, c1d
        self.close5 = [_pt(c["time"]) + timedelta(seconds=300) for c in c5]
        self.hclose = [_pt(c["time"]) + timedelta(hours=1) for c in c1h]
        self.dclose = [_pt(c["time"]) + timedelta(days=1) for c in c1d]
        self.k5, self.kh, self.kd = {}, {}, {}

    @staticmethod
    def _an(cache, cs, idx):
        if idx not in cache:
            cache[idx] = analyze(cs[max(0, idx - 199):idx + 1])
        return cache[idx]

    def run(self, use_d1=True, rr=1.5, spread=0.3, sl_min=1.0, sl_max=2.5, close_weekend=True):
        import bisect
        trades = []
        c5, n = self.c5, len(self.c5)
        i = 199
        while i < n - 1:
            now = self.close5[i]
            ok, _ = market_state(now)
            if (not ok) or (close_weekend and now.weekday() == 4 and now.hour * 60 + now.minute >= 20 * 60 + 30):
                i += 1
                continue
            hi = bisect.bisect_right(self.hclose, now) - 1
            di = bisect.bisect_right(self.dclose, now) - 1
            if hi < 199 or di < 199:
                i += 1
                continue
            a5 = self._an(self.k5, c5, i)
            ah = self._an(self.kh, self.c1h, hi)
            ad = self._an(self.kd, self.c1d, di)
            side, _why = find_setup({"5m": a5, "1h": ah, "1d": ad}, use_d1)
            if not side:
                i += 1
                continue
            atr5, atr1h = a5["atr"], ah["atr"]
            entry = c5[i + 1]["open"]
            if side == "BUY":
                struct = entry - (a5["low20"] - 0.2 * atr5)
            else:
                struct = (a5["high20"] + 0.2 * atr5) - entry
            sl_dist = min(max(struct, sl_min * atr5), sl_max * atr5)
            if atr1h:
                sl_dist = min(sl_dist, 2.5 * atr1h)
            if sl_dist <= 0:
                i += 1
                continue
            sl = entry - sl_dist if side == "BUY" else entry + sl_dist
            tp = entry + rr * sl_dist if side == "BUY" else entry - rr * sl_dist
            j, px, why = bt_sim(side, entry, sl, tp, c5, i + 1, self.close5, close_weekend)
            pnl = (px - entry) if side == "BUY" else (entry - px)
            trades.append({"entry_time": c5[i + 1]["time"], "side": side, "entry": round(entry, 2), "sl": round(sl, 2),
                           "tp": round(tp, 2), "exit_time": c5[j]["time"], "exit": round(px, 2), "reason": why,
                           "r": (pnl - spread) / sl_dist})
            i = j + 1
        return trades


def bt_stats(trades):
    if not trades:
        return None
    rs = [t["r"] for t in trades]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x <= 0]
    cum = peak = dd = 0.0
    streak = best = 0
    for x in rs:
        cum += x
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        if x <= 0:
            streak += 1
            best = max(best, streak)
        else:
            streak = 0
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) < 0 else None
    return {"n": len(rs), "win": len(wins) / len(rs) * 100, "sum": sum(rs), "avg": sum(rs) / len(rs),
            "pf": pf, "dd": dd, "streak": best}


def bt_report(name, trades, weeks):
    s = bt_stats(trades)
    if not s:
        return "▶ %s\nไม่มีไม้เลยในช่วงนี้" % name
    months = {}
    for t in trades:
        m = t["entry_time"][:7]
        v = months.setdefault(m, [0.0, 0])
        v[0] += t["r"]
        v[1] += 1
    return "\n".join([
        "▶ %s" % name,
        "ไม้ %d (%.1f/สัปดาห์) | ชนะ %.0f%% | R รวม %+.1f | เฉลี่ย %+.2fR | PF %s | ขาดทุนสะสมสูงสุด %.1fR | แพ้ติดกันสูงสุด %d" % (
            s["n"], s["n"] / weeks, s["win"], s["sum"], s["avg"], ("%.2f" % s["pf"]) if s["pf"] else "-", s["dd"], s["streak"]),
        "รายเดือน: " + " | ".join("%s %+.1fR (%d)" % (m, v[0], v[1]) for m, v in sorted(months.items()))])


def run_backtest(days=90, spread=0.30):
    cfg = Cfg()
    tg = TG(cfg.tg_token, cfg.tg_chat)
    if not cfg.twelve_key:
        tg.send("⛔ backtest ต้องมี TWELVEDATA_API_KEY ใน Secrets")
        return
    days = max(14, min(180, int(days)))
    print("ดึงราคาย้อนหลัง %d วัน ..." % days)
    try:
        c5 = td_history(cfg.twelve_key, "5m", days * 200 + 300)
        c1h = td_history(cfg.twelve_key, "1h", days * 17 + 250)
        c1d = td_history(cfg.twelve_key, "1d", days + 300)
    except Exception as e:
        tg.send("❌ backtest ดึงข้อมูลย้อนหลังไม่ได้: %s" % str(e)[:300])
        raise
    print("ได้แท่ง 5m=%d 1h=%d 1d=%d" % (len(c5), len(c1h), len(c1d)))
    if len(c5) < 600 or len(c1h) < 250 or len(c1d) < 250:
        tg.send("⚠️ ข้อมูลย้อนหลังที่ได้น้อยเกินไป (5m=%d, 1h=%d, 1d=%d) ทดสอบไม่ได้" % (len(c5), len(c1h), len(c1d)))
        return
    bt = BT(c5, c1h, c1d)
    weeks = max((_pt(c5[-1]["time"]) - _pt(c5[199]["time"])).days / 7.0, 0.5)
    rr = cfg.min_rr
    A = bt.run(True, rr, spread)
    B = bt.run(False, rr, spread)
    rows = [("A", t) for t in A] + [("B", t) for t in B]
    try:
        import csv
        with open("backtest_trades.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["variant", "entry_time", "side", "entry", "sl", "tp", "exit_time", "exit", "reason", "R"])
            for v, t in rows:
                w.writerow([v, t["entry_time"], t["side"], t["entry"], t["sl"], t["tp"], t["exit_time"], t["exit"],
                            t["reason"], round(t["r"], 3)])
    except Exception as e:
        print("เขียน CSV ไม่ได้:", e)
    txt = "\n\n".join([
        "📊 Backtest ทอง XAUUSD (เฉพาะกฎที่เป็นโค้ด ไม่รวม AI/ข่าว)\n"
        "ช่วง %s → %s (~%.0f สัปดาห์) | สเปรดสมมติ %.2f$/ไม้\n"
        "SL = โครงสร้าง 20 แท่ง จำกัด 1–2.5 ATR(5น.) | TP = RR %.1f | เลื่อน SL เหนือคุ้มทุนเมื่อกำไร 1R | ถือได้ทีละ 1 ไม้" % (
            c5[199]["time"][:10], c5[-1]["time"][:10], weeks, spread, rr),
        bt_report("A) กฎปัจจุบัน (ห้ามเข้าสวนกรอบ 1 วัน)", A, weeks),
        bt_report("B) ไม่สนกรอบ 1 วัน (ผ่อนกฎ)", B, weeks),
        "หมายเหตุ: ผลย้อนหลังไม่การันตีอนาคต / แท่งรายวันจัดเวลาแบบประมาณ / ถ้าจำนวนไม้ < 30 ยังสรุปไม่ได้ / PF = กำไรรวม ÷ ขาดทุนรวม"])
    print(txt)
    tg.send(txt)


def check(cfg, db, tg, meta, now):
    """รันตอนกด Run workflow เอง: ส่งรายงานทดสอบระบบ"""
    L = ["✅ ทดสอบระบบ (โหมด %s)" % cfg.mode.upper()]
    try:
        a = meta.account()
        L.append("MetaApi เชื่อมได้ | Balance %.2f Equity %.2f %s" % (float(a["balance"]), float(a["equity"]), a.get("currency")))
        pr = meta.price()
        L.append("ราคา %s: bid %s ask %s" % (cfg.symbol, pr["bid"], pr["ask"]))
        spec = meta.spec()
        pl = per_lot_value(cfg, spec, a.get("currency"))
        eq = float(a["equity"])
        _, r3 = calc_lots(eq, cfg.risk_pct, 3.0, spec, pl)
        L.append("ล็อตต่ำสุด %s | contract %s | ถ้า SL ห่าง 3 ดอลลาร์ ล็อตต่ำสุดเสี่ยง ~%.1f%% ของพอร์ต (เพดาน %.1f%%)" % (
            spec.get("minVolume"), spec.get("contractSize"), r3, cfg.risk_pct))
        if r3 > cfg.risk_pct:
            L.append("⚠️ ถ้าตัวเลขนี้เกินเพดาน บอทจะข้ามเกือบทุกไม้ ปรับ RISK_PCT หรือเติมทุนได้ (ตรวจกับพอร์ตเดโมว่าตัวคูณถูกไหม)")
    except Exception as e:
        L.append("❌ MetaApi มีปัญหา: %s" % str(e)[:250])
    try:
        text, who = ask_ai(cfg, "ตอบสั้นๆ ว่า OK", json_mode=False)
        L.append("AI ใช้ได้: %s" % who)
    except Exception as e:
        L.append("❌ AI มีปัญหา: %s" % str(e)[:250])
    L.append("ปฏิทินข่าว: %s" % ("พร้อม" if db.sget("news_cache") else "ยังไม่มีข้อมูล"))
    tg.send("\n".join(L))


def run():
    cfg = Cfg()
    os.makedirs("data", exist_ok=True)
    tg = TG(cfg.tg_token, cfg.tg_chat)
    if cfg.mode not in ("signal", "demo", "live"):
        tg.send("⛔ MODE ต้องเป็น signal, demo หรือ live เท่านั้น")
        return
    need = [("TELEGRAM_TOKEN", cfg.tg_token), ("TELEGRAM_CHAT_ID", cfg.tg_chat)]
    if cfg.mode != "signal":
        need += [("METAAPI_TOKEN", cfg.token), ("METAAPI_ACCOUNT_ID_" + cfg.mode.upper(), cfg.account)]
    miss = [k for k, v in need if not v]
    if miss:
        print("ยังไม่ได้ตั้งค่า Secrets:", ", ".join(miss))
        tg.send("⛔ ยังไม่ได้ตั้งค่า Secrets: " + ", ".join(miss))
        return
    if cfg.mode == "live" and not cfg.live_ok:
        tg.send("⛔ MODE=live แต่ยังไม่ได้ตั้ง LIVE_CONFIRMED=yes บอทจึงไม่ทำงาน (กันสลับพลาด)")
        return
    db = DB(cfg.db_path)
    now = datetime.now(UTC)
    meta = Meta(cfg.token, cfg.account, cfg.region, cfg.symbol) if cfg.mode != "signal" else None
    feed = Feed(cfg.twelve_key)
    try:
        if cfg.mode == "signal":
            if env("GITHUB_EVENT_NAME") == "workflow_dispatch":
                check_signal(cfg, db, tg, feed, now)
            handle_telegram(cfg, db, tg, None, now)
            cycle_signal(cfg, db, tg, feed, now)
        else:
            if env("GITHUB_EVENT_NAME") == "workflow_dispatch":
                check(cfg, db, tg, meta, now)
            handle_telegram(cfg, db, tg, meta, now)
            cycle(cfg, db, tg, meta, now)
        db.prune()
    except Exception as e:
        traceback.print_exc()
        last = float(db.sget("last_err_ts", "0"))
        if time.time() - last > 1800:
            db.sset("last_err_ts", time.time())
            tg.send("⚠️ บอทมีปัญหา (ไม่เทรดรอบนี้): %s\nถ้าเป็นซ้ำ ให้ก๊อปข้อความนี้ไปถามผู้ช่วย" % str(e)[:300])
    finally:
        db.close()


# ----------------------------------------------------------------------------
# ทดสอบภายใน: python bot.py selftest
# ----------------------------------------------------------------------------
def selftest():
    cfg = Cfg()
    spec = {"minVolume": 0.01, "volumeStep": 0.01, "maxVolume": 100, "contractSize": 100, "digits": 2}

    # อินดิเคเตอร์
    up = list(range(1, 80))
    assert rsi([float(x) for x in up]) > 95
    e = ema([float(x) for x in up], 20)
    assert e[18] is None and e[19] is not None
    cs = [{"open": i, "high": i + 1, "low": i - 1, "close": i + 0.5} for i in range(100, 200)]
    a = analyze(cs)
    assert a["trend"] == "UP" and a["atr"] > 0

    # คำนวณล็อต: บัญชีใหญ่ -> ล็อตตามความเสี่ยง
    lots, act = calc_lots(100000, 1.0, 5.0, spec, 100.0)
    assert abs(lots - 2.0) < 1e-9 and abs(act - 1.0) < 0.01, (lots, act)
    # บัญชี cent เล็ก -> ล็อตต่ำสุดเสี่ยงเกิน
    lots, act = calc_lots(1000, 1.0, 3.0, spec, 10000.0)
    assert lots == 0.01 and act > 1.0
    assert per_lot_value(cfg, spec, "USC") == 10000.0 and per_lot_value(cfg, spec, "USD") == 100.0

    # Risk Guard
    big = dict(spec)
    ctx = {"paused": False, "fresh": True, "market_ok": True, "news": None, "daily_loss": 0, "weekly_loss": 0}
    good = {"action": "BUY", "prob": 0.7, "sl": 2990.0, "tp": 3020.0}
    ok, why, lots, r = risk_guard(cfg, good, 3000.0, 3000.3, 100000, big, 100.0, 0, ctx)
    assert ok, why
    assert risk_guard(cfg, dict(good, sl=None), 3000, 3000.3, 100000, big, 100.0, 0, ctx)[0] is False
    assert risk_guard(cfg, dict(good, prob=0.5), 3000, 3000.3, 100000, big, 100.0, 0, ctx)[0] is False
    assert risk_guard(cfg, dict(good, tp=3005.0), 3000, 3000.3, 100000, big, 100.0, 0, ctx)[0] is False  # RR ต่ำ
    assert risk_guard(cfg, good, 3000, 3000.3, 100000, big, 100.0, 1, ctx)[0] is False  # ไม้เต็ม
    assert risk_guard(cfg, good, 3000, 3000.3, 100000, big, 100.0, 0, dict(ctx, paused=True))[0] is False
    assert risk_guard(cfg, good, 3000, 3000.3, 100000, big, 100.0, 0, dict(ctx, daily_loss=3.5))[0] is False
    assert risk_guard(cfg, good, 3000, 3000.3, 100000, big, 100.0, 0, dict(ctx, news="CPI"))[0] is False
    assert risk_guard(cfg, good, 3000, 3002.0, 100000, big, 100.0, 0, ctx)[0] is False  # สเปรดกว้าง
    assert risk_guard(cfg, dict(good, sl=3010.0), 3000, 3000.3, 100000, big, 100.0, 0, ctx)[0] is False  # SL ผิดฝั่ง
    # พอร์ตเล็กมาก ล็อตต่ำสุดเสี่ยงเกิน -> ข้าม
    assert risk_guard(cfg, good, 3000, 3000.3, 1000, big, 10000.0, 0, ctx)[0] is False

    # ตรวจคำตอบ AI
    cfg.min_rr = 1.5
    d = validate_ai({"action": "SELL", "probability": 70, "sl": 3010, "tp": 2990}, "BUY", 3000, 3000.3, 2.0, 10.0, cfg)
    assert d["action"] == "WAIT" and "กลับทิศ" in d["reject"]
    d = validate_ai({"action": "BUY", "probability": 0.7, "sl": 2999.5, "tp": 3010}, "BUY", 3000, 3000.3, 2.0, 10.0, cfg)
    assert d["action"] == "WAIT" and "ใกล้" in d["reject"]
    d = validate_ai({"action": "BUY", "probability": 70, "sl": 2996.0, "tp": 3010, "timeframe_style": "swing"}, "BUY", 3000, 3000.3, 2.0, 10.0, cfg)
    assert d["action"] == "BUY" and abs(d["prob"] - 0.7) < 1e-9 and d["style"] == "swing"
    assert validate_ai("ขยะ", "BUY", 3000, 3000.3, 2.0, 10.0, cfg)["action"] == "WAIT"
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}

    # ตลาด
    assert market_state(datetime(2026, 12, 19, 10, 0, tzinfo=UTC))[0] is False  # เสาร์
    assert market_state(datetime(2026, 12, 23, 10, 0, tzinfo=UTC))[0] is True   # พุธ
    assert market_state(datetime(2026, 12, 23, 21, 30, tzinfo=UTC))[0] is False  # ช่วงพัก
    assert market_state(datetime(2026, 12, 20, 12, 0, tzinfo=UTC))[0] is False  # อาทิตย์

    # จังหวะ
    base = {"close": 3000.0, "ema20": 3000.5, "atr": 2.0, "rsi": 50.0, "macd_hist": 0.5, "macd_prev": 0.2, "trend": "UP"}
    side, _ = find_setup({"5m": base, "1h": dict(base, trend="UP"), "1d": dict(base, trend="SIDE")})
    assert side == "BUY"
    side, _ = find_setup({"5m": base, "1h": dict(base, trend="UP"), "1d": dict(base, trend="DOWN")})
    assert side is None

    # DB
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "t.db"))
        now = datetime.now(UTC)
        db.add_trade(pos_id="1", ts_open=now.isoformat(), side="BUY", lots=0.01, entry=3000, sl0=2990, sl=2990, tp=3020,
                     style="intraday", prob=0.7, reasoning="x", status="open")
        assert len(db.open_trades()) == 1
        db.close_trade("1", now.isoformat(), 5.0, "ถึง TP")
        assert len(db.open_trades()) == 0 and "กำไรสุทธิ" in stats_text(db)
        dl, wl = baseline_loss(db, 970.0, 1000.0, now)
        assert abs(dl - 3.0) < 1e-6
        db.close()
    # โหมดสัญญาณ
    p = entry_plan("BUY", 2650.0, 2649.0, 2.0, "intraday", 10)
    assert p["pending"][0] == "Buy Limit" and abs(p["chase"] - 2650.6) < 1e-9 and p["valid_min"] == 10
    p = entry_plan("SELL", 2650.0, 2650.0, 2.0, "swing", 10)
    assert p["pending"] is None and p["valid_min"] == 30 and abs(p["chase"] - 2649.4) < 1e-9
    txt = format_signal(datetime(2026, 12, 23, 5, 7, tzinfo=UTC),
                        {"action": "BUY", "prob": 0.72, "style": "intraday", "sl": 2645.0, "tp": 2658.0,
                         "reasoning": "ทดสอบ", "feeling": "มั่นใจ", "risks": "ข่าว"},
                        2650.0, entry_plan("BUY", 2650.0, 2649.0, 2.0, "intraday", 10), 1.0)
    assert "12:07" in txt and "12:17" in txt and "Buy Limit" in txt and "SL 2645.00" in txt, txt

    def cndl(t, o, h, l, c):
        return {"time": t, "open": o, "high": h, "low": l, "close": c}

    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "s.db"))
        t0 = datetime(2026, 12, 23, 5, 0, tzinfo=UTC)
        db.add_trade(pos_id="P1", ts_open=t0.isoformat(), side="BUY", lots=0.01, entry=2650.0, sl0=2645.0, sl=2645.0,
                     tp=2660.0, style="intraday", prob=0.7, reasoning="x", status="open")
        db.add_trade(pos_id="P2", ts_open=t0.isoformat(), side="SELL", lots=0.01, entry=2650.0, sl0=2655.0, sl=2655.0,
                     tp=2640.0, style="intraday", prob=0.7, reasoning="x", status="open")
        msgs = []
        cs = [cndl("2026-12-23T05:05:00Z", 2650, 2652, 2649, 2651),
              cndl("2026-12-23T05:10:00Z", 2651, 2656, 2650.5, 2655),
              cndl("2026-12-23T05:15:00Z", 2655, 2656, 2650.0, 2651)]
        sim_paper(db, msgs.append, cs, None, t0 + timedelta(minutes=20))
        rows = {r["pos_id"]: r for r in db.closed_trades()}
        assert abs(rows["P1"]["profit"] - 0.5) < 1e-6 and "เลื่อนแล้ว" in rows["P1"]["close_reason"], dict(rows["P1"])
        assert any("เลื่อน SL" in m for m in msgs)
        assert abs(rows["P2"]["profit"] + 5.0) < 1e-6 and rows["P2"]["close_reason"] == "ชน SL"  # high 2656 แตะ SL 2655
        assert "R" in stats_text(db, "signal")
        db.close()

    # backtest
    import random
    base = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    cl5 = [(base + timedelta(minutes=5 * k)) for k in range(300)]
    close5 = [t + timedelta(seconds=300) for t in cl5]
    bars = [{"time": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0} for t in cl5]
    # BUY: แท่งแรกกำไรถึง 1R -> เลื่อน SL เป็น 100.1 แท่งสองแตะ 100.0 -> ออกที่ 100.1
    bars[1].update({"open": 100.0, "high": 101.1, "low": 99.9, "close": 101.0})
    bars[2].update({"open": 101.0, "high": 101.0, "low": 100.0, "close": 100.5})
    j, px, why = bt_sim("BUY", 100.0, 99.0, 101.5, bars, 1, close5)
    assert j == 2 and abs(px - 100.1) < 1e-9 and "เลื่อน" in why, (j, px, why)
    # SELL ถึง TP
    bars[5].update({"open": 100.0, "high": 100.2, "low": 98.4, "close": 98.5})
    j, px, why = bt_sim("SELL", 100.0, 101.0, 98.5, bars, 4, close5)
    assert why == "TP" and abs(px - 98.5) < 1e-9
    # แตะ SL และ TP ในแท่งเดียวกัน = SL ก่อน
    bars[8].update({"open": 100.0, "high": 102.0, "low": 98.9, "close": 100.0})
    j, px, why = bt_sim("BUY", 100.0, 99.0, 101.5, bars, 8, close5)
    assert why == "SL" and abs(px - 99.0) < 1e-9
    st = bt_stats([{"r": 1.5}, {"r": -1.0}, {"r": -1.0}, {"r": 1.5}])
    assert st["n"] == 4 and abs(st["sum"] - 1.0) < 1e-9 and st["streak"] == 2 and abs(st["dd"] - 2.0) < 1e-9
    assert "ไม้ 4" in bt_report("x", [{"r": 1.5, "entry_time": "2026-01-01T00:00:00Z"}] * 4, 2.0)

    # ดึงหลายหน้าจากฟีด (จำลอง)
    pages = [
        {"values": [{"datetime": "2026-12-18 10:05:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
                    {"datetime": "2026-12-18 10:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"}]},
        {"values": [{"datetime": "2026-12-18 10:00:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
                    {"datetime": "2026-12-18 09:55:00", "open": "1", "high": "2", "low": "0.5", "close": "1.5"}]},
    ]
    calls = {"n": 0}

    def fake_http(method, url, headers=None, body=None, timeout=25, retries=2):
        k = min(calls["n"], 1)
        calls["n"] += 1
        return pages[k]

    g = globals()
    real_http = g["http"]
    g["http"] = fake_http
    try:
        got = td_history("k", "5m", 100, sleep_s=0)
    finally:
        g["http"] = real_http
    assert [c["time"] for c in got] == ["2026-12-18T09:55:00Z", "2026-12-18T10:00:00Z", "2026-12-18T10:05:00Z"], got

    # รันทั้งชุดบนข้อมูลสังเคราะห์ ต้องไม่พัง
    rng = random.Random(7)

    def gen(t0, step, n, p, vol):
        out = []
        for k in range(n):
            o = p
            p = p + rng.gauss(0.2 * vol * math.sin(k / 40.0), vol)
            out.append({"time": (t0 + step * k).strftime("%Y-%m-%dT%H:%M:%SZ"), "open": o,
                        "high": max(o, p) + abs(rng.gauss(0, vol * 0.5)), "low": min(o, p) - abs(rng.gauss(0, vol * 0.5)),
                        "close": p})
        return out

    t0 = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    s5 = gen(t0, timedelta(minutes=5), 1500, 2000.0, 1.0)
    s1h = gen(t0 - timedelta(hours=400), timedelta(hours=1), 600, 1900.0, 4.0)
    s1d = gen(t0 - timedelta(days=300), timedelta(days=1), 320, 1500.0, 15.0)
    bt = BT(s5, s1h, s1d)
    for flag in (True, False):
        tr = bt.run(flag, 1.5, 0.3)
        for t in tr:
            assert t["side"] in ("BUY", "SELL") and math.isfinite(t["r"]) and t["r"] > -3.0, t
        bt_report("t", tr, 1.0)
    print("ALL TESTS OK")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        selftest()
    elif len(sys.argv) > 1 and sys.argv[1] == "backtest":
        try:
            _d = int(float(sys.argv[2])) if len(sys.argv) > 2 else 90
        except Exception:
            _d = 90
        try:
            _s = float(sys.argv[3]) if len(sys.argv) > 3 else 0.30
        except Exception:
            _s = 0.30
        run_backtest(_d, _s)
    else:
        run()
