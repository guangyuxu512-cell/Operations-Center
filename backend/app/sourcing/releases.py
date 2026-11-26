"""Read-only distribution of already signed 1688 application releases."""
import base64
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse

from app.security.access import require_api_access
from app.security.scoped_tokens import Principal
from app.sourcing.jobs import _worker

router = APIRouter(prefix='/api/v1/sourcing/worker/releases', tags=['sourcing-worker'])
MAX_ARCHIVE = 512 * 1024 * 1024
DIGEST = re.compile(r'^[0-9a-f]{64}$')


def _artifact(root: Path, name: str, limit: int) -> Path:
    try:
        if root.is_symlink():
            raise ValueError
        parent = root.resolve(strict=True)
        path = parent.joinpath(*name.split('/'))
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError
        resolved = path.resolve(strict=True)
        resolved.relative_to(parent)
        if not resolved.is_file() or not 0 < resolved.stat().st_size <= limit:
            raise ValueError
        return resolved
    except (OSError, ValueError):
        raise HTTPException(404, '更新包不可用') from None


@router.get('/manifest')
def manifest(request: Request, response: Response,
             principal: Annotated[Principal, Depends(require_api_access)]):
    _worker(principal)
    root = request.app.state.settings.state_dir / 'sourcing-releases'
    data = _artifact(root, 'manifest.json', 64 * 1024).read_bytes()
    signature = _artifact(root, 'manifest.sig', 64).read_bytes()
    if len(signature) != 64:
        raise HTTPException(404, '更新包不可用')
    response.headers['Cache-Control'] = 'no-store'
    return {'manifest':base64.b64encode(data).decode('ascii'), 'signature':base64.b64encode(signature).decode('ascii')}


@router.get('/blobs/{digest}')
def archive(digest: str, request: Request, principal: Annotated[Principal, Depends(require_api_access)]):
    _worker(principal)
    if DIGEST.fullmatch(digest) is None:
        raise HTTPException(404, '更新包不可用')
    root = request.app.state.settings.state_dir / 'sourcing-releases'
    return FileResponse(_artifact(root, f'packages/{digest}.zip', MAX_ARCHIVE), media_type='application/zip',
                        headers={'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff'})
