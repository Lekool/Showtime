"""OAuth 2.1 + PKCE (S256) + RFC 7591/8414/9728 server for Gemini Custom Apps & remote MCP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from curtaincall.config import Settings
from curtaincall.db import Database

WEB_DIR = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(WEB_DIR / "templates"))
SUPPORTED_SCOPES = ["showtime"]


def compute_public_base_url(request: Request, settings: Settings) -> str:
    """Resolve canonical public HTTPS base URL for OAuth metadata & WWW-Authenticate."""
    configured = (settings.public_base_url or "").strip().rstrip("/")
    if configured and "localhost" not in configured and "127.0.0.1" not in configured:
        return configured
    proto = request.headers.get("X-Forwarded-Proto") or request.url.scheme or "http"
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _merge_query_params(url: str, extra: dict[str, str]) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(extra)
    return urlunparse(parsed._replace(query=urlencode(query)))


def _is_valid_redirect_uri(uri: str) -> bool:
    parsed = urlparse(uri)
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"):
        return True
    return False


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def _extract_client_credentials(
    request: Request, params: dict[str, Any]
) -> tuple[str | None, str | None]:
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.lower().startswith("basic "):
        try:
            raw = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
            if ":" in raw:
                cid, csec = raw.split(":", 1)
                return (cid, csec)
        except Exception:
            pass
    cid = params.get("client_id")
    csec = params.get("client_secret")
    return (str(cid) if cid else None, str(csec) if csec else None)


def _oauth_error(error: str, description: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "error_description": description},
        headers={"Cache-Control": "no-store"},
    )


def register_oauth_routes(app: FastAPI, settings: Settings, db: Database) -> None:
    """Attach RFC 9728 / RFC 8414 / RFC 7591 / OAuth 2.1 routes onto FastAPI."""

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/mcp")
    def protected_resource_metadata(request: Request) -> dict[str, Any]:
        base = compute_public_base_url(request, settings)
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": SUPPORTED_SCOPES,
        }

    @app.get("/.well-known/oauth-authorization-server")
    @app.get("/.well-known/openid-configuration")
    def authorization_server_metadata(request: Request) -> dict[str, Any]:
        base = compute_public_base_url(request, settings)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "scopes_supported": SUPPORTED_SCOPES,
            "service_documentation": f"{base}/go",
        }

    @app.post("/oauth/register")
    async def oauth_register(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return _oauth_error("invalid_client_metadata", "Expected JSON request body")

        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return _oauth_error("invalid_redirect_uri", "redirect_uris must be a non-empty array")
        if not all(isinstance(u, str) and _is_valid_redirect_uri(u) for u in redirect_uris):
            return _oauth_error("invalid_redirect_uri", "All redirect_uris must use https or localhost")

        client_name = str(body.get("client_name") or "MCP Client")[:120]
        auth_method = str(body.get("token_endpoint_auth_method") or "client_secret_post")
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            auth_method = "client_secret_post"

        client_id = f"cc_{secrets.token_urlsafe(16)}"
        client_secret = secrets.token_urlsafe(32) if auth_method != "none" else None

        db.save_oauth_client(
            client_id=client_id,
            client_secret=client_secret,
            client_name=client_name,
            redirect_uris=redirect_uris,
            token_endpoint_auth_method=auth_method,
        )

        resp_payload: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(datetime.now(UTC).timestamp()),
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            resp_payload["client_secret"] = client_secret
            resp_payload["client_secret_expires_at"] = 0

        return JSONResponse(status_code=201, content=resp_payload)

    @app.get("/oauth/authorize", response_class=HTMLResponse)
    def oauth_authorize_get(
        request: Request,
        client_id: str = "",
        redirect_uri: str = "",
        response_type: str = "",
        code_challenge: str = "",
        code_challenge_method: str = "",
        state: str = "",
        scope: str = "showtime",
        resource: str = "",
    ) -> Response:
        client = db.get_oauth_client(client_id) if client_id else None
        if client is None:
            return HTMLResponse("Unknown OAuth client_id.", status_code=400)
        if redirect_uri not in client["redirect_uris"]:
            return HTMLResponse("Unregistered redirect_uri.", status_code=400)
        if response_type != "code":
            return RedirectResponse(
                _merge_query_params(
                    redirect_uri,
                    {"error": "unsupported_response_type", **({"state": state} if state else {})},
                ),
                status_code=302,
            )
        if not code_challenge or code_challenge_method != "S256":
            return RedirectResponse(
                _merge_query_params(
                    redirect_uri,
                    {"error": "invalid_request", **({"state": state} if state else {})},
                ),
                status_code=302,
            )

        return TEMPLATES.TemplateResponse(
            request,
            "oauth_consent.html",
            {
                "client_name": client["client_name"],
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "scope": scope or "showtime",
                "resource": resource,
                "error_message": None,
            },
        )

    @app.post("/oauth/authorize", response_class=HTMLResponse)
    async def oauth_authorize_post(request: Request) -> Response:
        form = await request.form()
        client_id = str(form.get("client_id") or "")
        redirect_uri = str(form.get("redirect_uri") or "")
        state = str(form.get("state") or "")
        code_challenge = str(form.get("code_challenge") or "")
        code_challenge_method = str(form.get("code_challenge_method") or "")
        scope = str(form.get("scope") or "showtime")
        resource = str(form.get("resource") or "")
        app_token = str(form.get("app_token") or "").strip()
        decision = str(form.get("decision") or "approve")

        client = db.get_oauth_client(client_id) if client_id else None
        if client is None or redirect_uri not in client["redirect_uris"]:
            return HTMLResponse("Invalid OAuth authorization request.", status_code=400)

        if decision == "deny":
            params = {"error": "access_denied"}
            if state:
                params["state"] = state
            return RedirectResponse(_merge_query_params(redirect_uri, params), status_code=302)

        if not app_token or not hmac.compare_digest(app_token, settings.app_secret_token):
            return TEMPLATES.TemplateResponse(
                request,
                "oauth_consent.html",
                {
                    "client_name": client["client_name"],
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "code_challenge": code_challenge,
                    "code_challenge_method": code_challenge_method,
                    "scope": scope,
                    "resource": resource,
                    "error_message": "Invalid APP_SECRET_TOKEN.",
                },
                status_code=401,
            )

        if not code_challenge or code_challenge_method != "S256":
            params = {"error": "invalid_request"}
            if state:
                params["state"] = state
            return RedirectResponse(_merge_query_params(redirect_uri, params), status_code=302)

        code = secrets.token_urlsafe(32)
        db.save_oauth_code(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            resource=resource or None,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        params = {"code": code}
        if state:
            params["state"] = state
        return RedirectResponse(_merge_query_params(redirect_uri, params), status_code=302)

    @app.post("/oauth/token")
    async def oauth_token(request: Request) -> JSONResponse:
        ctype = request.headers.get("content-type", "").lower()
        if "application/json" in ctype:
            try:
                params = dict(await request.json())
            except Exception:
                return _oauth_error("invalid_request", "Invalid JSON payload")
        else:
            form = await request.form()
            params = {k: v for k, v in form.items()}

        grant_type = str(params.get("grant_type") or "")
        req_client_id, req_client_secret = _extract_client_credentials(request, params)

        if grant_type == "authorization_code":
            code = str(params.get("code") or "")
            redirect_uri = str(params.get("redirect_uri") or "")
            code_verifier = str(params.get("code_verifier") or "")
            if not code or not req_client_id:
                return _oauth_error("invalid_request", "Missing code or client_id")

            client = db.get_oauth_client(req_client_id)
            if client is None:
                return _oauth_error("invalid_client", "Unknown client_id", status_code=401)
            if client["client_secret_hash"] is not None:
                sec_hash = hashlib.sha256((req_client_secret or "").encode("utf-8")).hexdigest()
                if not req_client_secret or not hmac.compare_digest(
                    sec_hash, client["client_secret_hash"]
                ):
                    return _oauth_error("invalid_client", "Invalid client credentials", status_code=401)

            code_row = db.consume_oauth_code(code)
            if code_row is None:
                return _oauth_error("invalid_grant", "Authorization code is invalid, expired, or used")
            if code_row["client_id"] != req_client_id or code_row["redirect_uri"] != redirect_uri:
                return _oauth_error("invalid_grant", "Authorization code binding mismatch")
            if not _verify_pkce_s256(code_verifier, code_row["code_challenge"]):
                return _oauth_error("invalid_grant", "Invalid PKCE code_verifier")

            access_token = secrets.token_urlsafe(32)
            refresh_token = secrets.token_urlsafe(40)
            now = datetime.now(UTC)
            db.save_oauth_token(
                client_id=req_client_id,
                access_token=access_token,
                refresh_token=refresh_token,
                scope=code_row["scope"] or "showtime",
                access_expires_at=now + timedelta(seconds=3600),
                refresh_expires_at=now + timedelta(days=365),
            )
            return JSONResponse(
                status_code=200,
                content={
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh_token,
                    "scope": code_row["scope"] or "showtime",
                },
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        if grant_type == "refresh_token":
            refresh_token = str(params.get("refresh_token") or "")
            if not refresh_token:
                return _oauth_error("invalid_request", "Missing refresh_token")
            if req_client_id:
                client = db.get_oauth_client(req_client_id)
                if client is None:
                    return _oauth_error("invalid_client", "Unknown client_id", status_code=401)
                if client["client_secret_hash"] is not None:
                    sec_hash = hashlib.sha256((req_client_secret or "").encode("utf-8")).hexdigest()
                    if not req_client_secret or not hmac.compare_digest(
                        sec_hash, client["client_secret_hash"]
                    ):
                        return _oauth_error("invalid_client", "Invalid client credentials", status_code=401)

            new_access_token = secrets.token_urlsafe(32)
            now = datetime.now(UTC)
            scope = db.rotate_access_keep_refresh(
                refresh_token=refresh_token,
                new_access_token=new_access_token,
                new_access_expires_at=now + timedelta(seconds=3600),
                new_refresh_expires_at=now + timedelta(days=365),
            )
            if scope is None:
                return _oauth_error("invalid_grant", "Refresh token invalid, expired, or revoked")

            # Return the exact same refresh_token for Google Gemini Persistent Linking
            return JSONResponse(
                status_code=200,
                content={
                    "access_token": new_access_token,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh_token,
                    "scope": scope,
                },
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        return _oauth_error("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")

    @app.post("/oauth/revoke")
    async def oauth_revoke(request: Request) -> JSONResponse:
        ctype = request.headers.get("content-type", "").lower()
        if "application/json" in ctype:
            try:
                params = dict(await request.json())
            except Exception:
                params = {}
        else:
            form = await request.form()
            params = {k: v for k, v in form.items()}
        token = str(params.get("token") or "")
        revoked = db.revoke_oauth_token(token) if token else False
        return JSONResponse(status_code=200, content={"revoked": revoked})
