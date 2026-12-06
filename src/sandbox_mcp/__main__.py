import asyncio
import hmac
import logging
import os

import docker
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from .containers import Config, Limits, Sandboxes
from .server import build


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


class RequireToken:
    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self._expected):
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await self._app(scope, receive, send)


async def serve() -> None:
    token = os.environ["SANDBOX_MCP_TOKEN"]
    config = Config(
        default_image=env("SANDBOX_DEFAULT_IMAGE", "debian:stable"),
        default_limits=Limits(
            cpus=float(env("SANDBOX_DEFAULT_CPUS", "2")),
            memory_mib=int(env("SANDBOX_DEFAULT_MEMORY_MIB", "2048")),
        ),
        pids=int(env("SANDBOX_PIDS", "4096")),
        seccomp=env("SANDBOX_SECCOMP", "default"),
        no_new_privileges=env("SANDBOX_NO_NEW_PRIVILEGES", "true") == "true",
        idle_minutes=int(env("SANDBOX_IDLE_MINUTES", "30")),
        max_timeout=int(env("SANDBOX_MAX_TIMEOUT", "600")),
        pull_timeout=int(env("SANDBOX_PULL_TIMEOUT", "300")),
    )
    host, port = env("SANDBOX_LISTEN", "0.0.0.0:8000").rsplit(":", 1)

    sandboxes = Sandboxes(docker.from_env(), config)
    app = build(sandboxes).streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=["sandbox-mcp:8000"]),
    )
    server = uvicorn.Server(uvicorn.Config(RequireToken(app, token), host=host, port=int(port)))
    idle = asyncio.create_task(sandboxes.stop_idle_forever())
    try:
        await server.serve()
    finally:
        idle.cancel()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())


if __name__ == "__main__":
    main()
