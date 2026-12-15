#!/usr/bin/env python3
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from starlette.requests import Request
from starlette.responses import JSONResponse

DB = os.environ["GARMIN_DB"]
ALLOWED_LOGIN = os.environ["GARMIN_ALLOWED_LOGIN"]
API_TOKEN = os.environ["GARMIN_API_TOKEN"]
MAX_ROWS = 2000

Kind = Literal[
    "stats",
    "heart_rates",
    "stress",
    "sleep",
    "hrv",
    "respiration",
    "spo2",
    "training_readiness",
    "training_status",
]
Metric = Literal["heart_rate", "stress", "body_battery", "respiration", "spo2"]


class AllowedGitHubVerifier(GitHubTokenVerifier):
    async def verify_token(self, token):
        result = await super().verify_token(token)
        if result is None or (result.claims or {}).get("login") != ALLOWED_LOGIN:
            return None
        return result


auth = OAuthProxy(
    upstream_authorization_endpoint="https://github.com/login/oauth/authorize",
    upstream_token_endpoint="https://github.com/login/oauth/access_token",
    upstream_client_id=os.environ["GITHUB_CLIENT_ID"],
    upstream_client_secret=os.environ["GITHUB_CLIENT_SECRET"],
    token_verifier=AllowedGitHubVerifier(required_scopes=["read:user"], cache_ttl_seconds=600),
    base_url=os.environ["GARMIN_BASE_URL"],
    jwt_signing_key=os.environ["GARMIN_JWT_KEY"],
    allowed_client_redirect_uris=[
        "https://claude.ai/*",
        "https://claude.com/*",
        "claude://claude.ai/*",
        "http://localhost:*/*",
        "http://127.0.0.1:*/*",
    ],
)

mcp = FastMCP(
    name="garmin",
    instructions=(
        "Read-only cache of the owner's Garmin watch data, refreshed from Garmin Connect a few "
        "minutes after each watch sync. Dates are the owner's local calendar dates (YYYY-MM-DD). "
        "Intraday timestamps are UTC epoch milliseconds. Call sync_status first when freshness "
        "matters, daily_summary for trends, intraday for within-day curves, day_detail for the raw "
        "Garmin payload, and query for anything else."
    ),
    auth=auth,
)


def authorize_sql(action, name, value, *_):
    if action == sqlite3.SQLITE_PRAGMA and value is not None:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) else sqlite3.SQLITE_OK


def open_db():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.set_authorizer(authorize_sql)
    return closing(db)


def dig(obj, *path):
    for key in path:
        if isinstance(obj, list):
            obj = obj[key] if isinstance(key, int) and len(obj) > key else None
        elif isinstance(obj, dict):
            obj = obj.get(key)
        else:
            return None
    return obj


def hours(seconds):
    return round(seconds / 3600, 2) if isinstance(seconds, (int, float)) else None


def flatten(day, kinds):
    stats = kinds.get("stats")
    sleep = dig(kinds.get("sleep"), "dailySleepDTO")
    hrv = dig(kinds.get("hrv"), "hrvSummary")
    readiness = kinds.get("training_readiness")
    if isinstance(readiness, list):
        readiness = readiness[0] if readiness else None
    row = {
        "date": day,
        "steps": dig(stats, "totalSteps"),
        "distance_km": round(dig(stats, "totalDistanceMeters") / 1000, 2) if isinstance(dig(stats, "totalDistanceMeters"), (int, float)) else None,
        "floors": dig(stats, "floorsAscended"),
        "calories": dig(stats, "totalKilocalories"),
        "active_calories": dig(stats, "activeKilocalories"),
        "intensity_minutes_moderate": dig(stats, "moderateIntensityMinutes"),
        "intensity_minutes_vigorous": dig(stats, "vigorousIntensityMinutes"),
        "resting_hr": dig(stats, "restingHeartRate"),
        "min_hr": dig(stats, "minHeartRate"),
        "max_hr": dig(stats, "maxHeartRate"),
        "stress_avg": dig(stats, "averageStressLevel"),
        "stress_max": dig(stats, "maxStressLevel"),
        "body_battery_high": dig(stats, "bodyBatteryHighestValue"),
        "body_battery_low": dig(stats, "bodyBatteryLowestValue"),
        "body_battery_charged": dig(stats, "bodyBatteryChargedValue"),
        "body_battery_drained": dig(stats, "bodyBatteryDrainedValue"),
        "spo2_avg": dig(stats, "averageSpo2"),
        "spo2_low": dig(stats, "lowestSpo2"),
        "respiration_waking_avg": dig(stats, "avgWakingRespirationValue"),
        "sleep_hours": hours(dig(sleep, "sleepTimeSeconds")),
        "sleep_deep_hours": hours(dig(sleep, "deepSleepSeconds")),
        "sleep_light_hours": hours(dig(sleep, "lightSleepSeconds")),
        "sleep_rem_hours": hours(dig(sleep, "remSleepSeconds")),
        "sleep_awake_hours": hours(dig(sleep, "awakeSleepSeconds")),
        "sleep_score": dig(sleep, "sleepScores", "overall", "value"),
        "hrv_last_night": dig(hrv, "lastNightAvg"),
        "hrv_weekly": dig(hrv, "weeklyAvg"),
        "hrv_status": dig(hrv, "status"),
        "training_readiness": dig(readiness, "score"),
        "training_readiness_level": dig(readiness, "level"),
        "vo2max": dig(kinds.get("training_status"), "mostRecentVO2Max", "generic", "vo2MaxPreciseValue"),
    }
    return row if any(v is not None for k, v in row.items() if k != "date") else None


