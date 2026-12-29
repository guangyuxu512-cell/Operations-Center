"""Read the live grant on the same host. Never forward a key across redirects."""
from http.client import HTTPConnection, HTTPException as ProtocolError
import json
import re
import time

from fastapi import HTTPException

from app.security.scoped_tokens import PERMISSIONS, Principal, TokenInputError, normalize_groups


def unified_access(raw):
    if not re.fullmatch(r"syai_[A-Za-z0-9_-]{43}", raw):
        raise HTTPException(401, "钥匙无效")
    conn = HTTPConnection("127.0.0.1", 18001, timeout=3)
    try:
        conn.request("GET", "/api/v1/ai/me?service=operations", headers={"Authorization": "Bearer " + raw})
        reply = conn.getresponse()
        if reply.status in (401, 403):
            raise HTTPException(reply.status, "钥匙失效或没有此权限")
        if reply.status != 200:
            raise ValueError
        info = json.loads(reply.read())
        identity, rights, scope, expiry = info["id"], info["permissions"], info["scope"], info["expiresAt"]
        if not re.fullmatch("[0-9a-f]{32}", identity) or not isinstance(rights, list) or not rights:
            raise ValueError
        if not all(p in PERMISSIONS and not p.startswith("token.") and not p.endswith(".worker") for p in rights):
            raise ValueError
        if expiry is not None and (type(expiry) is not int or expiry <= time.time()):
            raise HTTPException(401, "钥匙已过期")
        if scope is not None and (not isinstance(scope, list) or not scope or not all(isinstance(s, str) for s in scope)):
            raise ValueError
        return Principal(identity, frozenset(rights), normalize_groups(scope), expiry)
    except (OSError, ProtocolError, ValueError, KeyError, TypeError, TokenInputError):
        raise HTTPException(503, "暂时无法核对权限") from None
    finally:
        conn.close()
