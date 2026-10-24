#!/usr/bin/env python3
import getpass
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

from garminconnect import Garmin, GarminConnectAuthenticationError

DB = os.environ["GARMIN_DB"]
TOKENS = os.environ["GARMIN_TOKENS"]
FULL_EVERY = 3 * 3600

log = logging.getLogger("garmin-sync")

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
  kind TEXT NOT NULL,
  date TEXT NOT NULL,
  data TEXT NOT NULL,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (kind, date)
);
CREATE TABLE IF NOT EXISTS samples (
  metric TEXT NOT NULL,
  ts INTEGER NOT NULL,
  value REAL NOT NULL,
  PRIMARY KEY (metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS activities (
  id INTEGER PRIMARY KEY,
  start_local TEXT,
  type TEXT,
  name TEXT,
  data TEXT NOT NULL,
  fetched_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS activities_start ON activities (start_local);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

KINDS = {
    "stats": lambda g, d: g.get_stats(d),
    "heart_rates": lambda g, d: g.get_heart_rates(d),
    "stress": lambda g, d: g.get_stress_data(d),
    "sleep": lambda g, d: g.get_sleep_data(d),
    "hrv": lambda g, d: g.get_hrv_data(d),
    "respiration": lambda g, d: g.get_respiration_data(d),
    "spo2": lambda g, d: g.get_spo2_data(d),
    "training_readiness": lambda g, d: g.get_training_readiness(d),
    "training_status": lambda g, d: g.get_training_status(d),
}


def pairs(rows, index=1, minimum=None):
    out = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) <= index:
            continue
        ts, value = row[0], row[index]
        if not isinstance(ts, (int, float)) or not isinstance(value, (int, float)):
            continue
        if minimum is not None and value < minimum:
            continue
        out.append((int(ts), float(value)))
    return out


def extract(kind, data):
    if not isinstance(data, dict):
        return {}
    if kind == "heart_rates":
        return {"heart_rate": pairs(data.get("heartRateValues"), minimum=1)}
    if kind == "stress":
        return {
            "stress": pairs(data.get("stressValuesArray"), minimum=0),
            "body_battery": pairs(data.get("bodyBatteryValuesArray"), index=2, minimum=0),
        }
    if kind == "respiration":
        return {"respiration": pairs(data.get("respirationValuesArray"), minimum=1)}
    if kind == "spo2":
        return {"spo2": pairs(data.get("spO2HourlyAverages"), minimum=1)}
    return {}


def connect():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    db = sqlite3.connect(DB)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def meta_get(db, key):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def fetch_day(g, db, day):
    now = int(time.time())
    for kind, call in KINDS.items():
        try:
            data = call(g, day)
        except GarminConnectAuthenticationError:
            raise
        except Exception as e:
            log.info("%s %s: %s", kind, day, e)
            continue
        if not data:
            continue
        db.execute(
            "INSERT OR REPLACE INTO daily (kind, date, data, fetched_at) VALUES (?, ?, ?, ?)",
            (kind, day, json.dumps(data, separators=(",", ":")), now),
        )
        for metric, points in extract(kind, data).items():
            db.executemany(
                "INSERT OR REPLACE INTO samples (metric, ts, value) VALUES (?, ?, ?)",
                [(metric, ts, value) for ts, value in points],
            )
    db.commit()


def fetch_activities(g, db, start, end):
    now = int(time.time())
    for a in g.get_activities_by_date(start, end) or []:
        if not isinstance(a, dict) or "activityId" not in a:
            continue
        db.execute(
            "INSERT OR REPLACE INTO activities (id, start_local, type, name, data, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                a["activityId"],
                a.get("startTimeLocal"),
                (a.get("activityType") or {}).get("typeKey"),
                a.get("activityName"),
                json.dumps(a, separators=(",", ":")),
                now,
            ),
        )
    db.commit()


def client():
    g = Garmin()
    g.login(TOKENS)
    return g


def run():
    db = connect()
    try:
        g = client()
        synced = g.get_sync_timestamp()
        last_full = int(meta_get(db, "last_full") or 0)
        now = int(time.time())
        if synced and str(synced) == meta_get(db, "device_sync") and now - last_full < FULL_EVERY:
            log.info("no new device sync since %s", synced)
            meta_set(db, "last_check", now)
            db.commit()
            return
        today = datetime.now(timezone.utc).date()
        for offset in (-1, 0, 1):
            fetch_day(g, db, (today + timedelta(days=offset)).isoformat())
        fetch_activities(g, db, (today - timedelta(days=3)).isoformat(), (today + timedelta(days=1)).isoformat())
        meta_set(db, "device_sync", synced or "")
        meta_set(db, "last_full", now)
        meta_set(db, "last_check", now)
        meta_set(db, "last_error", "")
        db.commit()
        log.info("synced window around %s, device sync %s", today, synced)
    except Exception as e:
        meta_set(db, "last_error", f"{datetime.now(timezone.utc).isoformat()} {type(e).__name__}: {e}")
        db.commit()
        raise


def backfill(days):
    db = connect()
    g = client()
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=days)
    for n in range(days + 1):
        day = (start + timedelta(days=n)).isoformat()
        fetch_day(g, db, day)
        log.info("backfilled %s", day)
        time.sleep(2)
    fetch_activities(g, db, start.isoformat(), today.isoformat())


def login():
    email = input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    g = Garmin(email, password, prompt_mfa=lambda: input("MFA code: ").strip())
    g.login(TOKENS)
    os.chmod(TOKENS, 0o600)
    print(f"logged in as {g.get_full_name()}, tokens saved to {TOKENS}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = sys.argv[1:]
    if not args:
        run()
    elif args[0] == "login":
        login()
    elif args[0] == "backfill":
        backfill(int(args[1]) if len(args) > 1 else 30)
    else:
        sys.exit("usage: garmin-sync [login | backfill DAYS]")


if __name__ == "__main__":
    main()
