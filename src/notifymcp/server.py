from __future__ import annotations

import asyncio
import os
import sys
import threading
from typing import Any

from fastmcp import FastMCP

from .config import load_http_settings, load_settings
from .publisher import publish_to_mqtt
from .questions import ask_over_mqtt

mcp = FastMCP("NotifyMCP")


@mcp.tool
def publish_message(message: str, qos: int = 1, retain: bool = False) -> dict[str, Any]:
    """Publish a message to the configured MQTT topic.

    The broker URL, username, password, and topic are configured through the
    container environment: MQTT_URL, MQTT_USERNAME, MQTT_PASSWORD, MQTT_TOPIC.
    """
    settings = load_settings()
    return publish_to_mqtt(settings, message, qos=qos, retain=retain)


@mcp.tool
async def ask_question(
    question: str,
    timeout_seconds: float = 300,
    quiet_seconds: float = 30,
    max_collection_seconds: float = 120,
) -> dict[str, Any]:
    """Ask humans on NotifyMQTT and return all replies after a quiet period.

    The initial timeout is separate from the rolling quiet period. Configure the
    MCP client timeout to allow both the initial wait and response collection.
    """
    stop = threading.Event()
    try:
        return await asyncio.to_thread(
            ask_over_mqtt, load_settings(), question,
            timeout_seconds=timeout_seconds, quiet_seconds=quiet_seconds,
            max_collection_seconds=max_collection_seconds, cancelled=stop,
        )
    finally:
        stop.set()


@mcp.tool
def get_mqtt_config() -> dict[str, Any]:
    """Return the configured MQTT target, excluding secrets."""
    settings = load_settings()
    return {
        "url": settings.url,
        "host": settings.host,
        "port": settings.port,
        "use_tls": settings.use_tls,
        "topic": settings.topic,
        "username_configured": settings.username is not None,
        "password_configured": settings.password is not None,
        "keepalive_seconds": settings.keepalive_seconds,
        "publish_timeout_seconds": settings.publish_timeout_seconds,
    }


def main() -> None:
    from .http_server import start_in_background

    if os.getenv("HTTP_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
        mqtt_settings = load_settings()
        http_settings = load_http_settings()
        server, _thread = start_in_background(
            mqtt_settings,
            http_settings.host,
            http_settings.port,
            http_settings.api_key_hash,
        )
        # NOTE: stdout is the MCP protocol stream when running over stdio,
        # so the banner must go to stderr to avoid corrupting JSON-RPC.
        print(
            f"NotifyMCP HTTP listening on {http_settings.host}:{server.server_port} "
            f"(POST /notify, GET /healthz)",
            file=sys.stderr,
        )
    mcp.run()


if __name__ == "__main__":
    main()
