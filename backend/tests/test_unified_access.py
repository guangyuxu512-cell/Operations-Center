import json
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException as Failure

from app.security import unified_access as client


class GrantTests(TestCase):
    def setUp(self):
        self.raw = "syai_" + "a" * 43
        self.scope = str(uuid4())
        self.grant = {"id": uuid4().hex, "scope": [self.scope],
                      "permissions": ["collection.read"], "expiresAt": None}
        mock = patch.object(client, "HTTPConnection")
        self.addCleanup(mock.stop)
        self.connection = mock.start().return_value
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.read.side_effect = lambda: json.dumps(self.grant).encode()

    def blocked(self, status):
        with self.assertRaises(Failure) as e:
            client.unified_access(self.raw)
        self.assertEqual(e.exception.status_code, status)

    def test_live_scope_revocation_and_failure(self):
        grant = client.unified_access(self.raw)
        self.assertEqual(list(grant.groups), [self.scope])
        self.assertEqual(self.connection.request.call_args.args, ("GET", "/api/v1/ai/me?service=operations"))
        for status in (401, 403, 302, 500):
            self.response.status = status
            self.blocked(status if status < 500 and status != 302 else 503)
        self.connection.getresponse.side_effect = TimeoutError
        self.blocked(503)
        self.assertEqual(self.connection.close.call_count, 6)

    def test_rejects_partial_grants_and_extra_authority(self):
        for field in ("id", "scope", "expiresAt", "permissions"):
            value = self.grant.pop(field)
            self.blocked(503)
            self.grant[field] = value
        for scope in ([], ["invalid"], 1):
            self.grant["scope"] = scope
            self.blocked(503)
        self.grant["scope"] = None
        for rights in (["token.create"], ["collection.worker"], ["*"], []):
            self.grant["permissions"] = rights
            self.blocked(503)

    def test_unified_identity_reaches_native_permission_checks(self):
        from types import SimpleNamespace
        from app.security import access
        settings = SimpleNamespace(admin_token="x"*40, configured_token=lambda: "x"*40)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings)), state=SimpleNamespace())
        credentials = SimpleNamespace(credentials=self.raw, scheme="Bearer")
        principal = access.require_api_access(request, credentials)
        self.assertEqual(principal.groups, frozenset([self.scope]))
        self.assertFalse(principal.master)
        self.assertTrue(principal.has("collection.read"))
        with self.assertRaises(Failure) as denied:
            access.require_permission("collection.submit")(principal)
        self.assertEqual(denied.exception.status_code, 403)

    def test_legacy_key_never_leaves_process(self):
        self.raw = "old"
        self.blocked(401)
        self.connection.request.assert_not_called()
