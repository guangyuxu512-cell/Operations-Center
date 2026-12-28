import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from app.security.scoped_tokens import (
    MASTER, TokenDenied, TokenInvalid, TokenNotFound, TokenStore,
)


class GrantDeletionTests(unittest.TestCase):
    def test_same_name_independent_access_and_children(self):
        with TemporaryDirectory() as folder:
            store = TokenStore(Path(folder) / "isolated.sqlite")
            rights = ["token.create", "token.revoke", "candidate.read"]
            parent, secret = store.create(MASTER, "MUSE", rights, None, None)
            actor = store.authenticate(secret)
            child, sub = store.create(actor, "A", ["candidate.read"], None, None)
            other, untouched = store.create(MASTER, "MUSE", rights, None, None)
            group = [parent["id"], child["id"]]
            with self.assertRaises(TokenDenied):
                store.delete_grants(actor, [child["id"]], False)
            for check in (True, False):
                self.assertEqual(store.delete_grants(MASTER, group[:1], check)["conflict"], "children")
            with self.assertRaises(TokenNotFound):
                store.delete_grants(MASTER, group + ["a" * 32], False)
            self.assertEqual(store.delete_grants(MASTER, group, True)["absent"], [])
            self.assertEqual(store.authenticate(sub).token_id, child["id"])
            for _ in range(2):
                self.assertEqual(store.delete_grants(MASTER, group, False)["deleted"], group)
            self.assertCountEqual(store.delete_grants(MASTER, group, True)["absent"], group)
            for raw in (secret, sub):
                with self.assertRaises(TokenInvalid):
                    store.authenticate(raw)
            self.assertEqual(store.authenticate(untouched).token_id, other["id"])
            with closing(store._connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM scoped_tokens").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM scoped_token_events WHERE action='delete'").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM scoped_token_events WHERE action='create'").fetchone()[0], 3)
