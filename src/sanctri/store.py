"""SQLite store: watchlist, customers, payments (held while alerts are open), alerts, prior decisions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (uid TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS customers (id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS payments (id TEXT PRIMARY KEY, data TEXT, status TEXT NOT NULL DEFAULT 'screening');
CREATE TABLE IF NOT EXISTS alerts (
  id TEXT PRIMARY KEY, key TEXT UNIQUE, run_id TEXT, kind TEXT, payment_id TEXT, party TEXT, entry_uid TEXT,
  matched_name TEXT, score REAL, status TEXT NOT NULL DEFAULT 'open', disposition TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS decisions (party_id TEXT, entry_uid TEXT, data TEXT);
"""


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def load_reference(self, watchlist: list[dict], customers: list[dict], prior: list[dict]) -> None:
        with self.db:
            self.db.execute("DELETE FROM watchlist")
            self.db.executemany(
                "INSERT INTO watchlist VALUES (?,?)", [(w["uid"], json.dumps(w)) for w in watchlist]
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO customers VALUES (?,?)", [(c["id"], json.dumps(c)) for c in customers]
            )
            for d in prior:
                if not self.db.execute(
                    "SELECT 1 FROM decisions WHERE party_id=? AND entry_uid=? AND data=?",
                    (d["party_id"], d["entry_uid"], json.dumps(d)),
                ).fetchone():
                    self.db.execute(
                        "INSERT INTO decisions VALUES (?,?,?)", (d["party_id"], d["entry_uid"], json.dumps(d))
                    )

    def watchlist(self) -> list[dict]:
        return [json.loads(r["data"]) for r in self.db.execute("SELECT data FROM watchlist ORDER BY uid")]

    def entry(self, uid: str) -> dict | None:
        r = self.db.execute("SELECT data FROM watchlist WHERE uid = ?", (uid,)).fetchone()
        return json.loads(r["data"]) if r else None

    def customer(self, cid: str) -> dict | None:
        r = self.db.execute("SELECT data FROM customers WHERE id = ?", (cid,)).fetchone()
        return json.loads(r["data"]) if r else None

    def add_payment(self, p: dict) -> bool:
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO payments (id, data) VALUES (?,?)", (p["id"], json.dumps(p))
            )
        return cur.rowcount == 1

    def payment(self, pid: str) -> dict | None:
        r = self.db.execute("SELECT data, status FROM payments WHERE id = ?", (pid,)).fetchone()
        return json.loads(r["data"]) | {"status": r["status"]} if r else None

    def set_payment(self, pid: str, status: str) -> None:
        with self.db:
            self.db.execute("UPDATE payments SET status = ? WHERE id = ?", (status, pid))

    def add_alert(self, a: dict) -> str | None:
        n = self.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] + 1
        aid = f"AL-{n:05d}"
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO alerts (id, key, run_id, kind, payment_id, party, entry_uid, matched_name, score) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    a["key"],
                    a["run_id"],
                    a["kind"],
                    a["payment_id"],
                    json.dumps(a["party"]),
                    a.get("entry_uid"),
                    a.get("matched_name"),
                    a.get("score", 1.0),
                ),
            )
        return aid if cur.rowcount == 1 else None

    def _alert(self, r: sqlite3.Row) -> dict:
        return dict(r) | {"party": json.loads(r["party"]), "disposition": json.loads(r["disposition"])}

    def alert(self, aid: str) -> dict | None:
        r = self.db.execute("SELECT * FROM alerts WHERE id = ?", (aid,)).fetchone()
        return self._alert(r) if r else None

    def alerts(
        self, run_id: str | None = None, status: str | None = None, payment_id: str | None = None
    ) -> list[dict]:
        sql, args = "SELECT * FROM alerts WHERE 1=1", []
        for col, v in (("run_id", run_id), ("status", status), ("payment_id", payment_id)):
            if v:
                sql += f" AND {col} = ?"
                args.append(v)
        return [self._alert(r) for r in self.db.execute(sql + " ORDER BY id", args)]

    def set_alert(self, aid: str, status: str, disposition: dict) -> None:
        with self.db:
            self.db.execute(
                "UPDATE alerts SET status = ?, disposition = ? WHERE id = ?",
                (status, json.dumps(disposition), aid),
            )

    def decisions(self, party_id: str, entry_uid: str) -> list[dict]:
        return [
            json.loads(r["data"])
            for r in self.db.execute(
                "SELECT data FROM decisions WHERE party_id = ? AND entry_uid = ?", (party_id, entry_uid)
            )
        ]

    def add_decision(self, d: dict) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO decisions VALUES (?,?,?)", (d["party_id"], d["entry_uid"], json.dumps(d))
            )
