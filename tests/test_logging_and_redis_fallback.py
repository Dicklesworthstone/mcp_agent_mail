from __future__ import annotations

import contextlib
import json
import subprocess
from io import StringIO

import pytest
from fastmcp import Client
from httpx import ASGITransport, AsyncClient
from rich.console import Console

from mcp_agent_mail import app as app_module, config as _config, rich_logger
from mcp_agent_mail.app import build_mcp_server
from mcp_agent_mail.http import build_http_app


def test_tool_logs_redact_project_and_agent_credentials(monkeypatch):
    output = StringIO()
    monkeypatch.setattr(rich_logger, "console", Console(file=output, width=160, color_system=None))
    arguments = {
        "project_token": "private-project-credential",
        "registration_token": "private-agent-credential",
        "headers": {"X-Agent-Mail-Project-Token": "private-header-credential"},
    }
    result = {
        "slug": "visible-project",
        "nested": [{"project_token": "new-project-credential", "admin_token_hash": "private-verifier"}],
    }
    context = rich_logger.ToolCallContext(tool_name="ensure_project", args=[], kwargs=arguments, result=result)
    rich_logger.log_tool_call_start(context)
    panel = rich_logger.log_tool_call_end(context)
    rendered = output.getvalue() + (panel or "")
    for secret in (
        "private-project-credential", "private-agent-credential", "private-header-credential",
        "new-project-credential", "private-verifier",
    ):
        assert secret not in rendered
    assert "[REDACTED]" in rendered
    assert "visible-project" in rendered
    # Redaction must not strip the credentials actually returned to the client.
    assert arguments["project_token"] == "private-project-credential"
    assert result["nested"][0]["project_token"] == "new-project-credential"


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["json", "toon"])
async def test_live_tool_credentials_are_redacted_before_output_encoding(isolated_env, monkeypatch, output_format):
    """Exercise real MCP registration; the encoder fixture tests only the log boundary."""
    output = StringIO()
    monkeypatch.setenv("TOOLS_LOG_ENABLED", "true")
    monkeypatch.setattr(rich_logger, "console", Console(file=output, width=180, color_system=None))
    if output_format == "toon":
        # Deliberately preserve every credential in opaque encoded text. This
        # checks log isolation, not TOON syntax or encoder conformance.
        monkeypatch.setattr(app_module, "_looks_like_toon_rust_encoder", lambda _exe: True)

        def encode(payload, settings):
            return subprocess.CompletedProcess(["tru", "--encode"], 0, stdout=payload, stderr="")

        monkeypatch.setattr(app_module, "_run_toon_encode", encode)
    _config.clear_settings_cache()
    server = build_mcp_server()

    def payload(result):
        if output_format == "toon":
            assert result.data["format"] == "toon"
            return json.loads(result.data["data"])
        return result.data

    async with Client(server) as owner:
        project = payload(await owner.call_tool(
            "ensure_project", {"human_key": "/log-credential-project", "format": output_format},
        ))
        project_token = project["project_token"]
    async with Client(server) as member:
        registered = payload(await member.call_tool("register_agent", {
            "project_key": project["human_key"], "project_token": project_token,
            "name": "BlueLake", "program": "test", "model": "test", "format": output_format,
        }))
        agent_token = registered["registration_token"]
    async with Client(server) as reconnected:
        resumed = payload(await reconnected.call_tool("register_agent", {
            "project_key": project["human_key"], "registration_token": agent_token,
            "name": "BlueLake", "program": "test", "model": "test", "format": output_format,
        }))
        assert resumed["registration_token"] == agent_token

    logs = output.getvalue()
    assert project_token not in logs
    assert agent_token not in logs
    assert "[REDACTED]" in logs
    assert "BlueLake" in logs


@pytest.mark.asyncio
async def test_log_json_enabled_path(isolated_env, monkeypatch):
    # Enable JSON logging in settings to hit JSONRenderer branch
    monkeypatch.setenv("LOG_JSON_ENABLED", "true")
    with contextlib.suppress(Exception):
        _config.clear_settings_cache()
    settings = _config.get_settings()
    app = build_http_app(settings, build_mcp_server())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Liveness should work; logging config path executed on app build
        r = await client.get("/health/liveness")
        assert r.status_code == 200


@pytest.mark.asyncio
async def test_rate_limit_redis_fallback(isolated_env, monkeypatch):
    # Force redis backend but make import fail so it falls back to memory
    monkeypatch.setenv("HTTP_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("HTTP_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("HTTP_RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0")
    with contextlib.suppress(Exception):
        _config.clear_settings_cache()
    settings = _config.get_settings()
    # Simulate import failure by shadowing importlib.import_module to raise for redis.asyncio
    import importlib

    def fake_import(name: str, *a, **k):
        if name == "redis.asyncio":
            raise ImportError("no redis")
        return real_import(name, *a, **k)

    real_import = importlib.import_module
    monkeypatch.setattr(importlib, "import_module", fake_import)

    app = build_http_app(settings, build_mcp_server())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/health/liveness")
        assert r.status_code == 200
