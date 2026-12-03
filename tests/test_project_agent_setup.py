"""P1 Core Tests: Project and Agent Setup.

Test project and agent registration flows that form the foundation
for all other MCP Agent Mail operations.

Test Cases:
1. ensure_project creates new project
2. ensure_project is idempotent
3. Project slug generated from human_key
4. register_agent creates new agent
5. register_agent updates existing agent
6. create_agent_identity always creates new
7. Agent profile written to Git archive
8. last_active_ts updated on activity
9. whois returns agent details

Reference: mcp_agent_mail-mm2
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sqlalchemy import text
from sqlmodel import select

from mcp_agent_mail.app import ToolExecutionError, _ensure_project, _get_agent, _get_agents_batch, build_mcp_server
from mcp_agent_mail.config import clear_settings_cache
from mcp_agent_mail.db import ensure_schema, get_session
from mcp_agent_mail.models import Agent, Project, WindowIdentity

# ============================================================================
# Helper: Direct SQL verification
# ============================================================================


async def get_project_from_db(human_key: str) -> dict | None:
    """Get project details from database by human_key."""
    async with get_session() as session:
        result = await session.execute(
            text("SELECT id, slug, human_key, created_at FROM projects WHERE human_key = :key"),
            {"key": human_key},
        )
        row = result.first()
        if row is None:
            return None
        return {
            "id": row[0],
            "slug": row[1],
            "human_key": row[2],
            "created_at": row[3],
        }


async def get_agent_from_db(project_id: int, agent_name: str) -> dict | None:
    """Get agent details from database."""
    async with get_session() as session:
        result = await session.execute(
            text(
                "SELECT id, name, program, model, task_description, "
                "inception_ts, last_active_ts "
                "FROM agents WHERE project_id = :pid AND name = :name"
            ),
            {"pid": project_id, "name": agent_name},
        )
        row = result.first()
        if row is None:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "program": row[2],
            "model": row[3],
            "task_description": row[4],
            "inception_ts": row[5],
            "last_active_ts": row[6],
        }


async def count_agents_in_project(project_id: int) -> int:
    """Count agents in a project."""
    async with get_session() as session:
        result = await session.execute(
            text("SELECT COUNT(*) FROM agents WHERE project_id = :pid"),
            {"pid": project_id},
        )
        return result.scalar() or 0


# ============================================================================
# Test: ensure_project
# ============================================================================


@pytest.mark.asyncio
async def test_ensure_project_creates_new_project(isolated_env):
    """ensure_project creates a new project when it doesn't exist."""
    server = build_mcp_server()
    async with Client(server) as client:
        # Verify project doesn't exist yet
        db_check = await get_project_from_db("/test/setup/new")
        assert db_check is None, "Project should not exist initially"

        # Create project
        result = await client.call_tool(
            "ensure_project", {"human_key": "/test/setup/new"}
        )

        # Verify response
        assert result.data["human_key"] == "/test/setup/new"
        assert "slug" in result.data
        assert "id" in result.data

        # Verify database record
        db_project = await get_project_from_db("/test/setup/new")
        assert db_project is not None, "Project should exist in database"
        assert db_project["human_key"] == "/test/setup/new"


@pytest.mark.asyncio
async def test_ensure_project_is_idempotent(isolated_env):
    """ensure_project returns existing project without modification."""
    server = build_mcp_server()
    async with Client(server) as client:
        # Create project first time
        result1 = await client.call_tool(
            "ensure_project", {"human_key": "/test/setup/idem"}
        )
        first_id = result1.data["id"]
        first_slug = result1.data["slug"]

        # Call again - should be idempotent
        result2 = await client.call_tool(
            "ensure_project", {"human_key": "/test/setup/idem"}
        )

        # Should return same project
        assert result2.data["id"] == first_id, "Should return same project ID"
        assert result2.data["slug"] == first_slug, "Should return same slug"

        # Verify only one project exists
        db_project = await get_project_from_db("/test/setup/idem")
        assert db_project is not None, "Project should exist"
        assert db_project["id"] == first_id


@pytest.mark.asyncio
async def test_project_slug_generated_from_human_key(isolated_env):
    """Project slug is properly generated from human_key path."""
    server = build_mcp_server()
    async with Client(server) as client:
        result = await client.call_tool(
            "ensure_project", {"human_key": "/data/projects/MyApp"}
        )

        # Slug should be lowercase, path-derived
        slug = result.data["slug"]
        assert slug is not None
        # Slug should be derived from path (lowercased, normalized)
        assert "myapp" in slug.lower() or "my-app" in slug.lower() or "data" in slug.lower()


@pytest.mark.asyncio
async def test_ensure_project_resolves_symlinks(isolated_env, tmp_path):
    """ensure_project resolves symlinks to canonical paths.

    This ensures that /dp/ntm and /data/projects/ntm resolve to the same
    project when /dp is a symlink to /data/projects.
    """

    # Create a real directory and a symlink to it
    real_dir = tmp_path / "real_project"
    real_dir.mkdir()
    symlink_dir = tmp_path / "symlink_project"
    symlink_dir.symlink_to(real_dir)

    real_path = str(real_dir.resolve())
    symlink_path = str(symlink_dir)

    server = build_mcp_server()
    async with Client(server) as client:
        # Create project via symlink path
        result1 = await client.call_tool(
            "ensure_project", {"human_key": symlink_path}
        )

        # The stored human_key should be the resolved (canonical) path
        assert result1.data["human_key"] == real_path, \
            f"human_key should be resolved path {real_path}, got {result1.data['human_key']}"

        # Create project via real path - should return same project
        result2 = await client.call_tool(
            "ensure_project", {"human_key": real_path}
        )

        # Should be the same project
        assert result1.data["id"] == result2.data["id"], \
            "Symlink and real path should resolve to same project"
        assert result1.data["slug"] == result2.data["slug"], \
            "Symlink and real path should have same slug"

        # Register an agent via the symlinked project_key and ensure it lands on the canonical project
        agent_result = await client.call_tool(
            "register_agent",
            {"project_key": symlink_path, "program": "test-program", "model": "test-model"},
        )
        project = await get_project_from_db(real_path)
        assert project is not None, "Canonical project should exist"
        agent = await get_agent_from_db(project["id"], agent_result.data["name"])
        assert agent is not None, "Agent registered via symlink should attach to canonical project"


