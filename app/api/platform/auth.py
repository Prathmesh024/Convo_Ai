"""Super Admin authentication — separate secret, audience and token type from the org panel."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.api.deps import (
    CurrentPlatformUser,
    auth_rate_limit,
    client_ip,
    get_auth_service,
    get_current_platform_claims,
)
from app.core.security import TokenClaims
from app.schemas.auth import PlatformLoginRequest, PlatformTokenResponse, PlatformUserProfile
from app.services.auth_service import AuthService

router = APIRouter(prefix="/auth", tags=["Auth (Super Admin)"])

Auth = Annotated[AuthService, Depends(get_auth_service)]


@router.post(
    "/login",
    response_model=PlatformTokenResponse,
    dependencies=[Depends(auth_rate_limit)],
    summary="Super Admin sign-in",
)
async def platform_login(payload: PlatformLoginRequest, request: Request, auth: Auth) -> PlatformTokenResponse:
    platform_user, token, claims = await auth.platform_login(
        email=payload.email, password=payload.password, ip_address=client_ip(request)
    )
    return PlatformTokenResponse(
        access_token=token,
        expires_in=claims.expires_at - claims.issued_at,
        user=PlatformUserProfile.model_validate(platform_user),
    )


@router.get("/me", response_model=PlatformUserProfile, summary="Current Super Admin profile")
async def platform_me(platform_user: CurrentPlatformUser) -> PlatformUserProfile:
    return PlatformUserProfile.model_validate(platform_user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Revoke the current token")
async def platform_logout(
    _: CurrentPlatformUser,
    claims: Annotated[TokenClaims, Depends(get_current_platform_claims)],
    auth: Auth,
) -> Response:
    await auth.platform_logout(claims=claims)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
