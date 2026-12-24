"""Stateless MCP transport for the existing Garmin Personal API bridge."""

import os
import secrets
from datetime import date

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
def get_garmin_sleep(day: date) -> dict:
    """Read the full daily sleep response Garmin provides, for one local date."""
    from main import metrics

    return metrics("sleep", day, authorization=_owner_header())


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
    """Read up to 31 days: summary, sleep, hrv, body_battery, stress, steps, hydration, weight, weight_all, weight_goal, vo2_max, wellness_activities. One day: heart_rate, spo2, fitness_age, heart_rate_zones, nutrition."""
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
