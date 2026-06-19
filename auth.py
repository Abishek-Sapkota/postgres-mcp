"""Authentication for the HTTP transport.

Two modes, picked from the environment:

- OAuth (OAUTH_ISSUER set): the server is an OAuth 2.1 resource server. Clients
  get a JWT access token from your authorization server (Keycloak, Auth0,
  Entra ID, ...). The server checks its signature against the issuer's JWKS,
  plus issuer, audience, expiry and scopes. The SDK publishes the RFC 9728
  protected-resource metadata, so clients like Claude Code can find the
  authorization server on their own.

- API key (MCP_API_TOKEN set): clients send `Authorization: Bearer <token>`.
  Simple, good for a demo or a single trusted client.
"""

import hmac
import json
import os
import urllib.request

import anyio
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from starlette.responses import JSONResponse


class JwtVerifier:
    """Checks JWT access tokens issued by an OIDC authorization server."""

    def __init__(self, issuer: str, audience: str):
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        discovery = f"{self.issuer}/.well-known/openid-configuration"
        with urllib.request.urlopen(discovery, timeout=10) as resp:
            jwks_uri = json.load(resp)["jwks_uri"]
        # Caches keys and refetches when it sees an unknown key id (key rotation).
        self.jwks = jwt.PyJWKClient(jwks_uri, cache_keys=True)

    def _verify(self, token: str) -> AccessToken | None:
        try:
            key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"],
                issuer=self.issuer,
                audience=self.audience,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError:
            return None
        scope = claims.get("scope") or claims.get("scp") or ""
        scopes = scope.split() if isinstance(scope, str) else list(scope)
        return AccessToken(
            token=token,
            client_id=claims.get("azp") or claims.get("client_id") or claims["sub"],
            scopes=scopes,
            expires_at=claims["exp"],
            resource=self.audience,
            subject=claims["sub"],
            claims=claims,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        # JWKS fetches are blocking; keep them off the event loop.
        return await anyio.to_thread.run_sync(self._verify, token)


def oauth_settings() -> dict:
    """MCPServer keyword arguments for OAuth mode, or {} when it is off."""
    issuer = os.environ.get("OAUTH_ISSUER")
    if not issuer:
        return {}
    port = os.environ.get("MCP_PORT", "8000")
    public_url = os.environ.get("MCP_PUBLIC_URL", f"http://localhost:{port}/mcp")
    audience = os.environ.get("OAUTH_AUDIENCE", public_url)
    scope = os.environ.get("OAUTH_REQUIRED_SCOPE", "")
    return {
        "token_verifier": JwtVerifier(issuer, audience),
        "auth": AuthSettings(
            issuer_url=issuer,
            resource_server_url=public_url,
            required_scopes=scope.split() or None,
        ),
    }


class ApiKeyMiddleware:
    """ASGI middleware: rejects HTTP requests without the right bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            got = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                resp = JSONResponse(
                    {"error": "invalid_token", "error_description": "Missing or wrong bearer token."},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="mcp"'},
                )
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)