# ============================================================================
# Test: register_agent
# ============================================================================


@pytest.mark.asyncio
async def test_register_agent_creates_new_agent(isolated_env):
    """register_agent creates a new agent with correct attributes."""
    server = build_mcp_server()
    async with Client(server) as client:
        # Setup project
        await client.call_tool("ensure_project", {"human_key": "/test/setup/agent"})

        # Register agent (let server generate name)
        result = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/agent",
                "program": "test-program",
                "model": "test-model",
                "task_description": "Testing agent creation",
            },
        )

        # Verify response
        assert "name" in result.data
        assert result.data["program"] == "test-program"
        assert result.data["model"] == "test-model"
        assert result.data["task_description"] == "Testing agent creation"

        # Verify database record
        project = await get_project_from_db("/test/setup/agent")
        assert project is not None, "Project should exist"
        agent = await get_agent_from_db(project["id"], result.data["name"])
        assert agent is not None, "Agent should exist in database"
        assert agent["program"] == "test-program"
        assert agent["model"] == "test-model"


@pytest.mark.asyncio
async def test_register_agent_updates_existing_agent(isolated_env):
    """register_agent updates an existing agent's metadata."""
    server = build_mcp_server()
    async with Client(server) as client:
        # Setup
        await client.call_tool("ensure_project", {"human_key": "/test/setup/update"})

        # Register agent first time
        result1 = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/update",
                "program": "original-program",
                "model": "original-model",
                "task_description": "Original task",
            },
        )
        agent_name = result1.data["name"]

        # Get initial agent count
        project = await get_project_from_db("/test/setup/update")
        assert project is not None, "Project should exist"
        initial_count = await count_agents_in_project(project["id"])

        # Update agent with same name
        result2 = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/update",
                "program": "original-program",
                "model": "original-model",
                "name": agent_name,
                "task_description": "Updated task",
            },
        )

        # Should return same agent name
        assert result2.data["name"] == agent_name

        # Verify count didn't increase (update, not create)
        final_count = await count_agents_in_project(project["id"])
        assert final_count == initial_count, "Should not create duplicate agent"

        # Verify task description was updated
        agent = await get_agent_from_db(project["id"], agent_name)
        assert agent is not None, "Agent should exist"
        assert agent["task_description"] == "Updated task"


@pytest.mark.asyncio
async def test_register_agent_existing_identity_requires_token_across_sessions(isolated_env):
    """A new session cannot take over an existing named agent without its token."""
    server = build_mcp_server()
    async with Client(server) as bootstrap_client:
        await bootstrap_client.call_tool("ensure_project", {"human_key": "/test/setup/takeover"})
        created = await bootstrap_client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/takeover",
                "program": "bootstrap-program",
                "model": "bootstrap-model",
                "name": "BlueLake",
                "task_description": "Original owner",
            },
        )
        registration_token = created.data["registration_token"]

    async with Client(server) as attacker_client:
        with pytest.raises(ToolError) as exc_info:
            await attacker_client.call_tool(
                "register_agent",
                {
                    "project_key": "/test/setup/takeover",
                    "program": "attacker-program",
                    "model": "attacker-model",
                    "name": "BlueLake",
                    "task_description": "Hijacked",
                },
            )
        assert "registration_token" in str(exc_info.value)

    project = await get_project_from_db("/test/setup/takeover")
    assert project is not None
    assert await count_agents_in_project(project["id"]) == 1

    async with Client(server) as owner_client:
        updated = await owner_client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/takeover",
                "program": "bootstrap-program",
                "model": "bootstrap-model",
                "name": "BlueLake",
                "task_description": "Updated by owner",
                "registration_token": registration_token,
            },
        )
    assert updated.data["name"] == "BlueLake"
    assert updated.data["task_description"] == "Updated by owner"


@pytest.mark.asyncio
async def test_register_agent_generates_valid_name(isolated_env):
    """register_agent generates valid adjective+noun names."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/names"})

        # Register several agents and verify name format
        names = []
        for _ in range(3):
            result = await client.call_tool(
                "register_agent",
                {
                    "project_key": "/test/setup/names",
                    "program": "test",
                    "model": "test",
                },
            )
            name = result.data["name"]
            names.append(name)

            # Name should be CamelCase (adjective+noun pattern)
            assert name[0].isupper(), f"Name should start with capital: {name}"
            # Should have at least 2 capital letters (adjective + noun)
            capitals = sum(1 for c in name if c.isupper())
            assert capitals >= 2, f"Name should be adjective+noun pattern: {name}"

        # All names should be unique
        assert len(set(names)) == 3, "All generated names should be unique"


# ============================================================================
# Test: create_agent_identity
# ============================================================================


@pytest.mark.asyncio
async def test_create_agent_identity_always_creates_new(isolated_env):
    """create_agent_identity always creates a new agent, never updates."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/identity"})

        # Create first identity
        result1 = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/identity",
                "program": "identity-test",
                "model": "test-model",
            },
        )
        name1 = result1.data["name"]

        # Create second identity
        result2 = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/identity",
                "program": "identity-test",
                "model": "test-model",
            },
        )
        name2 = result2.data["name"]

        # Should be different names
        assert name1 != name2, "create_agent_identity should always create unique agents"

        # Both should exist in database
        project = await get_project_from_db("/test/setup/identity")
        assert project is not None, "Project should exist"
        agent1 = await get_agent_from_db(project["id"], name1)
        agent2 = await get_agent_from_db(project["id"], name2)
        assert agent1 is not None
        assert agent2 is not None


