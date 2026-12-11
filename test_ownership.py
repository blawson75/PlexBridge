import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from plex_login import LoginRegistry

class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.registry = LoginRegistry()
        self.owned = SimpleNamespace(owned=True, provides="server", clientIdentifier="owned", name="Mine")
        self.shared = SimpleNamespace(owned=False, provides="server", clientIdentifier="shared", name="Shared")
        self.account = Mock()
        self.account.resources.return_value = [self.owned, self.shared]
        self.registry.accounts["account"] = ("owner", self.account)

    def test_only_owned_servers_listed(self):
        rows = self.registry.list_servers("owner", "account")
        self.assertEqual([r["name"] for r in rows], ["Mine"])

    def test_missing_ownership_rejected(self):
        self.assertFalse(self.registry.eligible(SimpleNamespace(provides="server")))
        self.assertFalse(self.registry.eligible(SimpleNamespace(owned=True, provides="player")))

    def test_verify_ownership(self):
        self.assertTrue(self.registry.verify("owner", "owned"))
        self.assertFalse(self.registry.verify("owner", "shared"))
        self.assertFalse(self.registry.verify("other", "owned"))

    def test_second_login_rejected(self):
        with self.assertRaises(ValueError):
            self.registry.start("other")

    def test_session_isolation(self):
        self.assertTrue(self.registry.owns_session("owner"))
        self.assertFalse(self.registry.owns_session("other"))
        with self.assertRaises(ValueError):
            self.registry.list_servers("other", "account")

    def test_revoked_ownership_rejected(self):
        key = self.registry.list_servers("owner", "account")[0]["id"]
        self.owned.owned = False
        with self.assertRaises(ValueError):
            self.registry.connect("owner", key)

    def test_connected_identity_must_match(self):
        key = self.registry.list_servers("owner", "account")[0]["id"]
        self.owned.connect = Mock(return_value=SimpleNamespace(machineIdentifier="wrong"))
        with self.assertRaises(ValueError):
            self.registry.connect("owner", key)

if __name__ == "__main__":
    unittest.main()
