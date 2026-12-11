"""Plex hosted login helpers. Tokens stay in memory on the application host."""
import secrets
import time
from plexapi.myplex import MyPlexAccount, MyPlexPinLogin

class LoginRegistry:
    def __init__(self):
        self.pending = {}
        self.accounts = {}
        self.resources = {}

    def start(self, owner):
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        if len(self.pending) >= 16:
            raise ValueError("Too many pending logins")
        pin = MyPlexPinLogin(oauth=True, requestTimeout=15)
        key = secrets.token_urlsafe(24)
        self.pending[key] = (owner, pin, now + 180)
        return {"id": key, "url": pin.oauthUrl()}

    def poll(self, owner, key):
        entry = self.pending.get(key)
        if not entry or entry[0] != owner or entry[2] <= time.monotonic():
            raise ValueError("Login expired or unavailable")
        pin = entry[1]
        if not pin.checkLogin():
            if pin.expired:
                self.pending.pop(key, None)
                raise ValueError("Plex login expired")
            return {"state": "pending"}
        account = MyPlexAccount(token=pin.token, requestTimeout=15)
        account_id = secrets.token_urlsafe(24)
        self.accounts[account_id] = (owner, account)
        self.pending.pop(key, None)
        return {"state": "connected", "account": account_id,
                "name": account.username}

    def list_servers(self, owner, account_id):
        entry = self.accounts.get(account_id)
        if not entry or entry[0] != owner:
            raise ValueError("Account unavailable")
        result = []
        for resource in entry[1].resources():
            if "server" not in (resource.provides or "").split(","):
                continue
            key = secrets.token_urlsafe(24)
            self.resources[key] = (owner, resource)
            result.append({"id": key, "name": resource.name})
        return result

    def connect(self, owner, key):
        entry = self.resources.get(key)
        if not entry or entry[0] != owner:
            raise ValueError("Server unavailable")
        return entry[1].connect(ssl=True, timeout=15)
