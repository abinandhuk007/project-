"""
llm_service.py — AI Translation Layer (MODULE 2)

Handles all LLM interactions:
  - Translating natural language queries into structured JSON intents
  - Generating human-readable AI commentary on container data
  - Keyword-based fallback when LLM is unavailable

PUBLIC API IS UNCHANGED — all callers (agent_loop.py, app.py) work as before.

Provider is now selected via LLM_PROVIDER env var (default: ollama).
Provider switching is handled by services/providers.py.

Classes:
    LLMTranslator  — primary AI translation and commentary class
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional
from loguru import logger

from utils.parser import parse_intent
from services.providers import build_provider, LLMProvider


# ---------------------------------------------------------------------------
# Load prompts
# ---------------------------------------------------------------------------

_PROMPTS_DIR = Path(__file__).parent.parent / "prompts"


def _load_system_prompt() -> str:
    path = _PROMPTS_DIR / "system_prompt.txt"
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("system_prompt.txt not found — using inline fallback")
        return (
            "You are a Docker monitoring assistant. "
            "Convert user queries into JSON with keys: action, duration, "
            "container_name, intent, filters. "
            "action must be one of: running, restarting, exited, unhealthy, "
            "all, logs, inspect, stats, stopped, paused."
        )


_SYSTEM_PROMPT = _load_system_prompt()

_SUMMARY_PROMPT_TEMPLATE = """You are a helpful DevOps assistant. Analyze the following Docker container data and provide a brief, actionable summary.

Container data:
{container_json}

Respond ONLY with a JSON object in this exact format:
{{
  "summary": "<one sentence summary>",
  "explanation": "<beginner-friendly explanation in 2-3 sentences>",
  "recommendation": "<concrete action the user should take>"
}}

Rules:
- Be specific about container names and counts
- If all containers are healthy, say so clearly
- Highlight any containers that need immediate attention (exited, restarting, unhealthy)
- If requested or relevant, analyze CPU and Memory usage. Highlight abnormally high usage.
- Keep the tone professional but approachable
- Do NOT include any text outside the JSON object"""

_LOG_ANALYSIS_PROMPT_TEMPLATE = """You are an expert DevOps engineer. Analyze the following container logs and provide a detailed root cause analysis.

Container: {container_name}
Logs (last 200 lines):
{logs}

Respond ONLY with a JSON object in this exact format:
{{
  "summary": "<one sentence describing the overall log state>",
  "explanation": "<2-3 sentences explaining what the logs show, including any errors found>",
  "root_cause": "<the specific root cause of any errors or issues>",
  "severity": "<one of: OK | WARNING | ERROR | CRITICAL>",
  "recommendation": "<specific actionable fix the user should apply>"
}}

Rules:
- Identify connection errors, exceptions, OOM errors, startup failures
- Be specific — name the error type and the affected component
- If logs are healthy, say so clearly
- Do NOT include any text outside the JSON object"""

_HEALTH_ANALYSIS_PROMPT_TEMPLATE = """You are a Docker health monitoring expert. Analyze the following container health data and provide an assessment.

Health Summary:
- Total containers: {total}
- Healthy: {healthy_count} ({healthy_names})
- Warning: {warning_count} ({warning_names})
- Critical: {critical_count} ({critical_names})

Critical details:
{critical_details}

Warning details:
{warning_details}

Respond ONLY with a JSON object in this exact format:
{{
  "summary": "<one sentence overall health assessment>",
  "explanation": "<2-3 sentences explaining the current state and what needs attention>",
  "recommendation": "<prioritised list of actions to take, most urgent first>"
}}

Do NOT include any text outside the JSON object"""

_RESOURCE_ANALYSIS_PROMPT_TEMPLATE = """You are a Docker performance expert. Analyze the following resource usage data and identify issues.

