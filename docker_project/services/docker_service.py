"""
docker_service.py — Docker Monitoring Engine (MODULE 4)

Wraps the Docker Python SDK to provide all container inspection capabilities
needed by the agent loop and UI layer.

Classes:
    DockerService     — primary interface to the Docker daemon
    ContainerAnalyzer — stateless helper that enriches raw container dicts
    HealthAnalyzer    — categorises containers into Healthy/Warning/Critical
    ResourceAnalyzer  — identifies CPU/memory hotspots
    CrashDetector     — detects containers that exited with non-zero exit codes
"""

from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Any, Optional
from loguru import logger

try:
    import docker
    from docker.errors import DockerException, NotFound, APIError
    DOCKER_AVAILABLE = True
except ImportError:
    DOCKER_AVAILABLE = False
    logger.warning("docker SDK not installed — running in demo mode")


# ---------------------------------------------------------------------------
# Demo data — shown when Docker daemon is not reachable
# ---------------------------------------------------------------------------
_DEMO_CONTAINERS: list[dict[str, Any]] = [
    {
        "id": "abc123def456",
        "name": "nginx-proxy",
        "status": "running",
        "state": "running",
        "image": "nginx:latest",
        "created": "2024-06-07T08:00:00Z",
        "uptime": "23h 14m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:80->80/tcp",
        "health": "healthy",
        "cpu_percent": 72.4,
        "mem_mb": 24.5,
    },
    {
        "id": "bcd234ef5678",
        "name": "api-server",
        "status": "running",
        "state": "running",
        "image": "myapp:v2.1",
        "created": "2024-06-07T07:45:00Z",
        "uptime": "23h 29m",
        "restart_count": 2,
        "exit_code": 0,
        "ports": "0.0.0.0:8080->8080/tcp",
        "health": "healthy",
        "cpu_percent": 3.2,
        "mem_mb": 128.7,
    },
    {
        "id": "cde345fg6789",
        "name": "redis-cache",
        "status": "restarting",
        "state": "restarting",
        "image": "redis:7-alpine",
        "created": "2024-06-07T09:30:00Z",
        "uptime": "0h 02m",
        "restart_count": 8,
        "exit_code": 137,
        "ports": "6379/tcp",
        "health": "unhealthy",
        "cpu_percent": 0.1,
        "mem_mb": 8.2,
    },
    {
        "id": "def456gh7890",
        "name": "postgres-db",
        "status": "running",
        "state": "running",
        "image": "postgres:15",
        "created": "2024-06-07T07:00:00Z",
        "uptime": "24h 14m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "5432/tcp",
        "health": "healthy",
        "cpu_percent": 1.1,
        "mem_mb": 312.3,
    },
    {
        "id": "ef5678hi9012",
        "name": "worker-job",
        "status": "exited",
        "state": "exited",
        "image": "myapp-worker:latest",
        "created": "2024-06-08T06:00:00Z",
        "uptime": "N/A",
        "restart_count": 3,
        "exit_code": 1,
        "ports": "",
        "health": "unknown",
        "cpu_percent": 0.0,
        "mem_mb": 0.0,
    },
    {
        "id": "fg6789ij0123",
        "name": "monitoring-agent",
        "status": "running",
        "state": "running",
        "image": "prom/prometheus:latest",
        "created": "2024-06-07T08:30:00Z",
        "uptime": "22h 44m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:9090->9090/tcp",
        "health": "healthy",
        "cpu_percent": 0.8,
        "mem_mb": 45.6,
    },
    {
        "id": "gh7890jk1234",
        "name": "grafana-ui",
        "status": "running",
        "state": "running",
        "image": "grafana/grafana:10.2.0",
        "created": "2024-06-07T09:00:00Z",
        "uptime": "22h 14m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:3000->3000/tcp",
        "health": "healthy",
        "cpu_percent": 1.4,
        "mem_mb": 87.3,
    },
    {
        "id": "hi8901kl2345",
        "name": "celery-worker",
        "status": "running",
        "state": "running",
        "image": "myapp-celery:v1.4",
        "created": "2024-06-07T10:15:00Z",
        "uptime": "21h 00m",
        "restart_count": 1,
        "exit_code": 0,
        "ports": "",
        "health": "healthy",
        "cpu_percent": 18.7,
        "mem_mb": 196.4,
    },
    {
        "id": "ij9012lm3456",
        "name": "rabbitmq-broker",
        "status": "restarting",
        "state": "restarting",
        "image": "rabbitmq:3-management",
        "created": "2024-06-08T05:45:00Z",
        "uptime": "0h 01m",
        "restart_count": 12,
        "exit_code": 143,
        "ports": "5672/tcp, 15672/tcp",
        "health": "unhealthy",
        "cpu_percent": 0.2,
        "mem_mb": 11.0,
    },
    {
        "id": "jk0123mn4567",
        "name": "elasticsearch",
        "status": "running",
        "state": "running",
        "image": "elasticsearch:8.13.0",
        "created": "2024-06-06T22:00:00Z",
        "uptime": "33h 14m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:9200->9200/tcp",
        "health": "healthy",
        "cpu_percent": 42.1,
        "mem_mb": 1024.0,
    },
    {
        "id": "kl1234no5678",
        "name": "log-shipper",
        "status": "exited",
        "state": "exited",
        "image": "fluent/fluent-bit:3.0",
        "created": "2024-06-08T03:20:00Z",
        "uptime": "N/A",
        "restart_count": 5,
        "exit_code": 2,
        "ports": "",
        "health": "unknown",
        "cpu_percent": 0.0,
        "mem_mb": 0.0,
    },
    {
        "id": "lm2345op6789",
        "name": "mail-service",
        "status": "paused",
        "state": "paused",
        "image": "mailhog/mailhog:latest",
        "created": "2024-06-07T12:00:00Z",
        "uptime": "19h 14m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:8025->8025/tcp",
        "health": "unknown",
        "cpu_percent": 0.0,
        "mem_mb": 18.9,
    },
    {
        "id": "mn3456pq7890",
        "name": "traefik-lb",
        "status": "running",
        "state": "running",
        "image": "traefik:v3.0",
        "created": "2024-06-07T07:30:00Z",
        "uptime": "23h 44m",
        "restart_count": 0,
        "exit_code": 0,
        "ports": "0.0.0.0:443->443/tcp, 0.0.0.0:8080->8080/tcp",
        "health": "healthy",
        "cpu_percent": 5.6,
        "mem_mb": 52.1,
    },
]


