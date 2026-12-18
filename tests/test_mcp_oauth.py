"""End-to-end tests for OAuth 2.1 + PKCE and Streamable HTTP /mcp endpoints."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from curtaincall.config import Settings
from curtaincall.db import Database
from curtaincall.web.app import create_app

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _make_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _build_test_app(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "oauth_mcp.db",
        app_secret_token="test-showtime-secret",
        enable_scheduler=False,
        public_base_url="http://localhost:8000",
    )
    db = Database(settings.db_path)
    return create_app(settings=settings, db=db)


def test_unauthenticated_mcp_returns_rfc9728_challenge(tmp_path: Path) -> None:
    app = _build_test_app(tmp_path)
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "gemini-test", "version": "1.0"},
        },
    }

    with TestClient(app) as client:
        for path in ("/mcp", "/mcp/"):
            resp = client.post(
                path,
                json=init_body,
                headers={
                    **MCP_HEADERS,
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "showtime.tail123.ts.net",
                },
                follow_redirects=False,
            )
            assert resp.status_code == 401
            www_auth = resp.headers.get("WWW-Authenticate", "")
            assert www_auth.startswith("Bearer ")
            assert (
                'resource_metadata="https://showtime.tail123.ts.net/.well-known/oauth-protected-resource"'
                in www_auth
            )
            assert 'scope="showtime"' in www_auth


def test_oauth_discovery_metadata_endpoints(tmp_path: Path) -> None:
    app = _build_test_app(tmp_path)
    fwd_headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "showtime.tail123.ts.net",
    }

    with TestClient(app) as client:
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            r = client.get(path, headers=fwd_headers)
            assert r.status_code == 200
            data = r.json()
            assert data["resource"] == "https://showtime.tail123.ts.net/mcp"
            assert data["authorization_servers"] == ["https://showtime.tail123.ts.net"]
            assert "header" in data["bearer_methods_supported"]
            assert data["scopes_supported"] == ["showtime"]

        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ):
            r = client.get(path, headers=fwd_headers)
            assert r.status_code == 200
            meta = r.json()
            assert meta["issuer"] == "https://showtime.tail123.ts.net"
            assert meta["authorization_endpoint"] == "https://showtime.tail123.ts.net/oauth/authorize"
            assert meta["token_endpoint"] == "https://showtime.tail123.ts.net/oauth/token"
            assert meta["registration_endpoint"] == "https://showtime.tail123.ts.net/oauth/register"
            assert meta["revocation_endpoint"] == "https://showtime.tail123.ts.net/oauth/revoke"
            assert meta["code_challenge_methods_supported"] == ["S256"]
            assert "authorization_code" in meta["grant_types_supported"]
            assert "refresh_token" in meta["grant_types_supported"]


def test_full_oauth_pkce_mcp_tools_refresh_and_revoke(tmp_path: Path) -> None:
    app = _build_test_app(tmp_path)
    redirect_uri = "https://gemini.google.com/oauth/callback"

    with TestClient(app) as client:
        # 1. Dynamic Client Registration rejects insecure external redirect URI
        bad_reg = client.post(
            "/oauth/register",
            json={"client_name": "Bad", "redirect_uris": ["http://evil.example/cb"]},
        )
        assert bad_reg.status_code == 400
        assert bad_reg.json()["error"] == "invalid_redirect_uri"

        # 2. Valid DCR
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "Gemini iOS App",
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": "client_secret_post",
            },
        )
        assert reg.status_code == 201
        client_data = reg.json()
        client_id = client_data["client_id"]
        client_secret = client_data["client_secret"]
        assert client_id.startswith("cc_")
        assert client_secret

        # 3. Authorization GET consent screen + deny path + wrong token path
        verifier1, challenge1 = _make_pkce_pair()
        auth_params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": challenge1,
            "code_challenge_method": "S256",
            "state": "state-123",
            "scope": "showtime",
        }
        consent = client.get("/oauth/authorize", params=auth_params)
        assert consent.status_code == 200
        assert "Gemini iOS App" in consent.text

        denied = client.post(
            "/oauth/authorize",
            data={**auth_params, "app_token": "", "decision": "deny"},
            follow_redirects=False,
        )
        assert denied.status_code == 302
        denied_qs = parse_qs(urlparse(denied.headers["location"]).query)
        assert denied_qs["error"] == ["access_denied"]
        assert denied_qs["state"] == ["state-123"]

        wrong_tok = client.post(
            "/oauth/authorize",
            data={**auth_params, "app_token": "wrong-secret", "decision": "approve"},
        )
        assert wrong_tok.status_code == 401
        assert "Invalid APP_SECRET_TOKEN" in wrong_tok.text

        # 4. Approve -> receive code1 -> wrong PKCE code_verifier fails & burns code1
        ok_auth1 = client.post(
            "/oauth/authorize",
            data={**auth_params, "app_token": "test-showtime-secret", "decision": "approve"},
            follow_redirects=False,
        )
        assert ok_auth1.status_code == 302
        code1 = parse_qs(urlparse(ok_auth1.headers["location"]).query)["code"][0]

        bad_pkce = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code1,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": "not-the-right-verifier",
            },
        )
        assert bad_pkce.status_code == 400
        assert bad_pkce.json()["error"] == "invalid_grant"

        # 5. Approve fresh flow -> valid PKCE succeeds -> replay fails
        verifier2, challenge2 = _make_pkce_pair()
        auth_params2 = {**auth_params, "code_challenge": challenge2, "state": "state-456"}
        ok_auth2 = client.post(
            "/oauth/authorize",
            data={**auth_params2, "app_token": "test-showtime-secret", "decision": "approve"},
            follow_redirects=False,
        )
        assert ok_auth2.status_code == 302
        loc2 = urlparse(ok_auth2.headers["location"])
        qs2 = parse_qs(loc2.query)
        assert qs2["state"] == ["state-456"]
        code2 = qs2["code"][0]

        tok_resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code2,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier2,
            },
        )
        assert tok_resp.status_code == 200
        tokens = tok_resp.json()
        access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]
        assert tokens["token_type"] == "Bearer"
        assert tokens["scope"] == "showtime"

        # Code replay rejected
        replay = client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code2,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier2,
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # 6. Call Streamable HTTP /mcp AND /mcp/ (no 307 redirect)
        bearer_headers = {**MCP_HEADERS, "Authorization": f"Bearer {access_token}"}
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "gemini-ios", "version": "1.0"},
            },
        }
        for mcp_path in ("/mcp", "/mcp/"):
            init_r = client.post(
                mcp_path, json=init_req, headers=bearer_headers, follow_redirects=False
            )
            assert init_r.status_code == 200
            init_json = init_r.json()
            assert init_json["result"]["serverInfo"]["name"] == "showtime"

        tools_r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=bearer_headers,
        )
        assert tools_r.status_code == 200
        listed_tools = tools_r.json()["result"]["tools"]
        by_name = {t["name"]: t for t in listed_tools}
        assert len(by_name) == 9
        for ro_name in ("list_shows", "get_todays_action_slate", "get_ticket_ledger"):
            assert by_name[ro_name]["annotations"]["readOnlyHint"] is True
            assert by_name[ro_name]["annotations"]["destructiveHint"] is False
        for rw_name in (
            "set_schedule_preferences",
            "add_blackout_dates",
            "set_show_tier",
            "set_entrant_profile",
            "mark_entry_status",
            "refresh_broadway_catalog",
        ):
            assert by_name[rw_name]["annotations"]["readOnlyHint"] is False
            assert by_name[rw_name]["annotations"]["destructiveHint"] is False

        call_sched = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "set_schedule_preferences",
                    "arguments": {"preference_text": "Wed matinees, 2 tickets, max $55"},
                },
            },
            headers=bearer_headers,
        )
        assert call_sched.status_code == 200
        sched_payload = json.loads(call_sched.json()["result"]["content"][0]["text"])
        assert sched_payload["ok"] is True

        call_ledger = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_ticket_ledger", "arguments": {}},
            },
            headers=bearer_headers,
            follow_redirects=False,
        )
        assert call_ledger.status_code == 200
        ledger_payload = json.loads(call_ledger.json()["result"]["content"][0]["text"])
        assert "forfeits_count" in ledger_payload

        # 7. Refresh token rotation keeps identical refresh_token (Google Persistent Linking)
        ref_r = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        assert ref_r.status_code == 200
        ref_json = ref_r.json()
        new_access_token = ref_json["access_token"]
        assert new_access_token != access_token
        assert ref_json["refresh_token"] == refresh_token

        new_headers = {**MCP_HEADERS, "Authorization": f"Bearer {new_access_token}"}
        check_new = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}},
            headers=new_headers,
        )
        assert check_new.status_code == 200

        # 8. Revoke token blocks subsequent /mcp calls
        rev = client.post("/oauth/revoke", data={"token": new_access_token})
        assert rev.status_code == 200
        assert rev.json()["revoked"] is True

        after_rev = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}},
            headers=new_headers,
        )
        assert after_rev.status_code == 401


def test_direct_app_secret_bearer_works_on_mcp(tmp_path: Path) -> None:
    app = _build_test_app(tmp_path)
    direct_headers = {**MCP_HEADERS, "Authorization": "Bearer test-showtime-secret"}

    with TestClient(app) as client:
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "direct-client", "version": "1.0"},
                },
            },
            headers=direct_headers,
        )
        assert r.status_code == 200
        assert r.json()["result"]["serverInfo"]["name"] == "showtime"
