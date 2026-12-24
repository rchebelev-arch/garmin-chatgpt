"""Stateless MCP transport for the existing Garmin Personal API bridge."""

import os
import secrets
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor
from fastapi import HTTPException

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

mcp = FastMCP(
    "Garmin Connect Personal",
    instructions="Данные Garmin Connect через персональный API владельца. Только чтение.",
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "localhost:*",
            "127.0.0.1:*",
            *filter(None, [os.environ.get("RAILWAY_PUBLIC_DOMAIN"), os.environ.get("MCP_HOST")]),
        ],
        allowed_origins=[
            *[f"https://{host}" for host in
              [os.environ.get("RAILWAY_PUBLIC_DOMAIN"), os.environ.get("MCP_HOST")] if host],
        ],
    ),
)


@mcp.tool()
def list_garmin_activities(limit: int = 10, start: int = 0) -> dict:
    """List Garmin workouts. Use start for pagination and activity IDs for details."""
    from main import activities

    return activities(limit=limit, start=start, authorization=_owner_header())


@mcp.tool()
def get_garmin_activity(activity_id: int) -> dict:
    """Read the activity detail payload Garmin provides for this ID."""
    from main import activity

    return activity(activity_id=activity_id, authorization=_owner_header())


@mcp.tool()
def get_garmin_sleep(day: date, include_health: bool = True) -> dict:
    """Daily sleep and health: resting pulse, HRV, Body Battery, stress, fitness age and recent VO2 max. Set include_health=False for sleep alone."""
    from main import metrics

    auth = _owner_header()
    if not include_health:
        return metrics("sleep", day, authorization=auth)

    def read(key):
        start = day - timedelta(days=30) if key == "vo2_max" else day
        try:
            item = metrics(key, start, day, authorization=auth)
        except HTTPException as error:
            if error.status_code in (401, 403):
                raise
            return {"metric": key, "status": "unavailable", "data": None}
        if key == "vo2_max" and isinstance(item["data"], list):
            item["data"] = [v for v in item["data"] if v]
        return item

    keys = ["sleep", "summary", "hrv", "fitness_age", "vo2_max"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        result = dict(zip(keys, pool.map(read, keys)))
    sleep = result.pop("sleep")
    sleep["health"] = result
    return sleep


@mcp.tool()
def get_garmin_sleep_history(start_date: date, end_date: date) -> dict:
    """List Garmin sleep summaries for an inclusive range of up to 31 local dates."""
    from main import metrics

    return metrics("sleep", start_date, end_date, authorization=_owner_header())


@mcp.tool()
def get_garmin_fit(activity_id: int, section: str = "record", offset: int = 0, limit: int = 100) -> dict:
    """Read FIT messages by name (record, lap, session, time_in_zone, device_info, all). Follow next_offset until null."""
    from main import fit_data
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("Invalid pagination")
    return fit_data(activity_id, section, offset, limit, _owner_header())


@mcp.tool()
def get_garmin_metrics(metric: str, start_date: date, end_date: date | None = None) -> dict:
    """Read up to 31 days: summary, sleep, hrv, body_battery, stress, steps, hydration, weight, weight_all, weight_goal, vo2_max, wellness_activities. One day: heart_rate, spo2, fitness_age, heart_rate_zones, nutrition, cycle_summary, cycle_day. Current only: profile_settings, activity_types (pass today)."""
    from main import metrics
    return metrics(metric, start_date, end_date, _owner_header())


@mcp.tool()
def get_garmin_original(activity_id: int, offset: int = 0, size: int = 12000) -> dict:
    """Read original Garmin file in base64 chunks. Decode each independently, follow next_offset and verify SHA256."""
    import base64
    import hashlib
    from main import authorize, original
    authorize(_owner_header())
    if offset < 0 or not 1 <= size <= 24000:
        raise ValueError("Invalid byte range")
    data = original(activity_id)
    if offset >= len(data):
        raise ValueError("Offset outside file")
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "base64": base64.b64encode(data[offset:offset+size]).decode(),
            "next_offset": offset + size if offset + size < len(data) else None}


@mcp.tool()
def get_garmin_workouts(activity_id: int) -> dict:
    """Read the structured workout associated with an activity, if recorded."""
    from main import authorize, garmin_json
    authorize(_owner_header())
    if activity_id < 1:
        raise ValueError("Invalid activity ID")
    return {"source": "Garmin", "workouts": garmin_json(f"/activity-service/activity/{activity_id}/workouts")}


def _owner_header() -> str:
    return f"Bearer {os.environ['API_TOKEN']}"


_mcp_app = mcp.streamable_http_app()


class ProtectedMCPApp:
    """Accept the bridge token or delegate to the configured OAuth app."""

    def __init__(self, oauth_app=None):
        self.oauth_app = oauth_app

    async def __call__(self, scope, receive, send):
        token = os.environ.get("API_TOKEN", "")
        supplied = Headers(scope=scope).get("authorization", "")
        if token and secrets.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            await _mcp_app(scope, receive, send)
            return
        if self.oauth_app is not None:
            await self.oauth_app(scope, receive, send)
            return

        response = JSONResponse(
            {"detail": "Unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)