# ---------------------------------------------------------------------------
# Demo logs — realistic per-container logs for demo / RCA mode
# ---------------------------------------------------------------------------
_DEMO_LOGS: dict[str, str] = {
    "nginx-proxy": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 08:00:01 INFO  nginx/1.25 started — worker processes: 4\n"
        "2024-06-08 08:00:02 INFO  Listening on 0.0.0.0:80\n"
        "2024-06-08 08:01:10 WARN  High CPU detected — worker 2 at 72%\n"
        "2024-06-08 08:01:11 WARN  Connection queue near capacity (450/512)\n"
        "2024-06-08 08:01:12 ERROR upstream timed out (110: Connection timed out)\n"
        "2024-06-08 08:01:15 ERROR 502 Bad Gateway — upstream api-server:8080 unreachable\n"
        "2024-06-08 08:01:20 WARN  Retrying upstream connection (attempt 3/5)\n"
    ),
    "api-server": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 07:45:00 INFO  FastAPI application starting...\n"
        "2024-06-08 07:45:01 INFO  Connecting to PostgreSQL at postgres-db:5432\n"
        "2024-06-08 07:45:02 INFO  Database connection established\n"
        "2024-06-08 07:45:03 INFO  Uvicorn running on 0.0.0.0:8080\n"
        "2024-06-08 08:00:10 ERROR Redis connection failed: Connection refused at redis-cache:6379\n"
        "2024-06-08 08:00:11 WARN  Session cache unavailable — falling back to in-memory\n"
        "2024-06-08 08:01:15 ERROR Health check endpoint /health returned 503\n"
        "2024-06-08 08:01:16 WARN  Restart count: 2\n"
    ),
    "redis-cache": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 09:30:00 INFO  Redis 7.0.12 starting...\n"
        "2024-06-08 09:30:01 INFO  Configuration loaded\n"
        "2024-06-08 09:30:02 FATAL Out of memory: kill process — OOM killer invoked\n"
        "2024-06-08 09:30:02 ERROR Process received SIGKILL (exit code 137)\n"
        "2024-06-08 09:30:05 INFO  Redis restarting (attempt 8/∞)\n"
        "2024-06-08 09:30:06 FATAL Out of memory: kill process — OOM killer invoked\n"
        "2024-06-08 09:30:06 ERROR Process received SIGKILL (exit code 137)\n"
        "2024-06-08 09:30:09 INFO  Redis restarting (attempt 9/∞)\n"
    ),
    "postgres-db": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 07:00:00 INFO  PostgreSQL 15.3 on x86_64-linux starting\n"
        "2024-06-07 07:00:01 INFO  database system was shut down at 2024-06-06\n"
        "2024-06-07 07:00:02 INFO  database system is ready to accept connections\n"
        "2024-06-08 08:01:05 WARN  autovacuum: VACUUM table pg_catalog.pg_statistic\n"
        "2024-06-08 08:01:10 INFO  checkpoint complete: wrote 314 buffers\n"
    ),
    "worker-job": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 06:00:00 INFO  Worker starting up...\n"
        "2024-06-08 06:00:01 INFO  Connecting to DATABASE_URL=postgresql://appuser:***@postgres-db:5432/appdb\n"
        "2024-06-08 06:00:02 ERROR FATAL: password authentication failed for user 'appuser'\n"
        "2024-06-08 06:00:02 ERROR sqlalchemy.exc.OperationalError: connection refused\n"
        "2024-06-08 06:00:02 ERROR Traceback (most recent call last):\n"
        "2024-06-08 06:00:02 ERROR   File 'worker.py', line 42, in main\n"
        "2024-06-08 06:00:02 ERROR     db.connect()\n"
        "2024-06-08 06:00:02 ERROR SystemExit: 1\n"
    ),
    "monitoring-agent": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 08:30:00 INFO  Prometheus 2.45 starting...\n"
        "2024-06-07 08:30:01 INFO  Loading configuration from /etc/prometheus/prometheus.yml\n"
        "2024-06-07 08:30:02 INFO  Scraping targets: nginx-proxy, api-server, postgres-db\n"
        "2024-06-08 08:01:00 INFO  TSDB compaction completed in 0.3s\n"
        "2024-06-08 08:01:15 INFO  All scrape targets healthy\n"
    ),
    "grafana-ui": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 09:00:00 INFO  Grafana v10.2.0 starting...\n"
        "2024-06-07 09:00:01 INFO  Connected to Prometheus datasource at http://monitoring-agent:9090\n"
        "2024-06-07 09:00:02 INFO  HTTP server started on port 3000\n"
        "2024-06-08 07:50:00 WARN  Dashboard slow query detected (>2s): Container Overview\n"
        "2024-06-08 08:00:00 INFO  Alert rule evaluated — no alerts firing\n"
    ),
    "celery-worker": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 10:15:00 INFO  Celery v5.3 worker starting...\n"
        "2024-06-07 10:15:01 INFO  Connected to broker: amqp://rabbitmq-broker:5672\n"
        "2024-06-07 10:15:02 INFO  Concurrency: 4 (prefork)\n"
        "2024-06-08 07:55:00 WARN  Task send_email[a1b2c3] retrying (attempt 2/3): SMTP timeout\n"
        "2024-06-08 08:00:00 INFO  Task process_order[d4e5f6] succeeded in 1.42s\n"
        "2024-06-08 08:01:10 WARN  High memory usage detected — 196 MB / 256 MB limit\n"
    ),
    "rabbitmq-broker": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 05:45:00 INFO  RabbitMQ 3.12 starting...\n"
        "2024-06-08 05:45:01 INFO  Mnesia database initialising...\n"
        "2024-06-08 05:45:02 ERROR Disk free space alarm triggered — only 512 MB remaining\n"
        "2024-06-08 05:45:03 ERROR Flow control activated: publisher connections blocked\n"
        "2024-06-08 05:45:04 FATAL Forced shutdown due to resource alarm (exit code 143)\n"
        "2024-06-08 05:45:07 INFO  RabbitMQ restarting (attempt 12/∞)\n"
        "2024-06-08 05:45:08 ERROR Disk free space alarm triggered again\n"
    ),
    "elasticsearch": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-06 22:00:00 INFO  Elasticsearch 8.13.0 starting...\n"
        "2024-06-06 22:00:02 INFO  JVM heap: 512m initial, 1024m max\n"
        "2024-06-06 22:00:05 INFO  Node 'es-node-1' joined cluster 'docker-cluster'\n"
        "2024-06-08 07:45:00 WARN  High CPU usage: 42.1% — consider scaling\n"
        "2024-06-08 07:50:00 WARN  GC overhead: 18% — JVM heap pressure detected\n"
        "2024-06-08 08:00:00 INFO  Index health: green (5 active shards)\n"
    ),
    "log-shipper": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 03:20:00 INFO  Fluent Bit v3.0 starting...\n"
        "2024-06-08 03:20:01 INFO  Loaded config: /fluent-bit/etc/fluent-bit.conf\n"
        "2024-06-08 03:20:02 ERROR Failed to connect to Elasticsearch at elasticsearch:9200\n"
        "2024-06-08 03:20:02 ERROR certificate verify failed: unable to get local issuer certificate\n"
        "2024-06-08 03:20:02 ERROR Output plugin 'es' failed — flushing buffer to disk\n"
        "2024-06-08 03:20:03 FATAL Too many consecutive flush failures (exit code 2)\n"
    ),
    "mail-service": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 12:00:00 INFO  MailHog SMTP server listening on :1025\n"
        "2024-06-07 12:00:01 INFO  MailHog HTTP UI listening on :8025\n"
        "2024-06-08 07:30:00 INFO  Message received: welcome@example.com\n"
        "2024-06-08 08:00:00 INFO  Container paused by operator (maintenance window)\n"
    ),
    "traefik-lb": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-07 07:30:00 INFO  Traefik v3.0 starting...\n"
        "2024-06-07 07:30:01 INFO  Configuration loaded from /etc/traefik/traefik.yml\n"
        "2024-06-07 07:30:02 INFO  Listening on :443 (HTTPS) and :8080 (dashboard)\n"
        "2024-06-08 07:50:00 WARN  Backend api-server returned 503 — removing from rotation\n"
        "2024-06-08 07:50:05 INFO  Backend api-server healthy again — re-added to rotation\n"
        "2024-06-08 08:01:00 INFO  TLS certificate renewed for *.example.com\n"
    ),
    "default": (
        "[DEMO] Showing last {tail} lines for '{name}':\n"
        "2024-06-08 08:00:01 INFO  Starting service...\n"
        "2024-06-08 08:00:02 INFO  Listening on port 8080\n"
        "2024-06-08 08:01:15 ERROR Connection refused: redis:6379\n"
        "2024-06-08 08:01:15 WARN  Retrying in 5s (attempt 3/5)\n"
        "2024-06-08 08:01:20 ERROR Max retries exceeded, exiting.\n"
    ),
}


