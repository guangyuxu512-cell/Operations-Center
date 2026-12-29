from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.security.scoped_tokens import MASTER, Principal, TokenInvalid, TokenStore, TokenStoreUnavailable


from app.security.unified_access import unified_access

bearer = HTTPBearer(auto_error=False)


def require_api_access(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Principal:
    settings = request.app.state.settings
    expected = settings.admin_token
    if not expected or len(expected.encode("utf-8")) < 32:
        raise HTTPException(503, "运营中心管理凭据尚未配置")
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, "访问未授权", headers={"WWW-Authenticate": "Bearer"})
    if compare_digest(credentials.credentials.encode(), expected.encode()):
        request.state.log_actor = "master"
        return MASTER
    if credentials.credentials.startswith("syai_"):
        principal = unified_access(credentials.credentials)
        request.state.log_actor = principal.token_id
        return principal
    try:
        principal = TokenStore(settings.state_dir / "api-tokens.sqlite3").authenticate(credentials.credentials)
        request.state.log_actor = principal.token_id
        return principal
    except TokenInvalid:
        raise HTTPException(401, "访问未授权", headers={"WWW-Authenticate": "Bearer"}) from None
    except TokenStoreUnavailable:
        raise HTTPException(503, "Token 服务暂不可用") from None


def require_permission(permission: str):
    def check(principal: Annotated[Principal, Depends(require_api_access)]) -> Principal:
        if not principal.has(permission):
            raise HTTPException(403, "当前 Token 没有此操作的权限")
        return principal
    return check