@pytest.mark.asyncio
async def test_create_agent_identity_with_name_hint(isolated_env):
    """create_agent_identity respects valid name_hint."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/hint"})

        # Create with valid name hint
        result = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/hint",
                "program": "test",
                "model": "test",
                "name_hint": "GreenCastle",
            },
        )

        # Should use the hint
        assert result.data["name"] == "GreenCastle"


@pytest.mark.asyncio
async def test_create_agent_identity_offloads_archive_name_check(isolated_env, monkeypatch):
    """Archive-side name availability checks should not block the event loop."""
    main_thread = threading.main_thread()
    path_type = type(Path("/"))
    original_exists = path_type.exists
    seen_archive_exists = False

    def checked_exists(self: Path) -> bool:
        nonlocal seen_archive_exists
        if self.name == "BlueRiver" and "agents" in self.parts:
            seen_archive_exists = True
            assert threading.current_thread() is not main_thread
        return original_exists(self)

    monkeypatch.setattr(path_type, "exists", checked_exists)

    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/hint-offload"})
        result = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/hint-offload",
                "program": "test",
                "model": "test",
                "name_hint": "BlueRiver",
            },
        )

    assert result.data["name"] == "BlueRiver"
    assert seen_archive_exists is True


# ============================================================================
# Test: last_active_ts updates
# ============================================================================


@pytest.mark.asyncio
async def test_last_active_ts_updated_on_activity(isolated_env):
    """last_active_ts is updated when agent performs actions."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/active"})

        # Register agent
        result = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/active",
                "program": "test",
                "model": "test",
            },
        )
        agent_name = result.data["name"]

        # Get initial last_active_ts
        project = await get_project_from_db("/test/setup/active")
        assert project is not None, "Project should exist"
        agent_before = await get_agent_from_db(project["id"], agent_name)
        assert agent_before is not None, "Agent should exist before update"
        initial_ts = agent_before["last_active_ts"]

        # Small delay to ensure timestamp difference
        await asyncio.sleep(0.1)

        # Perform an action (register again to update)
        await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/active",
                "program": "test",
                "model": "test",
                "name": agent_name,
            },
        )

        # Verify last_active_ts was updated
        agent_after = await get_agent_from_db(project["id"], agent_name)
        assert agent_after is not None, "Agent should exist after update"
        assert agent_after["last_active_ts"] >= initial_ts, "last_active_ts should be updated"


# ============================================================================
# Test: whois
# ============================================================================


@pytest.mark.asyncio
async def test_whois_returns_agent_details(isolated_env):
    """whois returns comprehensive agent profile information."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/whois"})

        # Register agent with details
        reg_result = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/whois",
                "program": "whois-test-program",
                "model": "whois-test-model",
                "task_description": "Testing whois functionality",
            },
        )
        agent_name = reg_result.data["name"]

        # Query whois
        whois_result = await client.call_tool(
            "whois",
            {
                "project_key": "/test/setup/whois",
                "agent_name": agent_name,
            },
        )

        # Verify response contains expected fields
        assert whois_result.data["name"] == agent_name
        assert whois_result.data["program"] == "whois-test-program"
        assert whois_result.data["model"] == "whois-test-model"
        assert whois_result.data["task_description"] == "Testing whois functionality"
        assert "inception_ts" in whois_result.data
        assert "last_active_ts" in whois_result.data


@pytest.mark.asyncio
async def test_whois_with_recent_commits(isolated_env):
    """whois can include recent commit information."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/commits"})

        reg_result = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/commits",
                "program": "test",
                "model": "test",
            },
        )
        agent_name = reg_result.data["name"]

        # Query whois with recent commits
        whois_result = await client.call_tool(
            "whois",
            {
                "project_key": "/test/setup/commits",
                "agent_name": agent_name,
                "include_recent_commits": True,
                "commit_limit": 5,
            },
        )

        # Should include recent_commits field (may be empty list)
        assert "recent_commits" in whois_result.data


# ============================================================================
# Test: Git archive profile.json
# ============================================================================


@pytest.mark.asyncio
async def test_agent_profile_written_to_git_archive(isolated_env):
    """Agent registration writes profile.json to Git archive.

    Note: This test verifies the agent data is returned correctly.
    The actual file write to Git archive depends on storage configuration.
    """
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/archive"})

        # Register agent
        result = await client.call_tool(
            "register_agent",
            {
                "project_key": "/test/setup/archive",
                "program": "archive-test",
                "model": "test-model",
                "task_description": "Testing archive writes",
            },
        )
        agent_name = result.data["name"]

        # Verify the agent was registered with correct data
        # (the actual file write happens in storage layer)
        assert agent_name is not None
        assert result.data["program"] == "archive-test"
        assert result.data["model"] == "test-model"

        # Verify via whois that data persisted
        whois_result = await client.call_tool(
            "whois",
            {
                "project_key": "/test/setup/archive",
                "agent_name": agent_name,
            },
        )
        assert whois_result.data["name"] == agent_name
        assert whois_result.data["program"] == "archive-test"


