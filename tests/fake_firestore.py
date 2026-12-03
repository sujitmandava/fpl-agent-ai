"""Just enough of the Firestore client for FirestoreAccountStore, in memory.

Covers what the store calls: collections and subcollections, document
get/set/create/update/delete, ``where(filter=FieldFilter(...))``, ``limit``,
``stream`` and write batches (all-or-nothing, ``create`` fails if the
document exists). Not a general Firestore emulator.
"""

from __future__ import annotations

import copy

from google.api_core.exceptions import AlreadyExists, NotFound


class FakeFirestore:
    def __init__(self):
        self.docs: dict[tuple[str, ...], dict] = {}

    def collection(self, name: str) -> Collection:
        return Collection(self, (name,))

    def batch(self) -> Batch:
        return Batch(self)


class Snapshot:
    def __init__(self, ref: DocRef, data: dict | None):
        self.reference, self._data = ref, data

    @property
    def id(self) -> str:
        return self.reference.id

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict | None:
        return copy.deepcopy(self._data)


class DocRef:
    def __init__(self, db: FakeFirestore, path: tuple[str, ...]):
        self.db, self.path = db, path

    @property
    def id(self) -> str:
        return self.path[-1]

    def collection(self, name: str) -> Collection:
        return Collection(self.db, self.path + (name,))

    def get(self) -> Snapshot:
        return Snapshot(self, self.db.docs.get(self.path))

    def set(self, data: dict) -> None:
        self.db.docs[self.path] = copy.deepcopy(data)

    def create(self, data: dict) -> None:
        if self.path in self.db.docs:
            raise AlreadyExists("exists")
        self.set(data)

    def update(self, data: dict) -> None:
        if self.path not in self.db.docs:
            raise NotFound("missing")
        self.db.docs[self.path].update(copy.deepcopy(data))

    def delete(self) -> None:
        self.db.docs.pop(self.path, None)


class Collection:
    def __init__(self, db: FakeFirestore, path: tuple[str, ...], filters=(), max_n=None):
        self.db, self.path, self.filters, self.max_n = db, path, filters, max_n

    def document(self, doc_id: str) -> DocRef:
        return DocRef(self.db, self.path + (doc_id,))

    def where(self, *, filter) -> Collection:
        return Collection(self.db, self.path, self.filters + (filter,), self.max_n)

    def limit(self, n: int) -> Collection:
        return Collection(self.db, self.path, self.filters, n)

    def stream(self):
        n = len(self.path)
        out = []
        for path, data in list(self.db.docs.items()):
            if len(path) != n + 1 or path[:n] != self.path:
                continue
            if all(f.op_string == "==" and data.get(f.field_path) == f.value for f in self.filters):
                out.append(Snapshot(DocRef(self.db, path), data))
        return iter(out[: self.max_n] if self.max_n is not None else out)


class Batch:
    def __init__(self, db: FakeFirestore):
        self.db, self.ops = db, []

    def create(self, ref: DocRef, data: dict) -> None:
        self.ops.append(("create", ref, data))

    def delete(self, ref: DocRef) -> None:
        self.ops.append(("delete", ref, None))

    def commit(self) -> None:
        if any(op == "create" and ref.path in self.db.docs for op, ref, _ in self.ops):
            raise AlreadyExists("exists")
        for op, ref, data in self.ops:
            ref.set(data) if op == "create" else ref.delete()
