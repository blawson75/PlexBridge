"""Plex hosted login helpers. Tokens stay in memory on the application host."""
import secrets
import time
import threading
from plexapi.myplex import MyPlexAccount, MyPlexPinLogin

class LoginRegistry:
    def __init__(self):
        self.lock = threading.RLock()
        self.pending = {}
        self.accounts = {}
        self.resources = {}

    def start(self, owner):
        if self.accounts:
            raise ValueError('One Plex account is allowed; restart the local application to change accounts')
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
        account = MyPlexAccount(token=pin.token, timeout=15)
        with self.lock:
            if self.accounts:
                raise ValueError('A Plex account is already connected')
            account_id = secrets.token_urlsafe(24)
            self.accounts[account_id] = (owner, account)
            self.pending.clear()
        return {"state": "connected", "account": account_id,
                "name": account.username}

    def list_servers(self, owner, account_id):
        entry = self.accounts.get(account_id)
        if not entry or entry[0] != owner:
            raise ValueError("Account unavailable")
        result = []
        for resource in entry[1].resources():
            if not self.eligible(resource):
                continue
            with self.lock:
                key = next((k for k, (who, old) in self.resources.items()
                            if who == owner and old.clientIdentifier == resource.clientIdentifier), None)
                if key is None:
                    key = secrets.token_urlsafe(24)
                self.resources[key] = (owner, resource)
            result.append({"id": key, "name": resource.name, "machine": resource.clientIdentifier})
        return result

    @staticmethod
    def eligible(resource):
        return (getattr(resource, "owned", None) is True
                and "server" in (resource.provides or "").split(","))

    def account_info(self, owner):
        with self.lock:
            return next(({'account': key, 'name': account.username} for key, (who, account) in self.accounts.items() if who == owner), None)

    def stable_account(self, owner):
        with self.lock:
            return next((str(account.id) for who, account in self.accounts.values()
                         if who == owner and getattr(account, 'id', None) is not None), None)

    def logout(self, owner):
        with self.lock:
            for registry in (self.pending, self.accounts, self.resources):
                for key in [k for k, v in registry.items() if v[0] == owner]:
                    registry.pop(key, None)

    def owns_session(self, owner):
        return any(entry[0] == owner for entry in self.accounts.values())

    def verify(self, owner, machine_id):
        for session_owner, account in self.accounts.values():
            if session_owner == owner:
                return any(self.eligible(r) and r.clientIdentifier == machine_id
                           for r in account.resources())
        return False

    def connect(self, owner, key):
        entry = self.resources.get(key)
        if not entry or entry[0] != owner:
            raise ValueError("Server unavailable")
        resource = entry[1]
        if not self.verify(owner, resource.clientIdentifier):
            raise ValueError('Server ownership could not be verified')
        server = resource.connect(ssl=True, timeout=15)
        if server.machineIdentifier != resource.clientIdentifier:
            raise ValueError('Server identity mismatch')
        return server
