#!/usr/bin/env python3
"""scripts/db_health.py — database details and freshness for the control panel.

Prints JSON (or a text block with --text). Password is masked; nothing here
writes to the database.

    python scripts/db_health.py          # JSON
    python scripts/db_health.py --text   # human-readable
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except Exception:
    pass

CHECK = [("NIFTY", "1m"), ("NIFTY", "5m"), ("NIFTY", "15m"), ("NIFTY", "1d"),
         ("BANKNIFTY", "1m"), ("RELIANCE", "1m")]


def _mask(s, keep=4):
    if not s:
        return "(not set)"
    return "*" * 6 + s[-keep:] if len(s) > keep else "*" * len(s)


def main() -> int:
    url = os.environ.get("DB_URL", "")
    if not url:
        try:
            url = json.loads((ROOT / "data" / "setup.json").read_text("utf-8"))["db"]["url"]
        except Exception:
            url = ""
    out = {"configured": bool(url)}
    if url:
        u = urlsplit(url)
        out.update({"host": u.hostname, "port": u.port, "database": u.path.lstrip("/"),
                    "user": u.username, "password": _mask(u.password or "")})
    if not url:
        _emit(out)
        return 1
    try:
        import psycopg2
        conn = psycopg2.connect(url, connect_timeout=5)
        cur = conn.cursor()
        cur.execute("SELECT version()")
        out["server"] = cur.fetchone()[0].split(",")[0]
        cur.execute("SELECT pg_size_pretty(pg_database_size(current_database()))")
        out["size"] = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM candles")
        n, s = cur.fetchone()
        out["candles_rows"], out["candles_symbols"] = n, s
        fresh = {}
        for sym, iv in CHECK:
            cur.execute('SELECT MAX(ts) FROM candles WHERE symbol=%s AND "interval"=%s', (sym, iv))
            ts = cur.fetchone()[0]
            fresh[f"{sym} {iv}"] = ts.strftime("%Y-%m-%d %H:%M") if ts else None
        out["last_bar"] = fresh
        for table, key in (("paper_trades", "paper_trades_rows"), ("spot_ticks", "spot_ticks_rows")):
            try:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                out[key] = cur.fetchone()[0]
            except Exception:
                conn.rollback()
        try:
            cur.execute("SELECT MAX(ts) FROM spot_ticks")
            ts = cur.fetchone()[0]
            out["last_tick"] = ts.strftime("%Y-%m-%d %H:%M:%S") if ts else None
        except Exception:
            conn.rollback()
        conn.close()
        out["ok"] = True
    except Exception as exc:
        out["ok"] = False
        out["error"] = str(exc).strip().splitlines()[0][:200]
    _emit(out)
    return 0 if out.get("ok") else 1


def _emit(out: dict) -> None:
    if "--text" in sys.argv:
        for k, v in out.items():
            if isinstance(v, dict):
                print(f"  {k}:")
                for kk, vv in v.items():
                    print(f"      {kk:<14} {vv}")
            else:
                print(f"  {k:<16} {v}")
    else:
        print(json.dumps(out, default=str))


if __name__ == "__main__":
    sys.exit(main())