Resource Summary:
- Total CPU across all running containers: {total_cpu}%
- Total Memory: {total_mem_mb} MB
- Top CPU consumer: {top_cpu_name} at {top_cpu_val}%
- Top Memory consumer: {top_mem_name} at {top_mem_mb} MB

CPU hotspots (>80%): {cpu_hotspots}
Memory hotspots (>500MB): {mem_hotspots}

All containers (CPU, Mem):
{container_list}

Respond ONLY with a JSON object in this exact format:
{{
  "summary": "<one sentence describing resource utilisation>",
  "explanation": "<2-3 sentences about the resource patterns and any concerns>",
  "recommendation": "<specific actions to take about high-resource containers>"
}}

Do NOT include any text outside the JSON object"""

_CRASH_ANALYSIS_PROMPT_TEMPLATE = """You are a Docker troubleshooting expert. Analyze the following crashed containers and explain what went wrong.

Crashed containers:
{crash_details}

Respond ONLY with a JSON object in this exact format:
{{
  "summary": "<one sentence: how many containers crashed and general cause>",
  "explanation": "<2-3 sentences explaining the crashes and their likely root causes>",
  "recommendation": "<specific steps to investigate and fix the crashes>"
}}

Do NOT include any text outside the JSON object"""

_INSIGHTS_PROMPT_TEMPLATE = """You are a Docker monitoring AI. Based on this container data, generate 3 smart operational insights. Focus on unusual patterns, risks, or optimisation opportunities.

Container data:
{container_json}

Respond ONLY with a JSON array of exactly 3 insight strings. Each insight must start with "Insight:".
Example: ["Insight: nginx-proxy CPU usage is 3x higher than average.", "Insight: redis-cache has restarted 8 times indicating a crash loop.", "Insight: postgres-db has been running 24h with zero restarts — stable."]

Do NOT include any text outside the JSON array."""

# ── Root Cause Analysis prompt ────────────────────────────────────────────────
_RCA_PROMPT_TEMPLATE = """You are a senior DevOps engineer performing a root cause analysis on a Docker container that is experiencing issues.

Container Details:
  Name:          {container_name}
  Status:        {status}
  Health:        {health}
  Image:         {image}
  Restart Count: {restart_count}
  Exit Code:     {exit_code}
  Uptime:        {uptime}

Health Check Details:
{health_detail}

Recent Logs (last {log_lines} lines):
{logs}

Perform a thorough root cause analysis. Respond ONLY with a JSON object in this exact format:
{{
  "likely_cause": "<one clear sentence stating the most probable root cause>",
  "evidence": "<specific log lines or metrics that support this conclusion>",
  "explanation": "<2-3 beginner-friendly sentences explaining what is happening and why>",
  "recommended_action": "<specific, numbered steps the user should take to fix this>",
  "confidence": "<one of: High | Medium | Low>",
  "severity": "<one of: CRITICAL | ERROR | WARNING | INFO>"
}}

