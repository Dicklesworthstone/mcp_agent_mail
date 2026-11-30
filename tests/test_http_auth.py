"""HTTP Authentication Tests.

Comprehensive tests for HTTP authentication mechanisms:
1. Bearer token authentication
2. JWT authentication with HMAC secret
3. JWT authentication with JWKS URL
4. RBAC role enforcement
5. Localhost bypass behavior
6. OAuth metadata endpoints

Reference: mcp_agent_mail-w51
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import pytest
from authlib.jose import jwt
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware

from mcp_agent_mail import config as _config
from mcp_agent_mail.app import build_mcp_server
from mcp_agent_mail.db import ensure_schema, get_engine, get_session
from mcp_agent_mail.http import build_http_app
from mcp_agent_mail.models import Agent, Message, MessageRecipient, Project
from mcp_agent_mail.storage import ensure_archive, write_message_bundle


def _rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
    """Create a JSON-RPC 2.0 request payload."""
    return {"jsonrpc": "2.0", "id": "1", "method": method, "params": params}


def _make_fake_jwt(claims: dict[str, Any], alg: str = "HS256") -> str:
    """Create a fake JWT for testing (not cryptographically valid)."""
    header = {"alg": alg, "typ": "JWT"}
    header_b64 = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
    payload_b64 = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    sig_b64 = base64.urlsafe_b64encode(b"fake_signature").decode().rstrip("=")
    return f"{header_b64}.{payload_b64}.{sig_b64}"


# =============================================================================
# Test: Bearer Token Authentication
# =============================================================================


class TestBearerTokenAuth:
    """Test simple bearer token authentication."""

    @pytest.mark.asyncio
    async def test_unauthorized_without_token(self, isolated_env, monkeypatch):
        """Request without bearer token returns 401."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_authorized_with_correct_token(self, isolated_env, monkeypatch):
        """Request with correct bearer token succeeds."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "my-secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer my-secret-token"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_unauthorized_with_wrong_token(self, isolated_env, monkeypatch):
        """Request with incorrect bearer token returns 401."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "correct-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer wrong-token"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_unauthorized_with_malformed_auth_header(self, isolated_env, monkeypatch):
        """Request with malformed Authorization header returns 401."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Missing "Bearer " prefix
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "secret-token"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_no_auth_required_without_bearer_token_config(self, isolated_env, monkeypatch):
        """Without bearer token configured, requests are allowed."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "true")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 200


# =============================================================================
# Test: Localhost Bypass
# =============================================================================