def load_daily(start, end):
    with open_db() as db:
        rows = db.execute(
            "SELECT date, kind, data FROM daily WHERE date BETWEEN ? AND ? ORDER BY date",
            (start, end),
        ).fetchall()
    days = {}
    for r in rows:
        days.setdefault(r["date"], {})[r["kind"]] = json.loads(r["data"])
    return [row for day, kinds in sorted(days.items()) if (row := flatten(day, kinds))]


def to_ms(value, end=False):
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value)
    if len(text) == 10:
        d = date.fromisoformat(text) + timedelta(days=1 if end else 0)
        return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def load_series(metric, start_ms, end_ms, bucket_ms):
    with open_db() as db:
        if bucket_ms > 0:
            rows = db.execute(
                "SELECT (ts / ?) * ? AS t, round(avg(value), 1) AS v FROM samples "
                "WHERE metric = ? AND ts BETWEEN ? AND ? GROUP BY t ORDER BY t LIMIT ?",
                (bucket_ms, bucket_ms, metric, start_ms, end_ms, MAX_ROWS),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT ts AS t, value AS v FROM samples WHERE metric = ? AND ts BETWEEN ? AND ? ORDER BY ts LIMIT ?",
                (metric, start_ms, end_ms, MAX_ROWS),
            ).fetchall()
    return [{"time": r["t"], "value": r["v"]} for r in rows]


@mcp.tool
def sync_status() -> dict:
    """When the watch last synced to Garmin Connect, when this cache last checked and fetched, and the last error if any."""
    with open_db() as db:
        meta = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM meta")}
        span = db.execute("SELECT min(date) AS first, max(date) AS last FROM daily WHERE kind = 'stats'").fetchone()
    stamp = lambda k: datetime.fromtimestamp(int(meta[k]), timezone.utc).isoformat() if meta.get(k) else None
    return {
        "device_last_sync_utc": meta.get("device_sync") or None,
        "cache_last_check_utc": stamp("last_check"),
        "cache_last_fetch_utc": stamp("last_full"),
        "last_error": meta.get("last_error") or None,
        "first_date": span["first"],
        "last_date": span["last"],
    }


@mcp.tool
def daily_summary(start: str, end: str) -> list[dict]:
    """Per-day metrics between start and end (YYYY-MM-DD, inclusive): steps, calories, resting/min/max HR, stress, body battery, SpO2, respiration, sleep duration/stages/score, HRV, training readiness, VO2max."""
    return load_daily(start, end)


@mcp.tool
def day_detail(day: str, kind: Kind) -> dict | list | None:
    """Raw Garmin Connect payload of one kind for one day (YYYY-MM-DD). Large: prefer daily_summary or intraday unless a field is missing there."""
    with open_db() as db:
        row = db.execute("SELECT data FROM daily WHERE kind = ? AND date = ?", (kind, day)).fetchone()
    return json.loads(row["data"]) if row else None


