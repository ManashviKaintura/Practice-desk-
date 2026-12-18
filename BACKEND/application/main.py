import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import jobqueue
from .config import get_settings
from .db import create_all
from .logging_setup import get_logger, request_id_var, setup_logging
from .routers import admin, auth, clients, documents, query

log = get_logger("pd.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    create_all()
    if get_settings().queue_backend == "thread":
        jobqueue.recover_jobs()
    yield


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="Practice Desk API", version="1.0", lifespan=lifespan,
                  docs_url="/docs" if s.env != "production" else None, redoc_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in s.cors_origins.split(",")],
                       allow_credentials=False, allow_methods=["*"], allow_headers=["*"])

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        request_id_var.set(rid)
        t0 = time.time()
        resp = await call_next(request)
        resp.headers["x-request-id"] = rid
        log.info("request", extra={"method": request.method, "path": request.url.path, "http_status": resp.status_code,
                                   "duration_ms": int((time.time() - t0) * 1000)})
        return resp

    @app.exception_handler(StarletteHTTPException)
    async def http_exc(request: Request, exc: StarletteHTTPException):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exc(request: Request, exc: RequestValidationError):
        msgs = [f"{'.'.join(str(x) for x in e['loc'] if x != 'body')}: {e['msg']}" for e in exc.errors()]
        return JSONResponse({"detail": "Invalid request: " + "; ".join(msgs)}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error", extra={"path": request.url.path, "error_type": type(exc).__name__})
        return JSONResponse({"detail": "Internal error. Reference: " + request_id_var.get()}, status_code=500)

    for r in (auth.router, clients.router, documents.router, query.router, admin.router):
        app.include_router(r)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


app = create_app()
