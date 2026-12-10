import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import structlog
from fastapi import FastAPI, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

from config import settings

# 1. Настройка структурированных JSON-логов
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ]
)
logger = structlog.get_logger()

# 2. Объявление RED-метрик на уровне модуля
REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "endpoint", "http_status"],
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0],
)


def connect():
    # Явный таймаут 2 секунды для быстрой реакции при падении БД
    return psycopg.connect(settings.database_url, connect_timeout=2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    with connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "id SERIAL PRIMARY KEY, author TEXT, text TEXT)"
        )
    yield


app = FastAPI(lifespan=lifespan)


# 3. Middleware для логирования каждого запроса и сбора RED-метрик
@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    request_id = str(uuid.uuid4())
    start_time = time.perf_counter()

    try:
        response = await call_next(request)
        status_code = response.status_code
    except Exception as exc:
        duration = time.perf_counter() - start_time
        endpoint = request.url.path
        REQUEST_COUNT.labels(
            method=request.method, endpoint=endpoint, http_status=500
        ).inc()
        REQUEST_LATENCY.labels(method=request.method, endpoint=endpoint).observe(
            duration
        )
        logger.error(
            "http_request_failed",
            request_id=request_id,
            method=request.method,
            path=endpoint,
            status_code=500,
            duration_seconds=round(duration, 4),
            error=str(exc),
        )
        raise

    duration = time.perf_counter() - start_time
    endpoint = request.url.path

    # Обновляем метрики (исключаем сам /metrics, чтобы не зашумлять статистику)
    if endpoint != "/metrics":
        REQUEST_COUNT.labels(
            method=request.method, endpoint=endpoint, http_status=status_code
        ).inc()
        REQUEST_LATENCY.labels(method=request.method, endpoint=endpoint).observe(
            duration
        )

    logger.info(
        "http_request",
        request_id=request_id,
        method=request.method,
        path=endpoint,
        status_code=status_code,
        duration_seconds=round(duration, 4),
    )
    return response


class Message(BaseModel):
    author: str
    text: str


class AlertmanagerPayload(BaseModel):
    status: str
    alerts: list[dict[str, Any]]
    commonLabels: dict[str, Any] = {}
    commonAnnotations: dict[str, Any] = {}


@app.get("/")
def index():
    return {"message": settings.greeting}


# 4. Liveness-проба (дешёвая, без походов в БД)
@app.get("/health")
def health():
    return {"status": "ok"}


# 5. Readiness-проба (честная проверка БД с возвратом 503 при сбое)
@app.get("/ready")
def ready():
    try:
        with connect() as conn:
            conn.execute("SELECT 1")
        return {"status": "ready"}
    except Exception as exc:
        logger.error("readiness_check_failed", error=str(exc))
        return Response(
            content='{"status": "not ready", "reason": "database unavailable"}',
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            media_type="application/json",
        )


# 6. Эндпоинт метрик Prometheus
@app.get("/metrics")
def metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# 7. Вебхук-приёмник для Alertmanager
@app.post("/alerts/webhook")
def alert_webhook(payload: AlertmanagerPayload):
    logger.warning(
        "alert_received",
        alert_status=payload.status,
        alerts_count=len(payload.alerts),
        labels=payload.commonLabels,
        annotations=payload.commonAnnotations,
    )
    return {"status": "accepted"}


@app.get("/messages")
def list_messages():
    with connect() as conn:
        rows = conn.execute(
            "SELECT author, text FROM messages ORDER BY id DESC"
        ).fetchall()
    return [{"author": author, "text": text} for author, text in rows]


@app.post("/messages")
def add_message(message: Message):
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (author, text) VALUES (%s, %s)",
            (message.author, message.text),
        )
    return {"ok": True}