class TestLocalhostBypass:
    """Test localhost authentication bypass behavior."""

    @pytest.mark.asyncio
    async def test_localhost_bypass_enabled(self, isolated_env, monkeypatch):
        """With localhost bypass enabled, no auth required for localhost."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "true")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Should succeed without Authorization header (localhost)
            response = await client.post(
                settings.http.path,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_localhost_bypass_disabled(self, isolated_env, monkeypatch):
        """With localhost bypass disabled, auth required even for localhost."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Should fail without Authorization header
            response = await client.post(
                settings.http.path,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_ipv4_mapped_ipv6_localhost_bypass_allows_write_tools(
        self, isolated_env, monkeypatch, tmp_path
    ):
        """IPv4-mapped localhost addresses should get the same write bypass as 127.0.0.1."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "true")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app, client=("::ffff:127.0.0.1", 12345))
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                json=_rpc(
                    "tools/call",
                    {"name": "ensure_project", "arguments": {"human_key": str(tmp_path / "localhost-project")}},
                ),
            )
            assert response.status_code == 200


# =============================================================================
# Test: CORS Preflight Bypass
# =============================================================================


class TestCORSPreflightBypass:
    """Test that CORS preflight requests bypass authentication."""

    @pytest.mark.asyncio
    async def test_options_request_bypasses_auth(self, isolated_env, monkeypatch):
        """OPTIONS request should not require authentication."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        monkeypatch.setenv("HTTP_CORS_ENABLED", "true")
        monkeypatch.setenv("HTTP_CORS_ORIGINS", "*")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.options(
                settings.http.path,
                headers={
                    "Origin": "http://example.com",
                    "Access-Control-Request-Method": "POST",
                },
            )
            assert response.status_code in (200, 204)


# =============================================================================
# Test: Health Endpoint Bypass
# =============================================================================


class TestHealthEndpointBypass:
    """Test that health endpoints bypass authentication."""

    @pytest.mark.asyncio
    async def test_liveness_bypasses_auth(self, isolated_env, monkeypatch):
        """Liveness endpoint does not require authentication."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health/liveness")
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_readiness_bypasses_auth(self, isolated_env, monkeypatch):
        """Readiness endpoint does not require authentication."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "secret-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health/readiness")
            # May be 200 or 503 depending on DB state, but not 401
            assert response.status_code != 401


# =============================================================================
# Test: RBAC Role Enforcement
# =============================================================================


class TestRBACEnforcement:
    """Test RBAC (Role-Based Access Control) enforcement."""

    @pytest.mark.asyncio
    async def test_reader_role_can_read_resources(self, isolated_env, monkeypatch):
        """Reader role can access resources."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "reader-token")
        monkeypatch.setenv("HTTP_RBAC_ENABLED", "true")
        monkeypatch.setenv("HTTP_RBAC_READER_ROLES", "reader")
        monkeypatch.setenv("HTTP_RBAC_WRITER_ROLES", "writer")
        monkeypatch.setenv("HTTP_RBAC_DEFAULT_ROLE", "reader")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer reader-token"},
                json=_rpc("resources/list", {}),
            )
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_rbac_readonly_tools_accessible_to_readers(self, isolated_env, monkeypatch):
        """Read-only tools are accessible to readers."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "test-token")
        monkeypatch.setenv("HTTP_RBAC_ENABLED", "true")
        monkeypatch.setenv("HTTP_RBAC_READER_ROLES", "reader")
        monkeypatch.setenv("HTTP_RBAC_WRITER_ROLES", "writer")
        monkeypatch.setenv("HTTP_RBAC_DEFAULT_ROLE", "reader")
        monkeypatch.setenv("HTTP_RBAC_READONLY_TOOLS", "health_check,fetch_inbox")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer test-token"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            # health_check is read-only, should be allowed
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_reader_blocked_from_write_tools(self, isolated_env, monkeypatch):
        """Reader role is blocked from write tools."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "test-token")
        monkeypatch.setenv("HTTP_RBAC_ENABLED", "true")
        monkeypatch.setenv("HTTP_RBAC_READER_ROLES", "reader")
        monkeypatch.setenv("HTTP_RBAC_WRITER_ROLES", "writer")
        monkeypatch.setenv("HTTP_RBAC_DEFAULT_ROLE", "reader")
        monkeypatch.setenv("HTTP_RBAC_READONLY_TOOLS", "health_check")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer test-token"},
                json=_rpc("tools/call", {"name": "ensure_project", "arguments": {"human_key": "/test"}}),
            )
            # ensure_project is NOT read-only, should be blocked for readers
            assert response.status_code == 403


# =============================================================================
# Test: OAuth Metadata Endpoints
# =============================================================================


class TestOAuthMetadataEndpoints:
    """Test OAuth metadata endpoint responses."""

    @pytest.mark.asyncio
    async def test_oauth_metadata_root_returns_404(self, isolated_env):
        """OAuth metadata endpoint returns 404 so clients skip OAuth discovery."""
        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/.well-known/oauth-authorization-server")
            assert response.status_code == 404
            data = response.json()
            assert data.get("mcp_oauth") is False

    @pytest.mark.asyncio
    async def test_oauth_metadata_mcp_returns_404(self, isolated_env):
        """OAuth metadata MCP endpoint returns 404 so clients skip OAuth discovery."""
        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/.well-known/oauth-authorization-server/mcp")
            assert response.status_code == 404
            data = response.json()
            assert data.get("mcp_oauth") is False

    @pytest.mark.asyncio
    async def test_oauth_metadata_prefixed_mount_returns_404(self, isolated_env):
        """Mounted transport paths should not expose accidental OAuth metadata."""
        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/.well-known/oauth-authorization-server")
            assert response.status_code == 404
            data = response.json()
            assert data.get("mcp_oauth") is False

    @pytest.mark.asyncio
    async def test_oauth_metadata_suffix_probe_returns_404(self, isolated_env):
        """Codex-style suffix probes should also terminate OAuth discovery cleanly."""
        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/.well-known/oauth-authorization-server/api")
            assert response.status_code == 404
            data = response.json()
            assert data.get("mcp_oauth") is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "/api/.well-known/oauth-authorization-server/",
            "/api/.well-known/oauth-authorization-server/mcp/",
            "/mcp/.well-known/oauth-authorization-server/",
            "/mcp/.well-known/oauth-authorization-server/mcp/",
        ],
    )
    async def test_oauth_metadata_prefixed_trailing_slash_paths_return_404(
        self, isolated_env, path: str
    ):
        """Mounted trailing-slash probe paths should not fall through into the MCP transport."""
        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await asyncio.wait_for(client.get(path), timeout=1.0)
            assert response.status_code == 404
            data = response.json()
            assert data.get("mcp_oauth") is False


# =============================================================================
# Test: JWT Helper Functions
# =============================================================================


class TestJWTHelpers:
    """Test JWT-related helper functions."""

    def test_decode_jwt_header_segment_valid(self):
        """_decode_jwt_header_segment correctly decodes valid JWT header."""
        from mcp_agent_mail.http import _decode_jwt_header_segment

        # Create a valid JWT header segment
        header = {"alg": "HS256", "typ": "JWT"}
        header_b64 = base64.urlsafe_b64encode(json.dumps(header).encode()).decode().rstrip("=")
        token = f"{header_b64}.payload.signature"

        result = _decode_jwt_header_segment(token)
        assert result is not None
        assert result.get("alg") == "HS256"
        assert result.get("typ") == "JWT"

    def test_decode_jwt_header_segment_invalid(self):
        """_decode_jwt_header_segment returns None for invalid JWT."""
        from mcp_agent_mail.http import _decode_jwt_header_segment

        result = _decode_jwt_header_segment("not-a-jwt")
        assert result is None

    def test_decode_jwt_header_segment_empty(self):
        """_decode_jwt_header_segment returns None for empty string."""
        from mcp_agent_mail.http import _decode_jwt_header_segment

        result = _decode_jwt_header_segment("")
        assert result is None


# =============================================================================
# Test: Authorization Header Handling
# =============================================================================


class TestAuthorizationHeaderHandling:
    """Test various Authorization header formats."""

    @pytest.mark.asyncio
    async def test_bearer_prefix_required(self, isolated_env, monkeypatch):
        """Authorization header must start with 'Bearer '."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "token123")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Basic auth format (should fail)
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Basic dXNlcjpwYXNz"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_bearer_case_sensitive(self, isolated_env, monkeypatch):
        """Bearer token comparison is exact."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "MyToken123")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Different case should fail
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer mytoken123"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401

            # Correct case should succeed
            response = await client.post(
                settings.http.path,
                headers={"Authorization": "Bearer MyToken123"},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_empty_authorization_header(self, isolated_env, monkeypatch):
        """Empty Authorization header returns 401."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "token123")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                settings.http.path,
                headers={"Authorization": ""},
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert response.status_code == 401


# =============================================================================
# Test: Rate Limiting Integration
# =============================================================================


class TestRateLimitingIntegration:
    """Test rate limiting with authentication."""

    @pytest.mark.asyncio
    async def test_rate_limit_applies_after_auth(self, isolated_env, monkeypatch):
        """Rate limiting is enforced after successful authentication."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "test-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        monkeypatch.setenv("HTTP_RATE_LIMIT_ENABLED", "true")
        monkeypatch.setenv("HTTP_RATE_LIMIT_TOOLS_PER_MINUTE", "2")
        monkeypatch.setenv("HTTP_RATE_LIMIT_TOOLS_BURST", "2")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Authorization": "Bearer test-token"}

            # First two requests succeed (burst=2)
            r1 = await client.post(
                settings.http.path,
                headers=headers,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert r1.status_code == 200

            r2 = await client.post(
                settings.http.path,
                headers=headers,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert r2.status_code == 200

            # Third request hits rate limit
            r3 = await client.post(
                settings.http.path,
                headers=headers,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert r3.status_code == 429

    @pytest.mark.asyncio
    async def test_rate_limit_returns_429_response(self, isolated_env, monkeypatch):
        """Rate limit exceeded returns proper 429 response."""
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "test-token")
        monkeypatch.setenv("HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED", "false")
        monkeypatch.setenv("HTTP_RATE_LIMIT_ENABLED", "true")
        monkeypatch.setenv("HTTP_RATE_LIMIT_TOOLS_PER_MINUTE", "1")
        monkeypatch.setenv("HTTP_RATE_LIMIT_TOOLS_BURST", "1")
        with contextlib.suppress(Exception):
            _config.clear_settings_cache()

        settings = _config.get_settings()
        server = build_mcp_server()
        app = build_http_app(settings, server)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Authorization": "Bearer test-token"}

            # First request consumes the burst
            await client.post(
                settings.http.path,
                headers=headers,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )

            # Second request hits rate limit
            r = await client.post(
                settings.http.path,
                headers=headers,
                json=_rpc("tools/call", {"name": "health_check", "arguments": {}}),
            )
            assert r.status_code == 429
            data = r.json()
            assert data.get("detail") == "Rate limit exceeded"


@pytest.fixture
async def mail_security_data(isolated_env, monkeypatch):
    """Real database and archive records for the web authorization boundary."""
    for key, value in {
        "HTTP_BEARER_TOKEN": "", "HTTP_JWT_ENABLED": "false", "HTTP_RBAC_ENABLED": "true",
        "HTTP_RBAC_DEFAULT_ROLE": "reader", "HTTP_RATE_LIMIT_ENABLED": "false",
        "HTTP_ALLOW_LOCALHOST_UNAUTHENTICATED": "true",
    }.items():
        monkeypatch.setenv(key, value)
    _config.clear_settings_cache()
    await ensure_schema()
    settings = _config.get_settings()
    data: dict[str, dict[str, Any]] = {}
    for slug in ("mail-victim", "mail-other"):
        project_token, agent_token = f"project-secret-{slug}", f"agent-secret-{slug}"
        async with get_session() as session:
            project = Project(
                slug=slug, human_key=f"/tmp/{slug}",
                admin_token_hash=hashlib.sha256(project_token.encode()).hexdigest(),
            )
            session.add(project)
            await session.flush()
            assert project.id is not None
            agent = Agent(
                project_id=project.id, name="BlueLake", program="pytest", model="test",
                registration_token=agent_token,
            )
            session.add(agent)
            await session.flush()
            assert agent.id is not None
            message = Message(
                project_id=project.id, sender_id=agent.id, subject=f"Private {slug}",
                body_md=f"CONFIDENTIAL BODY {slug}", created_ts=datetime(2026, 11, 29, 12),
            )
            session.add(message)
            await session.flush()
            assert message.id is not None
            session.add(MessageRecipient(message_id=message.id, agent_id=agent.id, kind="to"))
            await session.commit()
            entry = {
                "project_id": project.id, "agent_id": agent.id, "message_id": message.id,
                "project_token": project_token, "agent_token": agent_token,
            }
        archive = await ensure_archive(settings, slug)
        await write_message_bundle(
            archive,
            message={"id": entry["message_id"], "subject": f"Private {slug}", "created": "2026-11-29T12:00:00"},
            body_md=f"CONFIDENTIAL BODY {slug}", sender="BlueLake", recipients=["BlueLake"],
        )
        message_file = next(archive.root.glob("messages/**/*.md"))
        entry["file_path"] = message_file.relative_to(archive.root).as_posix()
        entry["file"] = message_file
        data[slug] = entry
    return data


def _mail_mutations(data: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    victim = data["mail-victim"]
    return [
        ("/mail/api/delete-messages", {"message_ids": [victim["message_id"]]}),
        ("/mail/api/retire-agent", {"agent_id": victim["agent_id"]}),
        ("/mail/api/unretire-agent", {"agent_id": victim["agent_id"]}),
        ("/mail/api/archive-project", {"project_id": victim["project_id"]}),
        ("/mail/api/unarchive-project", {"project_id": victim["project_id"]}),
        ("/mail/mail-victim/overseer/send", {"recipients": ["BlueLake"], "subject": "Injected", "body_md": "Do this"}),
        ("/mail/mail-victim/inbox/BlueLake/mark-read", {"message_ids": [victim["message_id"]]}),
        ("/mail/mail-victim/inbox/BlueLake/mark-all-read", {}),
        ("/mail/mail-victim/inbox/BlueLake/delete-messages", {"message_ids": [victim["message_id"]]}),
        (f"/mail/api/projects/{victim['project_id']}/siblings/{data['mail-other']['project_id']}", {"action": "confirm"}),
    ]


async def _assert_mail_unchanged(data: dict[str, dict[str, Any]]) -> None:
    async with get_session() as session:
        assert (await session.execute(text("SELECT COUNT(*) FROM messages"))).scalar_one() == 2
        assert (await session.execute(text("SELECT COUNT(*) FROM agents"))).scalar_one() == 2
        for entry in data.values():
            project = await session.get(Project, entry["project_id"])
            agent = await session.get(Agent, entry["agent_id"])
            recipient = await session.get(MessageRecipient, (entry["message_id"], entry["agent_id"]))
            assert project is not None and project.archived_at is None
            assert agent is not None and agent.retired_at is None
            assert recipient is not None and recipient.read_ts is None
            assert entry["file"].is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_host", ["127.0.0.1", "203.0.113.10"])
@pytest.mark.parametrize("rbac_enabled", ["true", "false"])
async def test_mail_anonymous_access_fails_closed(mail_security_data, monkeypatch, client_host, rbac_enabled):
    """The /mail surface stays protected even without transport auth or RBAC (#284/#285)."""
    monkeypatch.setenv("HTTP_RBAC_ENABLED", rbac_enabled)
    monkeypatch.setenv("HTTP_RBAC_DEFAULT_ROLE", "writer")
    _config.clear_settings_cache()
    app = build_http_app(_config.get_settings())
    victim = mail_security_data["mail-victim"]
    transport = ASGITransport(app=app, client=(client_host, 12345))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for path, body in _mail_mutations(mail_security_data):
            # JSON-RPC-looking input cannot downgrade a UI mutation to a read.
            response = await client.post(path, json={**body, "method": "resources/read", "params": {}})
            assert response.status_code == 401, (path, response.text)
        for path in (
            "/mail", "/mail/projects", "/mail/api/unified-inbox", "/mail/unified-inbox",
            "/mail/mail-victim", "/mail/mail-victim/search?q=CONFIDENTIAL",
            "/mail/mail-victim/inbox/BlueLake", f"/mail/mail-victim/message/{victim['message_id']}",
            "/mail/archive/activity", "/mail/archive/commit/HEAD", "/mail/api/locks",
            "/mail/archive/browser?project=mail-victim", "/mail/api/projects/mail-victim/agents",
            "/mail/archive/time-travel/snapshot?project=mail-victim&agent=BlueLake&timestamp=2026-11-29T12:00",
            f"/mail/archive/browser/mail-victim/file?path={victim['file_path']}",
            f"/mail/archive/browser/mail-victim/download?path={victim['file_path']}",
        ):
            response = await client.get(path)
            assert response.status_code == 401, (path, response.text)
            assert "CONFIDENTIAL" not in response.text
        for header in ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "forwarded", "x-real-ip"):
            response = await client.post(
                "/mail/api/archive-project", json={"project_id": victim["project_id"]},
                headers={header: "127.0.0.1", "Authorization": "Bearer arbitrary"},
            )
            assert response.status_code == 401
        assert (await client.get("/health/liveness")).status_code == 200
    await _assert_mail_unchanged(mail_security_data)


@pytest.mark.asyncio
async def test_mail_member_cannot_administer_or_read_other_projects(mail_security_data):
    app = build_http_app(_config.get_settings())
    victim, other = mail_security_data["mail-victim"], mail_security_data["mail-other"]
    headers = {"X-Agent-Mail-Agent-Token": victim["agent_token"]}
    transport = ASGITransport(app=app, client=("203.0.113.10", 12345))
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
        for suffix in ("file", "download"):
            response = await client.get(f"/mail/archive/browser/mail-victim/{suffix}", params={"path": victim["file_path"]})
            assert response.status_code == 200 and "CONFIDENTIAL BODY mail-victim" in response.text
            assert response.headers["cache-control"] == "private, no-store"
            response = await client.get(f"/mail/archive/browser/mail-other/{suffix}", params={"path": other["file_path"]})
            assert response.status_code == 403 and "CONFIDENTIAL" not in response.text
        for path, body in _mail_mutations(mail_security_data):
            response = await client.post(path, json=body)
            assert response.status_code == 403, (path, response.text)
        for path in (
            "/mail", "/mail/api/unified-inbox", "/mail/archive/commit/HEAD",
            "/mail/mail-other", f"/mail/mail-other/message/{other['message_id']}",
            "/mail/mail-other/inbox/BlueLake", "/mail/mail-other/search?q=CONFIDENTIAL",
            "/mail/archive/browser?project=mail-other", "/mail/api/projects/mail-other/agents",
            "/mail/archive/time-travel/snapshot?project=mail-other&agent=BlueLake&timestamp=2026-11-29T12:00",
        ):
            response = await client.get(path)
            assert response.status_code == 403, (path, response.text)
    await _assert_mail_unchanged(mail_security_data)


@pytest.mark.asyncio
async def test_mail_project_admin_token_is_scoped_and_permits_mutations(mail_security_data):
    app = build_http_app(_config.get_settings())
    victim, other = mail_security_data["mail-victim"], mail_security_data["mail-other"]
    headers = {"X-Agent-Mail-Project-Token": victim["project_token"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        for action, key in (
            ("archive-project", "project_id"), ("unarchive-project", "project_id"),
            ("retire-agent", "agent_id"), ("unretire-agent", "agent_id"),
        ):
            assert (await client.post(f"/mail/api/{action}", json={key: other[key]})).status_code == 403
            response = await client.post(f"/mail/api/{action}", json={key: victim[key]})
            assert response.status_code == 200, response.text
        response = await client.post(
            "/mail/mail-victim/overseer/send",
            json={"recipients": ["BlueLake"], "subject": "Authorized instruction", "body_md": "Proceed."},
        )
        assert response.status_code == 200 and response.json()["success"]
        assert (await client.get("/mail/api/unified-inbox")).status_code == 403
    async with get_session() as session:
        assert (await session.execute(text("SELECT COUNT(*) FROM messages WHERE project_id=:pid"), {"pid": victim["project_id"]})).scalar_one() == 2
        project = await session.get(Project, other["project_id"])
        agent = await session.get(Agent, other["agent_id"])
        assert project is not None and project.archived_at is None
        assert agent is not None and agent.retired_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/mail/api/delete-messages", "/mail/mail-victim/inbox/BlueLake/delete-messages"])
async def test_mail_delete_preserves_foreign_projects(mail_security_data, endpoint):
    app = build_http_app(_config.get_settings())
    victim, other = mail_security_data["mail-victim"], mail_security_data["mail-other"]
    headers = {"X-Agent-Mail-Project-Token": victim["project_token"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as client:
        response = await client.post(endpoint, json={"message_ids": [victim["message_id"], other["message_id"]]})
        if endpoint == "/mail/api/delete-messages":
            # Global deletion must authorize every project before deleting any.
            assert response.status_code == 403
            await _assert_mail_unchanged(mail_security_data)
            response = await client.post(endpoint, json={"message_ids": [victim["message_id"]]})
        assert response.status_code == 200 and response.json()["deleted_count"] == 1
    async with get_session() as session:
        assert await session.get(Message, victim["message_id"]) is None
        assert await session.get(Message, other["message_id"]) is not None
        # The scoped route used to remove recipients for foreign IDs even though
        # it correctly restricted the primary message deletion by project.
        assert await session.get(MessageRecipient, (other["message_id"], other["agent_id"])) is not None
    assert other["file"].is_file()


def _configure_web_transport(monkeypatch, *, mode: str, role: str) -> dict[str, str]:
    monkeypatch.setenv("HTTP_RBAC_DEFAULT_ROLE", role)
    if mode == "static":
        monkeypatch.setenv("HTTP_BEARER_TOKEN", "transport-secret")
        token = "transport-secret"
    else:
        monkeypatch.setenv("HTTP_JWT_ENABLED", "true")
        monkeypatch.setenv("HTTP_JWT_SECRET", "test-signing-secret-longer-than-32-bytes")
        monkeypatch.setenv("HTTP_JWT_ALGORITHMS", "HS256")
        token = jwt.encode(
            {"alg": "HS256"}, {"sub": "test-principal", "role": role},
            "test-signing-secret-longer-than-32-bytes",
        ).decode()
    _config.clear_settings_cache()
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["static", "jwt"])
@pytest.mark.parametrize("role", ["reader", "writer"])
async def test_mail_transport_role_does_not_replace_project_authorization(mail_security_data, monkeypatch, auth_mode, role):
    monkeypatch.setenv("HTTP_RBAC_ENABLED", "false")  # UI role/object checks remain mandatory.
    auth = _configure_web_transport(monkeypatch, mode=auth_mode, role=role)
    app = build_http_app(_config.get_settings())
    victim = mail_security_data["mail-victim"]
    project = {"X-Agent-Mail-Project-Token": victim["project_token"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/mail/api/archive-project", headers=project, json={"project_id": victim["project_id"]})).status_code == 401
        assert (await client.post("/mail/api/archive-project", headers=auth, json={"project_id": victim["project_id"]})).status_code == 403
        assert (await client.get("/mail/api/unified-inbox", headers={**auth, **project})).status_code == 403
        response = await client.get(
            "/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]},
            headers={**auth, "X-Agent-Mail-Agent-Token": victim["agent_token"]},
        )
        assert response.status_code == 200
        response = await client.post(
            "/mail/api/archive-project", headers={**auth, **project},
            json={"project_id": victim["project_id"], "method": "tools/call", "params": {"name": "health_check"}},
        )
        assert response.status_code == (200 if role == "writer" else 403)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["static", "jwt"])
async def test_mail_explicit_operator_can_use_global_views(mail_security_data, monkeypatch, auth_mode):
    auth = _configure_web_transport(monkeypatch, mode=auth_mode, role="admin")
    app = build_http_app(_config.get_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/mail/api/unified-inbox")).status_code == 401
        response = await client.get("/mail/api/unified-inbox", headers=auth)
        assert response.status_code == 200 and "CONFIDENTIAL BODY mail-victim" in response.text
        assert "CONFIDENTIAL BODY mail-other" in response.text
        response = await client.post(
            "/mail/api/archive-project", headers=auth,
            json={"project_id": mail_security_data["mail-victim"]["project_id"]},
        )
        assert response.status_code == 200
        # The verified principal must also survive the mounted MCP transport;
        # an HTTP success containing a tool error would not prove authorization.
        response = await client.post(
            _config.get_settings().http.path, headers=auth,
            json=_rpc("tools/call", {"name": "unarchive_project", "arguments": {"project_key": "/tmp/mail-victim"}}),
        )
        assert response.status_code == 200, response.text
        assert not response.json()["result"].get("isError", False), response.text
    async with get_session() as session:
        project = await session.get(Project, mail_security_data["mail-victim"]["project_id"])
        assert project is not None and project.archived_at is None


@pytest.mark.asyncio
async def test_mail_browser_mutations_reject_cross_origin_credentials(mail_security_data):
    app = build_http_app(_config.get_settings())
    victim = mail_security_data["mail-victim"]
    credentials = {"X-Agent-Mail-Project-Token": victim["project_token"]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for browser_headers in (
            {"Origin": "https://attacker.example"}, {"Origin": "null"},
            {"Origin": "http://test.attacker.example"}, {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"}, {"Origin": "http://test:invalid"},
        ):
            response = await client.post(
                "/mail/api/archive-project", headers={**credentials, **browser_headers},
                json={"project_id": victim["project_id"]},
            )
            assert response.status_code == 403
        await _assert_mail_unchanged(mail_security_data)
        response = await client.post(
            "/mail/api/archive-project", headers={**credentials, "Origin": "http://test", "Sec-Fetch-Site": "same-origin"},
            json={"project_id": victim["project_id"]},
        )
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_mail_retired_members_and_query_tokens_cannot_read_archives(mail_security_data):
    victim = mail_security_data["mail-victim"]
    async with get_session() as session:
        agent = await session.get(Agent, victim["agent_id"])
        assert agent is not None
        agent.retired_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(agent)
        await session.commit()
    app = build_http_app(_config.get_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]},
            headers={"X-Agent-Mail-Agent-Token": victim["agent_token"]},
        )
        assert response.status_code == 403
        response = await client.get(
            "/mail/archive/browser/mail-victim/file",
            params={"path": victim["file_path"], "project_token": victim["project_token"], "agent_token": victim["agent_token"]},
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_mail_bulk_delete_cannot_capture_a_future_foreign_message(mail_security_data):
    """Insert a real foreign message between authorization and the handler's query."""
    victim, other = mail_security_data["mail-victim"], mail_security_data["mail-other"]
    guessed_id = max(victim["message_id"], other["message_id"]) + 1

    class ConcurrentDelivery(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            async with get_session() as session:
                session.add(Message(
                    id=guessed_id, project_id=other["project_id"], sender_id=other["agent_id"],
                    subject="Concurrent private delivery", body_md="Keep this foreign message",
                ))
                session.add(MessageRecipient(message_id=guessed_id, agent_id=other["agent_id"], kind="to"))
                await session.commit()
            return await call_next(request)

    app = build_http_app(_config.get_settings())
    # Last middleware is innermost: actual authorization runs before the insert,
    # then the unmodified route executes against the changed database.
    app.user_middleware.append(Middleware(ConcurrentDelivery))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/mail/api/delete-messages", headers={"X-Agent-Mail-Project-Token": victim["project_token"]},
            json={"message_ids": [victim["message_id"], guessed_id]},
        )
        assert response.status_code == 200 and response.json()["deleted_count"] == 1
    async with get_session() as session:
        assert await session.get(Message, guessed_id) is not None
        assert await session.get(MessageRecipient, (guessed_id, other["agent_id"])) is not None
        assert await session.get(Message, victim["message_id"]) is None


@pytest.mark.asyncio
async def test_mail_writes_recheck_live_project_capability(mail_security_data):
    victim = mail_security_data["mail-victim"]
    initial_digest = hashlib.sha256(victim["project_token"].encode()).hexdigest()

    class ConcurrentRevocation(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            async with get_session() as session:
                await session.execute(
                    text("UPDATE projects SET admin_token_hash=:hash WHERE id=:pid"),
                    {"hash": hashlib.sha256(b"rotated-project-token").hexdigest(), "pid": victim["project_id"]},
                )
                await session.commit()
            return await call_next(request)

    app = build_http_app(_config.get_settings())
    app.user_middleware.append(Middleware(ConcurrentRevocation))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path, body in _mail_mutations(mail_security_data):
            async with get_session() as session:
                await session.execute(text("UPDATE projects SET admin_token_hash=:hash WHERE id=:pid"), {"hash": initial_digest, "pid": victim["project_id"]})
                await session.commit()
            response = await client.post(path, json=body, headers={"X-Agent-Mail-Project-Token": victim["project_token"]})
            assert response.status_code in {200, 403}, (path, response.text)
            await _assert_mail_unchanged(mail_security_data)


@pytest.mark.asyncio
async def test_mail_ambiguous_project_identifiers_and_duplicate_headers_fail_closed(mail_security_data):
    victim, other = mail_security_data["mail-victim"], mail_security_data["mail-other"]
    async with get_session() as session:
        await session.execute(text("UPDATE projects SET human_key='mail-victim' WHERE id=:pid"), {"pid": other["project_id"]})
        await session.commit()
    app = build_http_app(_config.get_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        own_headers = {"X-Agent-Mail-Agent-Token": victim["agent_token"]}
        assert (await client.get("/mail/mail-victim", headers=own_headers)).status_code == 403
        # Archive access resolves only literal slugs, never the conflicting human_key.
        response = await client.get("/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]}, headers=own_headers)
        assert response.status_code == 200
        response = await client.get(
            "/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]},
            headers={"X-Agent-Mail-Agent-Token": other["agent_token"]},
        )
        assert response.status_code == 403
        response = await client.get(
            "/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]},
            headers=[("X-Agent-Mail-Agent-Token", victim["agent_token"]), ("X-Agent-Mail-Agent-Token", "wrong")],
        )
        assert response.status_code == 401


@pytest.mark.asyncio
async def test_mail_jwt_missing_admin_claim_is_not_operator(mail_security_data, monkeypatch):
    _configure_web_transport(monkeypatch, mode="jwt", role="admin")
    token = jwt.encode({"alg": "HS256"}, {"sub": "no-role"}, "test-signing-secret-longer-than-32-bytes").decode()
    app = build_http_app(_config.get_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/mail/api/unified-inbox", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["/prefix", "/health/proxy"])
async def test_mail_mounted_application_preserves_authorization(mail_security_data, prefix):
    """Mount prefixes must not change route classification or trigger the health exemption."""
    app = FastAPI()
    app.mount(prefix, build_http_app(_config.get_settings()))
    victim = mail_security_data["mail-victim"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{prefix}/mail/api/unified-inbox")
        assert response.status_code == 401
        response = await client.post(
            f"{prefix}/mail/api/archive-project", json={"project_id": victim["project_id"]},
        )
        assert response.status_code == 401
        response = await client.get(
            f"{prefix}/mail/archive/browser/mail-victim/file", params={"path": victim["file_path"]},
            headers={"X-Agent-Mail-Agent-Token": victim["agent_token"]},
        )
        assert response.status_code == 200 and "CONFIDENTIAL BODY mail-victim" in response.text
        response = await client.post(
            f"{prefix}/mail/api/archive-project", json={"project_id": victim["project_id"]},
            headers={"X-Agent-Mail-Agent-Token": victim["agent_token"]},
        )
        assert response.status_code == 403
    await _assert_mail_unchanged(mail_security_data)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/mail/api/delete-messages", "/mail/mail-victim/inbox/BlueLake/delete-messages"])
async def test_mail_archive_cleanup_requires_an_actual_database_delete(mail_security_data, endpoint):
    """Revoke after metadata selection; a rejected DELETE must not remove archive files."""
    victim = mail_security_data["mail-victim"]
    revoked = False

    def revoke_before_delete(connection, cursor, statement, parameters, context, executemany):
        nonlocal revoked
        if not revoked and statement.lstrip().startswith("DELETE FROM message_recipients"):
            cursor.execute(
                "UPDATE projects SET admin_token_hash=? WHERE id=?",
                (hashlib.sha256(b"revoked-before-write").hexdigest(), victim["project_id"]),
            )
            revoked = True

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", revoke_before_delete)
    try:
        app = build_http_app(_config.get_settings())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                endpoint, json={"message_ids": [victim["message_id"]]},
                headers={"X-Agent-Mail-Project-Token": victim["project_token"]},
            )
            assert response.status_code == 200, response.text
            assert response.json()["deleted_count"] == 0
            assert response.json()["git_files_removed"] == 0
        assert revoked
        await _assert_mail_unchanged(mail_security_data)
    finally:
        event.remove(engine, "before_cursor_execute", revoke_before_delete)
