"""User accounts: sign up, sign in, and per-team settings kept on the server.

Optional. With ``FPL_ACCOUNT_STORE`` unset the API serves anonymous plans
only (settings stay in the browser) and every account route answers 404.

* ``config``: settings from the environment; fails closed in production.
* ``security``: password hashing (argon2id), session tokens, rate limits.
* ``store``: the storage interface plus the SQLite store (dev and tests).
* ``firestore_store``: the Firestore store (production on Cloud Run).
* ``models``: request and settings models, every field bounded.
* ``routes``: the ``/api/auth`` and ``/api/account`` routes.
"""