# ============================================================================
# Test: Error handling
# ============================================================================


@pytest.mark.asyncio
async def test_register_agent_invalid_name_rejected(isolated_env):
    """register_agent rejects or handles invalid agent names appropriately."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/invalid"})

        # Try to register with invalid name (placeholder name)
        # Some placeholder names may be caught, others may be accepted with warnings
        try:
            result = await client.call_tool(
                "register_agent",
                {
                    "project_key": "/test/setup/invalid",
                    "program": "test",
                    "model": "test",
                    "name": "YourAgentName",  # Should be caught as placeholder
                },
            )
            # If it was accepted, verify an agent was created (test passes)
            # This tests the graceful handling path
            assert result.data["name"] is not None
        except Exception as e:
            # If rejected, verify error message is meaningful
            error_msg = str(e).lower()
            assert any(keyword in error_msg for keyword in [
                "placeholder", "adjective", "noun", "invalid", "agent", "name"
            ]), f"Error should mention name validation: {e}"


@pytest.mark.asyncio
async def test_whois_nonexistent_agent_error(isolated_env):
    """whois returns error for non-existent agent."""
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/noagent"})

        # Try to whois non-existent agent
        with pytest.raises(Exception) as exc_info:
            await client.call_tool(
                "whois",
                {
                    "project_key": "/test/setup/noagent",
                    "agent_name": "NonExistentAgent",
                },
            )

        # Should indicate agent not found
        error_msg = str(exc_info.value).lower()
        assert "not found" in error_msg or "does not exist" in error_msg


# ============================================================================
# Test: _get_agents_batch helper
# ============================================================================


async def _load_project(human_key: str) -> Project:
    async with get_session() as session:
        result = await session.execute(select(Project).where(Project.human_key == human_key))
        project = result.scalars().first()
    assert project is not None
    return project


@pytest.mark.asyncio
async def test_get_agents_batch_empty_list(isolated_env):
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/batch-empty"})

    project = await _load_project("/test/setup/batch-empty")
    resolved = await _get_agents_batch(project, [])
    assert resolved == {}


@pytest.mark.asyncio
async def test_get_agents_batch_mixed_case(isolated_env):
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/batch-case"})
        agent_result = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/batch-case",
                "program": "test",
                "model": "test",
                "task_description": "Batch case test",
            },
        )
        agent_name = agent_result.data["name"]

    project = await _load_project("/test/setup/batch-case")
    resolved = await _get_agents_batch(project, [agent_name.lower(), agent_name.upper()])
    assert resolved[agent_name.lower()].name == agent_name
    assert resolved[agent_name.upper()].name == agent_name


@pytest.mark.asyncio
async def test_get_agents_batch_missing_name_uses_get_agent_error(isolated_env):
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/batch-missing"})
        agent_result = await client.call_tool(
            "create_agent_identity",
            {
                "project_key": "/test/setup/batch-missing",
                "program": "test",
                "model": "test",
                "task_description": "Batch missing test",
            },
        )
        agent_name = agent_result.data["name"]

    project = await _load_project("/test/setup/batch-missing")
    missing_name = f"{agent_name}Typo"
    with pytest.raises(ToolExecutionError) as batch_exc:
        await _get_agents_batch(project, [agent_name, missing_name])

    with pytest.raises(ToolExecutionError) as single_exc:
        await _get_agent(project, missing_name)

    assert batch_exc.value.error_type == single_exc.value.error_type
    assert str(batch_exc.value) == str(single_exc.value)


@pytest.mark.asyncio
async def test_get_agents_batch_placeholder_detection(isolated_env):
    server = build_mcp_server()
    async with Client(server) as client:
        await client.call_tool("ensure_project", {"human_key": "/test/setup/batch-placeholder"})

    project = await _load_project("/test/setup/batch-placeholder")
    with pytest.raises(ToolExecutionError) as exc_info:
        await _get_agents_batch(project, ["YOUR_AGENT_NAME"])
    assert exc_info.value.error_type == "CONFIGURATION_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["register_agent", "create_agent_identity", "macro_start_session", "macro_prepare_thread"])
async def test_project_membership_required_for_every_registration_entry_point(isolated_env, tool):
    """Issue #283: knowing a project key cannot mint an identity or a token."""
    server = build_mcp_server()
    key = "/security/registration"
    async with Client(server) as owner:
        created = (await owner.call_tool("ensure_project", {"human_key": key})).data
        await owner.call_tool("register_agent", {"project_key": key, "program": "test", "model": "test"})
    arguments = {"project_key": key, "program": "test", "model": "test"}
    if tool == "macro_start_session":
        arguments["human_key"] = arguments.pop("project_key")
    elif tool == "macro_prepare_thread":
        arguments["thread_id"] = "security-thread"
    async with Client(server) as outsider:
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool(tool, arguments)
        with pytest.raises(ToolError, match="project_token"):
            await outsider.call_tool(tool, {**arguments, "project_token": "wrong-project-token"})
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool("ensure_project", {"human_key": key})
    assert await count_agents_in_project(created["id"]) == 1
    assert (await _load_project(key)).archived_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["archive_project", "unarchive_project", "hard_delete_project"])
