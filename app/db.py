"""SQLite storage for signals + dedupe."""
import json, os, sqlite3, threading, time
from .config import DATA

DB_PATH = os.path.join(DATA, "signals.db")
_lock = threading.Lock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals(
  id TEXT PRIMARY KEY,
  source TEXT, source_name TEXT, coin TEXT, direction TEXT,
  entry TEXT, sl REAL, tp TEXT, raw_text TEXT,
  signal_time REAL, created_at REAL,
  dismissed INTEGER DEFAULT 0, remove_reason TEXT,
  price REAL, dist_pct REAL, verify TEXT, price_source TEXT,
  analysis TEXT, analysis_status TEXT DEFAULT 'pending',
  was_untriggered INTEGER DEFAULT 0,
  entry_state TEXT, entry_state_at REAL
);
CREATE TABLE IF NOT EXISTS chats(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  signal_id TEXT, role TEXT, content TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS live_events(
  id TEXT PRIMARY KEY,
  signal_id TEXT, source_name TEXT, coin TEXT, direction TEXT,
  event TEXT, qty REAL, price REAL, pos_from REAL, pos_to REAL,
  avg_price REAL, mark_price REAL, pnl REAL, leverage TEXT,
  raw_text TEXT, event_time REAL, created_at REAL
);
"""


def conn():
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
        cols = {r[1] for r in _conn.execute("PRAGMA table_info(signals)")}
        if "price_source" not in cols:   # migrate pre-v3.9 databases
            _conn.execute("ALTER TABLE signals ADD COLUMN price_source TEXT")
        if "entry_state" not in cols:    # migrate pre-v4.17 databases
            _conn.execute("ALTER TABLE signals ADD COLUMN entry_state TEXT")
            _conn.execute(
                "ALTER TABLE signals ADD COLUMN entry_state_at REAL")
        if "entry_estimated" not in cols:  # migrate pre-v4.31 databases
            _conn.execute(
                "ALTER TABLE signals ADD COLUMN entry_estimated INTEGER DEFAULT 0")
        _conn.commit()
    return _conn


def insert(sig: dict) -> bool:
    """Insert if new. Returns True when newly inserted."""
    with _lock:
        c = conn()
        cur = c.execute(
            """INSERT OR IGNORE INTO signals
               (id,source,source_name,coin,direction,entry,sl,tp,raw_text,
                signal_time,created_at,analysis_status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sig["id"], sig["source"], sig.get("source_name"), sig.get("coin"),
             sig.get("direction"), json.dumps(sig.get("entry") or []),
             sig.get("sl"), json.dumps(sig.get("tp") or []),
             sig.get("raw_text") or "", sig.get("signal_time") or time.time(),
             time.time(), sig.get("analysis_status", "pending")))
        c.commit()
        return cur.rowcount > 0