# ---------------------------------------------------------------------------
# ContainerAnalyzer — enriches raw Docker container objects
# ---------------------------------------------------------------------------

class ContainerAnalyzer:
    """
    Stateless helper class that converts raw docker-sdk Container objects
    (or attrs dicts) into clean, UI-ready dictionaries.
    """

    @staticmethod
    def parse_container(container: Any) -> dict[str, Any]:
        """
        Convert a docker-sdk Container object to a flat dict.

        Args:
            container: docker.models.containers.Container instance.

        Returns:
            Clean dictionary suitable for Pandas / Streamlit display.
        """
        attrs = container.attrs if hasattr(container, "attrs") else container

        state = attrs.get("State", {})
        config = attrs.get("Config", {})
        host_config = attrs.get("HostConfig", {})
        network = attrs.get("NetworkSettings", {})

        # Derive uptime string
        uptime = ContainerAnalyzer._calc_uptime(state.get("StartedAt", ""))

        # Port summary
        ports = ContainerAnalyzer._summarize_ports(
            network.get("Ports", {})
        )

        # Health status
        health_status = (
            state.get("Health", {}).get("Status", "unknown")
            if isinstance(state.get("Health"), dict)
            else "unknown"
        )

        return {
            "id": attrs.get("Id", "")[:12],
            "name": attrs.get("Name", "").lstrip("/"),
            "status": state.get("Status", "unknown"),
            "state": state.get("Status", "unknown"),
            "image": config.get("Image", "unknown"),
            "created": attrs.get("Created", "")[:19].replace("T", " "),
            "finished_at": state.get("FinishedAt", ""),
            "uptime": uptime,
            "restart_count": state.get("RestartCount", 0),   # actual restart count
            "exit_code": state.get("ExitCode", 0),
            "ports": ports,
            "health": health_status,
            "cpu_percent": 0.0,   # populated separately via stats
            "mem_mb": 0.0,
        }

    @staticmethod
    def _calc_uptime(started_at: str) -> str:
        """Calculate a human-readable uptime from an ISO-8601 start time."""
        if not started_at or started_at.startswith("0001"):
            return "N/A"
        try:
            # Docker returns times like "2024-06-07T08:00:00.123456789Z"
            # Strip sub-second precision for fromisoformat compatibility
            clean = started_at[:19]
            started = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
            delta = datetime.now(timezone.utc) - started
            hours, remainder = divmod(int(delta.total_seconds()), 3600)
            minutes = remainder // 60
            return f"{hours}h {minutes:02d}m"
        except Exception:
            return "N/A"

    @staticmethod
    def _summarize_ports(ports_dict: dict) -> str:
        """Collapse port bindings into a readable string."""
        if not ports_dict:
            return ""
        parts = []
        for container_port, bindings in ports_dict.items():
            if bindings:
                for b in bindings:
                    host_ip = b.get("HostIp", "0.0.0.0")
                    host_port = b.get("HostPort", "")
                    parts.append(f"{host_ip}:{host_port}->{container_port}")
            else:
                parts.append(container_port)
        return ", ".join(parts)


