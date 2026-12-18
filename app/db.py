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


def board(now=None):
    now = now or time.time()
    with _lock:
        rows = conn().execute(
            """SELECT * FROM signals WHERE dismissed=0 AND signal_time>?
               ORDER BY signal_time DESC""", (now - 12 * 3600,)).fetchall()
    return [_row(r) for r in rows]


def active_for_pricing(now=None):
    return board(now)


def get(sid):
    with _lock:
        r = conn().execute("SELECT * FROM signals WHERE id=?", (sid,)).fetchone()
    return _row(r) if r else None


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
