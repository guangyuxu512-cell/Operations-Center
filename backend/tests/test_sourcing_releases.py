import base64
from fastapi.testclient import TestClient

from test_sourcing import setup_app


def test_signed_release_distribution_requires_worker_and_has_no_arbitrary_paths(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    root = tmp_path / 'sourcing-releases'
    (root / 'packages').mkdir(parents=True)
    (root / 'manifest.json').write_bytes(b'{"version":"0.1.6"}')
    (root / 'manifest.sig').write_bytes(b's' * 64)
    digest = 'a' * 64
    (root / 'packages' / (digest + '.zip')).write_bytes(b'synthetic archive')
    with TestClient(app) as client:
        token = client.post('/api/v1/tokens', headers=admin,
            json={'name':'1688 worker', 'permissions':['sourcing.worker']}).json()['token']
        worker = {'Authorization':'Bearer ' + token}
        prefix = '/api/v1/sourcing/worker/releases'
        assert client.get(prefix + '/manifest').status_code == 401
        assert client.get(prefix + '/manifest', headers=admin).status_code == 403
        response = client.get(prefix + '/manifest', headers=worker)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert base64.b64decode(response.json()['signature']) == b's' * 64
        assert client.get(prefix + '/blobs/' + digest, headers=worker).content == b'synthetic archive'
        assert client.get(prefix + '/blobs/not-a-digest', headers=worker).status_code == 404
        assert client.get(prefix + '/blobs/' + 'b' * 64, headers=worker).status_code == 404
        (root / 'manifest.sig').write_bytes(b'short')
        assert client.get(prefix + '/manifest', headers=worker).status_code == 404