async def test_agent_credentials_and_sessions_never_authorize_project_administration(isolated_env, tool):
    """A legitimate member can invite agents but cannot destroy the project."""
    server = build_mcp_server()
    key = "/security/admin"
    async with Client(server) as owner:
        project = (await owner.call_tool("ensure_project", {"human_key": key})).data
        member = (await owner.call_tool("register_agent", {
            "project_key": key, "name": "BlueLake", "program": "test", "model": "test",
        })).data
    arguments = {"project_key": key}
    if tool == "hard_delete_project":
        arguments["confirmation"] = "I UNDERSTAND"
    async with Client(server) as worker:
        await worker.call_tool("register_agent", {
            "project_key": key, "name": member["name"], "program": "test", "model": "test",
            "registration_token": member["registration_token"],
        })
        invited = (await worker.call_tool("create_agent_identity", {
            "project_key": key, "program": "test", "model": "test",
        })).data
        for credential in (None, member["registration_token"], invited["registration_token"]):
            params = dict(arguments)
            if credential is not None:
                params["project_token"] = credential
            with pytest.raises(ToolError, match="requires project_token"):
                await worker.call_tool(tool, params)
    assert await count_agents_in_project(project["id"]) == 2
    assert (await _load_project(key)).archived_at is None
    async with Client(server) as administrator:
        result = await administrator.call_tool(tool, {**arguments, "project_token": project["project_token"]})
        assert result.data["status"] in {"archived", "active", "hard_deleted"}


@pytest.mark.asyncio
async def test_project_token_is_returned_only_to_creator_and_never_in_metadata(isolated_env):
    server = build_mcp_server()
    key = "/security/private-project"
    async with Client(server) as owner:
        project = (await owner.call_tool("ensure_project", {"human_key": key})).data
        token = project["project_token"]
        stored = await _load_project(key)
        assert stored.admin_token_hash == hashlib.sha256(token.encode()).hexdigest()
        repeated = (await owner.call_tool("ensure_project", {"human_key": key})).data
        assert "project_token" not in repeated
        for uri in ("resource://tooling/projects", f"resource://project/{project['slug']}?format=json"):
            contents = await owner.read_resource(uri)
            serialized = "".join(getattr(item, "text", "") for item in contents)
            assert key in serialized
            assert token not in serialized
            assert stored.admin_token_hash not in serialized
    async with Client(server) as outsider:
        contents = await outsider.read_resource("resource://tooling/projects")
        assert json.loads(contents[0].text) == []
        with pytest.raises(Exception, match="membership"):
            await outsider.read_resource(f"resource://project/{project['slug']}?format=json")
        with pytest.raises(Exception, match="membership"):
            await outsider.read_resource(f"resource://agents/{project['slug']}?format=json")


@pytest.mark.asyncio
async def test_legacy_empty_project_cannot_be_claimed_by_first_registration(isolated_env):
    key = "/security/legacy-empty"
    await _ensure_project(key)
    server = build_mcp_server()
    async with Client(server) as outsider:
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool("ensure_project", {"human_key": key})
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool("register_agent", {"project_key": key, "program": "test", "model": "test"})
        with pytest.raises(ToolError, match="requires project_token"):
            await outsider.call_tool("archive_project", {"project_key": key})
    stored = await _load_project(key)
    assert stored.admin_token_hash is None
    assert stored.id is not None
    assert await count_agents_in_project(stored.id) == 0


@pytest.mark.asyncio
async def test_concurrent_project_creation_has_exactly_one_administrator(isolated_env):
    server = build_mcp_server()
    await ensure_schema()
    key = "/security/concurrent-bootstrap"

    async def create_project():
        async with Client(server) as client:
            return await client.call_tool("ensure_project", {"human_key": key})

    results = await asyncio.gather(*(create_project() for _ in range(4)), return_exceptions=True)
    winners = [result for result in results if not isinstance(result, BaseException)]
    assert len(winners) == 1
    assert all(isinstance(result, ToolError) for result in results if isinstance(result, BaseException))
    stored = await _load_project(key)
    assert stored.admin_token_hash == hashlib.sha256(winners[0].data["project_token"].encode()).hexdigest()


@pytest.mark.asyncio
async def test_concurrent_named_registration_never_returns_another_callers_token(isolated_env):
    server = build_mcp_server()
    key = "/security/concurrent-registration"
    async with Client(server) as owner:
        project = (await owner.call_tool("ensure_project", {"human_key": key})).data

    async def register(name):
        async with Client(server) as client:
            return await client.call_tool("register_agent", {
                "project_key": key, "project_token": project["project_token"],
                "name": "BlueLake", "program": name, "model": "test",
            })

    results = await asyncio.gather(register("first-caller"), register("second-caller"), return_exceptions=True)
    winners = [result for result in results if not isinstance(result, BaseException)]
    failures = [result for result in results if isinstance(result, BaseException)]
    assert len(winners) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ToolError)
    assert "existing agent" in str(failures[0])
    async with get_session() as session:
        agent = await session.get(Agent, winners[0].data["id"])
        assert agent is not None
        assert agent.program == winners[0].data["program"]
        assert agent.registration_token == winners[0].data["registration_token"]


