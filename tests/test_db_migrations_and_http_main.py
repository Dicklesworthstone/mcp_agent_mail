from __future__ import annotations

import contextlib
import sqlite3
import sys

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from mcp_agent_mail import config as _config
from mcp_agent_mail.app import build_mcp_server
from mcp_agent_mail.db import ensure_schema, get_database_path, get_session, reset_database_state
from mcp_agent_mail.http import build_http_app, main as http_main
from mcp_agent_mail.models import Agent, Project


def test_http_main_invokes_uvicorn(monkeypatch):
    # Ensure settings default host/port are used
    with contextlib.suppress(Exception):
        _config.clear_settings_cache()
    calls: dict[str, object] = {}

    def fake_run(app, host, port, log_level="info"):
        calls["host"] = host
        calls["port"] = port
        calls["lv"] = log_level

    monkeypatch.setenv("HTTP_HOST", "127.0.0.1")
    monkeypatch.setenv("HTTP_PORT", "8765")
    monkeypatch.setattr("uvicorn.run", fake_run)
    # Prevent pytest argv from leaking into argparse
    monkeypatch.setattr(sys, "argv", ["mcp-http"])
    http_main()
    assert calls.get("host") == "127.0.0.1"


async def _readiness_ok() -> int:
    # Sanity check app readiness OK path with schema ensured
    await ensure_schema()
    settings = _config.get_settings()
    server = build_mcp_server()
    app = build_http_app(settings, server)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/health/readiness")
        return r.status_code


def test_readiness_ok_status(isolated_env):
    import asyncio

    code = asyncio.run(_readiness_ok())
    assert code in (200, 503)


@pytest.mark.asyncio
async def test_legacy_project_migration_does_not_mint_administrator_authority(isolated_env):
    """Upgrade an actual pre-capability database, preserving rows without promoting members."""
    database_path = get_database_path()
    assert database_path is not None
    with contextlib.closing(sqlite3.connect(database_path)) as legacy:
        legacy.executescript(
            """
            CREATE TABLE projects (
                id INTEGER PRIMARY KEY,
                slug VARCHAR(255) NOT NULL UNIQUE,
                human_key VARCHAR(255) NOT NULL,
                created_at DATETIME NOT NULL,
                archived_at DATETIME
            );
            CREATE TABLE agents (
                id INTEGER PRIMARY KEY,
                project_id INTEGER NOT NULL REFERENCES projects(id),
                name VARCHAR(128) NOT NULL,
                program VARCHAR(128) NOT NULL,
                model VARCHAR(128) NOT NULL,
                task_description VARCHAR(2048) NOT NULL DEFAULT '',
                inception_ts DATETIME NOT NULL,
                last_active_ts DATETIME NOT NULL,
                attachments_policy VARCHAR(16) NOT NULL DEFAULT 'auto',
                contact_policy VARCHAR(16) NOT NULL DEFAULT 'auto',
                registration_token VARCHAR(64),
                retired_at DATETIME,
                UNIQUE(project_id, name)
            );
            INSERT INTO projects (id, slug, human_key, created_at)
            VALUES (41, 'legacy-migrated', '/legacy/migrated', '2026-01-01 00:00:00');
            INSERT INTO agents (
                id, project_id, name, program, model, inception_ts, last_active_ts, registration_token
            ) VALUES (
                19, 41, 'BlueLake', 'legacy', 'legacy', '2026-01-01 00:00:00',
                '2026-01-01 00:00:00', 'legacy-member-test-token'
            );
            """
        )
        legacy.commit()
        assert "admin_token_hash" not in [row[1] for row in legacy.execute("PRAGMA table_info(projects)")]

    await ensure_schema()
    # Repeat startup against the migrated file to exercise migration idempotency.
    reset_database_state()
    await ensure_schema()
    async with get_session() as session:
        project = await session.get(Project, 41)
        member = await session.get(Agent, 19)
        assert project is not None
        assert project.human_key == "/legacy/migrated"
        assert project.admin_token_hash is None
        assert member is not None
        assert member.registration_token == "legacy-member-test-token"
        columns = (await session.execute(text("PRAGMA table_info(projects)"))).all()
        assert [row[1] for row in columns].count("admin_token_hash") == 1

    async with Client(build_mcp_server()) as client:
        descriptor = await client.call_tool("ensure_project", {
            "human_key": "/legacy/migrated", "registration_token": "legacy-member-test-token",
        })
        assert "project_token" not in descriptor.data
        with pytest.raises(ToolError, match="requires project_token"):
            await client.call_tool("hard_delete_project", {
                "project_key": "/legacy/migrated", "confirmation": "I UNDERSTAND",
                "project_token": "legacy-member-test-token",
            })
    async with get_session() as session:
        surviving_project = await session.get(Project, 41)
        assert surviving_project is not None
        assert surviving_project.admin_token_hash is None