Rules:
- Quote actual log lines as evidence where possible
- Be specific about connection errors, OOM kills, exit codes, missing environment variables
- Recommended actions must be concrete and actionable
- Do NOT include any text outside the JSON object"""


# ---------------------------------------------------------------------------
# Keyword fallback (unchanged — works with zero LLM dependency)
# ---------------------------------------------------------------------------

_KEYWORD_MAP = [
    (["restar"],                               "restarting"),
    (["crash", "exit", "exited", "died", "dead", "fail"], "exited"),
    (["unhealthy", "sick", "health"],          "unhealthy"),
    (["log", "logs", "output"],               "logs"),
    (["run", "running", "active", "alive"],   "running"),
    (["stop", "stopped", "pause", "paused"],  "stopped"),
    (["stat", "resource", "cpu", "mem", "memory"], "stats"),
    (["inspect", "detail", "info"],           "inspect"),
]


def _keyword_fallback(query: str) -> dict[str, Any]:
    """Rule-based intent extraction — used when LLM is unavailable."""
    q = query.lower()
    action = "all"
    for keywords, mapped_action in _KEYWORD_MAP:
        if any(kw in q for kw in keywords):
            action = mapped_action
            break

    duration: Optional[int] = None
    hour_m = re.search(r"(\d+)\s*hour", q)
    min_m  = re.search(r"(\d+)\s*min", q)
    if hour_m:
        duration = int(hour_m.group(1)) * 60
    elif min_m:
        duration = int(min_m.group(1))

    return {
        "action": action,
        "duration": duration,
        "container_name": None,
        "intent": "monitor",
        "filters": {},
        "_source": "keyword_fallback",
    }


# ---------------------------------------------------------------------------
# LLMTranslator  — PUBLIC API UNCHANGED
# ---------------------------------------------------------------------------

class LLMTranslator:
    """
    Translates natural language queries into structured Docker intents
    and generates AI commentary on container data.

    Provider is selected via LLM_PROVIDER env var:
        "ollama"  → Local Ollama  (DEFAULT — free, no API key)
        "gemini"  → Google Gemini (free tier, needs GEMINI_API_KEY)
        "groq"    → Groq cloud    (free tier, needs GROQ_API_KEY)

    Falls back to keyword-based rules when the provider is unavailable.
    """

    def __init__(self) -> None:
        # Build the provider with the system prompt for intent translation
        self._provider: LLMProvider = build_provider(system_prompt=_SYSTEM_PROMPT)
        logger.info(
            f"LLMTranslator: provider={self._provider.name}  "
            f"ready={self._provider.is_ready}"
        )

    # ------------------------------------------------------------------
    # Public properties (same as before)
    # ------------------------------------------------------------------

    @property
    def is_available(self) -> bool:
        return self._provider.is_ready

    @property
    def provider_name(self) -> str:
        if not self._provider.is_ready:
            return "keyword fallback"
        return self._provider.name

    # ------------------------------------------------------------------
    # Public methods (same signatures as before)
    # ------------------------------------------------------------------

    def translate(self, query: str) -> dict[str, Any]:
        """
        Convert a natural language query into a structured intent dict.
        Returns a validated intent dict (see utils/parser.py for schema).
        """
        if not self._provider.is_ready:
            logger.info("LLMTranslator.translate: provider not ready — keyword fallback")
            return _keyword_fallback(query)

        try:
            raw = self._provider.chat(_SYSTEM_PROMPT, query)
            intent = parse_intent(raw)
            intent["_source"] = self._provider.name
            return intent
        except Exception as exc:
            logger.warning(f"LLMTranslator.translate: failed ({exc}) — keyword fallback")
            return _keyword_fallback(query)

    def generate_summary(self, containers: list[dict[str, Any]], logs: str = "") -> dict[str, str]:
        """
        Generate a three-tier AI commentary on a container result set or log output.
        Returns dict with keys: summary, explanation, recommendation.
        """
        if logs and not containers:
            if not self._provider.is_ready:
                return self._fallback_summary([], logs=logs)
            prompt = _LOG_ANALYSIS_PROMPT_TEMPLATE.format(
                container_name="unknown", logs=logs[-4000:]
            )
        elif not containers:
            return {
                "summary": "No containers matched the query.",
                "explanation": "The Docker engine returned zero results for the given filters.",
                "recommendation": "Try broadening your query or checking if Docker is running.",
            }
        else:
            if not self._provider.is_ready:
                return self._fallback_summary(containers)

            trimmed = [
                {
                    "name":          c.get("name"),
                    "status":        c.get("status"),
                    "restart_count": c.get("restart_count"),
                    "health":        c.get("health"),
                    "uptime":        c.get("uptime"),
                    "image":         c.get("image"),
                    "cpu_percent":   c.get("cpu_percent"),
                    "mem_mb":        c.get("mem_mb"),
                }
                for c in containers[:20]
            ]
            prompt = _SUMMARY_PROMPT_TEMPLATE.format(
                container_json=json.dumps(trimmed, indent=2)
            )

        try:
            raw = self._provider.complete(prompt)
            return self._parse_summary_response(raw)
        except Exception as exc:
            logger.warning(f"LLMTranslator.generate_summary: {exc}")
            return self._fallback_summary(containers)

    def analyse_logs(self, container_name: str, logs: str) -> dict[str, str]:
        """
        Deep LLM-powered log analysis for a specific container.
        Returns: summary, explanation, root_cause, severity, recommendation.
        """
        if not self._provider.is_ready:
            return {
                "summary": "Log analysis requires an LLM provider.",
                "explanation": "Configure GROQ_API_KEY or GEMINI_API_KEY to enable log analysis.",
                "root_cause": "LLM provider not available.",
                "severity": "WARNING",
                "recommendation": "Set up an LLM provider and try again.",
            }
        try:
            prompt = _LOG_ANALYSIS_PROMPT_TEMPLATE.format(
                container_name=container_name,
                logs=logs[-4000:],
            )
            raw = self._provider.complete(prompt)
            result = self._parse_summary_response(raw)
            # Ensure all keys exist
            result.setdefault("root_cause", "")
            result.setdefault("severity", "WARNING")
            return result
        except Exception as exc:
            logger.warning(f"LLMTranslator.analyse_logs: {exc}")
            return {
                "summary": "Log analysis failed.",
                "explanation": str(exc),
                "root_cause": "LLM error",
                "severity": "WARNING",
                "recommendation": "Check the raw logs manually.",
            }

    def analyse_health(self, health_data: dict[str, Any]) -> dict[str, str]:
        """
        Generate AI health summary from HealthAnalyzer output.
        """
        healthy  = health_data.get("healthy", [])
        warning  = health_data.get("warning", [])
        critical = health_data.get("critical", [])

        if not self._provider.is_ready:
            return self._fallback_health_summary(healthy, warning, critical)

        def _names(lst: list) -> str:
            return ", ".join(c.get("name", "?") for c in lst) or "none"

        def _details(lst: list) -> str:
            return "\n".join(
                f"  - {c.get('name','?')}: {c.get('_health_reason','')}"
                for c in lst
            ) or "  none"

        try:
            prompt = _HEALTH_ANALYSIS_PROMPT_TEMPLATE.format(
                total=health_data.get("total", 0),
                healthy_count=len(healthy), healthy_names=_names(healthy),
                warning_count=len(warning), warning_names=_names(warning),
                critical_count=len(critical), critical_names=_names(critical),
                critical_details=_details(critical),
                warning_details=_details(warning),
            )
            raw = self._provider.complete(prompt)
            return self._parse_summary_response(raw)
        except Exception as exc:
            logger.warning(f"LLMTranslator.analyse_health: {exc}")
            return self._fallback_health_summary(healthy, warning, critical)

    def analyse_resources(self, resource_data: dict[str, Any]) -> dict[str, str]:
        """
        Generate AI resource analysis from ResourceAnalyzer output.
        """
        if not self._provider.is_ready:
            return self._fallback_resource_summary(resource_data)

        top_cpu = resource_data.get("top_cpu", [])
        top_mem = resource_data.get("top_memory", [])

        container_list = "\n".join(
            f"  {c.get('name','?')}: CPU={c.get('cpu_percent',0):.1f}%  Mem={c.get('mem_mb',0):.1f}MB"
            for c in top_cpu[:8]
        ) or "  No running containers"

        try:
            prompt = _RESOURCE_ANALYSIS_PROMPT_TEMPLATE.format(
                total_cpu=resource_data.get("total_cpu", 0),
                total_mem_mb=resource_data.get("total_mem_mb", 0),
                top_cpu_name=top_cpu[0].get("name", "N/A") if top_cpu else "N/A",
                top_cpu_val=top_cpu[0].get("cpu_percent", 0) if top_cpu else 0,
                top_mem_name=top_mem[0].get("name", "N/A") if top_mem else "N/A",
                top_mem_mb=top_mem[0].get("mem_mb", 0) if top_mem else 0,
                cpu_hotspots=", ".join(c.get("name","?") for c in resource_data.get("cpu_hotspots",[])) or "none",
                mem_hotspots=", ".join(c.get("name","?") for c in resource_data.get("mem_hotspots",[])) or "none",
                container_list=container_list,
            )
            raw = self._provider.complete(prompt)
            return self._parse_summary_response(raw)
        except Exception as exc:
            logger.warning(f"LLMTranslator.analyse_resources: {exc}")
            return self._fallback_resource_summary(resource_data)

    def analyse_crashes(self, crashed: list[dict[str, Any]]) -> dict[str, str]:
        """
        Generate AI crash analysis from CrashDetector output.
        """
        if not crashed:
            return {
                "summary": "No crashed containers detected.",
                "explanation": "All containers exited cleanly or are still running.",
                "recommendation": "No action required.",
            }
        if not self._provider.is_ready:
            return self._fallback_crash_summary(crashed)

        details = "\n".join(
            f"  - {c.get('name','?')} (image: {c.get('image','?')}): "
            f"exit_code={c.get('_crash_exit_code','?')}, "
            f"restarts={c.get('restart_count',0)}, "
            f"reason={c.get('_crash_reason','unknown')}"
            for c in crashed
        )
        try:
            prompt = _CRASH_ANALYSIS_PROMPT_TEMPLATE.format(crash_details=details)
            raw = self._provider.complete(prompt)
            return self._parse_summary_response(raw)
        except Exception as exc:
            logger.warning(f"LLMTranslator.analyse_crashes: {exc}")
            return self._fallback_crash_summary(crashed)

    def generate_insights(self, containers: list[dict[str, Any]]) -> list[str]:
        """
        Generate smart operational insights after every query.
        Returns a list of insight strings.
        """
        if not containers or not self._provider.is_ready:
            return self._fallback_insights(containers)

        trimmed = [
            {
                "name": c.get("name"), "status": c.get("status"),
                "cpu_percent": c.get("cpu_percent"), "mem_mb": c.get("mem_mb"),
                "restart_count": c.get("restart_count"), "health": c.get("health"),
                "uptime": c.get("uptime"),
            }
            for c in containers[:15]
        ]
        try:
            prompt = _INSIGHTS_PROMPT_TEMPLATE.format(
                container_json=json.dumps(trimmed, indent=2)
            )
            raw = self._provider.complete(prompt)
            # Parse JSON array
            fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.IGNORECASE)
            candidate = fence.group(1).strip() if fence else raw.strip()
            arr_m = re.search(r"\[[\s\S]*\]", candidate)
            if arr_m:
                insights = json.loads(arr_m.group(0))
                if isinstance(insights, list):
                    return [str(i) for i in insights[:5]]
        except Exception as exc:
            logger.warning(f"LLMTranslator.generate_insights: {exc}")
        return self._fallback_insights(containers)

    def root_cause_analysis(
        self,
        container_info: dict[str, Any],
        logs: str,
        health_detail: dict[str, Any],
    ) -> dict[str, str]:
        """
        Perform AI-powered root cause analysis on a specific container.

        Args:
            container_info:  Dict from DockerService.get_container_info().
            logs:            Raw log text from DockerService.get_logs().
            health_detail:   Health check info from DockerService.get_container_health_detail().

        Returns:
            Dict with keys: likely_cause, evidence, explanation,
                            recommended_action, confidence, severity.
        """
        container_name = container_info.get("name", "unknown")
        status         = container_info.get("status", "unknown")
        health         = container_info.get("health", "unknown")
        image          = container_info.get("image", "unknown")
        restart_count  = container_info.get("restart_count", 0)
        exit_code      = container_info.get("exit_code", 0)
        uptime         = container_info.get("uptime", "N/A")

        # Format health detail block
        if health_detail:
            hd_lines = [
                f"  Status: {health_detail.get('status','unknown')}",
                f"  Failing Streak: {health_detail.get('failing_streak', 0)}",
            ]
            for entry in health_detail.get("log", []):
                hd_lines.append(
                    f"  Check exit={entry.get('exit_code','?')}: "
                    f"{entry.get('output','').strip()[:120]}"
                )
            health_detail_str = "\n".join(hd_lines)
        else:
            health_detail_str = "  No health check configured or not available."

        if not self._provider.is_ready:
            return self._fallback_rca(container_info, logs)

        log_lines = len(logs.splitlines())
        try:
            prompt = _RCA_PROMPT_TEMPLATE.format(
                container_name=container_name,
                status=status,
                health=health,
                image=image,
                restart_count=restart_count,
                exit_code=exit_code,
                uptime=uptime,
                health_detail=health_detail_str,
                log_lines=log_lines,
                logs=logs[-4000:],
            )
            raw = self._provider.complete(prompt)
            result = self._parse_rca_response(raw)
            logger.info(f"LLMTranslator.root_cause_analysis: completed for '{container_name}'")
            return result
        except Exception as exc:
            logger.warning(f"LLMTranslator.root_cause_analysis: {exc}")
            return self._fallback_rca(container_info, logs)

    @staticmethod
    def _parse_rca_response(raw: str) -> dict[str, str]:
        """Extract and validate RCA JSON from raw LLM response."""
        fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.IGNORECASE)
        candidate = fence.group(1).strip() if fence else raw.strip()
        brace = re.search(r"\{[\s\S]*\}", candidate)
        if brace:
            candidate = brace.group(0)
        try:
            data = json.loads(candidate)
            return {
                "likely_cause":       str(data.get("likely_cause", "Unknown")),
                "evidence":           str(data.get("evidence", "")),
                "explanation":        str(data.get("explanation", "")),
                "recommended_action": str(data.get("recommended_action", "Inspect logs manually.")),
                "confidence":         str(data.get("confidence", "Low")),
                "severity":           str(data.get("severity", "WARNING")),
            }
        except json.JSONDecodeError:
            return {
                "likely_cause":       raw[:200],
                "evidence":           "",
                "explanation":        "",
                "recommended_action": "Review the raw logs manually.",
                "confidence":         "Low",
                "severity":           "WARNING",
            }

    @staticmethod
    def _fallback_rca(container_info: dict, logs: str) -> dict[str, str]:
        """Rule-based RCA when LLM is unavailable."""
        name       = container_info.get("name", "unknown")
        status     = container_info.get("status", "unknown")
        exit_code  = container_info.get("exit_code", 0) or 0
        restarts   = container_info.get("restart_count", 0) or 0
        logs_lower = logs.lower()

        # Heuristic pattern matching
        if "oom" in logs_lower or "out of memory" in logs_lower or exit_code == 137:
            cause  = f"{name} was killed by the OOM (Out of Memory) killer."
            action = "Increase the container memory limit in docker-compose.yml or reduce application memory usage."
            conf   = "High"
            sev    = "CRITICAL"
        elif "connection refused" in logs_lower or "connection timeout" in logs_lower:
            cause  = f"{name} cannot connect to a dependency (database, cache, or service)."
            action = "Verify all dependent services are running and reachable. Check environment variables for correct hostnames/ports."
            conf   = "High"
            sev    = "ERROR"
        elif "password authentication failed" in logs_lower or "authentication failed" in logs_lower:
            cause  = f"{name} failed to authenticate with a database or service."
            action = "Check the credentials in environment variables (DATABASE_URL, DB_PASSWORD, etc.) and ensure they match the service configuration."
            conf   = "High"
            sev    = "ERROR"
        elif "no such file" in logs_lower or "not found" in logs_lower or exit_code == 127:
            cause  = f"{name} could not find a required file or command."
            action = "Verify the Docker image is correctly built and the entrypoint/command is valid."
            conf   = "Medium"
            sev    = "ERROR"
        elif status == "restarting" and restarts >= 5:
            cause  = f"{name} is in a crash loop ({restarts} restarts)."
            action = "Check the logs above for the underlying error. Fix the root cause before the container will stabilise."
            conf   = "High"
            sev    = "CRITICAL"
        elif status == "exited" and exit_code != 0:
            cause  = f"{name} exited unexpectedly with code {exit_code}."
            action = "Review the logs for the last error message before exit and address it."
            conf   = "Medium"
            sev    = "ERROR"
        else:
            cause  = f"{name} is in {status} state. Exact cause requires LLM analysis."
            action = "Configure an LLM provider (GROQ_API_KEY or GEMINI_API_KEY) for detailed analysis."
            conf   = "Low"
            sev    = "WARNING"

        return {
            "likely_cause":       cause,
            "evidence":           "Determined from container status and log pattern matching (no LLM available).",
            "explanation":        f"Container '{name}' has status '{status}' with {restarts} restart(s). " + cause,
            "recommended_action": action,
            "confidence":         conf,
            "severity":           sev,
        }

    def suggest_retry_action(self, action: str, original_query: str) -> str:
        """
        Ask the LLM to suggest an alternative Docker action when results are empty.
        Returns a single action string (e.g. "running", "all").
        """
        if not self._provider.is_ready:
            return "all"

        prompt = (
            f"The Docker query for action='{action}' returned no results.\n"
            f"User originally asked: \"{original_query}\"\n"
            f"Suggest ONE alternative action from: "
            f"[all, running, exited, restarting, unhealthy, stopped]\n"
            f"Reply with ONLY the action word, nothing else."
        )
        try:
            raw = self._provider.complete(prompt).strip().lower()
            valid = {"all", "running", "exited", "restarting", "unhealthy", "stopped"}
            for token in raw.split():
                if token in valid:
                    return token
        except Exception as exc:
            logger.warning(f"suggest_retry_action: {exc}")
        return "all"

    # ------------------------------------------------------------------
    # Internal helpers (unchanged)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_summary_response(raw: str) -> dict[str, str]:
        fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.IGNORECASE)
        candidate = fence.group(1).strip() if fence else raw.strip()
        brace = re.search(r"\{[\s\S]*\}", candidate)
        if brace:
            candidate = brace.group(0)
        try:
            data = json.loads(candidate)
            return {
                "summary":        data.get("summary", "Summary unavailable."),
                "explanation":    data.get("explanation", ""),
                "recommendation": data.get("recommendation", ""),
            }
        except json.JSONDecodeError:
            return {
                "summary":        raw[:200],
                "explanation":    "",
                "recommendation": "Please review the container statuses manually.",
            }

    @staticmethod
    def _fallback_summary(containers: list[dict], logs: str = "") -> dict[str, str]:
        if logs and not containers:
            return {
                "summary": "Log analysis unavailable.",
                "explanation": "The AI provider is offline or not configured.",
                "recommendation": "Please read the raw logs manually.",
            }
            
        total      = len(containers)
        running    = sum(1 for c in containers if c.get("status") == "running")
        restarting = sum(1 for c in containers if c.get("status") == "restarting")
        exited     = sum(1 for c in containers if c.get("status") == "exited")
        unhealthy  = sum(1 for c in containers if c.get("health") == "unhealthy")

        problems = []
        if restarting: problems.append(f"{restarting} restarting")
        if exited:     problems.append(f"{exited} exited")
        if unhealthy:  problems.append(f"{unhealthy} unhealthy")

        if problems:
            summary        = f"Found {total} container(s): {', '.join(problems)} need attention."
            recommendation = "Investigate the highlighted containers and check their logs."
        else:
            summary        = f"All {total} container(s) appear healthy."
            recommendation = "No immediate action required."

        return {
            "summary": summary,
            "explanation": (
                f"Out of {total} containers, {running} are running normally. "
                + (f"Issues detected: {', '.join(problems)}." if problems else "")
            ),
            "recommendation": recommendation,
        }

    @staticmethod
    def _fallback_health_summary(
        healthy: list, warning: list, critical: list
    ) -> dict[str, str]:
        total = len(healthy) + len(warning) + len(critical)
        if critical:
            cnames = ", ".join(c.get("name","?") for c in critical)
            return {
                "summary": f"{len(critical)} critical container(s) require immediate attention.",
                "explanation": f"Critical: {cnames}. These containers have crashed or are in a restart loop.",
                "recommendation": "Check logs for critical containers immediately.",
            }
        if warning:
            wnames = ", ".join(c.get("name","?") for c in warning)
            return {
                "summary": f"{len(warning)} container(s) in warning state.",
                "explanation": f"Warning: {wnames}. These may need attention soon.",
                "recommendation": "Monitor these containers closely and check health checks.",
            }
        return {
            "summary": f"All {total} containers are healthy.",
            "explanation": "No issues detected across all containers.",
            "recommendation": "Continue monitoring. No action required.",
        }

    @staticmethod
    def _fallback_resource_summary(resource_data: dict) -> dict[str, str]:
        top_cpu = resource_data.get("top_cpu", [])
        top_mem = resource_data.get("top_memory", [])
        hotspots = resource_data.get("cpu_hotspots", [])
        name_cpu = top_cpu[0].get("name","N/A") if top_cpu else "N/A"
        val_cpu  = top_cpu[0].get("cpu_percent", 0) if top_cpu else 0
        name_mem = top_mem[0].get("name","N/A") if top_mem else "N/A"
        val_mem  = top_mem[0].get("mem_mb", 0) if top_mem else 0
        rec = f"Monitor {name_cpu} — high CPU usage detected." if hotspots else "Resource usage is within normal bounds."
        return {
            "summary": f"Top CPU: {name_cpu} ({val_cpu:.1f}%), Top Memory: {name_mem} ({val_mem:.0f} MB).",
            "explanation": f"{name_cpu} is the highest CPU consumer. {name_mem} uses the most memory.",
            "recommendation": rec,
        }

    @staticmethod
    def _fallback_crash_summary(crashed: list) -> dict[str, str]:
        names = ", ".join(c.get("name","?") for c in crashed)
        return {
            "summary": f"{len(crashed)} container(s) crashed: {names}.",
            "explanation": "These containers exited with a non-zero exit code indicating an error.",
            "recommendation": "Inspect logs for each crashed container to find the root cause.",
        }

    @staticmethod
    def _fallback_insights(containers: list) -> list[str]:
        insights = []
        if not containers:
            return ["Insight: No containers available to analyse."]
        running    = [c for c in containers if c.get("status") == "running"]
        restarting = [c for c in containers if c.get("status") == "restarting"]
        high_cpu   = [c for c in running if c.get("cpu_percent", 0) > 50]
        high_mem   = [c for c in running if c.get("mem_mb", 0) > 200]
        if high_cpu:
            top = max(high_cpu, key=lambda c: c.get("cpu_percent", 0))
            insights.append(f"Insight: {top['name']} has high CPU usage ({top.get('cpu_percent',0):.1f}%) — check for runaway processes.")
        if restarting:
            r = restarting[0]
            insights.append(f"Insight: {r['name']} has restarted {r.get('restart_count',0)} times — likely in a crash loop.")
        if high_mem:
            top = max(high_mem, key=lambda c: c.get("mem_mb", 0))
            insights.append(f"Insight: {top['name']} is consuming {top.get('mem_mb',0):.0f} MB of memory — consider memory limits.")
        if not insights:
            insights.append(f"Insight: All {len(running)} running containers appear stable with no obvious resource concerns.")
        return insights[:3]