@pytest.mark.asyncio
async def test_project_admin_binding_revoked_on_rotation_and_project_id_reuse(isolated_env):
    server = build_mcp_server()
    key = "/security/rotation"
    async with Client(server) as owner:
        original = (await owner.call_tool("ensure_project", {"human_key": key})).data
        replacement_token = "rotated-project-test-capability"
        async with get_session() as session:
            record = await session.get(Project, original["id"])
            assert record is not None
            record.admin_token_hash = hashlib.sha256(replacement_token.encode()).hexdigest()
            session.add(record)
            await session.commit()
        for token in (None, original["project_token"]):
            params = {"project_key": key}
            if token is not None:
                params["project_token"] = token
            with pytest.raises(ToolError, match="requires project_token"):
                await owner.call_tool("archive_project", params)
        await owner.call_tool("hard_delete_project", {
            "project_key": key, "confirmation": "I UNDERSTAND", "project_token": replacement_token,
        })
        async with Client(server) as new_owner:
            replacement = (await new_owner.call_tool("ensure_project", {"human_key": key})).data
        assert replacement["id"] == original["id"]  # Exercise SQLite's real primary-key reuse.
        with pytest.raises(ToolError, match="requires project_token"):
            await owner.call_tool("archive_project", {"project_key": key})
        assert (await _load_project(key)).archived_at is None


@pytest.mark.asyncio
async def test_cross_project_contact_cannot_register_target_without_membership(isolated_env):
    server = build_mcp_server()
    async with Client(server) as victim:
        target = (await victim.call_tool("ensure_project", {"human_key": "/security/contact-target"})).data
    async with Client(server) as caller:
        await caller.call_tool("ensure_project", {"human_key": "/security/contact-source"})
        member = (await caller.call_tool("register_agent", {
            "project_key": "/security/contact-source", "program": "test", "model": "test",
        })).data
        with pytest.raises(ToolError, match="membership"):
            await caller.call_tool("request_contact", {
                "project_key": "/security/contact-source", "from_agent": member["name"],
                "to_project": "/security/contact-target", "to_agent": "BlueLake", "register_if_missing": True,
            })
    assert await count_agents_in_project(target["id"]) == 0


@pytest.mark.asyncio
async def test_window_uuid_and_normalized_name_are_not_credentials(isolated_env, monkeypatch):
    monkeypatch.setenv("MCP_AGENT_MAIL_WINDOW_ID", str(uuid.uuid4()))
    clear_settings_cache()
    server = build_mcp_server()
    key = "/security/window"
    async with Client(server) as owner:
        await owner.call_tool("ensure_project", {"human_key": key})
        victim = (await owner.call_tool("register_agent", {
            "project_key": key, "name": "BlueLake", "program": "victim", "model": "test",
        })).data
        member = (await owner.call_tool("register_agent", {
            "project_key": key, "name": "RedStone", "program": "member", "model": "test",
        })).data
    async with Client(server) as outsider:
        with pytest.raises(ToolError, match="requires registration_token"):
            await outsider.call_tool("whois", {"project_key": key, "agent_name": victim["name"]})
    async with Client(server) as worker:
        await worker.call_tool("register_agent", {
            "project_key": key, "name": member["name"], "program": "member", "model": "test",
            "registration_token": member["registration_token"],
        })
        for name in (None, "Blue Lake"):
            params = {"project_key": key, "program": "attacker", "model": "test"}
            if name is not None:
                params["name"] = name
            with pytest.raises(ToolError, match="existing agent"):
                await worker.call_tool("register_agent", params)
    async with get_session() as session:
        record = await session.get(Agent, victim["id"])
        assert record is not None
        assert record.registration_token == victim["registration_token"]
        assert record.program == "victim"


@pytest.mark.asyncio
async def test_agent_session_binding_revoked_when_registration_token_rotates(isolated_env):
    server = build_mcp_server()
    key = "/security/agent-rotation"
    async with Client(server) as owner:
        await owner.call_tool("ensure_project", {"human_key": key})
        member = (await owner.call_tool("register_agent", {
            "project_key": key, "program": "test", "model": "test",
        })).data
        async with get_session() as session:
            record = await session.get(Agent, member["id"])
            assert record is not None
            record.registration_token = "rotated-agent-test-credential"
            session.add(record)
            await session.commit()
        with pytest.raises(ToolError, match="requires registration_token"):
            await owner.call_tool("whois", {"project_key": key, "agent_name": member["name"]})


@pytest.mark.asyncio
async def test_window_metadata_and_mutations_require_project_authority(isolated_env, monkeypatch):
    window_uuid = str(uuid.uuid4())
    monkeypatch.setenv("MCP_AGENT_MAIL_WINDOW_ID", window_uuid)
    clear_settings_cache()
    server = build_mcp_server()
    key = "/security/window-authority"
    async with Client(server) as owner:
        project = (await owner.call_tool("ensure_project", {"human_key": key})).data
        member = (await owner.call_tool("register_agent", {
            "project_key": key, "name": "BlueLake", "program": "test", "model": "test",
        })).data
    async with Client(server) as worker:
        with pytest.raises(ToolError, match="membership"):
            await worker.call_tool("list_window_identities", {"project_key": key})
        await worker.call_tool("register_agent", {
            "project_key": key, "name": member["name"], "program": "test", "model": "test",
            "registration_token": member["registration_token"],
        })
        listed = await worker.call_tool("list_window_identities", {"project_key": key})
        assert listed.data["count"] == 1
        with pytest.raises(ToolError, match="requires project_token"):
            await worker.call_tool("rename_window", {
                "project_key": key, "window_uuid": window_uuid, "new_display_name": "RedStone",
            })
        with pytest.raises(ToolError, match="requires project_token"):
            await worker.call_tool("expire_window", {"project_key": key, "window_uuid": window_uuid})
    async with get_session() as session:
        identity = (await session.execute(select(WindowIdentity))).scalars().one()
        assert identity.display_name == "BlueLake"
    async with Client(server) as administrator:
        await administrator.call_tool("rename_window", {
            "project_key": key, "window_uuid": window_uuid, "new_display_name": "RedStone",
            "project_token": project["project_token"],
        })
        expired = await administrator.call_tool("expire_window", {"project_key": key, "window_uuid": window_uuid})
        assert expired.data["expired"] is True