# ---------------------------------------------------------------------------
# HealthAnalyzer — categorises containers into Healthy / Warning / Critical
# ---------------------------------------------------------------------------

class HealthAnalyzer:
    """
    Categorises a flat list of container dicts into three tiers:
        Healthy  — running, no restart loops, passing health checks
        Warning  — high restart count, unhealthy status, or starting health
        Critical — exited with non-zero exit code, or continuously restarting
    """

    RESTART_WARNING_THRESHOLD  = 3
    RESTART_CRITICAL_THRESHOLD = 5

    @classmethod
    def analyse(cls, containers: list[dict[str, Any]]) -> dict[str, Any]:
        healthy:  list[dict] = []
        warning:  list[dict] = []
        critical: list[dict] = []

        for c in containers:
            tier, reason = cls._classify(c)
            entry = {**c, "_health_tier": tier, "_health_reason": reason}
            if tier == "healthy":
                healthy.append(entry)
            elif tier == "warning":
                warning.append(entry)
            else:
                critical.append(entry)

        return {
            "healthy":  healthy,
            "warning":  warning,
            "critical": critical,
            "total":    len(containers),
        }

    @classmethod
    def _classify(cls, c: dict[str, Any]) -> tuple[str, str]:
        status        = c.get("status", "unknown")
        health        = c.get("health", "unknown")
        restart_count = c.get("restart_count", 0) or 0
        exit_code     = c.get("exit_code", 0) or 0

        # Critical conditions
        if status == "restarting" and restart_count >= cls.RESTART_CRITICAL_THRESHOLD:
            return "critical", f"Continuously restarting ({restart_count} restarts)"
        if status == "exited" and exit_code != 0:
            return "critical", f"Exited with non-zero code {exit_code}"

        # Warning conditions
        if health in ("unhealthy",):
            return "warning", "Health check failing"
        if health == "starting":
            return "warning", "Health check still initialising"
        if restart_count >= cls.RESTART_WARNING_THRESHOLD:
            return "warning", f"High restart count ({restart_count})"
        if status in ("exited", "stopped", "paused"):
            return "warning", f"Container is {status}"

        # Healthy
        if status == "running":
            return "healthy", "Running normally"

        return "warning", f"Unknown state: {status}"


# ---------------------------------------------------------------------------
# ResourceAnalyzer — identifies CPU / memory hotspots
# ---------------------------------------------------------------------------

