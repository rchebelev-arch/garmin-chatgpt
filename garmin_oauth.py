"""OAuth for the ChatGPT web plugin, restricted to the Garmin account owner."""

import os

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, OAuthProxy, TokenVerifier
from mcp.types import ToolAnnotations

from garmin_mcp import (
    get_garmin_activity, get_garmin_fit, get_garmin_workouts, get_garmin_metrics, get_garmin_original,
    get_garmin_sleep,
    get_garmin_sleep_history,
    list_garmin_activities,
)

# Numeric GitHub account ID for rchebelev-arch. It survives username changes.
OWNER_ID = 355754084


class OwnerTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                )
                response.raise_for_status()
                identity = response.json()
        except (httpx.HTTPError, ValueError):
            return None

        if not isinstance(identity, dict) or identity.get("id") != OWNER_ID:
            return None
        return AccessToken(token=token, client_id=str(OWNER_ID), scopes=[],
                           claims={"sub": str(OWNER_ID)})


def create_oauth_app():
    client_id = os.environ.get("GARMIN_GITHUB_CLIENT_ID")
    client_secret = os.environ.get("GARMIN_GITHUB_CLIENT_SECRET")
    if not client_id and not client_secret:
        return None

    host = os.environ.get("MCP_HOST") or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
    if not all((host, client_id, client_secret, os.environ.get("FASTMCP_HOME"))):
        raise RuntimeError("GitHub OAuth requires both GitHub credentials, a public host and FASTMCP_HOME")

    auth = OAuthProxy(
        upstream_authorization_endpoint="https://github.com/login/oauth/authorize",
        upstream_token_endpoint="https://github.com/login/oauth/access_token",
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_endpoint_auth_method="client_secret_post",
        token_verifier=OwnerTokenVerifier(),
        base_url=f"https://{host}",
        redirect_path="/auth/callback",
        allowed_client_redirect_uris=[
            "https://chatgpt.com/connector_platform_oauth_redirect",
            "https://chatgpt.com/connector/oauth/*",
        ],
        forward_resource=False,
        token_expiry_threshold_seconds=60,
    )
    server = FastMCP("Garmin Connect Personal", auth=auth)
    for tool in (list_garmin_activities, get_garmin_activity, get_garmin_sleep, get_garmin_sleep_history, get_garmin_fit, get_garmin_workouts, get_garmin_metrics, get_garmin_original):
        server.tool(tool, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    return server.http_app(path="/mcp", stateless_http=True, json_response=True)