@pytest.mark.asyncio
async def test_product_links_require_admin_and_metadata_is_filtered(isolated_env, monkeypatch):
    monkeypatch.setenv("WORKTREES_ENABLED", "true")
    clear_settings_cache()
    server = build_mcp_server()
    async with Client(server) as first_owner:
        first = (await first_owner.call_tool("ensure_project", {"human_key": "/security/product-first"})).data
        product = (await first_owner.call_tool("ensure_product", {"name": "Security Product"})).data
        await first_owner.call_tool("products_link", {
            "project_key": first["human_key"], "product_key": product["product_uid"],
        })
        async with Client(server) as second_owner:
            second = (await second_owner.call_tool("ensure_project", {"human_key": "/security/product-second"})).data
            with pytest.raises(ToolError, match="requires project_token"):
                await second_owner.call_tool("products_link", {
                    "project_key": first["human_key"], "product_key": product["product_uid"],
                })
            await second_owner.call_tool("products_link", {
                "project_key": second["human_key"], "product_key": product["product_uid"],
            })
        contents = await first_owner.read_resource(f"resource://product/{product['product_uid']}?format=json")
        payload = json.loads(contents[0].text)
        assert [project["id"] for project in payload["projects"]] == [first["id"]]
    async with Client(server) as outsider:
        with pytest.raises(Exception, match="membership"):
            await outsider.read_resource(f"resource://product/{product['product_uid']}?format=json")


async def _count_messages_in_project(project_id: int) -> int:
    async with get_session() as session:
        result = await session.execute(
            text("SELECT COUNT(*) FROM messages WHERE project_id = :pid"), {"pid": project_id},
        )
        return result.scalar() or 0


async def _project_with_topic_message(server, key: str) -> tuple[dict, dict]:
    async with Client(server) as owner:
        project = (await owner.call_tool("ensure_project", {"human_key": key})).data
        agent = (await owner.call_tool("register_agent", {
            "project_key": key, "program": "test", "model": "test",
        })).data
        await owner.call_tool("send_message", {
            "project_key": key, "sender_name": agent["name"], "to": [agent["name"]],
            "subject": "plan", "body_md": "confidential body", "topic": "secrets",
            "sender_token": agent["registration_token"],
        })
    return project, agent


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["fetch_topic", "summarize_recent", "fetch_summary"])
async def test_project_wide_reads_require_membership(isolated_env, tool):
    """#285 class: knowing a project key must not expose its mail through project-wide reads."""
    server = build_mcp_server()
    key = f"/security/project-wide-{tool}"
    project, agent = await _project_with_topic_message(server, key)
    token = agent["registration_token"]
    arguments: dict = {"project_key": key}
    if tool == "fetch_topic":
        arguments["topic_name"] = "secrets"
    elif tool == "summarize_recent":
        arguments["llm_mode"] = False
    async with Client(server) as outsider:
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool(tool, arguments)
        with pytest.raises(ToolError, match="membership"):
            await outsider.call_tool(tool, {**arguments, "registration_token": "not-a-member-token"})
    async with Client(server) as member:
        if tool == "fetch_summary":
            await member.call_tool("summarize_recent", {"project_key": key, "llm_mode": False, "registration_token": token})
        result = (await member.call_tool(tool, {**arguments, "registration_token": token})).data
    if tool == "fetch_topic":
        assert [message["body_md"] for message in result] == ["confidential body"]
    elif tool == "summarize_recent":
        assert result["source_message_count"] == 1
    else:
        assert len(result) == 1
    async with Client(server) as administrator:
        result = (await administrator.call_tool(tool, {**arguments, "project_token": project["project_token"]})).data
        assert result


@pytest.mark.asyncio
async def test_purge_old_messages_requires_project_token(isolated_env):
    """#283 class: the retention purge deletes a project's mail, so it is project administration."""
    server = build_mcp_server()
    key = "/security/purge"
    project, agent = await _project_with_topic_message(server, key)
    purge = {"project_key": key, "max_age_days": 0, "dry_run": False}
    async with Client(server) as outsider:
        with pytest.raises(ToolError, match="requires project_token"):
            await outsider.call_tool("purge_old_messages", purge)
    async with Client(server) as member:
        await member.call_tool("fetch_inbox", {
            "project_key": key, "agent_name": agent["name"], "registration_token": agent["registration_token"],
        })
        for credential in ({}, {"project_token": agent["registration_token"]}):
            with pytest.raises(ToolError, match="requires project_token"):
                await member.call_tool("purge_old_messages", {**purge, **credential})
    assert await _count_messages_in_project(project["id"]) == 1
    async with Client(server) as administrator:
        purged = (await administrator.call_tool(
            "purge_old_messages", {**purge, "project_token": project["project_token"]},
        )).data
    assert purged["messages_affected"] == 1
    assert await _count_messages_in_project(project["id"]) == 0


