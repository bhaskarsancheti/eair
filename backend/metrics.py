"""
metrics.py — Prometheus metrics definitions for Kite Terminal.

Exposes via GET /metrics (plain text, Prometheus format).
Import counters/histograms from here in the modules that record events.
"""
from prometheus_client import Counter, Histogram, Gauge, CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

# Use a custom registry so we don't inherit default process/GC metrics
# (those can fail in some environments). Switch to REGISTRY for defaults.
registry = CollectorRegistry(auto_describe=False)

# ── Counters ──────────────────────────────────────────────────────────────────
ws_reconnects_total = Counter(
    "kite_ws_reconnects_total",
    "Number of WebSocket reconnections (Kite ticker)",
    registry=registry,
)

order_placed_total = Counter(
    "kite_orders_placed_total",
    "Total orders placed (all brokers)",
    ["broker", "direction"],
    registry=registry,
)

db_write_errors_total = Counter(
    "kite_db_write_errors_total",
    "SQLite write errors caught",
    registry=registry,
)

telegram_alerts_failed_total = Counter(
    "kite_telegram_alerts_failed_total",
    "Telegram alert send failures",
    registry=registry,
)

# ── Histograms ────────────────────────────────────────────────────────────────
order_latency_seconds = Histogram(
    "kite_order_latency_seconds",
    "Time from order submission to broker acknowledgement",
    buckets=[0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0],
    registry=registry,
)

# ── Gauges ────────────────────────────────────────────────────────────────────
active_positions_gauge = Gauge(
    "kite_active_positions",
    "Number of currently open positions",
    registry=registry,
)

circuit_breaker_open_gauge = Gauge(
    "kite_circuit_breaker_open",
    "1 if circuit breaker is tripped, 0 otherwise",
    registry=registry,
)

# ── Route ─────────────────────────────────────────────────────────────────────
router = APIRouter()

@router.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    """
    Prometheus scrape endpoint — returns metrics in text/plain exposition format.

    Requires the X-Metrics-Token header to match settings.METRICS_TOKEN.
    If METRICS_TOKEN is blank in .env the endpoint always returns 403 so
    an accidentally-exposed port never leaks operational data.

    Prometheus configuration example:
        scrape_configs:
          - job_name: kite_terminal
            static_configs:
              - targets: ["localhost:8000"]
            params: {}
            relabel_configs: []
            metric_relabel_configs: []
            headers:
              X-Metrics-Token: "<your_token_here>"
    """
    from config import settings  # local import avoids circular deps at module level

    expected = (settings.METRICS_TOKEN or "").strip()
    if not expected:
        raise HTTPException(status_code=403, detail="Metrics endpoint is disabled — set METRICS_TOKEN in .env")

    provided = request.headers.get("X-Metrics-Token", "").strip()
    if not provided or provided != expected:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Metrics-Token")

    data = generate_latest(registry)
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
