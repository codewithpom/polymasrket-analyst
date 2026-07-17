"""SQLite persistence: opportunities (paper), executions ledger, follow-up rechecks."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from common import DATA_DIR, iso_now

DB_PATH = DATA_DIR / "negrisk.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    epoch REAL NOT NULL,
    event_id TEXT,
    event_title TEXT,
    n INTEGER,
    side TEXT,
    size REAL,
    gross_cost REAL,
    total_fee REAL,
    payout REAL,
    gross_edge REAL,
    net_edge REAL,
    net_edge_frac REAL,
    executable INTEGER,
    legs_json TEXT,
    books_json TEXT,
    source TEXT
);
CREATE TABLE IF NOT EXISTS rechecks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER,
    ts TEXT,
    delay_sec REAL,
    net_edge REAL,
    still_executable INTEGER,
    FOREIGN KEY(opportunity_id) REFERENCES opportunities(id)
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    epoch REAL NOT NULL,
    event_id TEXT,
    event_title TEXT,
    side TEXT,
    size REAL,
    n INTEGER,
    status TEXT,
    net_edge REAL,
    realized_pnl REAL,
    legs_json TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_opp_epoch ON opportunities(epoch);
CREATE INDEX IF NOT EXISTS idx_exec_epoch ON executions(epoch);
"""


class Store:
    def __init__(self, path: Path = DB_PATH):
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def record_opportunity(self, result, executable: bool, books: dict,
                           source: str) -> int:
        legs = [vars(l) for l in result.legs]
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO opportunities
                (ts, epoch, event_id, event_title, n, side, size, gross_cost,
                 total_fee, payout, gross_edge, net_edge, net_edge_frac,
                 executable, legs_json, books_json, source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    iso_now(), __import__("time").time(), result.event_id,
                    result.event_title, result.n, result.side, result.size,
                    result.gross_cost, result.total_fee, result.payout,
                    result.payout - result.gross_cost, result.net_edge,
                    result.net_edge_frac, int(executable),
                    json.dumps(legs), json.dumps(books)[:200000], source,
                ),
            )
            self._conn.commit()
            return cur.lastrowid

    def record_recheck(self, opp_id: int, delay_sec: float, net_edge: float,
                       still_executable: bool) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO rechecks
                (opportunity_id, ts, delay_sec, net_edge, still_executable)
                VALUES (?,?,?,?,?)""",
                (opp_id, iso_now(), delay_sec, net_edge, int(still_executable)),
            )
            self._conn.commit()

    def record_execution(self, event_id, event_title, side, size, n, status,
                         net_edge, realized_pnl, legs, note="") -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO executions
                (ts, epoch, event_id, event_title, side, size, n, status,
                 net_edge, realized_pnl, legs_json, note)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (iso_now(), __import__("time").time(), event_id, event_title,
                 side, size, n, status, net_edge, realized_pnl,
                 json.dumps(legs), note),
            )
            self._conn.commit()
            return cur.lastrowid

    def executions_since(self, epoch: float) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM executions WHERE epoch >= ?", (epoch,)
            ).fetchall()
        return [dict(r) for r in rows]

    def daily_realized_loss(self, day_start_epoch: float) -> float:
        rows = self.executions_since(day_start_epoch)
        return -sum(min(0.0, r.get("realized_pnl") or 0.0) for r in rows)

    def summary_since(self, epoch: float) -> dict:
        with self._lock:
            opp = self._conn.execute(
                "SELECT COUNT(*) c, MAX(net_edge) mx FROM opportunities WHERE epoch>=?",
                (epoch,),
            ).fetchone()
            exe = self._conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(realized_pnl),0) pnl "
                "FROM executions WHERE epoch>=?",
                (epoch,),
            ).fetchone()
        return {
            "opportunities": opp["c"], "best_net_edge": opp["mx"],
            "executions": exe["c"], "realized_pnl": exe["pnl"],
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_STORE: Store | None = None


def get_store() -> Store:
    global _STORE
    if _STORE is None:
        _STORE = Store()
    return _STORE
