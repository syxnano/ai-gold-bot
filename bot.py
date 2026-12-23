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
import bisect
import json
import math
import time
import sqlite3
import traceback
import ssl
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
        self.mgmt_name = (env("MGMT_PROFILE", "base") or "base").lower()
        self.news_before = env_f("NEWS_BEFORE_MIN", 60)
        self.news_after = env_f("NEWS_AFTER_MIN", 20)
        self.news_close_min = env_f("NEWS_CLOSE_MIN", 15)
        self.news_close_mode = (env("NEWS_CLOSE_MODE", "all") or "all").lower()  # all | profit | off
        self.loc_mode = (env("ENTRY_LOC", "off") or "off").lower()  # off | swing | reject | both
        self.silent_idle = (env("SILENT_IDLE", "yes") or "yes").lower() == "yes"  # ข้อความ "ไม่เข้า/รอผล" ส่งแบบเงียบ
        self.mt5 = (env("MT5", "no") or "no").lower() == "yes"            # ดึงราคาจาก MT5 บน Windows
        self.mt5_exec = (env("MT5_EXECUTE", "no") or "no").lower() == "yes"  # ส่งออเดอร์จริงตามสัญญาณ
        self.mt5_account = (env("MT5_ACCOUNT", "demo") or "demo").lower()    # demo | real (ต้องตรงกับบัญชีจริงที่ล็อกอิน)
        self.mt5_login = env("MT5_LOGIN", "")
        self.mt5_password = env("MT5_PASSWORD", "")
        self.mt5_server = env("MT5_SERVER", "")
        self.mt5_path = env("MT5_PATH", "")
        self.mt5_max_lots = env_f("MT5_MAX_LOTS", 0.01)                   # เพดานล็อตต่อไม้ กันพลาด
        self.mt5_tz_h = env_f("MT5_TZ_OFFSET_H", 0)                       # เวลาเซิร์ฟเวอร์ MT5 ห่างจาก UTC กี่ชม.
        self.exec_pending = (env("EXEC_PENDING", "yes") or "yes").lower() == "yes"  # ถ้าสัญญาณมีราคารอ (Limit/Stop) ให้ตั้งออเดอร์รอ
        self.use_headlines = (env("USE_HEADLINES", "yes") or "yes").lower() == "yes"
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
_CTX = []


def ssl_ctx():
    """ตรวจใบรับรอง HTTPS ตามปกติ (ไม่ปิดการตรวจ) และเสริม certifi/CA_BUNDLE ถ้ามี
    แก้อาการ CERTIFICATE_VERIFY_FAILED ของ Windows ที่ขาด root cert บางตัว"""
    if not _CTX:
        ctx = ssl.create_default_context()
        ca = os.environ.get("CA_BUNDLE", "").strip()
        if not ca:
            try:
                import certifi
                ca = certifi.where()
            except Exception:
                ca = ""
        if ca:
            try:
                ctx.load_verify_locations(cafile=ca)
            except Exception as e:
                print("โหลดใบรับรองเสริมไม่ได้:", str(e)[:100])
        _CTX.append(ctx)
    return _CTX[0]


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
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx()) as r:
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

    def send(self, text, silent=False):
        """silent=True ส่งแบบเงียบ (ไม่มีเสียง/สั่นเตือน) ข้อความยังเข้าแชทตามปกติ"""
        print("[TG%s]" % (" เงียบ" if silent else ""), text.replace("\n", " | ")[:300])
        if not self.base or not self.chat:
            return
        for i in range(0, len(text), 3800):
            try:
                http("POST", self.base + "/sendMessage",
                     body={"chat_id": self.chat, "text": text[i:i + 3800],
                           "disable_notification": bool(silent)}, retries=1)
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
        CREATE TABLE IF NOT EXISTS shadow(id INTEGER PRIMARY KEY AUTOINCREMENT, ts_open TEXT, side TEXT, entry REAL,
            sl0 REAL, sl REAL, tp REAL, ai TEXT, loc_swing INTEGER, loc_reject INTEGER, loc_both INTEGER,
            status TEXT, ts_close TEXT, r REAL, reason TEXT);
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


def _pivots(h, l, k=3, look=80):
    """จุดสูง/ต่ำย่อย (swing) ล่าสุดที่ยืนยันแล้ว (มีแท่งรอบข้าง k แท่งแต่ละข้าง)"""
    n = len(h)
    ph = pl = None
    for i in range(n - 1 - k, max(k, n - look) - 1, -1):
        if ph is None and h[i] == max(h[i - k:i + k + 1]):
            ph = h[i]
        if pl is None and l[i] == min(l[i - k:i + k + 1]):
            pl = l[i]
        if ph is not None and pl is not None:
            break
    return ph, pl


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
    pv_hi, pv_lo = _pivots(h, l)
    seg_h, seg_l = h[-60:], l[-60:]
    leg_hi, leg_lo = max(seg_h), min(seg_l)
    down_leg = seg_h.index(leg_hi) < seg_l.index(leg_lo)  # จุดสูงมาก่อนจุดต่ำ = ขาลง
    r = lambda x: None if x is None else round(x, 2)
    return {
        "close": r(c[-1]), "ema20": r(e20), "ema50": r(e50), "ema200": r(e200),
        "rsi": r(rsi(c)), "atr": r(atr(h, l, c)), "macd_hist": r(mh), "macd_prev": r(mp),
        "pv_hi": r(pv_hi), "pv_lo": r(pv_lo), "leg_hi": r(leg_hi), "leg_lo": r(leg_lo), "down_leg": down_leg,
        "trend": trend, "high20": r(max(h[-20:])), "low20": r(min(l[-20:])),
        "last": [[r(o[i]), r(h[i]), r(l[i]), r(c[i])] for i in range(-6, 0)],
    }


def location_ok(loc, side, a):
    """กรอง 'ตำแหน่งเข้า': swing = ราคาย่อมาชนแนว (swing 5 นาที / EMA20,50 ของ 1 ชม.) และย่อลึกพอ,
    reject = แท่งเทียนล่าสุดมีไส้ปฏิเสธราคา, both = ทั้งสองอย่าง. คืน (ผ่านไหม, คำอธิบาย)"""
    if loc in (None, "", "off"):
        return True, ""
    m5, h1 = a["5m"], a["1h"]
    atr, px = m5["atr"], m5["close"]
    note = []
    if loc in ("swing", "both"):
        if side == "SELL":
            lv = [x for x in (m5.get("pv_hi"), h1.get("ema20"), h1.get("ema50")) if x]
            near = [x for x in lv if -0.2 * atr <= x - px <= 0.8 * atr]
        else:
            lv = [x for x in (m5.get("pv_lo"), h1.get("ema20"), h1.get("ema50")) if x]
            near = [x for x in lv if -0.2 * atr <= px - x <= 0.8 * atr]
        if not near:
            return False, "ราคายังไม่ชนแนว%s (swing 5 นาที/EMA 1 ชม.) ไม่เข้ากลางทาง" % ("ต้าน" if side == "SELL" else "รับ")
        hi, lo = m5["leg_hi"], m5["leg_lo"]
        if hi > lo:
            if side == "SELL" and m5.get("down_leg"):
                depth = (px - lo) / (hi - lo)
            elif side == "BUY" and not m5.get("down_leg"):
                depth = (hi - px) / (hi - lo)
            else:
                depth = None
            if depth is not None and depth < 0.35:
                return False, "ย่อตื้นเกินไป (%.0f%% ของคลื่น) รอย่อให้ลึกกว่านี้" % (depth * 100)
        note.append("ชนแนว %.2f" % near[0])
    if loc in ("reject", "both"):
        o_, h_, l_, c_ = m5["last"][-1]
        rng = h_ - l_
        if rng <= 0:
            return False, "แท่งล่าสุดไม่มีช่วงราคา รอแท่งปฏิเสธ"
        if side == "SELL":
            wick, good = h_ - max(o_, c_), c_ < (h_ + l_) / 2
        else:
            wick, good = min(o_, c_) - l_, c_ > (h_ + l_) / 2
        if not (wick / rng >= 0.35 and good):
            return False, "ยังไม่มีแท่งเทียนปฏิเสธราคา (ไส้ %.0f%%) รอแท่งยืนยัน" % (wick / rng * 100)
        note.append("มีแท่งปฏิเสธราคา")
    return True, ", ".join(note)


def find_setup(a, use_d1=True, loc="off"):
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
    ok, lnote = location_ok(loc, side, a)
    if not ok:
        return None, "เทรนด์ 1 ชม. %s เข้าเงื่อนไขหลักแล้ว แต่ตำแหน่งยังไม่สวย: %s" % (t, lnote)
    why = "เทรนด์ 1 ชม. %s ราคาย่อใกล้ EMA20 5 นาที RSI %.0f โมเมนตัมกลับทิศทางเดิม" % (t, rs)
    return side, why + (" | ตำแหน่งเข้า: " + lnote if lnote else "")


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