def insert_live_event(ev: dict):
    """实盘仓位变动（加仓/减仓/平仓/清仓）入库并挂原开仓卡。

    匹配：同来源频道 + 同币种 + 同方向、未被手动移除、开仓在事件
    前 7 天内（实盘仓位常拿数天），取最新一张。找不到先存孤儿
    事件（signal_id 空），开仓卡后到（补抓乱序）时再认领。
    返回 (是否新入库, 挂到的 signal_id 或 None)；重复消息靠主键
    去重，不重复挂。"""
    with _lock:
        c = conn()
        existing = c.execute(
            "SELECT signal_id FROM live_events WHERE id=?",
            (ev["id"],)).fetchone()
        if existing:
            return False, existing[0]
        et = ev.get("event_time") or time.time()
        row = c.execute(
            """SELECT id FROM signals
               WHERE source='tg' AND source_name=? AND coin=?
                 AND direction=? AND dismissed=0
                 AND signal_time<=? AND signal_time>=?
               ORDER BY signal_time DESC LIMIT 1""",
            (ev.get("source_name"), ev.get("coin"), ev.get("direction"),
             et + 300, et - 7 * 86400)).fetchone()
        signal_id = row[0] if row else None
        c.execute(
            """INSERT OR IGNORE INTO live_events
               (id,signal_id,source_name,coin,direction,event,qty,price,
                pos_from,pos_to,avg_price,mark_price,pnl,leverage,
                raw_text,event_time,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ev["id"], signal_id, ev.get("source_name"), ev.get("coin"),
             ev.get("direction"), ev.get("event"), ev.get("qty"),
             ev.get("price"), ev.get("pos_from"), ev.get("pos_to"),
             ev.get("avg_price"), ev.get("mark_price"), ev.get("pnl"),
             ev.get("leverage"), ev.get("raw_text") or "", et,
             time.time()))
        c.execute("DELETE FROM live_events WHERE event_time<?",
                  (time.time() - 30 * 86400,))
        c.commit()
        return True, signal_id


def attach_orphan_events(sig: dict) -> int:
    """开仓卡入库后认领先到的孤儿动态（补抓新→旧乱序时加仓消息
    先于开仓消息处理）。只认领开仓时刻之后（容 2 分钟时钟差）的
    同来源/同币/同向事件，旧仓位的动态不挂到新开仓上。"""
    if sig.get("source") != "tg":
        return 0
    with _lock:
        c = conn()
        cur = c.execute(
            """UPDATE live_events SET signal_id=?
               WHERE signal_id IS NULL AND source_name=? AND coin=?
                 AND direction=? AND event_time>=?""",
            (sig["id"], sig.get("source_name"), sig.get("coin"),
             sig.get("direction"),
             (sig.get("signal_time") or time.time()) - 120))
        c.commit()
        return cur.rowcount


def _attach_events(c, sigs):
    """给信号 dict 列表挂 live_events（按事件时间升序）。"""
    if not sigs:
        return sigs
    ids = [s["id"] for s in sigs]
    ph = ",".join("?" * len(ids))
    rows = c.execute(
        f"""SELECT signal_id,event,qty,price,pos_from,pos_to,avg_price,
                   mark_price,pnl,leverage,event_time
            FROM live_events WHERE signal_id IN ({ph})
            ORDER BY CAST(event_time AS INTEGER) ASC, created_at ASC""", ids).fetchall()
    by_id = {s["id"]: [] for s in sigs}
    for r in rows:
        d = dict(r)
        sid = d.pop("signal_id")
        if sid in by_id:
            by_id[sid].append(d)
    for s in sigs:
        s["live_events"] = by_id.get(s["id"], [])
    return sigs


def supersede_kol(source_name, coin, direction, keep_id):
    """Same KOL+coin+direction: keep only newest on board."""
    with _lock:
        c = conn()
        c.execute("""UPDATE signals SET dismissed=1, remove_reason='superseded'
                     WHERE source='kol' AND source_name=? AND coin=? AND direction=?
                       AND id<>? AND dismissed=0""",
                  (source_name, coin, direction, keep_id))
        c.commit()


def update(sid, **fields):
    if not fields:
        return
    with _lock:
        c = conn()
        cols = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE signals SET {cols} WHERE id=?",
                  (*fields.values(), sid))
        c.commit()


def dismiss(sid, reason="manual"):
    update(sid, dismissed=1, remove_reason=reason)


def dismiss_batch(ids):
    """勾选批量删除: soft-delete the given signals (TG + 观潮 mixed ok).

    Same contract as clear_board: rows stay so dedupe keeps catch-up/
    polling from re-boarding them; AI chats of the deleted signals go
    with them. Unknown / already-dismissed ids are ignored.
    Returns how many signals were actually removed from the board."""
    ids = list(dict.fromkeys(str(i) for i in (ids or []) if i))
    if not ids:
        return 0
    with _lock:
        c = conn()
        ph = ",".join("?" * len(ids))
        live = [r[0] for r in c.execute(
            f"SELECT id FROM signals WHERE dismissed=0 AND id IN ({ph})",
            ids).fetchall()]
        if live:
            ph = ",".join("?" * len(live))
            c.execute(
                f"""UPDATE signals SET dismissed=1, remove_reason='batch'
                    WHERE id IN ({ph})""", live)
            c.execute(f"DELETE FROM chats WHERE signal_id IN ({ph})", live)
            c.commit()
        return len(live)


def dismiss_infeasible(now=None):
    """移除不可行: soft-delete board signals whose AI verdict is 不可行.

    Only current-board (<12h, not dismissed) TG + 观潮 signals with a
    parsed analysis verdict of exactly '不可行'; feasible / cautious /
    unanalysed / errored signals stay. Rows stay for dedupe; AI chats
    of removed signals are deleted. Returns removed count."""
    now = now or time.time()
    with _lock:
        c = conn()
        rows = c.execute(
            """SELECT id, analysis FROM signals
               WHERE dismissed=0 AND signal_time>?""",
            (now - 12 * 3600,)).fetchall()
        ids = []
        for sid, analysis in rows:
            try:
                verdict = json.loads(analysis or "{}").get("verdict")
            except Exception:
                verdict = None
            if verdict == "不可行":
                ids.append(sid)
        if ids:
            ph = ",".join("?" * len(ids))
            c.execute(
                f"""UPDATE signals SET dismissed=1,
                    remove_reason='infeasible' WHERE id IN ({ph})""", ids)
            c.execute(f"DELETE FROM chats WHERE signal_id IN ({ph})", ids)
            c.commit()
        return len(ids)


def clear_board(now=None):
    """一键清空: soft-delete every not-yet-dismissed signal (TG + 观潮).

    Rows stay in the table so dedupe (INSERT OR IGNORE on id) keeps
    catch-up/polling from re-boarding the same old signals; genuinely new
    signals insert as usual. AI chat rows of the cleared signals are
    deleted with them so no orphan chats remain.
    Returns how many signals were on the board (<12h) when cleared."""
    now = now or time.time()
    with _lock:
        c = conn()
        ids = [r[0] for r in c.execute(
            "SELECT id FROM signals WHERE dismissed=0").fetchall()]
        on_board = c.execute(
            """SELECT COUNT(*) FROM signals
               WHERE dismissed=0 AND signal_time>?""",
            (now - 12 * 3600,)).fetchone()[0]
        if ids:
            c.execute(
                """UPDATE signals SET dismissed=1, remove_reason='cleared'
                   WHERE dismissed=0""")
            c.executemany("DELETE FROM chats WHERE signal_id=?",
                          [(i,) for i in ids])
            c.commit()
        return on_board


def recent_duplicate(source, source_name, raw_text, within=600):
    """同来源同群同原文 within 秒内已入库 -> True（脚本重复送达去重）。"""
    with _lock:
        c = conn()
        r = c.execute(
            """SELECT 1 FROM signals WHERE source=? AND source_name=?
               AND raw_text=? AND created_at>? LIMIT 1""",
            (source, source_name, raw_text, time.time() - within)).fetchone()
        return bool(r)


def rescue_stale(sig):
    """已入库但 signal_time 过旧被挡在板外的卡：同 id 带着更新的
    消息时间重送时修正时间并回板（手动移除过的卡不复活）。"""
    with _lock:
        c = conn()
        r = c.execute(
            "SELECT signal_time, dismissed, remove_reason FROM signals"
            " WHERE id=?", (sig["id"],)).fetchone()
        if not r or r[1] or r[2]:
            return False
        if sig["signal_time"] > r[0] + 60:
            c.execute("UPDATE signals SET signal_time=? WHERE id=?",
                      (sig["signal_time"], sig["id"]))
            c.commit()
            return True
        return False


def board(now=None):
    now = now or time.time()
    with _lock:
        c = conn()
        # 12 小时内信号照常上板；更早的开仓卡若最近 12 小时有实盘
        # 动态（加仓/减仓/平仓）也回到板上，原始开仓时间不变
        rows = c.execute(
            """SELECT * FROM signals WHERE dismissed=0 AND (
                 signal_time>?
                 OR EXISTS (SELECT 1 FROM live_events
                            WHERE live_events.signal_id=signals.id
                              AND live_events.event_time>?))
               ORDER BY signal_time DESC""",
            (now - 12 * 3600, now - 12 * 3600)).fetchall()
        return _attach_events(c, [_row(r) for r in rows])


def active_for_pricing(now=None):
    return board(now)


def get(sid):
    with _lock:
        c = conn()
        r = c.execute("SELECT * FROM signals WHERE id=?", (sid,)).fetchone()
        if not r:
            return None
        return _attach_events(c, [_row(r)])[0]


def _row(r):
    d = dict(r)
    d["entry"] = json.loads(d["entry"] or "[]")
    d["tp"] = json.loads(d["tp"] or "[]")
    if d.get("analysis"):
        try:
            d["analysis"] = json.loads(d["analysis"])
        except Exception:
            pass
    return d


def chat_list(sid):
    with _lock:
        rows = conn().execute(
            "SELECT role, content, created_at FROM chats WHERE signal_id=? ORDER BY id",
            (sid,)).fetchall()
    return [dict(r) for r in rows]


def chat_add(sid, role, content):
    with _lock:
        c = conn()
        c.execute("INSERT INTO chats(signal_id,role,content,created_at) VALUES(?,?,?,?)",
                  (sid, role, content, time.time()))
        c.commit()


def chat_clear(sid):
    with _lock:
        c = conn()
        c.execute("DELETE FROM chats WHERE signal_id=?", (sid,))
        c.commit()


import re as _re
_SUPPLEMENT_RE = _re.compile(r"补充|補充|修正|更新|止损|止損|止盈|目标|目標|\bSL\b|\bTP\b", _re.I)
_NEW_ORDER_RE = _re.compile(r"市价|市價|体验单|體驗單|新单|新單|挂单|掛單")


def apply_supplement(sig: dict):
    """后续补充修正估算卡：同来源+同币+同方向、4 小时内有市价估算
    入场的卡，且本条带补充/止损/止盈等修正词又不是新单标记时，
    把本条的入场/止损/止盈合并进原卡，返回原卡 id；否则 None。"""
    text = sig.get("raw_text") or ""
    if not (_SUPPLEMENT_RE.search(text) and not _NEW_ORDER_RE.search(text)):
        return None
    if not (sig.get("entry") or sig.get("sl") or sig.get("tp")):
        return None
    ts = sig.get("signal_time") or time.time()
    with _lock:
        c = conn()
        r = c.execute(
            """SELECT * FROM signals WHERE dismissed=0
               AND entry_estimated=1 AND source_name=? AND coin=?
               AND direction=? AND signal_time BETWEEN ? AND ?
               ORDER BY signal_time DESC LIMIT 1""",
            (sig.get("source_name"), sig.get("coin"), sig.get("direction"),
             ts - 4 * 3600, ts)).fetchone()
        if not r:
            return None
        old = _row(r)
        fields = {}
        if sig.get("entry"):
            fields["entry"] = json.dumps(sig["entry"])
            fields["entry_estimated"] = 0
        if sig.get("sl"):
            fields["sl"] = sig["sl"]
        if sig.get("tp"):
            fields["tp"] = json.dumps(sig["tp"])
        if not fields:
            return None
        cols = ", ".join(f"{k}=?" for k in fields)
        c.execute(f"UPDATE signals SET {cols} WHERE id=?",
                  (*fields.values(), old["id"]))
        c.commit()
        return old["id"]
