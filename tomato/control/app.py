"""Control plane: admin API, admin UI and MCP server."""
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles

from ..common import stores
from ..common.config import ROOT
from ..mcp_server import server as mcp_server
from .api import router, token_ok

UI_DIR = ROOT / "web" / "out"


class McpGate:
    """Checks the token, then passes /mcp to the MCP app."""

    def __init__(self):
        self.app = mcp_server.http_app()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        if not scope["path"].startswith("/mcp"):
            return await JSONResponse({"detail": "Not found."}, 404)(scope, receive, send)
        if not token_ok(Request(scope), write=False):
            return await JSONResponse({"detail": "Send the admin or viewer token as a bearer token."}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


def attach(app: FastAPI):
    app.include_router(router)

    @app.get("/", include_in_schema=False)
    async def home():
        return RedirectResponse("/ui/")

    if UI_DIR.exists():
        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True))
    app.mount("/", McpGate())       # last, because it answers everything not matched above


def mcp_running():
    return mcp_server.mcp.session_manager.run()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await stores.migrate()
    async with mcp_running():
        yield
    await stores.close()


app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    return {"postgres": await (await stores.db()).fetchval("SELECT 1") == 1}


attach(app)
