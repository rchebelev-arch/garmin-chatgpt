"""Read-only Garmin Connect API. Uses the official Garmin Connect Personal API."""
import os
import io
import zipfile
import math
import logging
import fitdecode
from fastapi import Response, Query
from datetime import datetime
from contextlib import AsyncExitStack
from contextlib import asynccontextmanager
import secrets
from functools import lru_cache
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import json
from fastapi import FastAPI, Header, HTTPException
from starlette.routing import Route
from datetime import date
from typing import Literal


from garmin_mcp import ProtectedMCPApp, mcp
from garmin_oauth import create_oauth_app


oauth_app = create_oauth_app()


@asynccontextmanager
async def lifespan(app):
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(mcp.session_manager.run())
        if oauth_app is not None:
            await stack.enter_async_context(oauth_app.lifespan(app))
        yield


app = FastAPI(title="Garmin Connect read-only bridge", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)


app.router.routes.append(Route("/mcp", endpoint=ProtectedMCPApp(oauth_app)))


def authorize(authorization: str | None):
    expected = os.environ.get("API_TOKEN", "")
    if not expected or not authorization or not secrets.compare_digest(authorization, f"Bearer {expected}"):
        raise HTTPException(status_code=401, detail="Unauthorized")


GARMIN_ORIGIN = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


def request_garmin(path: str, authorization: str, method: str = "GET") -> bytes:
    request = Request(
        GARMIN_ORIGIN + path,
        headers={"Authorization": authorization},
        method=method,
    )
    with urlopen(request, timeout=20) as response:
        data = response.read(32 * 1024 * 1024 + 1)
        if len(data) > 32 * 1024 * 1024:
            raise HTTPException(502, "Garmin response too large")
        return data


@lru_cache(maxsize=1)
def access_token() -> str:
    key = os.environ.get("GARMIN_API_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Garmin API key is missing")
    try:
        token = request_garmin(TOKEN_PATH, f"ApiKey {key}", "POST").decode().strip()
    except (URLError, TimeoutError, UnicodeError):
        raise HTTPException(status_code=502, detail="Garmin rejected the token request or is unavailable") from None
    if not token or any(character.isspace() for character in token):
        raise HTTPException(status_code=502, detail="Invalid token response from Garmin")
    return token


def garmin_bytes(path: str):
    token = access_token()
    try:
        try:
            payload = request_garmin(path, f"Bearer {token}")
        except HTTPError as exc:
            if exc.code != 401:
                raise
            access_token.cache_clear()
            payload = request_garmin(path, f"Bearer {access_token()}")
        return payload
    except (URLError, TimeoutError, ValueError):
        raise HTTPException(status_code=502, detail="Garmin data request failed") from None


def garmin_json(path: str):
    try:
        return json.loads(garmin_bytes(path))
    except ValueError:
        raise HTTPException(502, "Invalid Garmin JSON") from None


def original(activity_id):
    if activity_id <= 0:
        raise HTTPException(400, "Invalid activity ID")
    return garmin_bytes(f"/download-service/files/activity/{activity_id}")


def unpack(data):
    stream = io.BytesIO(data)
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            files = [f for f in archive.infolist() if f.filename.lower().endswith(".fit")]
            if len(files) != 1 or files[0].file_size > 32 * 1024 * 1024:
                raise ValueError("Expected one FIT")
            data = archive.read(files[0])
    if data[8:12] != b".FIT":
        raise ValueError("Not FIT")
    return data


def clean(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (tuple, list)):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, type(None))):
        return value
    return str(value)


def decode_activity(data, section="overview", offset=0, limit=500):
    result = {"source": "Garmin FIT", "section": section, "rows": []}
    count = 0
    last_minute = None
    origin = None
    with fitdecode.FitReader(unpack(data), check_crc=fitdecode.CrcCheck.RAISE) as reader:
        for msg in reader:
            if not isinstance(msg, fitdecode.FitDataMessage):
                continue
            name = msg.name
            if section != "overview" and section not in ("all", name):
                continue
            if section == "overview" and name not in ("session", "lap", "record", "time_in_zone", "device_info", "sport"):
                continue
            row = {f.name: clean(f.value) for f in msg.fields if f.value is not None}
            if name == "record":
                for axis in ("lat", "long"):
                    coord = row.get("position_" + axis)
                    if isinstance(coord, int):
                        row[axis + "_deg"] = round(coord * 180 / 2**31, 7)
                if section == "overview":
                    stamp = msg.get_value("timestamp", fallback=None)
                    if not isinstance(stamp, datetime):
                        continue
                    origin = origin or stamp
                    second = int((stamp - origin).total_seconds())
                    if second // 60 == last_minute:
                        continue
                    last_minute = second // 60
                    result.setdefault("columns", ["seconds_from_first_record", "lat_deg", "lon_deg", "bpm", "m_s", "altitude_m"])
                    result["first_record"] = origin.isoformat()
                    row = [second, row.get("lat_deg"), row.get("long_deg"), row.get("heart_rate"),
                           row.get("enhanced_speed", row.get("speed")), row.get("enhanced_altitude", row.get("altitude"))]
            if section == "overview":
                if name == "device_info":
                    row = {k: v for k, v in row.items() if k in ("device_index", "device_type", "battery_voltage", "battery_status", "product_name", "manufacturer", "timestamp")}
                if name == "lap":
                    row = {k: v for k, v in row.items() if k in ("start_time", "total_elapsed_time", "total_timer_time", "total_distance", "avg_heart_rate", "max_heart_rate", "lap_trigger", "total_ascent", "total_descent", "avg_speed", "enhanced_avg_speed")}
                result.setdefault(name, []).append(row)
            else:
                if offset <= count < offset + limit:
                    result["rows"].append([name, row])
                count += 1
    if section != "overview":
        result.update(total=count, next_offset=offset + limit if offset + limit < count else None)
    else:
        result.pop("rows")
        result["sampling"] = "First observed record per minute, no interpolation"
    return result