class ResourceAnalyzer:
    """Identifies the top CPU and memory consuming containers."""

    CPU_HIGH_THRESHOLD = 80.0   # % — flag as hotspot
    MEM_HIGH_THRESHOLD = 500.0  # MB — flag as hotspot

    @classmethod
    def analyse(cls, containers: list[dict[str, Any]]) -> dict[str, Any]:
        running = [c for c in containers if c.get("status") == "running"]
        if not running:
            return {
                "top_cpu": [], "top_memory": [],
                "cpu_hotspots": [], "mem_hotspots": [],
                "total_cpu": 0.0, "total_mem_mb": 0.0,
            }

        by_cpu = sorted(running, key=lambda c: c.get("cpu_percent", 0.0), reverse=True)
        by_mem = sorted(running, key=lambda c: c.get("mem_mb", 0.0), reverse=True)

        total_cpu    = sum(c.get("cpu_percent", 0.0) for c in running)
        total_mem_mb = sum(c.get("mem_mb", 0.0) for c in running)

        return {
            "top_cpu":      by_cpu[:5],
            "top_memory":   by_mem[:5],
            "cpu_hotspots": [c for c in running if c.get("cpu_percent", 0) > cls.CPU_HIGH_THRESHOLD],
            "mem_hotspots": [c for c in running if c.get("mem_mb", 0) > cls.MEM_HIGH_THRESHOLD],
            "total_cpu":    round(total_cpu, 2),
            "total_mem_mb": round(total_mem_mb, 2),
        }


# ---------------------------------------------------------------------------
# CrashDetector — finds containers that exited with non-zero exit codes
# ---------------------------------------------------------------------------

