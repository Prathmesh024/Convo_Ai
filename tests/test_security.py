import pytest

from app.core.exceptions import AuthenticationError
from app.core.security import (
    create_org_access_token,
    create_org_refresh_token,
    create_platform_access_token,
    decode_token,
    decrypt_secret,
    encrypt_secret,
    hash_password,
    verify_password,
)


def test_org_access_token_roundtrip() -> None:
    token, issued = create_org_access_token(user_id="u1", organization_id="o1", role="ADMIN")
    claims = decode_token(token, panel="org", token_type="access")
    assert claims.subject == "u1" and claims.organization_id == "o1" and claims.jti == issued.jti


def test_org_token_rejected_by_platform_panel() -> None:
    token, _ = create_org_access_token(user_id="u1", organization_id="o1", role="ADMIN")
    with pytest.raises(AuthenticationError):
        decode_token(token, panel="platform", token_type="access")


def test_platform_token_rejected_by_org_panel() -> None:
    token, _ = create_platform_access_token(platform_user_id="p1", role="SUPER_ADMIN")
    with pytest.raises(AuthenticationError):
        decode_token(token, panel="org", token_type="access")


def test_refresh_token_cannot_be_used_as_access_token() -> None:
    token, _ = create_org_refresh_token(user_id="u1", organization_id="o1", role="ADMIN")
    with pytest.raises(AuthenticationError):
        decode_token(token, panel="org", token_type="access")


def test_tampered_token_rejected() -> None:
    token, _ = create_org_access_token(user_id="u1", organization_id="o1", role="ADMIN")
    with pytest.raises(AuthenticationError):
        decode_token(token[:-2] + ("AA" if not token.endswith("AA") else "BB"), panel="org", token_type="access")


def test_fernet_roundtrip() -> None:
    assert decrypt_secret(encrypt_secret("Bearer sk-live-123")) == "Bearer sk-live-123"


async def test_password_hash_and_verify() -> None:
    hashed = await hash_password("correct horse battery")
    assert await verify_password("correct horse battery", hashed)
    assert not await verify_password("wrong", hashed)
    assert not await verify_password("anything", None)


def test_set_and_clear_httponly_auth_cookies() -> None:
    from fastapi import Response
    from app.api.v1.auth import _clear_auth_cookies, _set_auth_cookies
    from app.services.token_service import TokenPair

    resp = Response()
    pair = TokenPair(
        access_token="access_jwt_value",
        refresh_token="refresh_jwt_value",
        access_expires_in=3600,
        refresh_expires_in=86400,
    )
    _set_auth_cookies(resp, pair)
    set_cookie_headers = resp.headers.getlist("set-cookie")
    assert len(set_cookie_headers) == 2
    assert any("access_token=access_jwt_value" in h and "HttpOnly" in h for h in set_cookie_headers)
    assert any("refresh_token=refresh_jwt_value" in h and "HttpOnly" in h for h in set_cookie_headers)

    clear_resp = Response()
    _clear_auth_cookies(clear_resp)
    clear_headers = clear_resp.headers.getlist("set-cookie")
    assert len(clear_headers) == 2
    assert any("access_token=" in h and "Max-Age=0" in h for h in clear_headers)
    assert any("refresh_token=" in h and "Max-Age=0" in h for h in clear_headers)


async def test_get_current_org_claims_cookie_fallback() -> None:
    from starlette.requests import Request
    from app.api.deps import get_current_org_claims

    class _DummyTokenService:
        async def ensure_not_revoked(self, _claims) -> None:
            return None

    token, issued = create_org_access_token(user_id="u_cookie", organization_id="org_cookie", role="ADMIN")
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/auth/me",
        "headers": [(b"cookie", f"access_token={token}".encode("latin-1"))],
    }
    request = Request(scope)
    claims = await get_current_org_claims(request=request, credentials=None, tokens=_DummyTokenService())  # type: ignore[arg-type]
    assert claims.subject == "u_cookie"
    assert claims.organization_id == "org_cookie"
    assert claims.jti == issued.jti