@app.get("/activity/{activity_id}/original")
def download(activity_id: int, authorization: str | None = Header(default=None)):
    authorize(authorization)
    return Response(original(activity_id), media_type="application/octet-stream",
                    headers={"Cache-Control": "private, no-store"})


@app.get("/activity/{activity_id}/fit")
def fit_data(activity_id: int, section: str = "all", offset: int = Query(0, ge=0),
             limit: int = Query(250, ge=1, le=1000), authorization: str | None = Header(default=None)):
    authorize(authorization)
    data = original(activity_id)
    try:
        return decode_activity(data, section, offset, limit)
    except Exception:
        raise HTTPException(502, "Unable to decode Garmin FIT") from None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/activities")
def activities(limit: int = 10, start: int = 0, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if not 1 <= limit <= 100 or not 0 <= start <= 10000:
        raise HTTPException(status_code=400, detail="Invalid pagination")
    query = urlencode({"start": start, "limit": limit})
    data = garmin_json(f"/activitylist-service/activities/search/activities?{query}")
    return {"activities": data}


@app.get("/activity/{activity_id}")
def activity(activity_id: int, authorization: str | None = Header(default=None)):
    authorize(authorization)
    if activity_id < 1:
        raise HTTPException(status_code=400, detail="Invalid activity ID")
    payload = garmin_json(f"/activity-service/activity/{activity_id}")
    try:
        payload["fit"] = decode_activity(original(activity_id))
    except Exception as exc:
        logging.warning("FIT unavailable: %s", type(exc).__name__)
        payload["fit"] = {"status": "unavailable", "complete": False}
    return {"activity": payload}


Metric = Literal["profile_settings", "activity_types", "cycle_summary", "cycle_day", "vo2_max", "wellness_activities", "weight_all", "weight_goal", "nutrition", "summary", "sleep", "hrv", "heart_rate", "body_battery", "stress", "steps", "hydration", "weight", "spo2", "fitness_age", "heart_rate_zones"]


def metric_path(metric: str, start: date, end: date) -> str:
    a, b = start.isoformat(), end.isoformat()
    span = (end - start).days
    if span < 0 or span > 30:
        raise HTTPException(status_code=400, detail="Date range must be ordered and at most 31 days")
    single = {
        "profile_settings": "/userprofile-service/userprofile/settings",
        "activity_types": "/activity-service/activity/activityTypes/simple",
        "cycle_summary": f"/periodichealth-service/menstrualcycle/summary/{a}",
        "cycle_day": f"/periodichealth-service/menstrualcycle/dayview/{a}",
        "nutrition": f"/nutrition-service/food/logs/{a}",
        "heart_rate": f"/wellness-service/wellness/dailyHeartRate?date={a}",
        "spo2": f"/wellness-service/wellness/daily/spo2acclimation/{a}",
        "fitness_age": f"/fitnessage-service/fitnessage/v2/{a}",
        "heart_rate_zones": "/biometric-service/heartRateZones/v2",
    }
    if metric in single:
        if span:
            raise HTTPException(status_code=400, detail="This metric requires one date")
        return single[metric]
    paths = {
        "vo2_max": f"/metrics-service/metrics/maxmet/daily/{a}/{b}",
        "weight_all": f"/weight-service/weight/all/{a}/{b}",
        "weight_goal": f"/goal-service/goal/user/effective/weightgoal/{a}/{b}",
        "wellness_activities": f"/wellnessactivity-service/activity/summary/range/{a}/{b}",
        "summary": f"/usersummary-service/usersummary/daily?calendarDate={a}" if not span else f"/usersummary-service/v2/dailysummaries?startDate={a}&endDate={b}",
        "sleep": f"/sleep-service/sleep/dailySleep?date={a}" if not span else f"/sleep-service/sleep/dailySleepSummariesByDate?startDate={a}&endDate={b}",
        "hrv": f"/hrv-service/hrv/{a}" if not span else f"/hrv-service/hrv/daily/{a}/{b}",
        "body_battery": f"/wellness-service/wellness/bodyBattery/reports/daily?startDate={a}&endDate={b}",
        "stress": f"/usersummary-service/stats/stress/daily/{a}/{b}",
        "steps": f"/usersummary-service/stats/steps/daily/{a}/{b}",
        "hydration": f"/usersummary-service/stats/hydration/daily/{a}/{b}",
        "weight": f"/weight-service/weight/range/{a}/{b}?includeAll=true",
    }
    if metric not in paths:
        raise HTTPException(status_code=400, detail="Unsupported metric")
    return paths[metric]


@app.get("/metrics/{metric}")
def metrics(metric: Metric, start_date: date, end_date: date | None = None,
            authorization: str | None = Header(default=None)):
    authorize(authorization)
    end = end_date or start_date
    path = metric_path(metric, start_date, end)
    return {"metric": metric, "start_date": start_date, "end_date": end,
            "source": "Garmin Connect Personal API", "data": garmin_json(path)}


if oauth_app is not None:
    app.mount("/", oauth_app)