class CrashDetector:
    """Detects crashed containers and annotates probable causes."""

    _EXIT_CODE_REASONS: dict[int, str] = {
        1:   "Application error — check startup logs for exceptions",
        2:   "Misuse of shell built-ins or missing command",
        125: "Docker daemon error — container failed to run",
        126: "Command found but not executable",
        127: "Command not found — check image or entrypoint",
        128: "Invalid exit code used — application bug",
        130: "Container terminated by Ctrl+C (SIGINT)",
        137: "OOM killed or SIGKILL — check memory limits",
        139: "Segmentation fault — likely a bug in the application",
        143: "Container gracefully stopped (SIGTERM)",
    }

    @classmethod
    def detect(cls, containers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        crashed = []
        for c in containers:
            status    = c.get("status", "")
            exit_code = c.get("exit_code", 0) or 0
            if status == "exited" and exit_code != 0:
                reason = cls._EXIT_CODE_REASONS.get(
                    exit_code,
                    f"Non-zero exit code {exit_code} — application terminated unexpectedly",
                )
                crashed.append({
                    **c,
                    "_crash_reason":     reason,
                    "_crash_exit_code":  exit_code,
                    "_crash_recommendation": "Inspect recent logs: ask 'show logs for " + c.get("name", "?") + "'",
                })
        return crashed


# ---------------------------------------------------------------------------
# DockerService — main interface
# ---------------------------------------------------------------------------

class DockerService:
    """
    Provides all Docker monitoring capabilities used by the agent loop.

    Falls back to demo data when the Docker daemon is unreachable so the
    UI remains functional for demo / development purposes.
    """

    def __init__(self) -> None:
        self._client: Optional[Any] = None
        self._demo_mode: bool = False
        self._analyzer = ContainerAnalyzer()
        self._connect()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _connect(self) -> None:
        """Attempt to connect to the local Docker daemon."""
        if not DOCKER_AVAILABLE:
            logger.warning("DockerService: SDK not available — demo mode")
            self._demo_mode = True
            return

        try:
            host = os.getenv("DOCKER_HOST", None)
            if host:
                self._client = docker.DockerClient(base_url=host, timeout=5)
            else:
                self._client = docker.from_env(timeout=5)
            # Ping to verify connection
            self._client.ping()
            logger.info("DockerService: connected to Docker daemon")
        except Exception as exc:
            logger.warning(f"DockerService: cannot reach Docker — demo mode ({exc})")
            self._demo_mode = True

    @property
    def is_demo(self) -> bool:
        """True when the service is running against demo data."""
        return self._demo_mode

    # ------------------------------------------------------------------
    # Container listing
    # ------------------------------------------------------------------

    def list_all(self) -> list[dict[str, Any]]:
        """Return all containers (running + stopped)."""
        return self._fetch(all_containers=True)

    def list_running(self) -> list[dict[str, Any]]:
        """Return only running containers."""
        return self._filter_by_status(self._fetch(all_containers=False), "running")

    def list_restarting(self, duration_minutes: Optional[int] = None) -> list[dict[str, Any]]:
        """Return containers currently in a restarting state."""
        results = self._filter_by_status(self._fetch(all_containers=True), "restarting")
        if duration_minutes and not self._demo_mode:
            results = self._filter_by_duration(results, duration_minutes)
        return results

    def list_exited(self, duration_minutes: Optional[int] = None) -> list[dict[str, Any]]:
        """Return exited / crashed containers."""
        results = self._filter_by_status(self._fetch(all_containers=True), "exited")
        if duration_minutes and not self._demo_mode:
            results = self._filter_by_duration(results, duration_minutes, time_field="finished_at")
        return results

    def list_stopped(self) -> list[dict[str, Any]]:
        """Return stopped containers (exited + paused)."""
        all_c = self._fetch(all_containers=True)
        return [c for c in all_c if c["status"] in ("exited", "paused", "stopped")]

    def list_paused(self) -> list[dict[str, Any]]:
        """Return paused containers."""
        return self._filter_by_status(self._fetch(all_containers=True), "paused")

    def list_unhealthy(self) -> list[dict[str, Any]]:
        """Return containers with a failing health check."""
        all_c = self._fetch(all_containers=True)
        return [
            c for c in all_c
            if c.get("health") in ("unhealthy", "starting")
            or c.get("status") in ("restarting",)
        ]

    def health_analysis(self) -> dict[str, Any]:
        """
        Full health analysis of all containers.
        Returns categorised Healthy / Warning / Critical tiers + insights.
        """
        all_c = self._fetch(all_containers=True)
        return HealthAnalyzer.analyse(all_c)

    def resource_analysis(self) -> dict[str, Any]:
        """
        Resource hotspot analysis — top CPU and memory consumers.
        Returns sorted lists and hotspot flags.
        """
        all_c = self._fetch(all_containers=True)
        return ResourceAnalyzer.analyse(all_c)

    def crash_detection(self) -> list[dict[str, Any]]:
        """
        Detect crashed containers (exited with non-zero exit code).
        Returns annotated list with exit code reasons and recommendations.
        """
        all_c = self._fetch(all_containers=True)
        return CrashDetector.detect(all_c)

    def get_logs(
        self,
        container_name: str,
        tail: int = 100,
    ) -> str:
        """
        Retrieve the last `tail` lines of logs for a named container.
        """
        if self._demo_mode:
            return _DEMO_LOGS.get(container_name.lower(), _DEMO_LOGS["default"]).format(
                name=container_name, tail=tail
            )
        try:
            container = self._client.containers.get(container_name)
            raw_logs = container.logs(tail=tail, timestamps=True)
            return raw_logs.decode("utf-8", errors="replace")
        except NotFound:
            return f"Container '{container_name}' not found."
        except APIError as exc:
            logger.error(f"DockerService.get_logs: {exc}")
            return f"Error retrieving logs: {exc}"

    def get_container_info(self, container_name: str) -> dict[str, Any]:
        """
        Return a single container's metadata dict by name.
        Searches all containers (running + stopped).
        Returns empty dict if not found.
        """
        if self._demo_mode:
            matches = [
                c for c in _DEMO_CONTAINERS
                if container_name.lower() in c["name"].lower()
            ]
            return matches[0] if matches else {}

        try:
            container = self._client.containers.get(container_name)
            return self._analyzer.parse_container(container)
        except NotFound:
            return {}
        except APIError as exc:
            logger.error(f"DockerService.get_container_info: {exc}")
            return {}

    def get_container_health_detail(self, container_name: str) -> dict[str, Any]:
        """
        Return health check output for a specific container.
        Includes last health check log entries if available.
        Returns empty dict in demo mode or if not found.
        """
        if self._demo_mode:
            return {}

        try:
            container = self._client.containers.get(container_name)
            state = container.attrs.get("State", {})
            health = state.get("Health", {})
            if not health:
                return {}
            return {
                "status":        health.get("Status", "unknown"),
                "failing_streak": health.get("FailingStreak", 0),
                "log": [
                    {
                        "exit_code": entry.get("ExitCode", 0),
                        "output":    entry.get("Output", ""),
                        "start":     entry.get("Start", ""),
                    }
                    for entry in health.get("Log", [])[-5:]   # last 5 entries
                ],
            }
        except (NotFound, APIError, Exception) as exc:
            logger.debug(f"DockerService.get_container_health_detail({container_name}): {exc}")
            return {}

    def inspect_container(self, container_name: str) -> dict[str, Any]:
        """
        Return detailed metadata for a specific container.

        Args:
            container_name: Container name or ID prefix.

        Returns:
            Dict with key container attributes.
        """
        if self._demo_mode:
            matches = [
                c for c in _DEMO_CONTAINERS
                if container_name.lower() in c["name"].lower()
            ]
            return matches[0] if matches else {}

        try:
            container = self._client.containers.get(container_name)
            return self._analyzer.parse_container(container)
        except NotFound:
            return {}
        except APIError as exc:
            logger.error(f"DockerService.inspect_container: {exc}")
            return {}

    def get_stats(self, container_name: str) -> dict[str, Any]:
        """
        Return a snapshot of CPU and memory stats for a container.

        NOTE: stats() can be slow; called with stream=False for a single snapshot.
        """
        if self._demo_mode:
            return {"cpu_percent": 1.5, "mem_mb": 64.0}

        try:
            container = self._client.containers.get(container_name)
            raw = container.stats(stream=False)
            cpu = self._calc_cpu(raw)
            mem = self._calc_mem_mb(raw)
            return {"cpu_percent": cpu, "mem_mb": mem}
        except Exception as exc:
            logger.warning(f"DockerService.get_stats({container_name}): {exc}")
            return {"cpu_percent": 0.0, "mem_mb": 0.0}

    # ------------------------------------------------------------------
    # Container management actions
    # ------------------------------------------------------------------

    def stop_container(self, container_name: str) -> dict[str, Any]:
        """
        Stop a running container gracefully (SIGTERM, then SIGKILL after timeout).

        Args:
            container_name: Container name or ID prefix.

        Returns:
            Dict with keys: success (bool), message (str).
        """
        if self._demo_mode:
            match = next(
                (c for c in _DEMO_CONTAINERS if container_name.lower() in c["name"].lower()),
                None,
            )
            if not match:
                return {
                    "success": False,
                    "message": f"❌ [Demo] Container '{container_name}' not found in demo data.",
                }
            if match["status"] not in ("running", "restarting", "paused"):
                return {
                    "success": False,
                    "message": f"⚠️ [Demo] Container '{match['name']}' is already stopped (status: {match['status']}).",
                }
            # Mutate in-place so the table reflects the change on next rerun
            match["status"] = "exited"
            match["state"]  = "exited"
            match["uptime"] = "N/A"
            return {
                "success": True,
                "message": f"✅ [Demo] Container '{match['name']}' stopped. (Simulated — connect Docker Desktop for real actions)",
            }
        try:
            container = self._client.containers.get(container_name)
            container.stop(timeout=10)
            logger.info(f"DockerService: stopped container '{container_name}'")
            return {"success": True, "message": f"✅ Container '{container_name}' stopped successfully."}
        except NotFound:
            return {"success": False, "message": f"❌ Container '{container_name}' not found."}
        except APIError as exc:
            logger.error(f"DockerService.stop_container: {exc}")
            return {"success": False, "message": f"❌ Error stopping container: {exc}"}

    def restart_container(self, container_name: str) -> dict[str, Any]:
        """
        Restart a container (stop + start).

        Args:
            container_name: Container name or ID prefix.

        Returns:
            Dict with keys: success (bool), message (str).
        """
        if self._demo_mode:
            match = next(
                (c for c in _DEMO_CONTAINERS if container_name.lower() in c["name"].lower()),
                None,
            )
            if not match:
                return {
                    "success": False,
                    "message": f"❌ [Demo] Container '{container_name}' not found in demo data.",
                }
            # Mutate in-place — mark as running and reset restart count
            match["status"]        = "running"
            match["state"]         = "running"
            match["uptime"]        = "0h 00m"
            match["restart_count"] = match.get("restart_count", 0) + 1
            return {
                "success": True,
                "message": f"✅ [Demo] Container '{match['name']}' restarted. (Simulated — connect Docker Desktop for real actions)",
            }
        try:
            container = self._client.containers.get(container_name)
            container.restart(timeout=10)
            logger.info(f"DockerService: restarted container '{container_name}'")
            return {"success": True, "message": f"✅ Container '{container_name}' restarted successfully."}
        except NotFound:
            return {"success": False, "message": f"❌ Container '{container_name}' not found."}
        except APIError as exc:
            logger.error(f"DockerService.restart_container: {exc}")
            return {"success": False, "message": f"❌ Error restarting container: {exc}"}

    def delete_container(self, container_name: str, force: bool = False) -> dict[str, Any]:
        """
        Remove a container. Use force=True to remove a running container.

        Args:
            container_name: Container name or ID prefix.
            force: If True, kills and removes even if running.

        Returns:
            Dict with keys: success (bool), message (str).
        """
        if self._demo_mode:
            idx = next(
                (i for i, c in enumerate(_DEMO_CONTAINERS) if container_name.lower() in c["name"].lower()),
                None,
            )
            if idx is None:
                return {
                    "success": False,
                    "message": f"❌ [Demo] Container '{container_name}' not found in demo data.",
                }
            match = _DEMO_CONTAINERS[idx]
            if match["status"] == "running" and not force:
                return {
                    "success": False,
                    "message": f"⚠️ [Demo] Container '{match['name']}' is running. Enable 'Force delete' to remove it.",
                }
            # Remove from the in-memory list so the table no longer shows it
            name = match["name"]
            _DEMO_CONTAINERS.pop(idx)
            return {
                "success": True,
                "message": f"✅ [Demo] Container '{name}' deleted. (Simulated — connect Docker Desktop for real actions)",
            }
        try:
            container = self._client.containers.get(container_name)
            container.remove(force=force)
            logger.info(f"DockerService: removed container '{container_name}' (force={force})")
            return {"success": True, "message": f"✅ Container '{container_name}' deleted successfully."}
        except NotFound:
            return {"success": False, "message": f"❌ Container '{container_name}' not found."}
        except APIError as exc:
            logger.error(f"DockerService.delete_container: {exc}")
            return {"success": False, "message": f"❌ Error deleting container: {exc}"}

    def run_container(
        self,
        image: str,
        name: Optional[str] = None,
        ports: Optional[dict] = None,
        env: Optional[dict] = None,
        detach: bool = True,
    ) -> dict[str, Any]:
        """
        Pull (if needed) and run a new container from an image.

        Args:
            image:  Docker image name, e.g. 'nginx:latest'.
            name:   Optional container name.
            ports:  Port mapping dict, e.g. {'80/tcp': 8080}.
            env:    Environment variables dict, e.g. {'ENV': 'prod'}.
            detach: Run in background (always True for the UI).

        Returns:
            Dict with keys: success (bool), message (str), container_id (str).
        """
        if self._demo_mode:
            return {
                "success": False,
                "message": "⚠️ Demo mode — cannot run containers. Connect Docker Desktop first.",
                "container_id": "",
            }
        try:
            # Pull image first so we get a clear error if it doesn't exist
            try:
                self._client.images.get(image)
                logger.info(f"DockerService.run_container: image '{image}' already local")
            except Exception:
                logger.info(f"DockerService.run_container: pulling image '{image}'...")
                self._client.images.pull(image)
                logger.info(f"DockerService.run_container: pull complete for '{image}'")

            kwargs: dict[str, Any] = {"detach": detach}
            if name:
                kwargs["name"] = name
            if ports:
                kwargs["ports"] = ports
            if env:
                kwargs["environment"] = env

            container = self._client.containers.run(image, **kwargs)
            short_id = container.id[:12]
            cname = name or short_id
            logger.info(f"DockerService: started container '{cname}' from image '{image}'")
            return {
                "success": True,
                "message": f"✅ Container '{cname}' started from image '{image}'.",
                "container_id": short_id,
            }
        except Exception as exc:
            logger.error(f"DockerService.run_container: {exc}")
            # Give a cleaner message for the most common errors
            err = str(exc)
            if "image" in err.lower() and ("not found" in err.lower() or "pull" in err.lower()):
                msg = f"❌ Image '{image}' not found on Docker Hub. Check the image name and tag."
            elif "conflict" in err.lower() or "already in use" in err.lower():
                msg = f"❌ Container name '{name}' is already in use. Choose a different name or delete the existing container."
            elif "permission" in err.lower() or "daemon" in err.lower():
                msg = "❌ Cannot connect to Docker daemon. Make sure Docker Desktop is running."
            else:
                msg = f"❌ Error running container: {exc}"
            return {
                "success": False,
                "message": msg,
                "container_id": "",
            }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _fetch(self, all_containers: bool) -> list[dict[str, Any]]:
        """Fetch and parse containers from daemon or demo data."""
        if self._demo_mode:
            if all_containers:
                return list(_DEMO_CONTAINERS)
            return [c for c in _DEMO_CONTAINERS if c["status"] == "running"]

        try:
            containers = self._client.containers.list(all=all_containers)
            parsed = [self._analyzer.parse_container(c) for c in containers]
            # Enrich running containers with live CPU/memory stats
            self._enrich_stats(parsed)
            return parsed
        except DockerException as exc:
            logger.error(f"DockerService._fetch: {exc}")
            return []

    def _enrich_stats(self, containers: list[dict]) -> None:
        """
        Fetch CPU % and Mem (MB) for running containers in parallel threads.
        Modifies the list in-place. Skips exited/stopped containers (no stats).
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        running = [c for c in containers if c.get("status") == "running"]
        if not running:
            return

        def _fetch_one(container_dict: dict) -> None:
            name = container_dict["name"]
            try:
                raw = self._client.containers.get(name).stats(stream=False)
                container_dict["cpu_percent"] = self._calc_cpu(raw)
                container_dict["mem_mb"]      = self._calc_mem_mb(raw)
            except Exception as exc:
                logger.debug(f"_enrich_stats({name}): {exc}")

        # Cap at 8 threads to avoid hammering the daemon
        with ThreadPoolExecutor(max_workers=min(8, len(running))) as pool:
            futures = [pool.submit(_fetch_one, c) for c in running]
            for f in as_completed(futures):
                pass  # exceptions already handled inside _fetch_one

    @staticmethod
    def _filter_by_status(
        containers: list[dict], status: str
    ) -> list[dict]:
        return [c for c in containers if c.get("status", "") == status]

    @staticmethod
    def _filter_by_duration(
        containers: list[dict], minutes: int, time_field: str = "created"
    ) -> list[dict]:
        """Keep containers whose time_field timestamp is within `minutes` ago."""
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        result = []
        for c in containers:
            try:
                time_str = c.get(time_field, "")[:19]
                if not time_str or time_str.startswith("0001"):
                    if time_field == "finished_at":
                        continue
                time_val = datetime.fromisoformat(time_str).replace(
                    tzinfo=timezone.utc
                )
                if time_val >= cutoff:
                    result.append(c)
            except Exception:
                if time_field == "created":
                    result.append(c)  # include if we can't parse time
        return result

    @staticmethod
    def _calc_cpu(stats: dict) -> float:
        """Calculate CPU usage percent from raw stats dict."""
        try:
            cpu_delta = (
                stats["cpu_stats"]["cpu_usage"]["total_usage"]
                - stats["precpu_stats"]["cpu_usage"]["total_usage"]
            )
            sys_delta = (
                stats["cpu_stats"]["system_cpu_usage"]
                - stats["precpu_stats"]["system_cpu_usage"]
            )
            
            num_cpus = stats["cpu_stats"].get("online_cpus")
            if not num_cpus:
                num_cpus = len(stats["cpu_stats"].get("cpu_usage", {}).get("percpu_usage", [1]))
                
            if sys_delta > 0 and cpu_delta > 0:
                return round((cpu_delta / sys_delta) * num_cpus * 100.0, 2)
        except (KeyError, ZeroDivisionError):
            pass
        return 0.0

    @staticmethod
    def _calc_mem_mb(stats: dict) -> float:
        """Calculate memory usage in MB from raw stats dict."""
        try:
            usage = stats["memory_stats"]["usage"]
            mem_stats = stats["memory_stats"].get("stats", {})
            cache = mem_stats.get("cache", mem_stats.get("inactive_file", 0))
            return round((usage - cache) / (1024 ** 2), 2)
        except (KeyError, TypeError):
            return 0.0