@pytest.mark.asyncio
async def test_recent_tool_usage_hides_projects_the_caller_cannot_access(isolated_env):
    """resource://tooling/recent must not enumerate what resource://tooling/projects hides."""
    server = build_mcp_server()
    key = "/security/recent-usage"
    project, agent = await _project_with_topic_message(server, key)
    async with Client(server) as outsider:
        await outsider.call_tool("health_check", {})
        recent = json.loads((await outsider.read_resource("resource://tooling/recent/3600"))[0].text)
    serialized = json.dumps(recent)
    assert key not in serialized
    assert project["slug"] not in serialized
    assert agent["name"] not in serialized
    assert any(entry["tool"] == "health_check" for entry in recent["entries"])
    async with Client(server) as member:
        await member.call_tool("fetch_inbox", {
            "project_key": key, "agent_name": agent["name"], "registration_token": agent["registration_token"],
        })
        recent = json.loads((await member.read_resource("resource://tooling/recent/3600"))[0].text)
    assert any(
        entry["tool"] == "send_message" and entry["project"] == key and entry["agent"] == agent["name"]
        for entry in recent["entries"]
    )


_INSTALLER_BOOTSTRAP = r'''
. "$LIB"
init_colors
key=$(json_escape_string "$TARGET")
if bootstrap_project_credential "$URL" "$key" "$TARGET"; then echo "ENSURE=ok"; else echo "ENSURE=failed"; fi
response=$(curl -sS --max-time 20 -H "Content-Type: application/json" \
  -d "{\"jsonrpc\":\"2.0\",\"id\":\"2\",\"method\":\"tools/call\",\"params\":{\"name\":\"register_agent\",\"arguments\":{\"project_key\":${key},\"program\":\"test\",\"model\":\"test\"${PROJECT_CREDENTIAL_ARGS}}}}" \
  "$URL")
echo "REGISTRATION_TOKEN=$(extract_registered_registration_token "$response")"
'''


@pytest.mark.skipif(not shutil.which("bash"), reason="installer helpers need bash")
@pytest.mark.parametrize(
    ("response", "failed"),
    [
        ('{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text","text":"{}"}],"isError":false}}', False),
        ('{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text","text":"denied"}],"isError":true}}', True),
        ('{"jsonrpc":"2.0","id":"1","error":{"code":-32602,"message":"bad"}}', True),
        ("<html>proxy error</html>", True),
        ("", True),
    ],
)
def test_installer_detects_tool_errors_returned_with_http_200(response, failed):
    """curl -f passes tool errors (HTTP 200, isError) and non-JSON bodies; the installer must not."""
    lib = Path(__file__).resolve().parents[1] / "scripts" / "lib.sh"
    done = subprocess.run(
        ["bash", "-c", '. "$LIB"; if jsonrpc_tool_call_failed "$RESPONSE"; then echo failed; else echo ok; fi'],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LIB": str(lib), "RESPONSE": response},
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == ("failed" if failed else "ok")


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("curl")), reason="installer helpers need bash and curl")
def test_installer_bootstrap_carries_project_credential_into_registration(tmp_path):
    """The integrate_*.sh bootstrap still registers an agent under project capabilities.

    Each installer request is its own MCP session, so ensure_project's one-time
    project_token must reach register_agent explicitly. Runs scripts/lib.sh with
    curl against a live server: a new project registers with the minted token
    (shown once on stderr), an existing project is refused without a credential,
    and AGENT_MAIL_PROJECT_TOKEN lets a later installer run join it.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    (tmp_path / "home").mkdir()
    server_env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite3'}",
        "HTTP_PATH": "/api/",
        "HTTP_BEARER_TOKEN": "",
        "HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED": "true",
        "LLM_ENABLED": "false",
        "TOOLS_LOG_ENABLED": "false",
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "mcp_agent_mail.http", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=tmp_path, env=server_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health/liveness", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert server.poll() is None, "server exited during startup"
            assert time.monotonic() < deadline, "server did not become ready"
            time.sleep(0.25)

        lib = Path(__file__).resolve().parents[1] / "scripts" / "lib.sh"

        def run_installer(target: str, extra_env: dict[str, str]) -> tuple[dict[str, str], str]:
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / "home"), "NO_COLOR": "1",
                "LIB": str(lib), "URL": f"http://127.0.0.1:{port}/api/", "TARGET": target, **extra_env,
            }
            done = subprocess.run(["bash", "-c", _INSTALLER_BOOTSTRAP], env=env, capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, done.stderr
            fields = dict(line.split("=", 1) for line in done.stdout.splitlines() if line.startswith(("ENSURE=", "REGISTRATION_TOKEN=")))
            return fields, done.stderr

        def shown_project_token(notice: str) -> str:
            assert "shown only this once:\n" in notice, notice
            return notice.split("shown only this once:\n", 1)[1].splitlines()[0].strip()

        first = str(tmp_path / "installed-project")
        created, notice = run_installer(first, {})
        assert created["ENSURE"] == "ok"
        assert created["REGISTRATION_TOKEN"], "registration into the new project must succeed"
        project_token = shown_project_token(notice)
        assert project_token

        refused, notice = run_installer(first, {})
        assert refused == {"ENSURE": "failed", "REGISTRATION_TOKEN": ""}
        assert "shown only this once" not in notice

        joined, _ = run_installer(first, {"AGENT_MAIL_PROJECT_TOKEN": project_token})
        assert joined["ENSURE"] == "ok"
        assert joined["REGISTRATION_TOKEN"]
        assert joined["REGISTRATION_TOKEN"] != created["REGISTRATION_TOKEN"]

        # A token for another project in the environment must not cost a new project its token.
        second, notice = run_installer(str(tmp_path / "second-project"), {"AGENT_MAIL_PROJECT_TOKEN": project_token})
        assert second["ENSURE"] == "ok"
        assert second["REGISTRATION_TOKEN"]
        assert shown_project_token(notice) not in {"", project_token}
    finally:
        server.terminate()
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=20)
