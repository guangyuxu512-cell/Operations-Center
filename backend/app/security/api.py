from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import (
    PERMISSIONS, Principal, TokenDenied, TokenInputError, TokenInvalid,
    TokenNotFound, TokenNotRecoverable, TokenRecoveryUnavailable, TokenStore,
    TokenStoreUnavailable,
)


router = APIRouter(prefix="/api/v1/tokens", tags=["tokens"])


class TokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    permissions: list[str] = Field(min_length=1, max_length=50)
    groupIds: list[str] | None = Field(default=None, max_length=200)
    expiresAt: int | None = None
    recoverable: bool = True


class TokenUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=100)
    permissions: list[str] | None = Field(default=None, max_length=50)
    groupIds: list[str] | None = Field(default=None, max_length=200)
    expiresAt: int | None = None


def store(request: Request) -> TokenStore:
    return TokenStore(request.app.state.settings.state_dir / "api-tokens.sqlite3")


def call(operation, *args):
    try:
        return operation(*args)
    except TokenInputError as error:
        raise HTTPException(422, str(error)) from None
    except TokenDenied as error:
        raise HTTPException(403, str(error)) from None
    except TokenNotFound:
        raise HTTPException(404, "Token 不存在") from None
    except TokenInvalid:
        raise HTTPException(401, "访问未授权", headers={"WWW-Authenticate": "Bearer"}) from None
    except TokenStoreUnavailable:
        raise HTTPException(503, "Token 服务暂不可用") from None
    except TokenRecoveryUnavailable:
        raise HTTPException(503, "Token 查看密钥尚未配置") from None
    except TokenNotRecoverable:
        raise HTTPException(409, "该 Token 无法恢复") from None


class GrantDeletion(BaseModel):
    model_config = {"extra": "forbid"}
    refs: list[str] = Field(min_length=1)
    checkOnly: bool = Field(strict=True)


@router.post("/delete-grants")
def delete_grants(body: GrantDeletion, request: Request, response: Response,
                  principal: Annotated[Principal, Depends(require_permission("token.revoke"))]):
    response.headers["Cache-Control"] = "no-store"
    return call(store(request).delete_grants, principal, body.refs, body.checkOnly)


@router.get("/permissions")
def permissions(response: Response, principal: Annotated[Principal, Depends(require_api_access)]):
    response.headers["Cache-Control"] = "no-store"
    return {
        "items": [{"id": key, "description": description, "canGrant": principal.has(key)}
                  for key, description in PERMISSIONS.items()],
        "groupIds": sorted(principal.groups) if principal.groups is not None else None,
        "expiresAt": principal.expires_at,
    }


@router.get("")
def list_tokens(request: Request, response: Response,
                principal: Annotated[Principal, Depends(require_permission("token.read"))]):
    response.headers["Cache-Control"] = "no-store"
    return {"items": call(store(request).list, principal)}


@router.post("", status_code=201)
def create_token(body: TokenCreate, request: Request, response: Response,
                 principal: Annotated[Principal, Depends(require_permission("token.create"))]):
    if not body.recoverable:
        raise HTTPException(422, "运营中心 Token 必须支持查看")
    response.headers["Cache-Control"] = "no-store"
    record, secret = call(store(request).create, principal, body.name, body.permissions, body.groupIds,
                          body.expiresAt, True, request.app.state.settings.recovery_key)
    return {"token": secret, "record": record}


@router.post("/{token_id}/reveal")
def reveal_token(token_id: str, request: Request, response: Response,
                 principal: Annotated[Principal, Depends(require_permission("token.reveal"))]):
    response.headers["Cache-Control"] = "no-store"
    return {"token": call(store(request).reveal, principal, token_id, request.app.state.settings.recovery_key)}


@router.patch("/{token_id}")
def update_token(token_id: str, body: TokenUpdate, request: Request, response: Response,
                 principal: Annotated[Principal, Depends(require_permission("token.update"))]):
    response.headers["Cache-Control"] = "no-store"
    return {"record": call(store(request).update, principal, token_id, body.model_dump(exclude_unset=True))}


@router.delete("/{token_id}", status_code=204)
def revoke_token(token_id: str, request: Request,
                 principal: Annotated[Principal, Depends(require_permission("token.revoke"))]):
    call(store(request).revoke, principal, token_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