def news_events(db, now):
    """ข่าวแรง USD ของสัปดาห์นี้: [(เวลา UTC, ชื่อข่าว)] (ปฏิทินฟรี เก็บแคช 6 ชม.)"""
    try:
        ts = float(db.sget("news_ts", "0"))
        if time.time() - ts > 6 * 3600:
            data = http("GET", "https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=15, retries=1)
            if isinstance(data, list):
                db.sset("news_cache", json.dumps(data))
            db.sset("news_ts", str(time.time()))
    except Exception as e:
        print("ดึงปฏิทินข่าวไม่สำเร็จ:", str(e)[:120])
        db.sset("news_ts", str(time.time() - 6 * 3600 + 600))  # ลองใหม่ใน 10 นาที
    out = []
    try:
        for e in json.loads(db.sget("news_cache", "[]")):
            if e.get("country") == "USD" and e.get("impact") == "High":
                out.append((datetime.fromisoformat(e["date"]).astimezone(UTC), e.get("title", "ข่าวแรง")))
    except Exception as e:
        print("อ่านข่าวไม่ได้:", str(e)[:120])
    return out


NEWS_HI = ("fomc", "cpi", "nfp", "ppi", "pce", "gdp", "retail")
NEWS_TIME_ET = {"fomc": (14, 0), "cpi": (8, 30), "nfp": (8, 30), "ppi": (8, 30), "pce": (8, 30), "gdp": (8, 30),
                "retail": (8, 30)}


def et_to_utc(d, hh, mm):
    """เวลานิวยอร์ก (มีเวลาออมแสง: อาทิตย์ที่ 2 ของ มี.ค. ถึงอาทิตย์แรกของ พ.ย.) -> UTC"""
    def nth_sunday(y, mo, n):
        first = datetime(y, mo, 1)
        return 1 + (6 - first.weekday()) % 7 + 7 * (n - 1)
    s = datetime(d.year, 3, nth_sunday(d.year, 3, 2), 7, 0)   # 02:00 EST = 07:00 UTC
    e = datetime(d.year, 11, nth_sunday(d.year, 11, 1), 6, 0)  # 02:00 EDT = 06:00 UTC
    local = datetime(d.year, d.month, d.day, hh, mm)
    off = 4 if s <= local + timedelta(hours=5) < e else 5
    return (local + timedelta(hours=off)).replace(tzinfo=UTC)


def load_news_history(path=None, codes=NEWS_HI):
    """อ่านปฏิทินข่าวย้อนหลัง (ไฟล์ news_history.csv: คอลัมน์ event_date,event_code) -> [เวลา UTC] เรียงแล้ว"""
    import csv
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_history.csv")
    out = set()
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                code = (r.get("event_code") or "").strip().lower()
                if code in codes and code in NEWS_TIME_ET:
                    y, mo, d = [int(x) for x in r["event_date"].split("-")]
                    out.add(et_to_utc(datetime(y, mo, d), *NEWS_TIME_ET[code]))
    except FileNotFoundError:
        return []
    except Exception as e:
        print("อ่านปฏิทินข่าวย้อนหลังไม่ได้:", str(e)[:120])
        return []
    return sorted(out)


def news_block(db, now, before_min, after_min=None):
    """ชื่อข่าวแรงที่อยู่ในช่วง (ก่อนข่าว before_min นาที ถึงหลังข่าว after_min นาที) ไม่มี = None"""
    after = before_min if after_min is None else after_min
    for dt, title in news_events(db, now):
        d = (dt - now).total_seconds() / 60.0
        if -after <= d <= before_min:
            return title
    return None


def news_soon_event(db, now, within_min):
    """ข่าวแรงที่กำลังจะออกภายใน within_min นาที: (ชื่อ, เหลืออีกกี่นาที) หรือ None"""
    for dt, title in news_events(db, now):
        d = (dt - now).total_seconds() / 60.0
        if -2 <= d <= within_min:
            return title, max(d, 0.0)
    return None


def news_upcoming(db, now, hours=6):
    out = []
    for dt, title in news_events(db, now):
        d = (dt - now).total_seconds() / 60.0
        if 0 <= d <= hours * 60:
            out.append("%s ในอีก %d นาที" % (title, d))
    return out


NEWS_FEEDS = [
    "https://news.google.com/rss/search?q=gold+price+OR+XAUUSD+OR+%22Federal+Reserve%22+when%3A1d&hl=en-US&gl=US&ceid=US%3Aen",
    "https://www.fxstreet.com/rss/news",
]


def parse_rss(raw, now, max_age_h=12):
    """อ่านพาดหัวจาก RSS (ปฏิเสธไฟล์ที่ใหญ่ผิดปกติหรือมี ENTITY เพื่อความปลอดภัย)"""
    import xml.etree.ElementTree as ET
    import email.utils
    if not raw or len(raw) > 2000000 or b"<!ENTITY" in raw:
        return []
    out = []
    root = ET.fromstring(raw)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        pub = it.findtext("pubDate")
        if not title or not pub:
            continue
        try:
            dt = email.utils.parsedate_to_datetime(pub)
        except Exception:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        dt = dt.astimezone(UTC)
        age = (now - dt).total_seconds() / 3600.0
        if -0.5 <= age <= max_age_h:
            out.append((dt, title[:160]))
    return out


def fetch_headlines(db, now, max_items=8):
    """พาดหัวข่าวทอง/เศรษฐกิจล่าสุดจาก RSS ฟรี (แคช 10 นาที) ดึงไม่ได้ = รายการว่าง"""
    try:
        if time.time() - float(db.sget("hl_ts", "0")) < 600:
            return [(_pt(t), s) for t, s in json.loads(db.sget("hl_cache", "[]"))]
    except Exception:
        pass
    items = []
    for url in NEWS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (aigoldbot)"})
            with urllib.request.urlopen(req, timeout=15, context=ssl_ctx()) as r:
                raw = r.read(2000001)
            items += parse_rss(raw, now)
        except Exception as e:
            print("ดึงพาดหัวข่าวไม่ได้:", url[:45], str(e)[:100])
    seen, out = set(), []
    for dt, title in sorted(items, key=lambda x: x[0], reverse=True):
        k = title.lower()[:60]
        if k in seen:
            continue
        seen.add(k)
        out.append((dt, title))
        if len(out) >= max_items:
            break
    db.sset("hl_cache", json.dumps([[d.isoformat(), t] for d, t in out]))
    db.sset("hl_ts", str(time.time()))
    return out


def format_headlines(items, now):
    res = []
    for dt, title in items:
        mins = max(0, int((now - dt).total_seconds() / 60))
        age = ("%d นาทีก่อน" % mins) if mins < 90 else ("%d ชม.ก่อน" % (mins // 60))
        res.append("(%s) %s" % (age, title))
    return res


def news_gate(dec, obj, side):
    """ใช้ความเห็นเรื่องข่าวของ AI เป็นตัวกรอง (ทำให้ไม้น้อยลงเท่านั้น ไม่เพิ่มไม้)"""
    nb, nr = "NEUTRAL", "LOW"
    if isinstance(obj, dict):
        nb = str(obj.get("news_bias", "NEUTRAL")).upper()
        nr = str(obj.get("news_risk", "LOW")).upper()
    if nb not in ("BULLISH", "BEARISH", "NEUTRAL"):
        nb = "NEUTRAL"
    if nr not in ("LOW", "HIGH"):
        nr = "LOW"
    dec["news_bias"], dec["news_risk"] = nb, nr
    if dec.get("action") in ("BUY", "SELL") and not dec.get("reject"):
        if nr == "HIGH":
            dec["reject"] = "AI เห็นว่าข่าว/เหตุการณ์ตอนนี้เสี่ยงผันผวนสูง จึงไม่เข้า"
            dec["action"] = "WAIT"
        elif dec.get("style") in ("scalp", "intraday") and (
                (side == "BUY" and nb == "BEARISH") or (side == "SELL" and nb == "BULLISH")):
            dec["reject"] = "พาดหัวข่าวชี้ทางตรงข้ามกับทิศที่จะเข้า (%s) จึงไม่เข้า" % nb
            dec["action"] = "WAIT"
    return dec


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


def build_prompt(side, why, a, bid, ask, sess, news_note, acct_line, open_count, recent, headlines=None):
    data = {"price": {"bid": bid, "ask": ask, "spread": round(ask - bid, 2)}, "session": sess,
            "news_calendar": news_note, "headlines": headlines or [], "account": acct_line,
            "open_positions": open_count, "timeframes": a, "recent_decisions": recent}
    return (
        "คุณคือเทรดเดอร์ทองคำ XAUUSD ที่ระวังเงินต้นมาก เน้นกำไรน้อยแต่แน่นอน ไม่ชอบไล่ราคา และยอมไม่เข้าไม้ถ้าไม่สวยจริง\n"
        "โค้ดตรวจพบจังหวะ %s (เหตุผลของโค้ด: %s)\n"
        "หน้าที่ของคุณ: วิเคราะห์ 4 กรอบเวลา (5m, 1h, 1d, 1mn) แล้วตัดสินว่า 'เข้า %s จริง' หรือ 'WAIT' (ห้ามกลับทิศ)\n"
        "ข้อมูล (แท่งเทียน last = [open,high,low,close] ล่าสุดอยู่ท้ายสุด):\n%s\n\n"
        "กติกา:\n"
        "- probability = โอกาสที่ราคาไปถึง TP ก่อนโดน SL ตามความเห็นจริงของคุณ (0 ถึง 1) ตอบตรงไปตรงมา ไม่มั่นใจให้ WAIT\n"
        "- SL วางตามโครงสร้างราคา (เหนือ/ใต้ swing หรือแนวรับต้าน) ห่างอย่างน้อย 1 ATR ของ 5 นาที และไม่เกิน 2.5 ATR ของ 1 ชม.\n"
        "- TP ต้องให้ risk:reward อย่างน้อย %.1f และต้อง 'ไปถึงได้จริง' ตามสไตล์: scalp ไม่เกินราว 1 เท่าของ ATR(1h) จากราคาเข้า, "
        "intraday ไม่เกินราว 2 เท่า, swing/position ไกลกว่านั้นได้ ถ้าไม้นี้มีโอกาสกลับตัวสูงหรือราคาน่าจะวิ่งไม่ไกล ให้เลือก scalp และตั้ง TP ใกล้\n"
        "- timeframe_style: scalp (ไม่กี่ชม.), intraday (ภายในวัน), swing (หลายวัน), position (หลายสัปดาห์ ใช้เมื่อทั้ง 4 กรอบเห็นตรงกันมากเท่านั้น)\n"
        "- ข่าว: news_calendar คือข่าวแรงตามปฏิทิน, headlines คือพาดหัวล่าสุด (อาจเก่าหรือผิดพลาด ใช้ประกอบเท่านั้น) "
        "ประเมิน news_bias = BULLISH/BEARISH/NEUTRAL ต่อราคาทอง และ news_risk = HIGH ถ้ามีเหตุการณ์ที่ทำให้ราคากระโดดได้ มิฉะนั้น LOW "
        "ถ้า news_risk เป็น HIGH หรือข่าวสวนทิศที่จะเข้า (สำหรับ scalp/intraday) ให้ตอบ WAIT\n"
        "- ถ้ามีข่าวแรงภายใน 3 ชั่วโมงข้างหน้า ให้เลือก scalp ที่ TP ใกล้ หรือ WAIT (ไม่ถือไม้ผ่านข่าว)\n"
        "- reasoning และ feeling เขียนเป็นภาษาไทยสั้นๆ กระชับ (feeling = ความรู้สึก/ความมั่นใจของคุณต่อไม้นี้ เหมือนเทรดเดอร์คนหนึ่ง)\n\n"
        "ตอบเป็น JSON เท่านั้น รูปแบบ:\n"
        '{"action":"BUY|SELL|WAIT","probability":0.0,"timeframe_style":"scalp|intraday|swing|position",'
        '"entry":0.0,"sl":0.0,"tp":0.0,"reasoning":"...","feeling":"...","risks":"...",'
        '"news_bias":"BULLISH|BEARISH|NEUTRAL","news_risk":"LOW|HIGH"}'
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
        quiet = self.cfg.silent_idle
        if self.cfg.report_mode == "every":
            self.tg.send(text, silent=quiet)
            return
        last = float(self.db.sget("last_idle_report", "0"))
        if time.time() - last >= 3600:
            self.db.sset("last_idle_report", str(time.time()))
            self.tg.send("🕐 สรุปรายชั่วโมง\n" + text, silent=quiet)


# ----------------------------------------------------------------------------
# แชท Telegram
# ----------------------------------------------------------------------------
HELP = ("คำสั่ง:\n/status สถานะพอร์ต\n/why เหตุผลการตัดสินใจล่าสุด\n/stats สถิติ\n/real ดูบัญชีและไม้จริงใน MT5 (ถ้าเปิดโหมด MT5)\n/shadow เทียบกฎล้วนกับ AI (ไม้เงา)\n/stop หยุดเปิดไม้ใหม่\n"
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
                reply = stats_text(db, cfg.mode) + ("\n\n" + shadow_text(db) if cfg.mode == "signal" else "")
            elif cmd == "/shadow":
                reply = shadow_text(db)
            elif cmd == "/stop":
                db.sset("paused", "1")
                reply = "⏸️ หยุดเปิดไม้ใหม่แล้ว (ไม้ที่เปิดอยู่ยังมี SL/TP คุมอยู่) พิมพ์ /resume เพื่อเริ่มใหม่"
            elif cmd == "/resume":
                db.sset("paused", "0")
                reply = "▶️ กลับมาเทรดต่อแล้ว"
            elif cmd == "/real":
                reply = real_text(cfg)
            elif cmd == "/closeall" and EXEC is not None:
                db.sset("paused", "1")
                res_ = []
                for p in EXEC.positions():
                    ok_, msg_ = EXEC.close(p.ticket)
                    res_.append("#%s %s" % (p.ticket, "ปิดแล้ว" if ok_ else "ปิดไม่สำเร็จ: %s" % msg_))
                reply = "🛑 หยุดเปิดไม้ใหม่ และสั่งปิดไม้จริง: " + (", ".join(res_) if res_ else "ไม่มีไม้จริงเปิดอยู่") + "\nพิมพ์ /resume เมื่อพร้อมให้เทรดต่อ"
            elif cmd == "/closeall" and meta is None:
                db.sset("paused", "1")
                db.sset("closeall_req", now.isoformat())
                reply = ("🛑 หยุดเปิดไม้ใหม่แล้ว และส่งคำสั่ง \"ปิดไม้จริงทั้งหมด\" ให้เครื่อง MT5 (ถ้าเปิดตัวส่งออเดอร์ไว้ จะปิดภายในราว 2–7 นาที)\n"
                         "ถ้าเร่งด่วนให้ปิดในแอป MT5 เองทันที พิมพ์ /resume เมื่อพร้อมให้เทรดต่อ")
            elif cmd == "/yes" and meta is None:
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

    side, why = find_setup(a, True, cfg.loc_mode)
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


def format_signal(now, dec, price, plan, risk_pct, extra=None):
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
    if extra:
        L += extra
    L.append("ผมจะแจ้งเมื่อต้องเลื่อน SL / ปิดเอากำไร / ปิดก่อนข่าว และเมื่อไม้นี้ถึง SL-TP")
    return "\n".join(L)


def sim_paper(db, send, cs5, a1h, now, m=None, soon=None, price=None, close_mode="all"):
    """จำลองไม้ที่แจ้งสัญญาณไว้ด้วยแท่ง 5 นาที ตามโปรไฟล์จัดการไม้ m
    soon = (ชื่อข่าว, เหลืออีกกี่นาที) ถ้าใกล้ข่าวแรง -> ปิดไม้ก่อนข่าว (close_mode: all | profit | off)"""
    m = m or PROFILES["base"]
    atr1h = a1h["atr"] if a1h else None
    for t in db.open_trades():
        pid = str(t["pos_id"])
        if not pid.startswith("P"):
            continue
        side, entry = t["side"], float(t["entry"])
        st = {"side": side, "entry": entry, "R": abs(entry - float(t["sl0"])), "sl0": float(t["sl0"]),
              "sl": float(t["sl"]), "tp": float(t["tp"]), "trail": t["style"] in ("swing", "position")}
        t_open = _pt(t["ts_open"])
        last = db.sget("sim_" + pid)
        last_dt = _pt(last) if last else None
        px, reason = None, ""
        for k, c in enumerate(cs5):
            stt = _pt(c["time"])
            if stt < t_open:
                continue
            if last_dt and stt <= last_dt:
                st_feed(st, c)
                continue
            mom = False
            if m.mom_r:
                mom = mom_flag(side, analyze(cs5[max(0, k - 199):k + 1]))
            res = step_trade(st, c, m, mom, atr1h)
            if st["moved"]:
                new, g = st["moved"]
                db.update_trade_sl(pid, new)
                ex_sl(db, pid, new, send)
                locked = (side == "BUY" and new > entry) or (side == "SELL" and new < entry)
                send("[%s] 🛡️ ไม้ %s ที่แจ้งไว้: กำไรถึง %.1fR แล้ว ให้เลื่อน SL เป็น %.2f (%s)" % (
                    hhmm(now), side, g, new, "ล็อกกำไรไว้" if locked else "ลดความเสี่ยงเหลือ %.1fR" % (abs(entry - new) / st["R"])))
            if res:
                px, reason = res
                break
            db.sset("sim_" + pid, c["time"])
        news_msg = None
        if px is None and soon and close_mode != "off":
            last_px = price if price is not None else (float(cs5[-1]["close"]) if cs5 else None)
            if last_px is not None:
                pnl_now = (last_px - entry) if side == "BUY" else (entry - last_px)
                if close_mode == "all" or pnl_now > 0:
                    px, reason = last_px, "ปิดก่อนข่าว: %s" % soon[0]
                    news_msg = "[%s] 📰 ใกล้ข่าวแรง USD: %s (อีก ~%d นาที) → แนะนำปิดไม้ %s ตอนนี้ที่ ~%.2f (%+.2f$ / %+.1fR)\nถ้าคุณถือไม้นี้อยู่ ให้ปิดในแอป MT5 เพื่อเลี่ยงราคากระโดดตอนข่าวออก" % (
                        hhmm(now), soon[0], soon[1], side, last_px, pnl_now, pnl_now / st["R"] if st["R"] else 0)
        if px is None and cs5 and (now - t_open) > timedelta(days=5):
            px, reason = float(cs5[-1]["close"]), "หมดเวลาถือ 5 วัน"
        if px is not None:
            profit = (px - entry) if side == "BUY" else (entry - px)
            db.close_trade(pid, now.isoformat(), profit, reason)
            ex_close(db, pid, send, reason)
            if news_msg:
                send(news_msg)
            else:
                r_mult = profit / st["R"] if st["R"] else 0
                send("[%s] %s ไม้ %s ที่แจ้งไว้ปิดแล้ว: %s @ %.2f | %+.2f$ (%+.1fR)\nถ้าคุณถือไม้นี้อยู่และ SL/TP ตั้งไว้ถูก มันควรปิดเองแล้ว เช็กในแอป MT5%s" % (
                    hhmm(now), "✅" if profit > 0 else ("➖" if profit == 0 else "❌"), side, reason, px, profit, r_mult,
                    "\n(ข้อนี้ปิดเพราะโมเมนตัมกลับทิศ ถ้าถืออยู่ให้ปิดเองในแอป)" if "โมเมนตัม" in reason else ""))


def shadow_levels(side, entry, a, m, rr):
    """SL/TP ของไม้เงา (กฎล้วน) สูตรเดียวกับ backtest"""
    a5, ah = a["5m"], a["1h"]
    atr5, atr1h = a5["atr"], ah["atr"]
    if not atr5:
        return None
    struct = entry - (a5["low20"] - 0.2 * atr5) if side == "BUY" else (a5["high20"] + 0.2 * atr5) - entry
    sl_dist = min(max(struct, 1.0 * atr5), 2.5 * atr5)
    if atr1h:
        sl_dist = min(sl_dist, 2.5 * atr1h)
    lv = profile_levels(m, side, entry, sl_dist, atr1h, rr)
    if lv is None:
        return None
    return (entry - sl_dist if side == "BUY" else entry + sl_dist), lv[0]


def open_shadow(db, now, side, price, a, m, rr, tag):
    """จดไม้เงา 'กฎล้วน' (ไม่สน AI/ข่าว) ทุกครั้งที่โค้ดเจอจังหวะ ทีละไม้ พร้อมผลตรวจตำแหน่งเข้า 3 แบบ
    ใช้เทียบทีหลังว่า AI และตัวกรองตำแหน่งช่วยหรือไม่ คืน id หรือ None (มีไม้เงาค้างอยู่/คำนวณไม่ได้)"""
    if db.con.execute("SELECT 1 FROM shadow WHERE status='open'").fetchone():
        return None
    lv = shadow_levels(side, price, a, m, rr)
    if lv is None:
        return None
    sl, tp = lv
    f = lambda mode: 1 if location_ok(mode, side, a)[0] else 0
    cur = db.con.execute("INSERT INTO shadow(ts_open,side,entry,sl0,sl,tp,ai,loc_swing,loc_reject,loc_both,status) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,'open')",
                         (now.isoformat(), side, price, sl, sl, tp, tag, f("swing"), f("reject"), f("both")))
    db.con.commit()
    return cur.lastrowid


def shadow_tag(db, sid, tag):
    if sid:
        db.con.execute("UPDATE shadow SET ai=? WHERE id=?", (tag, sid))
        db.con.commit()


def sim_shadow(db, cs5, a1h, now, m):
    """จำลองไม้เงาด้วยแท่ง 5 นาที (ไม่ส่งข้อความ)"""
    atr1h = a1h["atr"] if a1h else None
    for t in db.con.execute("SELECT * FROM shadow WHERE status='open'").fetchall():
        side, entry = t["side"], float(t["entry"])
        R = abs(entry - float(t["sl0"]))
        if R <= 0:
            continue
        st = {"side": side, "entry": entry, "R": R, "sl0": float(t["sl0"]), "sl": float(t["sl"]), "tp": float(t["tp"])}
        t_open = _pt(t["ts_open"])
        key = "shsim_%d" % t["id"]
        last = db.sget(key)
        last_dt = _pt(last) if last else None
        px, reason = None, ""
        for k, c in enumerate(cs5):
            stt = _pt(c["time"])
            if stt < t_open:
                continue
            if last_dt and stt <= last_dt:
                st_feed(st, c)
                continue
            mom = mom_flag(side, analyze(cs5[max(0, k - 199):k + 1])) if m.mom_r else False
            res = step_trade(st, c, m, mom, atr1h)
            if res:
                px, reason = res
                break
            db.sset(key, c["time"])
        if px is None and cs5 and (now - t_open) > timedelta(days=5):
            px, reason = float(cs5[-1]["close"]), "หมดเวลาถือ 5 วัน"
        if px is not None:
            pnl = (px - entry) if side == "BUY" else (entry - px)
            db.con.execute("UPDATE shadow SET status='closed', ts_close=?, r=?, reason=?, sl=? WHERE id=?",
                           (now.isoformat(), pnl / R, reason, st["sl"], t["id"]))
            db.con.commit()


def shadow_text(db):
    rows = db.con.execute("SELECT * FROM shadow WHERE status='closed'").fetchall()
    n_open = db.con.execute("SELECT COUNT(*) FROM shadow WHERE status='open'").fetchone()[0]
    if not rows:
        return "🔬 ไม้เงา (กฎล้วน เทียบ AI/ตำแหน่งเข้า): ยังไม่มีไม้ที่ปิด (ค้างอยู่ %d)" % n_open

    def g(name, sel):
        x = [r["r"] for r in rows if sel(r)]
        if not x:
            return "• %s: -" % name
        w = sum(1 for v in x if v > 0)
        return "• %s: %d ไม้ ชนะ %.0f%% เฉลี่ย %+.2fR รวม %+.1fR" % (name, len(x), w * 100.0 / len(x), sum(x) / len(x), sum(x))

    L = ["🔬 ไม้เงา: จำลองทุกจังหวะที่โค้ดเจอ (ไม่สน AI/ข่าว) ปิดแล้ว %d ไม้ ค้าง %d" % (len(rows), n_open),
         g("กฎล้วนทั้งหมด", lambda r: True),
         "— แยกตามที่ AI ตัดสิน ตอนจังหวะนั้น —",
         g("AI อนุมัติ (แจ้งสัญญาณ)", lambda r: r["ai"] == "APPROVE"),
         g("AI ปัดตก (WAIT)", lambda r: r["ai"] == "WAIT"),
         g("ผ่าน AI แต่ Risk Guard ปัดตก", lambda r: r["ai"] == "guard"),
         g("ถูกบล็อก (ข่าว/หยุดบอท/เพดานขาดทุน)", lambda r: r["ai"] == "blocked"),
         g("ไม่ได้ถาม AI (มีไม้ค้าง/AI ใช้ไม่ได้)", lambda r: r["ai"] in ("busy", "error", "n/a", "no-setup")),
         "— แยกตามตำแหน่งเข้า (ถ้าเปิดตัวกรองนี้) —",
         g("reject ผ่าน", lambda r: r["loc_reject"] == 1),
         g("reject ไม่ผ่าน", lambda r: r["loc_reject"] == 0),
         g("swing ผ่าน", lambda r: r["loc_swing"] == 1),
         g("swing+reject ผ่านทั้งคู่", lambda r: r["loc_both"] == 1)]
    if len(rows) < 30:
        L.append("(ตัวอย่างยังน้อยกว่า 30 ไม้ อย่าเพิ่งสรุปอะไรจากตัวเลขนี้)")
    return "\n".join(L)


MT5_MAGIC = 20261223
EXEC = None  # ตัวส่งออเดอร์ MT5 (ตั้งใน run เมื่อเปิด MT5_EXECUTE=yes)


class MT5Link:
    """เชื่อม MetaTrader 5 (ติดตั้งในเครื่อง Windows เดียวกัน) ผ่านแพ็กเกจ MetaTrader5: ใช้เป็นฟีดราคา และ/หรือส่งออเดอร์"""
    label = "MT5"
    key = None
    TF = {"5m": "TIMEFRAME_M5", "1h": "TIMEFRAME_H1", "1d": "TIMEFRAME_D1", "1mn": "TIMEFRAME_MN1"}

    def __init__(self, cfg, module=None):
        self.cfg = cfg
        self.symbol = cfg.symbol
        if module is None:
            import importlib
            module = importlib.import_module("MetaTrader5")
        self.mt5 = module

    def connect(self):
        m, c = self.mt5, self.cfg
        kw = {}
        if c.mt5_path:
            kw["path"] = c.mt5_path
        if c.mt5_login:
            kw.update(login=int(c.mt5_login), password=c.mt5_password, server=c.mt5_server)
        if not m.initialize(**kw):
            return "เชื่อม MT5 ไม่ได้ (เปิดโปรแกรม MT5 และล็อกอินไว้หรือยัง?): %s" % (m.last_error(),)
        if m.account_info() is None:
            return "MT5 ยังไม่ได้ล็อกอินบัญชี"
        if not m.symbol_select(self.symbol, True):
            return "ไม่พบสัญลักษณ์ %s ใน MT5 (ตั้ง Secret/ตัวแปร SYMBOL ให้ตรงกับที่เห็นใน Market Watch)" % self.symbol
        return None

    def shutdown(self):
        try:
            self.mt5.shutdown()
        except Exception:
            pass

    def kind(self):
        return {0: "demo", 1: "contest", 2: "real"}.get(getattr(self.mt5.account_info(), "trade_mode", -1), "unknown")

    def check_exec(self):
        """ตรวจก่อนส่งออเดอร์จริง คืนข้อความผิดพลาด หรือ None ถ้าพร้อม"""
        c = self.cfg
        k = self.kind()
        if c.mt5_account not in ("demo", "real"):
            return "MT5_ACCOUNT ต้องเป็น demo หรือ real"
        if k != c.mt5_account:
            return "กันพลาด: ตั้งไว้ว่าบัญชี %s แต่บัญชีที่ล็อกอินอยู่เป็น %s จึงไม่ส่งออเดอร์" % (c.mt5_account, k)
        if k == "real" and not c.live_ok:
            return "กันพลาด: บัญชีจริงต้องตั้ง LIVE_CONFIRMED=yes ด้วย บอทจึงไม่ส่งออเดอร์"
        ti = self.mt5.terminal_info()
        if ti is not None and not getattr(ti, "trade_allowed", True):
            return "ปุ่ม Algo Trading ใน MT5 ยังปิดอยู่ (กดให้เป็นสีเขียว) ส่งออเดอร์ไม่ได้"
        return None

    def spec(self):
        si = self.mt5.symbol_info(self.symbol)
        return {"minVolume": si.volume_min, "volumeStep": si.volume_step, "maxVolume": si.volume_max,
                "contractSize": si.trade_contract_size, "digits": si.digits}

    def tick(self):
        t = self.mt5.symbol_info_tick(self.symbol)
        return float(t.bid), float(t.ask)

    def per_lot(self, price, spec, currency):
        """เงินสกุลบัญชีต่อราคาขยับ 1.00 ต่อ 1 ล็อต (ใช้ที่ MT5 คำนวณให้ แม่นกว่าสูตร)"""
        try:
            v = self.mt5.order_calc_profit(self.mt5.ORDER_TYPE_BUY, self.symbol, 1.0, price, price + 1.0)
            if v and v > 0:
                return float(v)
        except Exception:
            pass
        return per_lot_value(self.cfg, spec, currency)

    def candles(self, tf, limit):
        rates = self.mt5.copy_rates_from_pos(self.symbol, getattr(self.mt5, self.TF[tf]), 0, limit)
        if rates is None or len(rates) == 0:
            raise RuntimeError("MT5 ไม่ส่งแท่งเทียน %s (%s)" % (tf, self.mt5.last_error()))
        off = float(self.cfg.mt5_tz_h) * 3600
        out = [{"time": datetime.fromtimestamp(int(r["time"]) - off, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]), "close": float(r["close"]),
                "tickVolume": 0} for r in rates]
        out.sort(key=lambda x: x["time"])
        return out

    def positions(self):
        ps = self.mt5.positions_get(symbol=self.symbol) or []
        return [p for p in ps if getattr(p, "magic", MT5_MAGIC) == MT5_MAGIC]

    def position(self, ticket):
        ps = self.mt5.positions_get(ticket=int(ticket)) or []
        return ps[0] if ps else None

    def _send(self, req, fills=None):
        """ส่งคำสั่ง ลองโหมด filling อื่นเฉพาะเมื่อโบรกเกอร์ไม่รองรับโหมดนั้น (ไม่ส่งซ้ำกรณีอื่น กันเปิดซ้ำ)"""
        m = self.mt5
        res = None
        okc = (m.TRADE_RETCODE_DONE, getattr(m, "TRADE_RETCODE_PLACED", 10008))
        for fill in (fills or (m.ORDER_FILLING_IOC, m.ORDER_FILLING_FOK, m.ORDER_FILLING_RETURN)):
            r = dict(req, type_filling=fill)
            res = m.order_send(r)
            if res is None:
                return None, "order_send ไม่ตอบ: %s" % (m.last_error(),)
            if res.retcode in okc:
                return res, "ok"
            if res.retcode != getattr(m, "TRADE_RETCODE_INVALID_FILL", 10030):
                break
        return None, "โบรกเกอร์ปฏิเสธ retcode=%s %s" % (res.retcode, getattr(res, "comment", ""))

    def open(self, side, lots, sl, tp):
        m = self.mt5
        bid, ask = self.tick()
        dg = int(self.spec()["digits"])
        req = {"action": m.TRADE_ACTION_DEAL, "symbol": self.symbol, "volume": float(lots),
               "type": m.ORDER_TYPE_BUY if side == "BUY" else m.ORDER_TYPE_SELL,
               "price": ask if side == "BUY" else bid, "sl": round(sl, dg), "tp": round(tp, dg), "deviation": 30,
               "magic": MT5_MAGIC, "comment": "aigold", "type_time": m.ORDER_TIME_GTC}
        res, msg = self._send(req)
        if res is None:
            return None, msg
        ticket = getattr(res, "position", 0) or getattr(res, "order", 0)
        if not self.position(ticket):
            ps = sorted(self.positions(), key=lambda p: getattr(p, "time", 0))
            if ps:
                ticket = ps[-1].ticket
        return int(ticket), "ok @ %s" % getattr(res, "price", "?")

    def orders(self):
        os_ = self.mt5.orders_get(symbol=self.symbol) or []
        return [o for o in os_ if getattr(o, "magic", MT5_MAGIC) == MT5_MAGIC]

    def order(self, ticket):
        os_ = self.mt5.orders_get(ticket=int(ticket)) or []
        return os_[0] if os_ else None

    def position_by_order(self, order_ticket):
        for p in self.positions():
            if getattr(p, "identifier", p.ticket) == int(order_ticket) or p.ticket == int(order_ticket):
                return p
        return None

    def place_pending(self, kind, lots, price, sl, tp):
        m = self.mt5
        tmap = {"Buy Limit": m.ORDER_TYPE_BUY_LIMIT, "Sell Limit": m.ORDER_TYPE_SELL_LIMIT,
                "Buy Stop": m.ORDER_TYPE_BUY_STOP, "Sell Stop": m.ORDER_TYPE_SELL_STOP}
        if kind not in tmap:
            return None, "ไม่รู้จักชนิดออเดอร์รอ %s" % kind
        dg = int(self.spec()["digits"])
        req = {"action": m.TRADE_ACTION_PENDING, "symbol": self.symbol, "volume": float(lots), "type": tmap[kind],
               "price": round(price, dg), "sl": round(sl, dg), "tp": round(tp, dg), "magic": MT5_MAGIC,
               "comment": "aigold", "type_time": m.ORDER_TIME_GTC}
        res, msg = self._send(req, (m.ORDER_FILLING_RETURN, m.ORDER_FILLING_IOC, m.ORDER_FILLING_FOK))
        if res is None:
            return None, msg
        return int(getattr(res, "order", 0)), "ok"

    def remove_order(self, ticket):
        m = self.mt5
        res = m.order_send({"action": m.TRADE_ACTION_REMOVE, "order": int(ticket)})
        return res is not None and res.retcode == m.TRADE_RETCODE_DONE

    def modify_sl(self, ticket, new_sl):
        m = self.mt5
        p = self.position(ticket)
        if not p:
            return False, "ไม่พบไม้จริง (อาจปิดไปแล้ว)"
        dg = int(self.spec()["digits"])
        res = m.order_send({"action": m.TRADE_ACTION_SLTP, "symbol": self.symbol, "position": int(ticket),
                            "sl": round(new_sl, dg), "tp": p.tp, "magic": MT5_MAGIC})
        if res is None or res.retcode != m.TRADE_RETCODE_DONE:
            return False, "เลื่อน SL ไม่สำเร็จ: %s" % (getattr(res, "comment", None) or m.last_error(),)
        return True, "ok"

    def close(self, ticket):
        m = self.mt5
        p = self.position(ticket)
        if not p:
            return None, "ไม่พบไม้จริง (ปิดไปแล้ว)"
        bid, ask = self.tick()
        buy = p.type == m.ORDER_TYPE_BUY
        req = {"action": m.TRADE_ACTION_DEAL, "symbol": self.symbol, "volume": p.volume, "position": int(ticket),
               "type": m.ORDER_TYPE_SELL if buy else m.ORDER_TYPE_BUY, "price": bid if buy else ask, "deviation": 30,
               "magic": MT5_MAGIC, "comment": "aigold close", "type_time": m.ORDER_TIME_GTC}
        res, msg = self._send(req)
        return (res is not None), msg

    def deal_profit(self, ticket):
        try:
            ds = self.mt5.history_deals_get(position=int(ticket)) or []
            return sum(float(getattr(d, "profit", 0)) + float(getattr(d, "commission", 0)) + float(getattr(d, "swap", 0))
                       for d in ds) if ds else None
        except Exception:
            return None


def _ex_size(cfg, fill, side, sl, send):
    """คำนวณล็อตจากความเสี่ยง % คืน (lots, risk%) หรือ None ถ้าไม่ควรส่ง (พร้อมแจ้งเหตุผล)"""
    ai = EXEC.mt5.account_info()
    equity, cur = float(ai.equity), ai.currency
    spec = EXEC.spec()
    dist = abs(fill - sl)
    if dist <= 0 or (side == "BUY" and sl >= fill) or (side == "SELL" and sl <= fill):
        send("⚠️ ไม่ส่งออเดอร์จริง: SL อยู่ผิดด้านของราคาเข้า (%.2f vs SL %.2f)" % (fill, sl))
        return None
    pl = EXEC.per_lot(fill, spec, cur)
    lots, _a = calc_lots(equity, cfg.risk_pct, dist, spec, pl)
    lots = min(lots, cfg.mt5_max_lots)
    step = float(spec["volumeStep"])
    lots = round(math.floor(lots / step + 1e-9) * step, 4)
    if lots < float(spec["minVolume"]):
        send("⚠️ ไม่ส่งออเดอร์จริง: ล็อตที่ได้ (%s) ต่ำกว่าขั้นต่ำของโบรกเกอร์ (%s)" % (lots, spec["minVolume"]))
        return None
    risk = lots * dist * pl / equity * 100.0
    if risk > cfg.risk_pct * 2:
        send("⚠️ ไม่ส่งออเดอร์จริง: ล็อตต่ำสุดที่ส่งได้ (%s) จะเสี่ยง %.1f%% ของพอร์ต เกินเพดาน %.1f%%" % (lots, risk, cfg.risk_pct * 2))
        return None
    return lots, risk


def ex_open(cfg, db, pid, side, price, sl, tp, send):
    """ส่งออเดอร์จริง (ถ้าเปิดโหมดไว้) ตามสัญญาณที่เพิ่งแจ้ง ล็อตคิดจากความเสี่ยง % และไม่เกินเพดาน MT5_MAX_LOTS"""
    if EXEC is None:
        return
    try:
        if len(EXEC.positions()) + len(EXEC.orders()) >= cfg.max_open:
            send("⚠️ ไม่ส่งออเดอร์จริง: มีไม้จริงหรือออเดอร์รออยู่แล้ว (MAX_OPEN=%d)" % cfg.max_open)
            return
        bid, ask = EXEC.tick()
        fill = ask if side == "BUY" else bid
        if abs(fill - price) > 0.25 * abs(price - sl):
            send("⚠️ ไม่ส่งออเดอร์จริง: ราคาตลาด %.2f ห่างจากราคาสัญญาณ %.2f เกินไปแล้ว (ไม่ไล่ราคา)" % (fill, price))
            return
        sz = _ex_size(cfg, fill, side, sl, send)
        if sz is None:
            return
        lots, risk = sz
        ticket, msg = EXEC.open(side, lots, sl, tp)
        if not ticket:
            send("❌ ส่งออเดอร์จริงไม่สำเร็จ: %s\nไม้นี้ยังนับเป็นไม้จำลองต่อไป" % msg)
            return
        db.sset("mt5t_" + pid, str(ticket))
        send("🤖 ส่งออเดอร์จริงแล้ว: %s %s ล็อต | ticket %s | SL %.2f TP %.2f | เสี่ยง ~%.2f%% ของพอร์ต" % (
            side, lots, ticket, sl, tp, risk))
    except Exception as e:
        traceback.print_exc()
        send("❌ ส่งออเดอร์จริงมีปัญหา: %s\nไม้นี้ยังนับเป็นไม้จำลองต่อไป ตรวจไม้ในแอป MT5 ด้วย" % str(e)[:200])


def _pending_valid(side, kind, price, bid, ask):
    """ราคารอต้องอยู่ถูกด้านของราคาตลาด ไม่งั้นโบรกเกอร์ปฏิเสธ (หรือควรเข้าตลาดไปเลย)"""
    if kind == "Buy Limit":
        return side == "BUY" and price < ask - 1e-9
    if kind == "Buy Stop":
        return side == "BUY" and price > ask + 1e-9
    if kind == "Sell Limit":
        return side == "SELL" and price > bid + 1e-9
    if kind == "Sell Stop":
        return side == "SELL" and price < bid - 1e-9
    return False


def ex_pending(cfg, db, pid, side, kind, price, sl, tp, valid_until, send):
    """ตั้งออเดอร์รอที่ราคาตามสัญญาณ (หมดเวลาแล้วบอทจะยกเลิกให้) ล็อตคิดจากระยะ SL ที่ราคารอ"""
    try:
        if len(EXEC.positions()) + len(EXEC.orders()) >= cfg.max_open:
            send("⚠️ ไม่ตั้งออเดอร์รอ: มีไม้จริงหรือออเดอร์รออยู่แล้ว (MAX_OPEN=%d)" % cfg.max_open)
            return
        sz = _ex_size(cfg, price, side, sl, send)
        if sz is None:
            return
        lots, risk = sz
        ticket, msg = EXEC.place_pending(kind, lots, price, sl, tp)
        if not ticket:
            send("❌ ตั้งออเดอร์รอไม่สำเร็จ: %s\nไม้นี้ยังนับเป็นไม้จำลองต่อไป" % msg)
            return
        db.sset("mt5o_" + pid, str(ticket))
        send("📌 ตั้งออเดอร์รอแล้ว: %s %s ล็อต @ %.2f | SL %.2f TP %.2f | เสี่ยง ~%.2f%% | ยกเลิกเองถ้าไม่แมตช์ก่อน %s UTC" % (
            kind, lots, price, sl, tp, risk, valid_until.strftime("%H:%M")))
    except Exception as e:
        traceback.print_exc()
        send("❌ ตั้งออเดอร์รอมีปัญหา: %s" % str(e)[:200])


def ex_track_pending(db, pid, valid_until, now, send):
    o = db.sget("mt5o_" + pid)
    if not o or db.sget("mt5t_" + pid):
        return
    try:
        if EXEC.order(o):
            if now > valid_until:
                EXEC.remove_order(o)
                db.sset("mt5o_" + pid, "")
                send("⏱️ ยกเลิกออเดอร์รอ #%s: ราคาไม่มาถึงก่อนหมดเวลา (ไม่ไล่ราคา)" % o)
            return
        p = EXEC.position_by_order(o)
        db.sset("mt5o_" + pid, "")
        if p:
            db.sset("mt5t_" + pid, str(p.ticket))
            send("✅ ออเดอร์รอแมตช์แล้ว: ไม้จริง ticket %s @ %s SL %s TP %s" % (p.ticket, p.price_open, p.sl, p.tp))
        else:
            send("ℹ️ ออเดอร์รอ #%s หายไป (ถูกยกเลิก/หมดอายุที่โบรกเกอร์) ไม่มีไม้จริงเปิดจากสัญญาณนี้" % o)
    except Exception as e:
        send("⚠️ ตรวจออเดอร์รอมีปัญหา: %s" % str(e)[:150])


def ex_cancel_pending(db, pid, send, why=""):
    o = db.sget("mt5o_" + pid)
    if not o or EXEC is None:
        return
    try:
        if EXEC.order(o):
            EXEC.remove_order(o)
            send("⏱️ ยกเลิกออเดอร์รอ #%s (%s)" % (o, why))
    except Exception as e:
        send("⚠️ ยกเลิกออเดอร์รอไม่สำเร็จ: %s\nให้ลบเองในแอป MT5" % str(e)[:150])
    db.sset("mt5o_" + pid, "")


def ex_sl(db, pid, new_sl, send):
    t = db.sget("mt5t_" + str(pid)) if EXEC is not None else None
    if not t:
        return
    try:
        ok, msg = EXEC.modify_sl(t, new_sl)
        send("🤖 เลื่อน SL ไม้จริง ticket %s เป็น %.2f แล้ว" % (t, new_sl) if ok else "⚠️ เลื่อน SL ไม้จริง ticket %s ไม่สำเร็จ: %s\nให้เลื่อนเองในแอป MT5" % (t, msg))
    except Exception as e:
        send("⚠️ เลื่อน SL ไม้จริงมีปัญหา: %s\nให้เลื่อนเองในแอป MT5" % str(e)[:150])


def ex_close(db, pid, send, reason=""):
    t = db.sget("mt5t_" + str(pid)) if EXEC is not None else None
    if not t:
        return
    try:
        ok, msg = EXEC.close(t)
        if ok:
            send("🤖 ปิดไม้จริง ticket %s แล้ว (%s)" % (t, reason))
        elif ok is None:
            pr = EXEC.deal_profit(t)
            if pr is not None:
                send("🤖 ไม้จริง ticket %s ปิดแล้ว (โดย SL/TP) ผลจริง %+.2f (สกุลบัญชี รวมค่าธรรมเนียม)" % (t, pr))
        else:
            send("⚠️ ปิดไม้จริง ticket %s ไม่สำเร็จ: %s\nให้ปิดเองในแอป MT5" % (t, msg))
        if ok is not False:
            db.sset("mt5t_" + str(pid), "")
    except Exception as e:
        send("⚠️ ปิดไม้จริงมีปัญหา: %s\nให้ปิดเองในแอป MT5" % str(e)[:150])


def real_text(cfg):
    if EXEC is None:
        return "ยังไม่ได้เปิดส่งออเดอร์จริง (ตั้ง MT5=yes และ MT5_EXECUTE=yes บนเครื่อง Windows)"
    ai = EXEC.mt5.account_info()
    L = ["🤖 บัญชี MT5 (%s) | Balance %.2f | Equity %.2f %s | เพดานล็อต %s" % (
        EXEC.kind(), float(ai.balance), float(ai.equity), ai.currency, cfg.mt5_max_lots)]
    ps = EXEC.positions()
    for p in ps:
        L.append("ไม้จริง #%s %s %s ล็อต @ %s SL %s TP %s กำไร %+.2f" % (
            p.ticket, "BUY" if p.type == EXEC.mt5.ORDER_TYPE_BUY else "SELL", p.volume, p.price_open, p.sl, p.tp, float(p.profit)))
    if not ps:
        L.append("ไม่มีไม้จริงเปิดอยู่")
    return "\n".join(L)


def write_feed(db, now, path="data/signal_feed.json"):
    """เขียนสัญญาณ/ไม้ล่าสุดเป็นไฟล์ JSON (ขึ้นสาขา data พร้อมฐานข้อมูล) ให้เครื่องที่เปิด MT5 อ่านไปส่งออเดอร์"""
    rows = list(db.open_trades()) + list(db.closed_trades((now - timedelta(days=2)).isoformat()))
    out = []
    for t in rows:
        pid = str(t["pos_id"])
        if not pid.startswith("P"):
            continue
        plan = None
        try:
            raw = db.sget("plan_" + pid)
            plan = json.loads(raw) if raw else None
        except Exception:
            plan = None
        out.append({"pos_id": pid, "side": t["side"], "entry": t["entry"], "sl0": t["sl0"], "sl": t["sl"], "tp": t["tp"],
                    "style": t["style"], "ts_open": t["ts_open"], "status": t["status"], "ts_close": t["ts_close"],
                    "close_reason": t["close_reason"], "plan": plan})
    doc = {"version": 1, "generated_at": now.isoformat(), "closeall_req": db.sget("closeall_req"), "trades": out}
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)
    return doc


def exec_sync(cfg, db, feed, now, send, stale_min=20):
    """ตัวส่งออเดอร์บนเครื่อง MT5: อ่านสัญญาณจากฟีด แล้วเปิด/ตั้งออเดอร์รอ/เลื่อน SL/ปิด ไม้จริงให้ตรงกับไม้ที่บอทแจ้ง (ทำซ้ำได้ ไม่เปิดซ้ำ)"""
    if EXEC is None:
        return
    age = (now - _pt(feed["generated_at"])).total_seconds() / 60.0
    stale = age > stale_min
    if stale and time.time() - float(db.sget("exec_stale_ts", "0")) > 1800:
        db.sset("exec_stale_ts", str(time.time()))
        send("⚠️ ฟีดสัญญาณเก่า %d นาทีแล้ว (บอทบน GitHub อาจหยุด) ตัวส่งออเดอร์จะไม่เปิดไม้ใหม่จนกว่าฟีดจะอัปเดต ไม้ที่เปิดอยู่ยังมี SL/TP คุมอยู่" % age)
    req = feed.get("closeall_req")
    if req and req > db.sget("exec_closeall_done", ""):
        db.sset("exec_closeall_done", req)
        res = []
        for o in EXEC.orders():
            EXEC.remove_order(o.ticket)
            res.append("ลบออเดอร์รอ #%s" % o.ticket)
        for p in EXEC.positions():
            ok, msg = EXEC.close(p.ticket)
            res.append("#%s %s" % (p.ticket, "ปิดแล้ว" if ok else "ปิดไม่สำเร็จ: %s" % msg))
        send("🛑 ได้รับคำสั่ง /closeall: " + (", ".join(res) if res else "ไม่มีไม้จริงหรือออเดอร์รอ"))
    for t in feed.get("trades", []):
        pid = str(t["pos_id"])
        done = db.sget("mt5d_" + pid)
        plan = t.get("plan") or {}
        vu = _pt(plan["valid_until"]) if plan.get("valid_until") else _pt(t["ts_open"]) + timedelta(minutes=10)
        if t["status"] == "open":
            if done is None:
                if stale:
                    continue
                if now > vu:
                    db.sset("mt5d_" + pid, "expired")
                    continue
                bid, ask = EXEC.tick()
                pend = plan.get("pending")
                if pend and cfg.exec_pending and _pending_valid(t["side"], pend[0], float(pend[1]), bid, ask):
                    db.sset("mt5d_" + pid, "1")
                    ex_pending(cfg, db, pid, t["side"], pend[0], float(pend[1]), float(t["sl0"]), float(t["tp"]), vu, send)
                else:
                    px = ask if t["side"] == "BUY" else bid
                    chase = plan.get("chase")
                    if chase and ((t["side"] == "BUY" and px > chase) or (t["side"] == "SELL" and px < chase)):
                        db.sset("mt5d_" + pid, "chase")
                        send("⚠️ ข้ามไม้ %s ที่แจ้ง: ราคาตลาด %.2f เลยโซนเข้า (%.2f) ไม่ไล่ราคา" % (t["side"], px, chase))
                        continue
                    db.sset("mt5d_" + pid, "1")
                    ex_open(cfg, db, pid, t["side"], float(t["entry"]), float(t["sl0"]), float(t["tp"]), send)
            ex_track_pending(db, pid, vu, now, send)
            tk = db.sget("mt5t_" + pid)
            if tk and abs(float(t["sl"]) - float(db.sget("mt5sl_" + pid, t["sl0"]))) > 1e-9:
                db.sset("mt5sl_" + pid, str(t["sl"]))
                ex_sl(db, pid, float(t["sl"]), send)
        else:
            if db.sget("mt5t_" + pid):
                ex_close(db, pid, send, t.get("close_reason") or "ไม้ที่แจ้งปิดแล้ว")
            elif db.sget("mt5o_" + pid):
                ex_cancel_pending(db, pid, send, "ไม้ที่แจ้งปิดแล้ว")
            elif done is None:
                db.sset("mt5d_" + pid, "closed-before")


def fetch_feed_remote():
    repo = env("GITHUB_REPO", "syxnano/ai-gold-bot")
    url = env("FEED_URL", "https://api.github.com/repos/%s/contents/data/signal_feed.json?ref=data" % repo)
    h = {"Accept": "application/vnd.github.raw+json"}
    if env("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + env("GITHUB_TOKEN")
    return http("GET", url, h, timeout=30, retries=1)


def exec_heartbeat(url):
    """ping ไปบริการเฝ้าระวังฟรี (เช่น healthchecks.io) ทุกรอบ ถ้าเงียบเกินเวลา บริการนั้นจะแจ้งเตือนเอง
    ใช้ได้กับกรณีคอมดับ/เน็ตหลุด/โปรแกรมค้าง ที่ตัวมันเองส่งข้อความไม่ได้"""
    if not url:
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "aigoldbot"})
        with urllib.request.urlopen(req, timeout=15, context=ssl_ctx()) as r:
            r.read(64)
        return True
    except Exception:
        return False


def exec_health(db, link, send):
    """แจ้งเมื่อสถานะ MT5 เปลี่ยน: ปุ่ม Algo Trading ถูกปิด / terminal หลุดเซิร์ฟเวอร์ / กลับมาปกติ"""
    ti = link.mt5.terminal_info()
    if ti is None:
        return None
    if not getattr(ti, "connected", True):
        state = "disc"
    elif not getattr(ti, "trade_allowed", True):
        state = "noalgo"
    else:
        state = "ok"
    prev = db.sget("exec_health", "ok")
    if state != prev:
        db.sset("exec_health", state)
        if state == "noalgo":
            send("⛔ ปุ่ม Algo Trading ใน MT5 ถูกปิด ตัวส่งออเดอร์ส่งคำสั่งไม่ได้ (ไม้ที่เปิดอยู่ยังมี SL/TP ที่โบรกเกอร์คุม) กดให้เป็นสีเขียวอีกครั้ง")
        elif state == "disc":
            send("⛔ MT5 ไม่ได้เชื่อมต่อกับเซิร์ฟเวอร์โบรกเกอร์ (เช็กเน็ตหรือสถานะมุมขวาล่างของ MT5)")
        else:
            send("✅ MT5 กลับมาปกติ (เชื่อมต่อแล้ว และ Algo Trading เปิดอยู่)")
    return state


_STOP_SENT = [False]


def install_stop_alert(send):
    """ส่งข้อความเมื่อโปรแกรมถูกปิด (กด X ที่หน้าต่าง, Ctrl+C, ปิดเครื่อง/ล็อกเอาต์) ปิดด้วยการดับไฟ/เน็ตหลุดใช้ heartbeat แทน"""
    def notify(reason):
        if _STOP_SENT[0]:
            return
        _STOP_SENT[0] = True
        try:
            send("⛔ ตัวส่งออเดอร์ MT5 หยุดทำงาน (%s) ไม้จริงที่เปิดอยู่ยังมี SL/TP ที่โบรกเกอร์คุม แต่จะไม่เลื่อน SL/ปิดตามบอทจนกว่าจะเปิดใหม่" % reason)
        except Exception:
            pass
    import atexit
    atexit.register(notify, "ปิดโปรแกรม")
    if os.name == "nt":
        try:
            import ctypes
            handler_t = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
            names = {0: "กด Ctrl+C", 1: "Ctrl+Break", 2: "ปิดหน้าต่าง", 5: "ล็อกเอาต์", 6: "ปิดเครื่อง"}

            def _h(ev):
                notify(names.get(ev, "ถูกปิด"))
                return 0
            _KEEP.append(handler_t(_h))
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_KEEP[-1], 1)
        except Exception as e:
            print("ติดตั้งตัวแจ้งตอนปิดไม่สำเร็จ:", str(e)[:100])
    return notify


_KEEP = []


def executor_main():
    """รันบนเครื่อง Windows ที่เปิด MT5: python bot.py executor  (สัญญาณยังมาจากบอทบน GitHub เหมือนเดิม)"""
    global EXEC
    cfg = Cfg()
    cfg.mt5 = True
    tg = TG(cfg.tg_token, cfg.tg_chat)
    db = DB("data/exec.db")
    poll = max(30, int(env_f("EXEC_POLL_S", 90)))
    link = None
    print("ตัวส่งออเดอร์ MT5 เริ่มทำงาน ตรวจฟีดทุก %d วินาที" % poll)
    hb_url = env("HEARTBEAT_URL")
    install_stop_alert(tg.send)
    while True:
        try:
            if link is not None and link.mt5.account_info() is None:
                link.shutdown()
                link = EXEC = None
                tg.send("⚠️ MT5 หลุดการเชื่อมต่อ กำลังต่อใหม่")
            if link is None:
                link = MT5Link(cfg)
                err = link.connect() or link.check_exec()
                if err:
                    if time.time() - float(db.sget("exec_err_ts", "0")) > 1800:
                        db.sset("exec_err_ts", str(time.time()))
                        tg.send("⛔ MT5: " + err)
                    link.shutdown()
                    link = None
                    time.sleep(120)
                    continue
                EXEC = link
                ai = link.mt5.account_info()
                tg.send("✅ ตัวส่งออเดอร์ MT5 เชื่อมต่อแล้ว (บัญชี %s | Equity %.2f %s | เพดานล็อต %s) สัญญาณยังมาจากบอทบน GitHub" % (
                    link.kind(), float(ai.equity), ai.currency, cfg.mt5_max_lots))
            exec_health(db, link, tg.send)
            exec_sync(cfg, db, fetch_feed_remote(), datetime.now(UTC), tg.send)
            exec_heartbeat(hb_url)
        except Exception as e:
            traceback.print_exc()
            if time.time() - float(db.sget("exec_ex_ts", "0")) > 1800:
                db.sset("exec_ex_ts", str(time.time()))
                try:
                    tg.send("⚠️ ตัวส่งออเดอร์ MT5 มีปัญหา (จะลองใหม่เอง): %s" % str(e)[:200])
                except Exception:
                    pass
        time.sleep(poll)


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
    m = PROFILES.get(cfg.mgmt_name, PROFILES["base"])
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

    soon = news_soon_event(db, now, cfg.news_close_min) if cfg.news_close_mode != "off" else None
    sim_paper(db, tg.send, cs["5m"], a.get("1h"), now, m, soon, price, cfg.news_close_mode)
    open_tr = db.open_trades()
    sid = None
    try:
        sim_shadow(db, cs["5m"], a.get("1h"), now, m)
        side0, _w0 = find_setup(a, True, "off")
        if side0:
            sid = open_shadow(db, now, side0, price, a, m, cfg.min_rr, "busy" if len(open_tr) >= cfg.max_open else "n/a")
    except Exception as e:
        print("ไม้เงามีปัญหา (ข้ามไป ไม่กระทบสัญญาณ):", str(e)[:150])

    def sum_r(rows):
        return sum((r["profit"] or 0) / abs(r["entry"] - r["sl0"]) for r in rows if abs(r["entry"] - r["sl0"]) > 0)

    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily_loss = max(0.0, -sum_r(db.closed_trades(day0.isoformat()))) * cfg.risk_pct
    weekly_loss = max(0.0, -sum_r(db.closed_trades((day0 - timedelta(days=now.weekday())).isoformat()))) * cfg.risk_pct
    paused = db.sget("paused") == "1"
    news = news_block(db, now, cfg.news_before, cfg.news_after)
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

    side, why = find_setup(a, True, cfg.loc_mode)
    if not side:
        shadow_tag(db, sid, "no-setup")
        db.add_decision("idle", "WAIT", now, price=price, note=why)
        msg = "[%s] 🔍 ไม่เข้า | ทอง %.2f | %s" % (hhmm(now), price, why)
        if blocks:
            msg += "\n(ข้อจำกัดตอนนี้: %s)" % ", ".join(blocks)
        rep.idle(now, msg)
        return
    if blocks:
        shadow_tag(db, sid, "blocked")
        db.add_decision("blocked", "WAIT", now, price=price, note=", ".join(blocks))
        rep.idle(now, "[%s] ⛔ เจอจังหวะ %s แต่ไม่แจ้งเข้า | ทอง %.2f | %s" % (hhmm(now), side, price, ", ".join(blocks)))
        return

    last_ai = float(db.sget("last_ai_ts", "0"))
    if time.time() - last_ai < 15 * 60 and db.sget("last_ai_side") == side and db.sget("last_ai_action") == "WAIT":
        shadow_tag(db, sid, "WAIT")
        rep.idle(now, "[%s] 🤔 ไม่เข้า | ทอง %.2f | เพิ่งให้ AI ดู %s ไปแล้วและตอบ WAIT รอสัญญาณที่เปลี่ยนไปก่อน" % (hhmm(now), price, side))
        return

    eff_min = m.min_rr if m.min_rr is not None else cfg.min_rr
    CFG_MIN_RR[0] = eff_min
    a5 = a["5m"]["atr"]
    a1h = a["1h"]["atr"] if a.get("1h") else None
    recent = [{"t": d["ts"][11:16], "action": d["action"], "note": (d["reasoning"] or d["note"] or "")[:100]}
              for d in db.last_decisions(3)]
    up = news_upcoming(db, now, 6)
    news_note = "; ".join(up) if up else "ไม่มีข่าวแรง USD ภายใน 6 ชั่วโมงข้างหน้า"
    heads = []
    if cfg.use_headlines:
        try:
            heads = format_headlines(fetch_headlines(db, now), now)
        except Exception as e:
            print("พาดหัวข่าวมีปัญหา:", str(e)[:120])
    prompt = build_prompt(side, why, a, price, price, sess, news_note, "โหมดสัญญาณ (ผู้ใช้เข้าไม้เอง)", 0, recent, heads)
    try:
        text, who = ask_ai(cfg, prompt, True)
        obj = parse_json(text)
    except Exception as e:
        note = "AI ใช้ไม่ได้/ตอบผิดรูปแบบ จึงไม่เดา ไม่เข้า (%s)" % str(e)[:120]
        shadow_tag(db, sid, "error")
        db.add_decision("ai_error", "WAIT", now, price=price, note=note)
        rep.idle(now, "[%s] ⚠️ เจอจังหวะ %s แต่ไม่แจ้งเข้า | %s" % (hhmm(now), side, note))
        return

    dec = validate_ai(obj, side, price, price, a5, a1h, cfg)
    dec = news_gate(dec, obj, side)
    if dec["action"] in ("BUY", "SELL"):
        lv = profile_levels(m, dec["action"], price, abs(price - dec["sl"]), a1h, cfg.min_rr,
                            tp_dist_in=abs(dec["tp"] - price))
        if lv is None:
            dec["reject"] = "ระยะ TP/RR ไม่ผ่านโปรไฟล์จัดการไม้ (%s)" % m.name
            dec["action"] = "WAIT"
        else:
            dec["tp"] = lv[0]
    db.sset("last_ai_ts", time.time())
    db.sset("last_ai_side", side)
    db.sset("last_ai_action", dec["action"])
    ctx = {"paused": paused, "fresh": True, "market_ok": True, "market_note": sess, "news": news,
           "daily_loss": daily_loss, "weekly_loss": weekly_loss}
    old_rr = cfg.min_rr
    cfg.min_rr = eff_min
    try:
        ok, reason, _, _ = risk_guard(cfg, dec, price, price, 1000000.0, PAPER_SPEC, 100.0, len(open_tr), ctx)
    finally:
        cfg.min_rr = old_rr
    nb, nr = dec.get("news_bias", "NEUTRAL"), dec.get("news_risk", "LOW")
    shadow_tag(db, sid, "APPROVE" if ok else ("WAIT" if dec["action"] == "WAIT" else "guard"))
    if not ok:
        why_no = dec["reject"] or reason
        db.add_decision("ai_wait" if dec["action"] == "WAIT" else "guard", "WAIT", now, price=price, prob=dec["prob"],
                        style=dec["style"], reasoning=dec["reasoning"], feeling=dec["feeling"],
                        note="%s | news=%s/%s" % (why_no, nb, nr))
        msg = "[%s] 🤔 ไม่เข้า (%s) | ทอง %.2f | %s" % (hhmm(now), who, price, why_no)
        if dec["reasoning"]:
            msg += "\nAI คิดว่า: %s" % dec["reasoning"]
        if dec["feeling"]:
            msg += "\nรู้สึก: %s" % dec["feeling"]
        msg += "\n📰 ข่าว: %s / ความเสี่ยงข่าว %s" % (nb, nr)
        rep.idle(now, msg)
        return

    plan = entry_plan(dec["action"], price, dec["entry"], a5, dec["style"], cfg.signal_valid_min)
    pid_new = "P%d" % int(time.time())
    db.add_trade(pos_id=pid_new, ts_open=now.isoformat(), side=dec["action"], lots=0.01, entry=price,
                 sl0=dec["sl"], sl=dec["sl"], tp=dec["tp"], style=dec["style"], prob=dec["prob"],
                 reasoning=dec["reasoning"], status="open")
    db.sset("plan_" + pid_new, json.dumps({"chase": plan["chase"], "valid_until": (now + timedelta(minutes=plan["valid_min"])).isoformat(), "pending": plan["pending"]}))
    db.add_decision("entry", dec["action"], now, price=price, prob=dec["prob"], style=dec["style"], entry=price,
                    sl=dec["sl"], tp=dec["tp"], reasoning=dec["reasoning"], feeling=dec["feeling"],
                    note="news=%s/%s profile=%s" % (nb, nr, m.name))
    extra = ["📰 ข่าว: AI เห็น %s | ความเสี่ยงข่าว %s | %s" % (nb, nr, news_note)]
    if heads:
        extra.append("พาดหัวล่าสุด: " + heads[0][:140])
    extra.append("🧭 จัดการไม้ (%s): %s" % (m.name, m.desc))
    if cfg.news_close_mode != "off":
        extra.append("⏰ ก่อนข่าวแรง USD %d นาที ผมจะแจ้งให้ปิดไม้" % cfg.news_close_min)
    tg.send(format_signal(now, dec, price, plan, cfg.risk_pct, extra))
    ex_open(cfg, db, pid_new, dec["action"], price, dec["sl"], dec["tp"], tg.send)


def check_signal(cfg, db, tg, feed, now):
    L = ["✅ ทดสอบระบบ (โหมดสัญญาณ ฟรี ไม่ส่งออเดอร์จริง)"]
    try:
        c = feed.candles("5m", 5)
        L.append("ฟีดราคา (%s) ใช้ได้ | ล่าสุด %.2f เวลา %s UTC" % (
            getattr(feed, "label", None) or ("Twelve Data" if feed.key else "Yahoo สำรอง"), c[-1]["close"], c[-1]["time"][11:16]))
        if not feed.key and not getattr(feed, "label", None):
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


class Mgmt:
    """ชุดกฎจัดการไม้: เลื่อน SL (ลดความเสี่ยง/ล็อกกำไร), ปิดเอากำไรเมื่อโมเมนตัมกลับทิศ, ปรับระยะ TP"""

    def __init__(self, name, desc="", be_r=1.0, be_lock=0.1, stage_r=None, stage_loss=0.5, mom_r=None,
                 rr=None, tp_cap=None, min_rr=None, struct_r=None, struct_buf=0.15):
        self.name, self.desc = name, desc
        self.be_r, self.be_lock = be_r, be_lock          # ถึง be_r เท่าของ R -> ย้าย SL ไปเหนือจุดเข้า be_lock R
        self.stage_r, self.stage_loss = stage_r, stage_loss  # ถึง stage_r -> ลดความเสี่ยงเหลือ stage_loss R (ยังไม่ถึงจุดเข้า)
        self.mom_r = mom_r                                # กำไร >= mom_r R และโมเมนตัม 5 นาทีกลับทิศ -> ปิดเอากำไร
        self.rr, self.tp_cap, self.min_rr = rr, tp_cap, min_rr
        self.struct_r, self.struct_buf = struct_r, struct_buf  # ถึง struct_r -> เลื่อน SL ไปหลังจุดกลับตัว (swing) ล่าสุดที่อยู่ฝั่งกำไร


PROFILES = {p.name: p for p in [
    Mgmt("base", "เลื่อน SL ไปเหนือจุดเข้า 0.1R เมื่อกำไรถึง 1R"),
    Mgmt("none", "ไม่เลื่อน SL เลย ปล่อยถึง SL หรือ TP", be_r=None),
    Mgmt("be15", "เลื่อน SL ไปเหนือจุดเข้า 0.1R เมื่อกำไรถึง 1.5R", be_r=1.5),
    Mgmt("stage", "กำไร 0.8R ลดความเสี่ยงเหลือ 0.5R / กำไร 1.5R ล็อก +0.2R",
         stage_r=0.8, stage_loss=0.5, be_r=1.5, be_lock=0.2),
    Mgmt("mom", "เลื่อน SL ที่ 1.5R + ปิดเอากำไรเมื่อกำไร >= 0.8R และโมเมนตัมกลับทิศ", be_r=1.5, mom_r=0.8),
    Mgmt("tp12", "TP ใกล้ขึ้น (RR 1.2) + เลื่อน SL ที่ 1R", rr=1.2, min_rr=1.2),
    Mgmt("stage_mom", "ลดความเสี่ยงเป็นขั้น + ปิดเอากำไรเมื่อโมเมนตัมกลับทิศ",
         stage_r=0.8, stage_loss=0.5, be_r=1.5, be_lock=0.2, mom_r=0.8),
    Mgmt("cap", "จำกัดระยะ TP ไม่เกิน 1 เท่าของ ATR(1 ชม.)", tp_cap=1.0, min_rr=1.0),
    Mgmt("struct", "เลื่อน SL ตามโครงสร้างราคา: ถึง 1R แล้วย้ายไปหลังจุดกลับตัวล่าสุดที่อยู่ฝั่งกำไร ถ้ายังไม่มีจุดแบบนั้นคง SL เดิม (ไม่ดึงมาที่ทุนเป๊ะ)",
         be_r=None, struct_r=1.0),
    Mgmt("struct_be", "ตามโครงสร้างราคาที่ 1R + ถ้าไปถึง 1.5R ยังไม่มีจุดกลับตัวให้เกาะ ค่อยล็อกเหนือทุน 0.1R",
         be_r=1.5, struct_r=1.0),
    Mgmt("scalp_fast", "สกัลป์เร็ว: RR 1.2 ล็อกเร็ว ปิดเมื่อโมเมนตัมกลับทิศ",
         stage_r=0.6, stage_loss=0.4, be_r=1.0, be_lock=0.3, mom_r=0.6, rr=1.2, min_rr=1.2),
]}


def mom_flag(side, a5):
    """โมเมนตัม 5 นาทีกลับทิศสวนไม้หรือไม่ (ราคาปิดหลุด EMA20 และ MACD histogram ลดลงสวนทิศ)"""
    if not a5 or a5.get("macd_hist") is None or a5.get("macd_prev") is None or a5.get("ema20") is None:
        return False
    if side == "BUY":
        return a5["close"] < a5["ema20"] and a5["macd_hist"] < a5["macd_prev"]
    return a5["close"] > a5["ema20"] and a5["macd_hist"] > a5["macd_prev"]


def profile_levels(prof, side, entry, sl_dist, atr1h, default_rr, tp_dist_in=None):
    """คำนวณ TP ตามโปรไฟล์ คืน (tp, ระยะtp) หรือ None ถ้า RR ไม่ผ่านเกณฑ์"""
    if sl_dist is None or sl_dist <= 0:
        return None
    if prof.rr:
        tp_dist = prof.rr * sl_dist
    elif tp_dist_in is not None:
        tp_dist = tp_dist_in
    else:
        tp_dist = default_rr * sl_dist
    if prof.tp_cap and atr1h:
        tp_dist = min(tp_dist, prof.tp_cap * atr1h)
    need = prof.min_rr if prof.min_rr is not None else default_rr
    if tp_dist / sl_dist < need - 1e-9:
        return None
    return (entry + tp_dist if side == "BUY" else entry - tp_dist), tp_dist


def st_feed(st, bar):
    """จดแท่งราคาตั้งแต่เข้าไม้ และกำไรสูงสุดที่เคยไปถึง (ใช้กับกฎเลื่อน SL ตามโครงสร้าง)"""
    h = st.setdefault("hist", [])
    h.append(bar)
    if len(h) > 80:
        del h[0]
    gain = (bar["high"] - st["entry"]) if st["side"] == "BUY" else (st["entry"] - bar["low"])
    if gain > st.get("mfe", 0.0):
        st["mfe"] = gain


def struct_sl(st, buf_r):
    """SL ตามโครงสร้าง: จุดกลับตัว (swing) ล่าสุดที่ยืนยันแล้ว (ต่ำ/สูงกว่าแท่งข้างๆ 2 แท่งทั้งสองฝั่ง) หลังเข้าไม้
    BUY = swing low - buf, SELL = swing high + buf  คืน None ถ้ายังไม่มี หรือถ้า SL นั้นยังอยู่ฝั่งขาดทุนของจุดเข้า"""
    h = st.get("hist") or []
    buy = st["side"] == "BUY"
    buf = buf_r * st["R"]
    for p in range(len(h) - 3, 1, -1):
        if buy:
            if h[p]["low"] < min(h[p - 2]["low"], h[p - 1]["low"], h[p + 1]["low"], h[p + 2]["low"]):
                cand = h[p]["low"] - buf
                return cand if cand >= st["entry"] else None
        else:
            if h[p]["high"] > max(h[p - 2]["high"], h[p - 1]["high"], h[p + 1]["high"], h[p + 2]["high"]):
                cand = h[p]["high"] + buf
                return cand if cand <= st["entry"] else None
    return None


def step_trade(st, bar, m, mom_against=False, atr1h=None):
    """ประมวลผลไม้ 1 แท่ง: คืน (ราคาออก, เหตุผล) หรือ None. ถ้าเลื่อน SL จะใส่ st['moved']=(sl ใหม่, กำไรกี่ R)
    ถ้าแตะ SL และ TP ในแท่งเดียวกัน นับว่า SL ก่อน"""
    buy = st["side"] == "BUY"
    entry, R = st["entry"], st["R"]
    hi, lo, op, cl = bar["high"], bar["low"], bar["open"], bar["close"]
    cur = st["sl"]
    st["moved"] = None
    st_feed(st, bar)
    if (buy and op <= cur) or ((not buy) and op >= cur):
        return op, "SL (ราคากระโดด)"
    if (buy and lo <= cur) or ((not buy) and hi >= cur):
        return cur, ("SL ที่เลื่อนแล้ว" if abs(cur - st["sl0"]) > 1e-9 else "ชน SL")
    if (buy and hi >= st["tp"]) or ((not buy) and lo <= st["tp"]):
        return st["tp"], "TP"
    if R > 0:
        gain = (hi - entry) if buy else (entry - lo)
        cands = []
        if m.stage_r and gain >= m.stage_r * R:
            cands.append(entry - m.stage_loss * R if buy else entry + m.stage_loss * R)
        if m.be_r and gain >= m.be_r * R:
            cands.append(entry + m.be_lock * R if buy else entry - m.be_lock * R)
        if m.struct_r and st.get("mfe", 0.0) >= m.struct_r * R:
            ss = struct_sl(st, m.struct_buf)
            if ss is not None:
                cands.append(ss)
        if st.get("trail") and atr1h and gain >= 2.0 * R:
            cands.append(hi - 1.5 * atr1h if buy else lo + 1.5 * atr1h)
        if cands:
            new = max(cands) if buy else min(cands)
            if (buy and new > cur + 0.02) or ((not buy) and new < cur - 0.02):
                st["sl"] = new
                st["moved"] = (new, max(gain, st.get("mfe", 0.0)) / R)
        if m.mom_r and mom_against:
            pr = (cl - entry) if buy else (entry - cl)
            if pr >= m.mom_r * R:
                return cl, "ปิดเอากำไร (โมเมนตัมกลับทิศ)"
    return None


def bt_sim(side, entry, sl, tp, c5, j0, close5, close_weekend=True, max_bars=1380, m=None, an5=None, atr1h=None,
           evs=None, close_min=15):
    """จำลองไม้ตั้งแต่แท่ง j0 ตามโปรไฟล์ m (an5(j) = ผลวิเคราะห์ 5 นาที ณ แท่ง j ใช้กับกฎโมเมนตัม)"""
    m = m or PROFILES["base"]
    st = {"side": side, "entry": entry, "R": abs(entry - sl), "sl0": sl, "sl": sl, "tp": tp}
    for j in range(j0, len(c5)):
        mom = False
        if m.mom_r and an5 is not None:
            mom = mom_flag(side, an5(j))
        res = step_trade(st, c5[j], m, mom, atr1h)
        if res:
            return j, res[0], res[1]
        t = close5[j]
        if evs:
            k = bisect.bisect_left(evs, t)
            if k < len(evs) and (evs[k] - t).total_seconds() <= close_min * 60:
                return j, c5[j]["close"], "ปิดก่อนข่าว"
        if close_weekend and t.weekday() == 4 and t.hour * 60 + t.minute >= 20 * 60 + 30:
            return j, c5[j]["close"], "ปิดก่อนสุดสัปดาห์"
        if j - j0 >= max_bars:
            return j, c5[j]["close"], "หมดเวลา"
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

    def run(self, use_d1=True, rr=1.5, spread=0.3, sl_min=1.0, sl_max=2.5, close_weekend=True, prof=None, loc="off", evs=None, nb=60, na=20, nc=15):
        m = prof or PROFILES["base"]
        trades = []
        c5, n = self.c5, len(self.c5)
        an5 = lambda j: self._an(self.k5, c5, j)
        i = 199
        while i < n - 1:
            now = self.close5[i]
            ok, _ = market_state(now)
            if (not ok) or (close_weekend and now.weekday() == 4 and now.hour * 60 + now.minute >= 20 * 60 + 30):
                i += 1
                continue
            if evs:
                k = bisect.bisect_left(evs, now - timedelta(minutes=na))
                if k < len(evs) and (evs[k] - now).total_seconds() <= nb * 60:
                    i += 1
                    continue
            hi = bisect.bisect_right(self.hclose, now) - 1
            di = bisect.bisect_right(self.dclose, now) - 1
            if hi < 199 or di < 199:
                i += 1
                continue
            a5 = an5(i)
            ah = self._an(self.kh, self.c1h, hi)
            ad = self._an(self.kd, self.c1d, di)
            side, _why = find_setup({"5m": a5, "1h": ah, "1d": ad}, use_d1, loc)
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
            lv = profile_levels(m, side, entry, sl_dist, atr1h, rr)
            if lv is None:
                i += 1
                continue
            tp = lv[0]
            sl = entry - sl_dist if side == "BUY" else entry + sl_dist
            j, px, why = bt_sim(side, entry, sl, tp, c5, i + 1, self.close5, close_weekend, 1380, m, an5, atr1h, evs, nc)
            pnl = (px - entry) if side == "BUY" else (entry - px)
            trades.append({"i": i + 1, "entry_time": c5[i + 1]["time"], "side": side, "entry": round(entry, 2),
                           "sl": round(sl, 2), "tp": round(tp, 2), "exit_time": c5[j]["time"], "exit": round(px, 2),
                           "reason": why, "r": (pnl - spread) / sl_dist})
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


def sweep_line(name, trades, split_i):
    s = bt_stats(trades)
    if not s:
        return "• %s: ไม่มีไม้" % name, False
    s1 = bt_stats([t for t in trades if t["i"] < split_i])
    s2 = bt_stats([t for t in trades if t["i"] >= split_i])
    ok = bool(s1 and s2 and s1["n"] >= 30 and s2["n"] >= 30 and s1["avg"] > 0 and s2["avg"] > 0
              and s["pf"] and s["pf"] > 1.1)
    f = lambda x: ("%d ไม้ %+.2fR" % (x["n"], x["avg"])) if x else "-"
    return "%s %s: R รวม %+.1f | เฉลี่ย %+.2f | PF %s | DD %.1fR | ช่วงแรก %s | ช่วงหลัง %s" % (
        "✅" if ok else "•", name, s["sum"], s["avg"], ("%.2f" % s["pf"]) if s["pf"] else "-", s["dd"], f(s1), f(s2)), ok


def news_sweep(bt, cfg, spread, split_i, rows):
    """เทียบ: ไม่สนข่าว / บล็อกเข้า+ปิดก่อนข่าว (ข่าวหลักทั้งหมด) / เฉพาะ FOMC-CPI-NFP และดูไม้ที่ค้างคาข่าว"""
    ev_all = load_news_history()
    if not ev_all:
        return ["(ไม่พบไฟล์ news_history.csv ใน repo จึงข้ามการทดสอบข่าว)"]
    ev3 = load_news_history(codes=("fomc", "cpi", "nfp"))
    lines = []
    for pn in ("base", "mom"):
        prof = PROFILES[pn]
        base = bt.run(True, cfg.min_rr, spread, prof=prof)
        for tag, evs in (("ไม่สนข่าว", None), ("กันข่าวหลักทั้งหมด", ev_all), ("กันเฉพาะ FOMC/CPI/NFP", ev3)):
            tr = base if evs is None else bt.run(True, cfg.min_rr, spread, prof=prof, evs=evs)
            line, _ok = sweep_line("%s | %s" % (pn, tag), tr, split_i)
            lines.append(line)
            rows += [("%s+news:%s" % (pn, tag), t) for t in tr]
        # ไม้ (ตอนไม่สนข่าว) ที่ถือคาบเกี่ยวข่าวแรง เทียบไม้อื่น
        span, rest = [], []
        for t in base:
            a_, b_ = _pt(t["entry_time"]), _pt(t["exit_time"])
            k = bisect.bisect_left(ev_all, a_)
            (span if k < len(ev_all) and ev_all[k] <= b_ else rest).append(t["r"])
        avg = lambda x: (sum(x) / len(x)) if x else 0.0
        lines.append("   ↳ %s ตอนไม่สนข่าว: ไม้ที่ถือคาบเกี่ยวข่าว %d ไม้ เฉลี่ย %+.2fR | ไม้อื่น %d ไม้ เฉลี่ย %+.2fR" % (
            pn, len(span), avg(span), len(rest), avg(rest)))
    return lines


def run_sweep(days=120, spread=0.30):
    """เทียบโปรไฟล์จัดการไม้ทุกแบบบนข้อมูลชุดเดียวกัน แบ่งช่วงแรก 60% / ช่วงหลัง 40% กันหลอกตัวเอง"""
    cfg = Cfg()
    tg = TG(cfg.tg_token, cfg.tg_chat)
    if not cfg.twelve_key:
        tg.send("⛔ sweep ต้องมี TWELVEDATA_API_KEY ใน Secrets")
        return
    days = max(30, min(180, int(days)))
    print("ดึงราคาย้อนหลัง %d วัน ..." % days)
    try:
        c5 = td_history(cfg.twelve_key, "5m", days * 200 + 300)
        c1h = td_history(cfg.twelve_key, "1h", days * 17 + 250)
        c1d = td_history(cfg.twelve_key, "1d", days + 300)
    except Exception as e:
        tg.send("❌ sweep ดึงข้อมูลย้อนหลังไม่ได้: %s" % str(e)[:300])
        raise
    print("ได้แท่ง 5m=%d 1h=%d 1d=%d" % (len(c5), len(c1h), len(c1d)))
    if len(c5) < 1500 or len(c1h) < 250 or len(c1d) < 250:
        tg.send("⚠️ ข้อมูลย้อนหลังที่ได้น้อยเกินไป (5m=%d, 1h=%d, 1d=%d) ทดสอบไม่ได้" % (len(c5), len(c1h), len(c1d)))
        return
    bt = BT(c5, c1h, c1d)
    weeks = max((_pt(c5[-1]["time"]) - _pt(c5[199]["time"])).days / 7.0, 0.5)
    split_i = 199 + int((len(c5) - 199) * 0.6)
    lines, rows, good = [], [], []
    for name, prof in PROFILES.items():
        tr = bt.run(True, cfg.min_rr, spread, prof=prof)
        line, ok = sweep_line(name, tr, split_i)
        lines.append(line + "\n   " + prof.desc)
        rows += [(name, t) for t in tr]
        if ok:
            good.append(name)
    loc_lines = []
    for lm in ("off", "swing", "reject", "both"):
        for pn in ("base", "stage", "mom", "cap"):
            tr = bt.run(True, cfg.min_rr, spread, prof=PROFILES[pn], loc=lm)
            line, ok = sweep_line("%s+%s" % (pn, lm), tr, split_i)
            loc_lines.append(line)
            rows += [("%s+%s" % (pn, lm), t) for t in tr]
            if ok and lm != "off":
                good.append("%s (ENTRY_LOC=%s)" % (pn, lm))
    news_lines = news_sweep(bt, cfg, spread, split_i, rows)
    try:
        import csv
        with open("backtest_trades.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["profile", "entry_time", "side", "entry", "sl", "tp", "exit_time", "exit", "reason", "R"])
            for n_, t in rows:
                w.writerow([n_, t["entry_time"], t["side"], t["entry"], t["sl"], t["tp"], t["exit_time"], t["exit"],
                            t["reason"], round(t["r"], 3)])
    except Exception as e:
        print("เขียน CSV ไม่ได้:", e)
    head = ("🧪 Sweep จัดการไม้ ทอง XAUUSD (กฎเข้าไม้ปัจจุบัน ไม่รวม AI/ข่าว)\n"
            "ช่วง %s → %s (~%.0f สัปดาห์) | สเปรดสมมติ %.2f$/ไม้ | แบ่งช่วงแรก 60%% / ช่วงหลัง 40%%" % (
                c5[199]["time"][:10], c5[-1]["time"][:10], weeks, spread))
    foot = ("✅ = ผ่านทั้งสองช่วง (เฉลี่ยเป็นบวก ช่วงละ ≥30 ไม้ และ PF>1.1)\n"
            + ("โปรไฟล์ที่ผ่าน: %s → ตั้ง Secret MGMT_PROFILE เป็นชื่อนั้นได้" % ", ".join(good) if good
               else "ไม่มีโปรไฟล์ไหนผ่านทั้งสองช่วง → ยังไม่ควรเปลี่ยนจาก base")
            + "\nระวัง: ลองหลายแบบแล้วเลือกที่ดีสุดมีโอกาสได้แบบที่ดีเพราะบังเอิญ ผลย้อนหลังไม่การันตีอนาคต")
    txt = head + "\n\n" + "\n".join(lines) + "\n\n" + foot
    print(txt)
    tg.send(txt)
    txt2 = ("📍 Sweep ตำแหน่งเข้า (ENTRY_LOC): off=เดิม | swing=ชนแนว+ย่อลึก | reject=แท่งปฏิเสธราคา | both=ทั้งคู่\n\n"
            + "\n".join(loc_lines) + "\n\nดูว่าไม้ลดลงเท่าไร และเฉลี่ย R/PF ดีขึ้นทั้งสองช่วงไหม ถ้าไม่ดีขึ้นอย่างชัดเจน ให้คงเป็น off")
    print(txt2)
    tg.send(txt2)
    txt3 = ("📰 Sweep ข่าว: บล็อกเข้าไม้ 60 นาทีก่อน/20 นาทีหลังข่าว และปิดไม้ 15 นาทีก่อนข่าว\n"
            "(ปฏิทินข่าวตามเวลาธรรมเนียม ไม่ใช่เวลาที่ยืนยันแล้ว / ไม่รวมข่าวฉับพลันและ AI)\n\n"
            + "\n".join(news_lines))
    print(txt3)
    tg.send(txt3)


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
    global EXEC
    link = None
    if cfg.mt5:
        try:
            link = MT5Link(cfg)
        except Exception as e:
            tg.send("⛔ ใช้ MT5 ไม่ได้ (ติดตั้งแพ็กเกจ MetaTrader5 บน Windows แล้วหรือยัง? pip install MetaTrader5): %s" % str(e)[:150])
            db.close()
            return
        err = link.connect()
        if not err and cfg.mt5_exec:
            err = link.check_exec()
        if err:
            tg.send("⛔ MT5: " + err)
            link.shutdown()
            db.close()
            return
        feed = link
        EXEC = link if cfg.mt5_exec else None
    try:
        if cfg.mode == "signal":
            if env("GITHUB_EVENT_NAME") == "workflow_dispatch":
                check_signal(cfg, db, tg, feed, now)
            handle_telegram(cfg, db, tg, None, now)
            cycle_signal(cfg, db, tg, feed, now)
            try:
                write_feed(db, now)
            except Exception as e:
                print("เขียนฟีดสัญญาณไม่ได้:", str(e)[:150])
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
        if link is not None:
            link.shutdown()
        EXEC = None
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
    assert why == "ชน SL" and abs(px - 99.0) < 1e-9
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
    # ---------- รอบ 2: จัดการไม้ + ข่าว ----------
    base_m = PROFILES["base"]
    stage_m = PROFILES["stage"]
    st = {"side": "BUY", "entry": 100.0, "R": 1.0, "sl0": 99.0, "sl": 99.0, "tp": 103.0}
    assert step_trade(st, {"open": 100.2, "high": 100.9, "low": 100.1, "close": 100.8}, stage_m) is None
    assert st["moved"] and abs(st["sl"] - 99.5) < 1e-9
    res = step_trade(st, {"open": 100.6, "high": 100.7, "low": 99.4, "close": 99.6}, stage_m)
    assert res and abs(res[0] - 99.5) < 1e-9 and "เลื่อน" in res[1], res

    mom_m = PROFILES["mom"]
    st = {"side": "BUY", "entry": 100.0, "R": 1.0, "sl0": 99.0, "sl": 99.0, "tp": 103.0}
    barm = {"open": 100.5, "high": 100.95, "low": 100.4, "close": 100.9}
    assert step_trade(st, barm, mom_m, False) is None
    st = {"side": "BUY", "entry": 100.0, "R": 1.0, "sl0": 99.0, "sl": 99.0, "tp": 103.0}
    res = step_trade(st, barm, mom_m, True)
    assert res and abs(res[0] - 100.9) < 1e-9 and "โมเมนตัม" in res[1], res
    assert mom_flag("BUY", {"close": 99.0, "ema20": 100.0, "macd_hist": -0.2, "macd_prev": 0.1}) is True
    assert mom_flag("SELL", {"close": 99.0, "ema20": 100.0, "macd_hist": -0.2, "macd_prev": 0.1}) is False

    tp_, d_ = profile_levels(base_m, "BUY", 100.0, 1.0, 5.0, 1.5)
    assert abs(tp_ - 101.5) < 1e-9
    tp_, d_ = profile_levels(PROFILES["tp12"], "SELL", 100.0, 1.0, 5.0, 1.5)
    assert abs(tp_ - 98.8) < 1e-9
    assert profile_levels(PROFILES["cap"], "BUY", 100.0, 1.0, 0.8, 1.5) is None
    tp_, d_ = profile_levels(PROFILES["cap"], "BUY", 100.0, 1.0, 1.2, 1.5, tp_dist_in=3.0)
    assert abs(tp_ - 101.2) < 1e-9
    assert profile_levels(base_m, "BUY", 100.0, 1.0, 5.0, 1.5, tp_dist_in=1.2) is None  # RR ต่ำกว่าเกณฑ์

    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "n.db"))
        nowx = datetime(2026, 12, 23, 13, 0, tzinfo=UTC)
        ev = [{"country": "USD", "impact": "High", "title": "CPI", "date": (nowx + timedelta(minutes=30)).isoformat()},
              {"country": "EUR", "impact": "High", "title": "ECB", "date": nowx.isoformat()},
              {"country": "USD", "impact": "Low", "title": "Minor", "date": nowx.isoformat()}]
        db.sset("news_cache", json.dumps(ev))
        db.sset("news_ts", str(time.time()))
        assert news_block(db, nowx, 60, 20) == "CPI"
        assert news_block(db, nowx + timedelta(minutes=60), 60, 20) is None
        assert news_block(db, nowx - timedelta(minutes=75), 60, 20) is None
        assert news_soon_event(db, nowx + timedelta(minutes=20), 15)[0] == "CPI"
        assert news_soon_event(db, nowx, 15) is None
        assert news_upcoming(db, nowx, 6) == ["CPI ในอีก 30 นาที"]
        db.close()

    dd = {"action": "BUY", "style": "scalp", "reject": ""}
    assert news_gate(dict(dd), {"news_bias": "BEARISH", "news_risk": "LOW"}, "BUY")["action"] == "WAIT"
    assert news_gate(dict(dd, style="swing"), {"news_bias": "BEARISH", "news_risk": "LOW"}, "BUY")["action"] == "BUY"
    assert news_gate(dict(dd), {"news_bias": "BULLISH", "news_risk": "HIGH"}, "BUY")["action"] == "WAIT"
    assert news_gate(dict(dd), {}, "BUY")["action"] == "BUY"

    xml = (b'<?xml version="1.0"?><rss><channel>'
           b'<item><title>Gold edges higher</title><pubDate>Wed, 23 Dec 2026 12:30:00 GMT</pubDate></item>'
           b'<item><title>Old story</title><pubDate>Mon, 21 Dec 2026 12:30:00 GMT</pubDate></item>'
           b'</channel></rss>')
    got = parse_rss(xml, datetime(2026, 12, 23, 13, 0, tzinfo=UTC))
    assert [t for _, t in got] == ["Gold edges higher"], got
    assert parse_rss(b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', datetime.now(UTC)) == []
    assert "นาทีก่อน" in format_headlines(got, datetime(2026, 12, 23, 13, 0, tzinfo=UTC))[0]

    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "nc.db"))
        t0 = datetime(2026, 12, 23, 5, 0, tzinfo=UTC)
        for pid in ("P9", "P10"):
            db.add_trade(pos_id=pid, ts_open=t0.isoformat(), side="BUY", lots=0.01, entry=2650.0, sl0=2645.0, sl=2645.0,
                         tp=2670.0, style="intraday", prob=0.7, reasoning="x", status="open")
        msgs = []
        cs1 = [cndl("2026-12-23T05:05:00Z", 2650, 2651, 2649, 2650.5)]
        # ขาดทุนอยู่ + โหมด profit -> ยังไม่ปิด
        sim_paper(db, msgs.append, cs1, None, t0 + timedelta(minutes=12), None, ("CPI", 10.0), 2648.0, "profit")
        assert len(db.open_trades()) == 2 and not msgs
        # โหมด off -> ไม่ปิด
        sim_paper(db, msgs.append, cs1, None, t0 + timedelta(minutes=12), None, ("CPI", 10.0), 2652.0, "off")
        assert len(db.open_trades()) == 2
        # กำไรอยู่ + โหมด profit -> ปิดทั้งสองไม้
        sim_paper(db, msgs.append, cs1, None, t0 + timedelta(minutes=12), None, ("CPI", 10.0), 2652.0, "profit")
        closed = db.closed_trades()
        assert len(closed) == 2 and all(c["close_reason"].startswith("ปิดก่อนข่าว") for c in closed)
        assert abs(closed[0]["profit"] - 2.0) < 1e-9 and any("ใกล้ข่าวแรง" in x for x in msgs), msgs
        db.close()

    # รันรอบสัญญาณทั้งรอบด้วยฟีด/AI จำลอง
    class TGStub:
        def __init__(self):
            self.out = []

        def send(self, text, silent=False):
            self.out.append(text)

    px_state = {"p": 2000.0}

    class FakeFeed:
        key = None

        def candles(self, tf, limit):
            step = {"5m": timedelta(minutes=5), "1h": timedelta(hours=1), "1d": timedelta(days=1)}.get(tf, timedelta(days=30))
            end = {"5m": datetime(2026, 12, 23, 10, 0, tzinfo=UTC), "1h": datetime(2026, 12, 23, 10, 0, tzinfo=UTC),
                   "1d": datetime(2026, 12, 23, 0, 0, tzinfo=UTC)}.get(tf, datetime(2026, 12, 1, tzinfo=UTC))
            n = 60 if tf == "1mn" else 200
            vol = {"5m": 0.5, "1h": 2.0, "1d": 10.0, "1mn": 40.0}[tf]
            cs_ = gen(end - step * n, step, n, 2000.0, vol)
            if tf == "5m":
                px_state["p"] = cs_[-1]["close"]
            return cs_

    def fake_ai(cfg_, prompt, json_mode=True):
        p = px_state["p"]
        return json.dumps({"action": "SELL", "probability": 0.8, "timeframe_style": "intraday", "entry": p,
                           "sl": p + 4.0, "tp": p - 12.0, "reasoning": "ทดสอบ", "feeling": "มั่นใจ", "risks": "-",
                           "news_bias": "NEUTRAL", "news_risk": "LOW"}), "fake"

    g = globals()
    saved = {k: g[k] for k in ("find_setup", "ask_ai", "fetch_headlines", "news_events")}
    g["find_setup"] = lambda a, use_d1=True, loc="off": ("SELL", "ทดสอบ")
    g["ask_ai"] = fake_ai
    nowc = datetime(2026, 12, 23, 10, 2, tzinfo=UTC)
    g["fetch_headlines"] = lambda db_, now_, max_items=8: [(nowc - timedelta(minutes=30), "Gold slips as dollar firms")]
    g["news_events"] = lambda db_, now_: []
    try:
        with tempfile.TemporaryDirectory() as td:
            db = DB(os.path.join(td, "c.db"))
            cfgx = Cfg()
            tgs = TGStub()
            cycle_signal(cfgx, db, tgs, FakeFeed(), nowc)
            assert any("สัญญาณ SELL" in x and "จัดการไม้" in x and "ข่าว" in x for x in tgs.out), tgs.out
            assert len(db.open_trades()) == 1
            cycle_signal(cfgx, db, tgs, FakeFeed(), nowc)
            assert any("รอผลไม้" in x for x in tgs.out), tgs.out
            shw = db.con.execute("SELECT * FROM shadow").fetchall()
            assert len(shw) == 1 and shw[0]["ai"] == "APPROVE", [dict(x) for x in shw]
            db.close()
    finally:
        g.update(saved)

    # ทุกโปรไฟล์ต้องรันบนข้อมูลสังเคราะห์ได้
    for pname, prof_ in PROFILES.items():
        trs = bt.run(True, 1.5, 0.3, prof=prof_)
        for t in trs:
            assert math.isfinite(t["r"]) and "i" in t, (pname, t)
    assert sweep_line("x", [], 0)[0].startswith("• x")
    # ปฏิทินข่าวย้อนหลัง
    assert et_to_utc(datetime(2026, 7, 15), 8, 30) == datetime(2026, 7, 15, 12, 30, tzinfo=UTC)   # EDT
    assert et_to_utc(datetime(2026, 12, 9), 14, 0) == datetime(2026, 12, 9, 19, 0, tzinfo=UTC)    # EST
    assert et_to_utc(datetime(2026, 3, 9), 8, 30) == datetime(2026, 3, 9, 12, 30, tzinfo=UTC)     # หลังเปลี่ยน 8 มี.ค.
    assert et_to_utc(datetime(2026, 3, 6), 8, 30) == datetime(2026, 3, 6, 13, 30, tzinfo=UTC)
    assert et_to_utc(datetime(2026, 11, 2), 8, 30) == datetime(2026, 11, 2, 13, 30, tzinfo=UTC)   # ก่อนเปลี่ยน 1 พ.ย.
    with tempfile.TemporaryDirectory() as td:
        pth = os.path.join(td, "n.csv")
        open(pth, "w").write("event_date,event_code,x\n2026-12-10,cpi,a\n2026-12-10,cpi,dup\n2026-12-09,fomc,b\n2026-12-11,claims,c\n")
        evs_ = load_news_history(pth)
        assert evs_ == [datetime(2026, 12, 9, 19, 0, tzinfo=UTC), datetime(2026, 12, 10, 13, 30, tzinfo=UTC)], evs_
        assert load_news_history(os.path.join(td, "none.csv")) == []
    evs_t = [c_ for c_ in [_pt(bt.c5[300]["time"]) + timedelta(minutes=5 * 40)]]
    n_all = len(bt.run(True, 1.5, 0.3))
    t_news = bt.run(True, 1.5, 0.3, evs=evs_t)
    for t in t_news:   # ไม่มีไม้เข้าในช่วง 60 นาทีก่อน - 20 นาทีหลังข่าว
        te = _pt(t["entry_time"])
        assert not (evs_t[0] - timedelta(minutes=60) <= te <= evs_t[0] + timedelta(minutes=20)), t
    assert 0 < len(t_news) <= n_all
    assert os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_history.csv"))
    assert len(load_news_history()) > 50
    # ไม้เงา
    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "sh.db"))
        aA = {"5m": {"atr": 1.0, "low20": 98.0, "high20": 103.0, "close": 100.0, "ema20": 100.0, "macd_hist": -0.1,
                     "macd_prev": 0.1, "pv_hi": 100.3, "pv_lo": 95.0, "leg_hi": 104.0, "leg_lo": 96.0, "down_leg": True,
                     "last": [[99.5, 100.6, 99.4, 99.6]] * 6},
              "1h": {"atr": 6.0, "ema20": 90.0, "ema50": 85.0}}
        mb = PROFILES["base"]
        lv = shadow_levels("SELL", 100.0, aA, mb, 1.5)
        assert lv and abs(lv[0] - 102.5) < 1e-9 and abs(lv[1] - 96.25) < 1e-9, lv
        t0 = datetime(2026, 12, 23, 5, 0, tzinfo=UTC)
        sid_ = open_shadow(db, t0, "SELL", 100.0, aA, mb, 1.5, "n/a")
        assert sid_ and open_shadow(db, t0, "SELL", 100.0, aA, mb, 1.5, "n/a") is None   # ทีละไม้
        shadow_tag(db, sid_, "APPROVE")
        row = db.con.execute("SELECT * FROM shadow").fetchone()
        assert row["ai"] == "APPROVE" and row["loc_reject"] == 1 and row["loc_swing"] == 1
        cs_ = [cndl("2026-12-23T05:05:00Z", 100, 100.5, 97, 97.5), cndl("2026-12-23T05:10:00Z", 97.5, 98, 95.0, 95.5)]
        sim_shadow(db, cs_, None, t0 + timedelta(minutes=15), mb)
        row = db.con.execute("SELECT * FROM shadow").fetchone()
        assert row["status"] == "closed" and abs(row["r"] - 1.5) < 1e-6 and row["reason"] == "TP", dict(row)
        txt_ = shadow_text(db)
        assert "AI อนุมัติ" in txt_ and "+1.50R" in txt_ and "น้อยกว่า 30" in txt_, txt_
        db.close()
    # MT5 โดยตรง (ใช้โมดูลจำลอง เพราะจริงๆ ต้องรันบน Windows)
    import types as _ty

    class FakeMT5:
        TIMEFRAME_M5, TIMEFRAME_H1, TIMEFRAME_D1, TIMEFRAME_MN1 = 5, 60, 1440, 43200
        TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
        ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
        TRADE_RETCODE_DONE, TRADE_RETCODE_INVALID_FILL, TRADE_RETCODE_PLACED = 10009, 10030, 10008
        TRADE_ACTION_PENDING, TRADE_ACTION_REMOVE = 5, 8
        ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT, ORDER_TYPE_BUY_STOP, ORDER_TYPE_SELL_STOP = 2, 3, 4, 5

        def __init__(self, trade_mode=0, px=lambda: 2000.0, reject_ioc=False, reject_all=False):
            self.trade_mode, self.px, self.reject_ioc, self.reject_all = trade_mode, px, reject_ioc, reject_all
            self.pos, self.n, self.sent, self.orders = {}, 0, [], {}

        def initialize(self, **kw):
            self.init_kw = kw
            return True

        def shutdown(self):
            pass

        def last_error(self):
            return (0, "ok")

        def account_info(self):
            return _ty.SimpleNamespace(equity=1000.0, balance=1000.0, currency="USD", trade_mode=self.trade_mode)

        def terminal_info(self):
            return _ty.SimpleNamespace(trade_allowed=True)

        def symbol_select(self, sym, on):
            return True

        def symbol_info(self, sym):
            return _ty.SimpleNamespace(volume_min=0.01, volume_step=0.01, volume_max=100.0, trade_contract_size=100.0, digits=2)

        def symbol_info_tick(self, sym):
            return _ty.SimpleNamespace(bid=self.px(), ask=self.px() + 0.2)

        def order_calc_profit(self, typ, sym, lots, p0, p1):
            return (p1 - p0) * 100.0 * lots

        def copy_rates_from_pos(self, sym, tf, start, n):
            return [{"time": 1766476800 + 300 * i, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5} for i in range(n)]

        def positions_get(self, symbol=None, ticket=None):
            ps = [p for p in self.pos.values() if ticket is None or p.ticket == ticket]
            return tuple(ps) or None

        def orders_get(self, symbol=None, ticket=None):
            os_ = [o for o in self.orders.values() if ticket is None or o.ticket == ticket]
            return tuple(os_) or None

        def fill_pending(self, order_ticket):
            o = self.orders.pop(order_ticket)
            self.n += 1
            tk = 7000 + self.n
            self.pos[tk] = _ty.SimpleNamespace(ticket=tk, type=0 if o.type in (2, 4) else 1, volume=o.volume,
                                               price_open=o.price_open, sl=o.sl, tp=o.tp, profit=0.0, time=self.n,
                                               magic=o.magic, identifier=order_ticket)
            return tk

        def history_deals_get(self, position=None):
            return [_ty.SimpleNamespace(profit=1.5, commission=-0.1, swap=0.0)]

        def order_send(self, req):
            self.sent.append(req)
            if self.reject_all:
                return _ty.SimpleNamespace(retcode=10018, comment="Market closed")
            if req.get("type_filling") == self.ORDER_FILLING_IOC and self.reject_ioc:
                return _ty.SimpleNamespace(retcode=10030, comment="Unsupported filling mode")
            if req["action"] == self.TRADE_ACTION_PENDING:
                self.n += 1
                tk = 9000 + self.n
                self.orders[tk] = _ty.SimpleNamespace(ticket=tk, type=req["type"], price_open=req["price"], sl=req["sl"],
                                                      tp=req["tp"], volume=req["volume"], magic=req["magic"])
                return _ty.SimpleNamespace(retcode=10008, order=tk, position=0, price=req["price"], comment="")
            if req["action"] == self.TRADE_ACTION_REMOVE:
                self.orders.pop(req["order"], None)
                return _ty.SimpleNamespace(retcode=10009, comment="")
            if req["action"] == self.TRADE_ACTION_SLTP:
                self.pos[req["position"]].sl = req["sl"]
                return _ty.SimpleNamespace(retcode=10009, comment="")
            if "position" in req:
                self.pos.pop(req["position"], None)
                return _ty.SimpleNamespace(retcode=10009, comment="")
            self.n += 1
            tk = 5000 + self.n
            self.pos[tk] = _ty.SimpleNamespace(ticket=tk, type=req["type"], volume=req["volume"], price_open=req["price"],
                                               sl=req["sl"], tp=req["tp"], profit=0.0, time=self.n, magic=req["magic"], identifier=tk)
            return _ty.SimpleNamespace(retcode=10009, order=tk, position=0, price=req["price"], comment="")

    cfgm = Cfg()
    fm = FakeMT5()
    lk = MT5Link(cfgm, fm)
    assert lk.connect() is None and lk.check_exec() is None and lk.kind() == "demo"
    assert MT5Link(cfgm, FakeMT5(trade_mode=2)).check_exec().startswith("กันพลาด")           # ตั้ง demo แต่ล็อกอินบัญชีจริง
    cfg_real = Cfg()
    cfg_real.mt5_account, cfg_real.live_ok = "real", False
    assert "LIVE_CONFIRMED" in MT5Link(cfg_real, FakeMT5(trade_mode=2)).check_exec()
    cfg_real.live_ok = True
    assert MT5Link(cfg_real, FakeMT5(trade_mode=2)).check_exec() is None
    cs_m = lk.candles("5m", 3)
    assert len(cs_m) == 3 and cs_m[0]["time"] == "2025-12-23T08:00:00Z" and cs_m[1]["time"].endswith("08:05:00Z"), cs_m
    cfgm.mt5_tz_h = 2
    assert lk.candles("5m", 1)[0]["time"] == "2025-12-23T06:00:00Z"
    cfgm.mt5_tz_h = 0

    g = globals()
    msgs_m = []
    with tempfile.TemporaryDirectory() as td:
        db = DB(os.path.join(td, "m.db"))
        try:
            g["EXEC"] = lk
            ex_open(cfgm, db, "P1", "SELL", 2000.0, 2004.0, 1988.0, msgs_m.append)
            assert len(fm.pos) == 1 and db.sget("mt5t_P1") == "5001", (msgs_m, fm.pos)
            p_ = fm.pos[5001]
            assert p_.type == 1 and abs(p_.volume - 0.01) < 1e-9 and p_.sl == 2004.0 and p_.tp == 1988.0
            assert any("ส่งออเดอร์จริงแล้ว" in x for x in msgs_m), msgs_m
            ex_open(cfgm, db, "P2", "SELL", 2000.0, 2004.0, 1988.0, msgs_m.append)       # มีไม้เปิดอยู่แล้ว
            assert len(fm.pos) == 1 and "มีไม้จริงหรือออเดอร์รออยู่แล้ว" in msgs_m[-1]
            ex_sl(db, "P1", 2001.0, msgs_m.append)
            assert fm.pos[5001].sl == 2001.0 and "เลื่อน SL ไม้จริง" in msgs_m[-1]
            ex_close(db, "P1", msgs_m.append, "ทดสอบ")
            assert not fm.pos and db.sget("mt5t_P1") == "" and "ปิดไม้จริง" in msgs_m[-1]
            n_before = len(msgs_m)
            ex_close(db, "P1", msgs_m.append, "ซ้ำ")                                    # ไม่มี ticket แล้ว ต้องเงียบ
            assert len(msgs_m) == n_before
            # ราคาวิ่งหนีจากสัญญาณ -> ไม่ส่ง
            fm.px = lambda: 1990.0
            ex_open(cfgm, db, "P3", "SELL", 2000.0, 2004.0, 1988.0, msgs_m.append)
            assert not fm.pos and "ห่างจากราคาสัญญาณ" in msgs_m[-1], msgs_m[-1]
            fm.px = lambda: 2000.0
            # SL ผิดด้าน -> ไม่ส่ง
            ex_open(cfgm, db, "P4", "SELL", 2000.0, 1995.0, 1988.0, msgs_m.append)
            assert not fm.pos and "ผิดด้าน" in msgs_m[-1]
            # โบรกเกอร์ไม่รองรับ IOC -> ลอง FOK สำเร็จ
            fm.reject_ioc = True
            ex_open(cfgm, db, "P5", "BUY", 2000.0, 1996.0, 2012.0, msgs_m.append)
            assert len(fm.pos) == 1 and fm.sent[-1]["type_filling"] == FakeMT5.ORDER_FILLING_FOK, fm.sent[-2:]
            for k_ in list(fm.pos):
                fm.pos.pop(k_)
            # โบรกเกอร์ปฏิเสธ (ตลาดปิด) -> แจ้ง ไม่ส่งซ้ำ ไม่มีไม้
            fm.reject_ioc, fm.reject_all = False, True
            n_sent = len(fm.sent)
            ex_open(cfgm, db, "P6", "BUY", 2000.0, 1996.0, 2012.0, msgs_m.append)
            assert not fm.pos and len(fm.sent) == n_sent + 1 and "ส่งออเดอร์จริงไม่สำเร็จ" in msgs_m[-1], msgs_m[-1]
            fm.reject_all = False
            assert "ไม่มีไม้จริง" in real_text(cfgm) or "Balance" in real_text(cfgm)
            # ล็อตเกินเพดานเสี่ยง: ทุนเล็กมาก
            fm2 = FakeMT5()
            fm2.account_info = lambda: _ty.SimpleNamespace(equity=10.0, balance=10.0, currency="USD", trade_mode=0)
            g["EXEC"] = MT5Link(cfgm, fm2)
            ex_open(cfgm, db, "P7", "SELL", 2000.0, 2004.0, 1988.0, msgs_m.append)
            assert not fm2.pos and "เพดาน" in msgs_m[-1], msgs_m[-1]
        finally:
            g["EXEC"] = None
        db.close()
    assert ex_open(cfgm, None, "P9", "BUY", 1, 0, 2, msgs_m.append) is None      # ไม่เปิดโหมด -> ไม่ทำอะไร
    # ทั้งรอบ: สัญญาณ -> ออเดอร์จริง -> เลื่อน SL/ปิดตามไม้จำลอง
    saved2 = {k: g[k] for k in ("find_setup", "ask_ai", "fetch_headlines", "news_events")}
    g["find_setup"] = lambda a, use_d1=True, loc="off": ("SELL", "ทดสอบ")
    g["ask_ai"] = fake_ai
    nowm = datetime(2026, 12, 23, 10, 2, tzinfo=UTC)
    g["fetch_headlines"] = lambda db_, now_, max_items=8: []
    g["news_events"] = lambda db_, now_: []
    try:
        with tempfile.TemporaryDirectory() as td:
            db = DB(os.path.join(td, "mm.db"))
            fm3 = FakeMT5(px=lambda: px_state["p"])
            lk3 = MT5Link(cfgm, fm3)
            g["EXEC"] = lk3
            tgm = TGStub()
            cycle_signal(cfgm, db, tgm, FakeFeed(), nowm)
            assert len(fm3.pos) == 1 and any("ส่งออเดอร์จริงแล้ว" in x for x in tgm.out), tgm.out
            tr_ = db.open_trades()[0]
            assert abs(next(iter(fm3.pos.values())).sl - float(tr_["sl0"])) < 0.01
            # ไม้จำลองถึง TP -> ปิดไม้จริงตาม
            pid_ = str(tr_["pos_id"])
            tp_ = float(tr_["tp"])
            tcs = [cndl("2026-12-23T10:05:00Z", tp_ + 1, tp_ + 1.5, tp_ - 1, tp_ - 0.5)]
            sim_paper(db, tgm.send, tcs, None, nowm + timedelta(minutes=10), PROFILES["base"], None, None, "off")
            assert not fm3.pos and any("ปิดไม้จริง" in x for x in tgm.out), tgm.out
            db.close()
    finally:
        g.update(saved2)
        g["EXEC"] = None
    # โหมดแยก: ฟีดสัญญาณจาก GitHub -> ตัวส่งออเดอร์บนเครื่อง MT5
    with tempfile.TemporaryDirectory() as td:
        dbf = DB(os.path.join(td, "f.db"))
        tn = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
        dbf.add_trade(pos_id="P100", ts_open=tn.isoformat(), side="SELL", lots=0.01, entry=2000.0, sl0=2004.0, sl=2004.0,
                      tp=1988.0, style="scalp", prob=0.7, reasoning="x", status="open")
        dbf.add_trade(pos_id="X5", ts_open=tn.isoformat(), side="BUY", lots=0.01, entry=1, sl0=0, sl=0, tp=2, style="scalp",
                      prob=0.7, reasoning="x", status="open")                      # ไม้ที่ไม่ใช่ของโหมดสัญญาณ ต้องไม่อยู่ในฟีด
        dbf.sset("plan_P100", json.dumps({"chase": 1999.0, "valid_until": (tn + timedelta(minutes=10)).isoformat()}))
        fp = os.path.join(td, "sig.json")
        doc = write_feed(dbf, tn + timedelta(minutes=2), fp)
        assert [t["pos_id"] for t in doc["trades"]] == ["P100"] and doc["trades"][0]["plan"]["chase"] == 1999.0
        assert json.load(open(fp, encoding="utf-8"))["generated_at"] == (tn + timedelta(minutes=2)).isoformat()
        dbe = DB(os.path.join(td, "e.db"))
        fx = FakeMT5(px=lambda: 2000.0)
        lx = MT5Link(cfgm, fx)
        msgs_e = []
        try:
            g["EXEC"] = lx
            feed = json.loads(json.dumps(doc))
            now1 = tn + timedelta(minutes=3)
            exec_sync(cfgm, dbe, feed, now1, msgs_e.append)
            assert len(fx.pos) == 1 and dbe.sget("mt5t_P100") == "5001", msgs_e
            exec_sync(cfgm, dbe, feed, now1 + timedelta(minutes=1), msgs_e.append)        # ซ้ำ ต้องไม่เปิดเพิ่ม
            assert len(fx.pos) == 1 and fx.n == 1
            feed["trades"][0]["sl"] = 1999.5                                             # บอทเลื่อน SL
            exec_sync(cfgm, dbe, feed, now1 + timedelta(minutes=2), msgs_e.append)
            assert fx.pos[5001].sl == 1999.5
            exec_sync(cfgm, dbe, feed, now1 + timedelta(minutes=3), msgs_e.append)        # ไม่เปลี่ยน ไม่ส่งซ้ำ
            assert sum(1 for r in fx.sent if r["action"] == FakeMT5.TRADE_ACTION_SLTP) == 1
            feed["trades"][0].update(status="closed", close_reason="ถึง TP")               # บอทปิดไม้
            exec_sync(cfgm, dbe, feed, now1 + timedelta(minutes=4), msgs_e.append)
            assert not fx.pos and dbe.sget("mt5t_P100") == "", msgs_e
            # ไม้ใหม่แต่หมดเวลาเข้าแล้ว / ราคาเลยโซน / ฟีดเก่า -> ไม่เปิด
            t2 = dict(doc["trades"][0], pos_id="P200", status="open", sl=2004.0, close_reason=None)
            exec_sync(cfgm, dbe, dict(doc, trades=[t2], generated_at=(tn + timedelta(minutes=29)).isoformat()), tn + timedelta(minutes=30), msgs_e.append)
            assert not fx.pos and dbe.sget("mt5d_P200") == "expired"
            t3 = dict(t2, pos_id="P300")
            fx.px = lambda: 1998.0
            exec_sync(cfgm, dbe, dict(doc, trades=[t3]), tn + timedelta(minutes=3), msgs_e.append)
            assert not fx.pos and dbe.sget("mt5d_P300") == "chase" and "เลยโซนเข้า" in msgs_e[-1]
            fx.px = lambda: 2000.0
            t4 = dict(t2, pos_id="P400")
            exec_sync(cfgm, dbe, dict(doc, trades=[t4]), tn + timedelta(minutes=40), msgs_e.append, stale_min=20)
            assert not fx.pos and "ฟีดสัญญาณเก่า" in " ".join(msgs_e)
            # ออเดอร์รอ (Limit) ตามราคาที่สัญญาณกำหนด
            tp1 = dict(doc["trades"][0], pos_id="P600", status="open", sl0=2004.0, sl=2004.0, close_reason=None,
                       plan={"chase": 1999.0, "valid_until": (tn + timedelta(minutes=10)).isoformat(), "pending": ["Sell Limit", 2001.0]})
            fp_ = dict(doc, trades=[tp1])
            exec_sync(cfgm, dbe, fp_, tn + timedelta(minutes=3), msgs_e.append)
            assert len(fx.orders) == 1 and not fx.pos, (fx.orders, msgs_e)
            ot_ = next(iter(fx.orders))
            assert fx.orders[ot_].price_open == 2001.0 and fx.orders[ot_].sl == 2004.0 and fx.orders[ot_].tp == 1988.0
            assert fx.sent[-1]["type"] == FakeMT5.ORDER_TYPE_SELL_LIMIT
            exec_sync(cfgm, dbe, fp_, tn + timedelta(minutes=4), msgs_e.append)            # ยังรออยู่ ไม่ตั้งซ้ำ
            n_ord = fx.n
            assert len(fx.orders) == 1 and fx.n == n_ord
            tkp = fx.fill_pending(ot_)                                                     # ราคามาถึง ออเดอร์แมตช์
            exec_sync(cfgm, dbe, fp_, tn + timedelta(minutes=5), msgs_e.append)
            assert dbe.sget("mt5t_P600") == str(tkp) and "ออเดอร์รอแมตช์แล้ว" in msgs_e[-1], msgs_e[-1]
            exec_sync(cfgm, dbe, dict(fp_, trades=[dict(tp1, status="closed", close_reason="ถึง TP")]), tn + timedelta(minutes=6), msgs_e.append)
            assert not fx.pos
            # ออเดอร์รอที่ไม่แมตช์จนหมดเวลา -> ยกเลิก
            tp2 = dict(tp1, pos_id="P700")
            fp2 = dict(doc, trades=[tp2], generated_at=(tn + timedelta(minutes=9)).isoformat())
            exec_sync(cfgm, dbe, fp2, tn + timedelta(minutes=3), msgs_e.append)
            assert len(fx.orders) == 1
            exec_sync(cfgm, dbe, fp2, tn + timedelta(minutes=11), msgs_e.append)
            assert not fx.orders and "ยกเลิกออเดอร์รอ" in msgs_e[-1]
            # ไม้ที่บอทแจ้งปิดก่อนออเดอร์รอแมตช์ -> ลบออเดอร์
            tp3 = dict(tp1, pos_id="P800")
            exec_sync(cfgm, dbe, dict(doc, trades=[tp3]), tn + timedelta(minutes=3), msgs_e.append)
            assert len(fx.orders) == 1
            exec_sync(cfgm, dbe, dict(doc, trades=[dict(tp3, status="closed", close_reason="ชน SL")]), tn + timedelta(minutes=5), msgs_e.append)
            assert not fx.orders
            # ราคารอผิดด้าน (Sell Limit ต่ำกว่าราคาตลาด) -> ใช้ตลาด/โซนเข้าแทน
            tp4 = dict(tp1, pos_id="P900", plan={"chase": 1999.0, "valid_until": (tn + timedelta(minutes=10)).isoformat(), "pending": ["Sell Limit", 1995.0]})
            exec_sync(cfgm, dbe, dict(doc, trades=[tp4]), tn + timedelta(minutes=3), msgs_e.append)
            assert not fx.orders and len(fx.pos) == 1
            for k_ in list(fx.pos):
                fx.pos.pop(k_)
            # คำสั่ง /closeall จากโทรศัพท์
            exec_sync(cfgm, dbe, dict(doc, trades=[dict(t2, pos_id="P500", ts_open=tn.isoformat())]), tn + timedelta(minutes=3), msgs_e.append)
            assert len(fx.pos) == 1
            exec_sync(cfgm, dbe, dict(doc, trades=[], closeall_req="2026-12-23T10:05:00+00:00"), tn + timedelta(minutes=5), msgs_e.append)
            assert not fx.pos and "/closeall" in msgs_e[-1]
            n_ = len(msgs_e)
            exec_sync(cfgm, dbe, dict(doc, trades=[], closeall_req="2026-12-23T10:05:00+00:00"), tn + timedelta(minutes=6), msgs_e.append)
            assert len(msgs_e) == n_                                                        # คำสั่งเดิมไม่ทำซ้ำ
        finally:
            g["EXEC"] = None
        dbf.close()
        dbe.close()
    # ส่งแบบเงียบ
    global http
    _h, sent_ = http, []
    http = lambda method, url, headers=None, body=None, timeout=25, retries=2: sent_.append(body) or {}
    try:
        tt = TG("tok", "1")
        tt.send("a", silent=True)
        tt.send("b")
    finally:
        http = _h
    assert sent_[0]["disable_notification"] is True and sent_[1]["disable_notification"] is False, sent_
    # ตำแหน่งเข้า
    am = {"close": 100.0, "atr": 1.0, "pv_hi": 100.5, "pv_lo": 95.0, "leg_hi": 104.0, "leg_lo": 96.0, "down_leg": True,
          "last": [[99.5, 100.6, 99.4, 99.6]] * 6}
    ah_ = {"ema20": 90.0, "ema50": 85.0}
    A = {"5m": am, "1h": ah_}
    assert location_ok("off", "SELL", A)[0]
    assert location_ok("swing", "SELL", A)[0]
    assert location_ok("reject", "SELL", A)[0]
    assert not location_ok("swing", "BUY", A)[0]
    assert not location_ok("swing", "SELL", dict(A, **{"5m": dict(am, pv_hi=103.0)}))[0]
    assert not location_ok("swing", "SELL", dict(A, **{"5m": dict(am, leg_hi=120.0)}))[0]
    assert not location_ok("reject", "SELL", dict(A, **{"5m": dict(am, last=[[99.5, 100.0, 99.0, 99.9]] * 6)}))[0]
    ph_, pl_ = _pivots([1, 2, 3, 9, 3, 2, 1, 2, 3, 4, 5, 6], [0, 1, 2, 8, 2, 1, 0, 1, 2, 3, 4, 5], 3, 20)
    assert ph_ == 9 and pl_ == 0, (ph_, pl_)
    for lm_ in ("swing", "reject", "both"):
        for t in bt.run(True, 1.5, 0.3, prof=PROFILES["base"], loc=lm_):
            assert math.isfinite(t["r"])

    # ---- ตัวแจ้งเตือนสถานะตัวส่งออเดอร์ ----
    import types as _t3
    dbh = DB(":memory:")
    msgs_h = []
    ln = _t3.SimpleNamespace(mt5=_t3.SimpleNamespace(terminal_info=lambda: _t3.SimpleNamespace(connected=True, trade_allowed=True)))
    assert exec_health(dbh, ln, msgs_h.append) == "ok" and msgs_h == []
    ln.mt5.terminal_info = lambda: _t3.SimpleNamespace(connected=True, trade_allowed=False)
    assert exec_health(dbh, ln, msgs_h.append) == "noalgo" and "Algo Trading" in msgs_h[-1]
    exec_health(dbh, ln, msgs_h.append)
    assert len(msgs_h) == 1                                   # สถานะเดิมไม่แจ้งซ้ำ
    ln.mt5.terminal_info = lambda: _t3.SimpleNamespace(connected=False, trade_allowed=True)
    assert exec_health(dbh, ln, msgs_h.append) == "disc" and "ไม่ได้เชื่อมต่อ" in msgs_h[-1]
    ln.mt5.terminal_info = lambda: _t3.SimpleNamespace(connected=True, trade_allowed=True)
    assert exec_health(dbh, ln, msgs_h.append) == "ok" and "กลับมาปกติ" in msgs_h[-1]
    assert ssl_ctx() is ssl_ctx()
    assert exec_heartbeat("") is False
    assert exec_heartbeat("http://127.0.0.1:1/x") is False      # ต่อไม่ได้ ต้องไม่ error
    sent_stop = []
    _STOP_SENT[0] = False
    nf = install_stop_alert(sent_stop.append)
    nf("ทดสอบ"); nf("ทดสอบ")
    assert len(sent_stop) == 1 and "หยุดทำงาน" in sent_stop[0]   # แจ้งครั้งเดียว
    _STOP_SENT[0] = True                                        # กัน atexit ส่งจริงตอนจบเทสต์

    # ---- เลื่อน SL ตามโครงสร้าง (struct) ----
    sm = PROFILES["struct"]
    def bars(rows):
        return [{"open": o, "high": h, "low": l, "close": c} for o, h, l, c in rows]
    # SELL เข้า 100 SL 104 (R=4) ถึง 1R ที่แท่ง 5 และมี swing high 99.2 ยืนยันแล้ว -> SL = 99.2+0.6 = 99.8
    st = {"side": "SELL", "entry": 100.0, "R": 4.0, "sl0": 104.0, "sl": 104.0, "tp": 92.0}
    seq = bars([(100.2, 100.8, 99.0, 99.2), (99.2, 98.9, 97.5, 97.8), (97.8, 98.6, 96.8, 97.0),
                (97.0, 99.2, 97.3, 98.0), (98.0, 98.4, 95.9, 96.0), (96.0, 98.0, 95.5, 96.5)])
    seq[1]["high"] = 98.9; seq[1]["open"] = 99.2
    got = None
    for b in seq:
        r = step_trade(st, b, sm)
        assert r is None, r
        if st["moved"]:
            got = st["moved"]
    assert got and abs(got[0] - 99.8) < 1e-6 and abs(st["sl"] - 99.8) < 1e-6, (got, st["sl"])
    # swing high อยู่เหนือจุดเข้า -> ไม่เลื่อน (คง SL เดิม ไม่ดึงมาที่ทุน)
    st = {"side": "SELL", "entry": 100.0, "R": 4.0, "sl0": 104.0, "sl": 104.0, "tp": 92.0}
    seq = bars([(100.2, 100.5, 99.0, 99.2), (99.2, 100.0, 97.5, 97.8), (97.8, 101.0, 96.8, 97.0),
                (97.0, 100.2, 97.3, 98.0), (98.0, 99.0, 95.9, 96.0), (96.0, 98.0, 95.5, 96.5)])
    for b in seq:
        assert step_trade(st, b, sm) is None
        assert st["moved"] is None, st["moved"]
    assert st["sl"] == 104.0
    # BUY สมมาตร: เข้า 100 SL 96 swing low 100.8 -> SL = 100.8-0.6 = 100.2
    st = {"side": "BUY", "entry": 100.0, "R": 4.0, "sl0": 96.0, "sl": 96.0, "tp": 108.0}
    seq = bars([(99.8, 101.0, 99.2, 100.8), (100.8, 102.5, 101.1, 102.2), (102.2, 103.2, 101.4, 103.0),
                (103.0, 102.7, 100.8, 102.0), (102.0, 104.1, 101.6, 104.0), (104.0, 104.5, 102.0, 103.5)])
    seq[0]["low"] = 99.2
    got = None
    for b in seq:
        assert step_trade(st, b, sm) is None
        if st["moved"]:
            got = st["moved"]
    assert got and abs(st["sl"] - 100.2) < 1e-6, (got, st["sl"])
    # โปรไฟล์ struct ต้องรันบน backtest สังเคราะห์ได้
    for pn in ("struct", "struct_be"):
        for t in bt.run(True, 1.5, 0.3, prof=PROFILES[pn]):
            assert math.isfinite(t["r"]) and t["r"] > -3.0, t
    print("ALL TESTS OK")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        selftest()
    elif len(sys.argv) > 1 and sys.argv[1] in ("backtest", "sweep"):
        try:
            _d = int(float(sys.argv[2])) if len(sys.argv) > 2 else 90
        except Exception:
            _d = 90
        try:
            _s = float(sys.argv[3]) if len(sys.argv) > 3 else 0.30
        except Exception:
            _s = 0.30
        (run_sweep if sys.argv[1] == "sweep" else run_backtest)(_d, _s)
    elif len(sys.argv) > 1 and sys.argv[1] == "executor":
        executor_main()
    else:
        run()
