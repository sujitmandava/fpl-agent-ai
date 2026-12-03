"""Accounts in Google Cloud Firestore (production on Cloud Run).

Why Firestore: it's serverless like the API (no instance or connection pool
to keep warm, which matters for a service that scales to zero), it has a free
daily quota far above a small league's use, and Cloud Run reaches it with the
service's own identity, so there's no database password to manage.

Layout (``prefix`` defaults to ``fpl_``)::

    {prefix}users/{user_id}                 email, password_hash, created_at
    {prefix}users/{user_id}/teams/{team_id} settings, updated_at
    {prefix}emails/{sha256(email)}          user_id   (makes emails unique)
    {prefix}sessions/{sha256(token)}        user_id, created_at, expires_at, expires

``expires`` is a timestamp so a Firestore TTL policy can delete old sessions
(see README); expired sessions are rejected on read either way.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from google.api_core.exceptions import Conflict, NotFound
from google.cloud.firestore_v1.base_query import FieldFilter

from fpl_agent.accounts.config import AccountsConfig
from fpl_agent.accounts.security import email_key
from fpl_agent.accounts.store import Session, TeamLink, User, new_user_id

BATCH_LIMIT = 400   # Firestore allows 500 writes per batch


class FirestoreAccountStore:
    def __init__(self, client, prefix: str = "fpl_"):
        self.db = client
        self.users = client.collection(f"{prefix}users")
        self.emails = client.collection(f"{prefix}emails")
        self.sessions = client.collection(f"{prefix}sessions")

    @classmethod
    def from_config(cls, config: AccountsConfig) -> FirestoreAccountStore:
        from google.cloud import firestore
        client = firestore.Client(project=config.firestore_project, database=config.firestore_database)
        return cls(client, config.firestore_prefix)

    def _teams(self, user_id: str):
        return self.users.document(user_id).collection("teams")

    # -- users
    def create_user(self, email: str, password_hash: str) -> User | None:
        user = User(new_user_id(), email, password_hash, time.time())
        batch = self.db.batch()
        batch.create(self.emails.document(email_key(email)), {"user_id": user.id})
        batch.create(self.users.document(user.id), {
            "email": email, "password_hash": password_hash, "created_at": user.created_at})
        try:
            batch.commit()
        except Conflict:   # AlreadyExists: the email is taken
            return None
        return user

    def get_user(self, user_id: str) -> User | None:
        snap = self.users.document(user_id).get()
        if not snap.exists:
            return None
        d = snap.to_dict()
        return User(user_id, d["email"], d["password_hash"], float(d["created_at"]))

    def get_user_by_email(self, email: str) -> User | None:
        snap = self.emails.document(email_key(email)).get()
        if not snap.exists:
            return None
        user = self.get_user(snap.to_dict()["user_id"])
        return user if user and user.email == email else None

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        try:
            self.users.document(user_id).update({"password_hash": password_hash})
        except NotFound:
            pass

    def _delete_all(self, refs) -> None:
        refs = list(refs)
        for i in range(0, len(refs), BATCH_LIMIT):
            batch = self.db.batch()
            for ref in refs[i:i + BATCH_LIMIT]:
                batch.delete(ref)
            batch.commit()

    def delete_user(self, user_id: str) -> None:
        user = self.get_user(user_id)
        self.delete_user_sessions(user_id)
        refs = [d.reference for d in self._teams(user_id).stream()]
        if user is not None:
            refs.append(self.emails.document(email_key(user.email)))
        refs.append(self.users.document(user_id))
        self._delete_all(refs)

    # -- sessions
    def create_session(self, token_hash: str, user_id: str, expires_at: float) -> None:
        self.sessions.document(token_hash).create({
            "user_id": user_id, "created_at": time.time(), "expires_at": expires_at,
            "expires": datetime.fromtimestamp(expires_at, tz=timezone.utc),
        })

    def get_session(self, token_hash: str) -> Session | None:
        snap = self.sessions.document(token_hash).get()
        if not snap.exists:
            return None
        d = snap.to_dict()
        return Session(token_hash, d["user_id"], float(d["created_at"]), float(d["expires_at"]))

    def delete_session(self, token_hash: str) -> None:
        self.sessions.document(token_hash).delete()

    def delete_user_sessions(self, user_id: str, keep: str | None = None) -> None:
        docs = self.sessions.where(filter=FieldFilter("user_id", "==", user_id)).stream()
        self._delete_all(d.reference for d in docs if d.id != keep)

    # -- team settings
    def list_teams(self, user_id: str) -> list[TeamLink]:
        links = [TeamLink(int(d.id), d.to_dict()["settings"], float(d.to_dict()["updated_at"]))
                 for d in self._teams(user_id).stream()]
        return sorted(links, key=lambda t: t.updated_at, reverse=True)

    def get_team(self, user_id: str, team_id: int) -> TeamLink | None:
        snap = self._teams(user_id).document(str(int(team_id))).get()
        if not snap.exists:
            return None
        d = snap.to_dict()
        return TeamLink(int(team_id), d["settings"], float(d["updated_at"]))

    def put_team(self, user_id: str, team_id: int, settings: dict, max_teams: int) -> bool:
        ref = self._teams(user_id).document(str(int(team_id)))
        if not ref.get().exists:
            # Not transactional: two simultaneous links could pass this check
            # together. The cap only bounds storage per account, so that's fine.
            if sum(1 for _ in self._teams(user_id).limit(max_teams).stream()) >= max_teams:
                return False
        ref.set({"settings": settings, "updated_at": time.time()})
        return True

    def delete_team(self, user_id: str, team_id: int) -> bool:
        ref = self._teams(user_id).document(str(int(team_id)))
        if not ref.get().exists:
            return False
        ref.delete()
        return True
