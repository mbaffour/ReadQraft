from __future__ import annotations

import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import APP_VERSION, api_token
from app.pipeline.runner import job_manager
from app.routes.api import router
from app.security import InvalidRequestError


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await job_manager.shutdown()


app = FastAPI(title="ReadQraft local API", version=APP_VERSION, lifespan=lifespan)

# The backend binds to 127.0.0.1 only. `null` is dropped from the allowed
# origins because that is what sandboxed iframes and data: documents send, and
# credentials are disabled because ReadQraft uses no cookies (RQ-24).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_origin_regex=r"^file://.*$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-ReadQraft-Token"],
)

@app.exception_handler(InvalidRequestError)
async def invalid_request(_: Request, exc: InvalidRequestError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# Routes that must stay reachable without the token: the launcher polls health
# before it can pass the token to the window.
OPEN_PATHS = {"/", "/api/health"}


@app.middleware("http")
async def require_api_token(request: Request, call_next):
    """Require the per-launch token on every API route when one is configured.

    Any process on the machine could previously drive the local API, and
    multipart uploads are CORS-simple, so a hostile page could create projects
    and write files into ~/.readqraft/projects without a preflight.
    """
    token = api_token()
    path = request.url.path
    if token and request.method != "OPTIONS" and path.startswith("/api") and path not in OPEN_PATHS:
        provided = request.headers.get("x-readqraft-token") or request.query_params.get("token") or ""
        if not secrets.compare_digest(provided, token):
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid ReadQraft API token."},
            )
    return await call_next(request)


app.include_router(router)


@app.get("/")
def root() -> dict:
    return {"app": "ReadQraft", "message": "Local backend is running on 127.0.0.1 only."}