@mcp.tool
def intraday(metric: Metric, start: str, end: str, max_points: int = 300) -> list[dict]:
    """Within-day samples of one metric. start/end are YYYY-MM-DD or ISO datetimes (UTC unless an offset is given); a bare end date includes that whole day. Points are averaged into buckets so at most max_points come back."""
    start_ms, end_ms = to_ms(start), to_ms(end, end=True)
    bucket = max(0, (end_ms - start_ms) // max(1, min(max_points, MAX_ROWS)))
    return load_series(metric, start_ms, end_ms, bucket if bucket > 60000 else 0)[:MAX_ROWS]


@mcp.tool
def activities(start: str, end: str) -> list[dict]:
    """Recorded activities whose local start date is between start and end (YYYY-MM-DD, inclusive), newest first."""
    with open_db() as db:
        rows = db.execute(
            "SELECT data FROM activities WHERE substr(start_local, 1, 10) BETWEEN ? AND ? ORDER BY start_local DESC",
            (start, end),
        ).fetchall()
    out = []
    for r in rows:
        a = json.loads(r["data"])
        out.append({
            "id": a.get("activityId"),
            "name": a.get("activityName"),
            "type": dig(a, "activityType", "typeKey"),
            "start_local": a.get("startTimeLocal"),
            "duration_min": round(a["duration"] / 60, 1) if isinstance(a.get("duration"), (int, float)) else None,
            "distance_km": round(a["distance"] / 1000, 2) if isinstance(a.get("distance"), (int, float)) else None,
            "avg_hr": a.get("averageHR"),
            "max_hr": a.get("maxHR"),
            "calories": a.get("calories"),
            "aerobic_te": a.get("aerobicTrainingEffect"),
            "anaerobic_te": a.get("anaerobicTrainingEffect"),
            "training_load": a.get("activityTrainingLoad"),
            "avg_speed_mps": a.get("averageSpeed"),
            "elevation_gain_m": a.get("elevationGain"),
        })
    return out


@mcp.tool
def activity_detail(activity_id: int) -> dict | None:
    """Full Garmin summary payload of one activity."""
    with open_db() as db:
        row = db.execute("SELECT data FROM activities WHERE id = ?", (activity_id,)).fetchone()
    return json.loads(row["data"]) if row else None


@mcp.tool
def query(sql: str) -> list[dict]:
    """Read-only SQL against the cache. Tables: daily(kind, date, data JSON, fetched_at), samples(metric, ts ms UTC, value), activities(id, start_local, type, name, data JSON, fetched_at), meta(key, value). Use json_extract on data. At most 2000 rows."""
    with open_db() as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024 * 1024)
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 10000)
        rows = []
        size = 0
        for row in db.execute(sql):
            size += sum(len(v) if isinstance(v, (str, bytes)) else 8 for v in row)
            if size > 4 * 1024 * 1024:
                raise ValueError("Query result exceeds the size limit")
            rows.append(row)
            if len(rows) == MAX_ROWS:
                break
    return [dict(r) for r in rows]


def authorized(request: Request):
    header = request.headers.get("authorization", "")
    return header.startswith("Bearer ") and hmac.compare_digest(header[7:], API_TOKEN)


@mcp.custom_route("/api/series", methods=["GET"])
async def api_series(request: Request):
    if not authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    q = request.query_params
    if q.get("metric") not in Metric.__args__:
        return JSONResponse({"error": "unknown metric"}, status_code=400)
    bucket = int(q.get("interval", "0") or 0)
    return JSONResponse(load_series(q["metric"], int(q["from"]), int(q["to"]), bucket if bucket > 60000 else 0))


@mcp.custom_route("/api/daily", methods=["GET"])
async def api_daily(request: Request):
    if not authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    q = request.query_params
    start = datetime.fromtimestamp(int(q["from"]) / 1000, timezone.utc).date() - timedelta(days=1)
    end = datetime.fromtimestamp(int(q["to"]) / 1000, timezone.utc).date() + timedelta(days=1)
    rows = load_daily(start.isoformat(), end.isoformat())
    for row in rows:
        row["time"] = to_ms(row["date"])
    return JSONResponse(rows)


if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=int(os.environ["GARMIN_PORT"]), path="/mcp")
