"""
Org panel authentication — passwordless email OTP (ZeptoMail + Redis).

Supports hybrid token delivery & authentication:
  • Sets ``access_token`` and ``refresh_token`` as ``httpOnly`` cookies
  • Also returns tokens in JSON body (for Swagger UI, Postman, mobile/CLI clients)

Endpoints:
    POST /auth/register                 start sign-up: email a verification code
    POST /auth/register/verify-otp      create org + admin user + trial, return tokens + set cookies
    POST /auth/login/request-otp        email a sign-in code (never reveals if the account exists)
    POST /auth/login/verify-otp         exchange the code for tokens + set cookies
    POST /auth/refresh                  rotate refresh token (from body or cookie) → new token pair + cookies
    POST /auth/logout                   revoke access (+ refresh) token & clear cookies
    GET  /auth/me                       current user profile
"""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Request, Response, status

from app.api.deps import (
    ACCESS_TOKEN_COOKIE,
    REFRESH_TOKEN_COOKIE,
    CurrentUser,
    RedisClient,
    auth_rate_limit,
    client_ip,
    get_auth_service,
    get_current_org_claims,
)
from app.config import settings
from app.core.exceptions import AuthenticationError
from app.core.security import TokenClaims
from app.schemas.auth import (
    AuthResponse,
    LoginOtpRequest,
    LogoutRequest,
    OtpSentResponse,
    OtpVerifyRequest,
    RefreshRequest,
    RegisterRequest,
    TokenPairResponse,
    UserProfile,
)
from app.services.auth_service import AuthService, OrgSession, deliver_otp
from app.services.token_service import TokenPair

router = APIRouter(prefix="/auth", tags=["Auth (Org panel)"])

Auth = Annotated[AuthService, Depends(get_auth_service)]
RateLimited = [Depends(auth_rate_limit)]


def _token_response(tokens: TokenPair) -> TokenPairResponse:
    return TokenPairResponse(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.access_expires_in,
        refresh_expires_in=tokens.refresh_expires_in,
    )


def _auth_response(session: OrgSession) -> AuthResponse:
    return AuthResponse(tokens=_token_response(session.tokens), user=UserProfile.model_validate(session.user))


def _set_auth_cookies(response: Response, tokens: TokenPair) -> None:
    """Attach access_token and refresh_token as httpOnly cookies on the response."""
    secure_flag = settings.is_production
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE,
        value=tokens.access_token,
        max_age=tokens.access_expires_in,
        httponly=True,
        secure=secure_flag,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE,
        value=tokens.refresh_token,
        max_age=tokens.refresh_expires_in,
        httponly=True,
        secure=secure_flag,
        samesite="lax",
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    """Clear both access_token and refresh_token httpOnly cookies."""
    secure_flag = settings.is_production
    response.delete_cookie(
        key=ACCESS_TOKEN_COOKIE,
        path="/",
        httponly=True,
        secure=secure_flag,
        samesite="lax",
    )
    response.delete_cookie(
        key=REFRESH_TOKEN_COOKIE,
        path="/",
        httponly=True,
        secure=secure_flag,
        samesite="lax",
    )


def _mark_audited(request: Request) -> None:
    """The service already wrote a precise audit row; stop the middleware duplicating it."""
    request.state.audit_skip = True


@router.post(
    "/register",
    response_model=OtpSentResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=RateLimited,
    summary="Start sign-up: send a verification code",
)
async def register(payload: RegisterRequest, auth: Auth) -> OtpSentResponse:
    result = await auth.start_registration(
        organization_name=payload.organization_name, full_name=payload.full_name, email=payload.email
    )
    return OtpSentResponse(
        message="Verification code sent. Check your inbox.",
        expires_in_seconds=result.expires_in_seconds,
        resend_after_seconds=result.resend_after_seconds,
    )


@router.post(
    "/register/verify-otp",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=RateLimited,
    summary="Verify the code and create the organization",
)
async def register_verify(
    payload: OtpVerifyRequest,
    request: Request,
    response: Response,
    auth: Auth,
) -> AuthResponse:
    session = await auth.complete_registration(email=payload.email, code=payload.otp, ip_address=client_ip(request))
    _set_auth_cookies(response, session.tokens)
    _mark_audited(request)
    return _auth_response(session)


@router.post(
    "/login/request-otp",
    response_model=OtpSentResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=RateLimited,
    summary="Email a one-time sign-in code",
)
async def login_request_otp(
    payload: LoginOtpRequest, background_tasks: BackgroundTasks, auth: Auth, redis: RedisClient
) -> OtpSentResponse:
    result, delivery = await auth.request_login_otp(email=payload.email)
    if delivery is not None:
        background_tasks.add_task(deliver_otp, delivery, redis)
    return OtpSentResponse(
        message="If an account exists for this email, a sign-in code has been sent.",
        expires_in_seconds=result.expires_in_seconds,
        resend_after_seconds=result.resend_after_seconds,
    )


@router.post(
    "/login/verify-otp",
    response_model=AuthResponse,
    dependencies=RateLimited,
    summary="Exchange the sign-in code for tokens",
)
async def login_verify_otp(
    payload: OtpVerifyRequest,
    request: Request,
    response: Response,
    auth: Auth,
) -> AuthResponse:
    session = await auth.verify_login_otp(email=payload.email, code=payload.otp, ip_address=client_ip(request))
    _set_auth_cookies(response, session.tokens)
    _mark_audited(request)
    return _auth_response(session)


@router.post("/refresh", response_model=TokenPairResponse, dependencies=RateLimited, summary="Rotate tokens")
async def refresh(
    request: Request,
    response: Response,
    auth: Auth,
    payload: Annotated[RefreshRequest | None, Body()] = None,
) -> TokenPairResponse:
    raw_refresh = (payload.refresh_token if payload and payload.refresh_token else None) or request.cookies.get(
        REFRESH_TOKEN_COOKIE
    )
    if not raw_refresh:
        raise AuthenticationError("Refresh token is required", code="REFRESH_TOKEN_MISSING")

    tokens = await auth.refresh(refresh_token=raw_refresh)
    _set_auth_cookies(response, tokens)
    _mark_audited(request)
    return _token_response(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Revoke the current session")
async def logout(
    request: Request,
    current_user: CurrentUser,
    claims: Annotated[TokenClaims, Depends(get_current_org_claims)],
    auth: Auth,
    payload: Annotated[LogoutRequest | None, Body()] = None,
) -> Response:
    raw_refresh = (payload.refresh_token if payload and payload.refresh_token else None) or request.cookies.get(
        REFRESH_TOKEN_COOKIE
    )
    await auth.logout(access_claims=claims, refresh_token=raw_refresh)
    request.state.audit_action = "auth.logout"
    request.state.audit_resource = ("user", current_user.id)
    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_auth_cookies(resp)
    return resp


@router.get("/me", response_model=UserProfile, summary="Current user profile")
async def me(current_user: CurrentUser) -> UserProfile:
    return UserProfile.model_validate(current_user)
