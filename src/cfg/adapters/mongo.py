# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Mongo StorageAdapter for cfgit."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlsplit

from cfg.adapters.base import (
    AmbiguousConfig,
    ApplyItem,
    ApplyResult,
    AtomicityUnavailable,
    AtomicityReport,
    CommitOutcomeUnknown,
    HistoryEnvMismatch,
    NoSuchConfig,
    ReconcileReport,
    StaleHead,
    StaleLive,
    history_env_mismatch_message,
)
from cfg.core.config import ProjectConfig
from cfg.core.hashing import hash_doc, preserve_ignored, strip_for_hash

try:  # pragma: no cover - exercised only when mongo extra is installed
    from pymongo import ASCENDING, MongoClient
    from pymongo.client_session import ClientSession
    from pymongo.errors import OperationFailure, PyMongoError
except ModuleNotFoundError as exc:  # pragma: no cover
    raise ModuleNotFoundError("the MongoDB driver is not installed: pip install 'cfgit[mongo]' (with uvx: uvx --from 'cfgit[mcp,mongo,postgres]' cfg-mcp)") from exc


# MongoClient is thread-safe and connection-pooled by design, so one per URI can be shared
# across engines. A fresh client pays a full TLS+SRV handshake (~2s on Atlas); the UI builds
# an engine per request, so without this cache every /api/state re-handshakes. Keyed by URI.
_CLIENT_CACHE: dict[str, "MongoClient"] = {}


def _client_for(uri: str) -> "MongoClient":
    client = _CLIENT_CACHE.get(uri)
    if client is None:
        client = MongoClient(uri)
        _CLIENT_CACHE[uri] = client
    return client


class MongoAdapter:
    def __init__(self, *, project: ProjectConfig, env_name: str):
        env = project.envs[env_name]
        if not env.uri:
            raise ValueError(f"missing Mongo URI for env {env_name}")
        self.project = project
        self.env_name = env_name
        self.runtime_uri = env.runtime_uri or env.uri
        self.history_uri = env.history_uri or env.uri
        self.runtime_db_name = env.runtime_db or env.db
        self.history_db_name = env.history_db or env.db
        self.client = _client_for(self.history_uri)
        self.history_client = self.client
        self.runtime_client = self.client if self.runtime_uri == self.history_uri else _client_for(self.runtime_uri)
        self.db = self.runtime_client[self.runtime_db_name]
        self.history_db = self.history_client[self.history_db_name]
        self.history = self.history_db[project.history.history_collection]
        self.heads = self.history_db[project.history.heads_collection]
        self.refs = self.history_db[project.branches.refs_collection]

    def get_record(self, collection: str, record_id: str) -> dict | None:
        docs = list(self.db[collection].find(self._runtime_query(collection, record_id)).limit(2))
        if len(docs) > 1:
            raise AmbiguousConfig(f"{collection}:{record_id}")
        return docs[0] if docs else None

    def put_record(self, collection: str, record_id: str, doc: dict) -> None:
        self._put_record(collection, record_id, doc, session=None)

    def seed_record(self, collection: str, record_id: str, doc: dict) -> None:
        self._seed_record(collection, record_id, doc, session=None)

    def list_record_ids(self, collection: str) -> list[str]:
        coll = self.project.collection(collection)
        values = self.db[collection].distinct(coll.id_field, coll.live_when)
        return sorted(str(v) for v in values if v is not None)

    def get_records(self, collection: str, record_ids: list[str]) -> dict[str, dict]:
        """Batch of get_record: one runtime query for many ids instead of one per id.

        Raises AmbiguousConfig if any id resolves to more than one live doc, matching
        get_record's single-doc guarantee. Ids with no live doc are simply absent.
        """
        if not record_ids:
            return {}
        coll = self.project.collection(collection)
        query = {coll.id_field: {"$in": list(record_ids)}, **coll.live_when}
        out: dict[str, dict] = {}
        for doc in self.db[collection].find(query):
            rid = str(doc.get(coll.id_field))
            if rid in out:
                raise AmbiguousConfig(f"{collection}:{rid}")
            out[rid] = doc
        return out

    def get_heads(self, collection: str, record_ids: list[str]) -> dict[str, dict]:
        """Batch of get_head: two history-store queries total (head pointers, then the
        pointed-to history rows) instead of two per id."""
        if not record_ids:
            return {}
        ids = list(record_ids)
        ptrs = list(
            self.heads.find(
                {"env": self.env_name, "collection": collection, "record_id": {"$in": ids}}
            )
        )
        if not ptrs:
            return {}
        want = {str(p["record_id"]): p["head_seq"] for p in ptrs}
        rows = self.history.find(
            {
                "env": self.env_name,
                "collection": collection,
                "record_id": {"$in": list(want)},
                "seq": {"$in": sorted(set(want.values()))},
            }
        )
        out: dict[str, dict] = {}
        for row in rows:
            rid = str(row["record_id"])
            if want.get(rid) == row["seq"]:
                out[rid] = _history_row(row, with_doc=True)
        return out

    def list_history_refs(self) -> list[tuple[str, str]]:
        """Distinct (collection, record_id) pairs that have history, projected to just
        those two fields — no doc, no per-row object churn. Feeds Engine._all_refs cheaply
        (~160ms vs ~5s of pulling full rows on a remote store)."""
        cursor = self.history.find(
            {"env": self.env_name}, {"collection": 1, "record_id": 1, "_id": 0}
        )
        seen: set[tuple[str, str]] = set()
        for row in cursor:
            seen.add((str(row["collection"]), str(row["record_id"])))
        return sorted(seen)

    def get_head(self, collection: str, record_id: str) -> dict | None:
        ptr = self.heads.find_one(self._head_query(collection, record_id))
        if not ptr:
            return None
        row = self.history.find_one(
            {
                "env": self.env_name,
                "collection": collection,
                "record_id": record_id,
                "seq": ptr["head_seq"],
            }
        )
        return _history_row(row, with_doc=True) if row else None

    def query_history(
        self,
        *,
        collection: str | None = None,
        record_id: str | None = None,
        ref: str | None = None,
        as_of_recorded: datetime | None = None,
        as_of_valid: datetime | None = None,
        tag: str | None = None,
        git_sha: str | None = None,
        limit: int | None = None,
        order: str = "desc",
        with_doc: bool = False,
    ) -> list[dict]:
        query: dict[str, Any] = {"env": self.env_name}
        if collection is not None:
            query["collection"] = collection
        if record_id is not None:
            query["record_id"] = record_id
        if tag is not None:
            query["tags"] = tag
        if git_sha is not None:
            query["git_shas"] = git_sha
        if as_of_recorded is not None:
            query["recorded_at"] = {"$lte": as_of_recorded}
        if as_of_valid is not None:
            query["valid_from"] = {"$lte": as_of_valid}
            query["$or"] = [{"valid_to": None}, {"valid_to": {"$gt": as_of_valid}}]
        if ref is not None:
            if ref.startswith("@"):
                query["seq"] = int(ref[1:])
            else:
                oid = ref.removeprefix("sha256:").removeprefix("#")
                query["oid"] = {"$regex": f"^{oid}"}

        projection = None if with_doc else {"doc": 0}
        direction = -1 if order == "desc" else 1
        cursor = self.history.find(query, projection).sort(
            [("collection", ASCENDING), ("record_id", ASCENDING), ("seq", direction)]
        )
        if limit is not None:
            cursor = cursor.limit(limit)
        rows = [_history_row(row, with_doc=with_doc) for row in cursor]
        if not rows and limit != 0 and collection is not None and record_id is not None:
            self._raise_env_mismatch_if_history_exists(collection, record_id, query)
        return rows

    def list_tags(self) -> list[dict]:
        pipeline = [
            {"$match": {"env": self.env_name, "tags": {"$exists": True, "$ne": []}}},
            {"$unwind": "$tags"},
            {"$group": {"_id": "$tags", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
        ]
        return [{"tag": row["_id"], "count": row["count"]} for row in self.history.aggregate(pipeline)]

    def put_ref(self, doc: dict) -> None:
        self._put_ref(doc)

    def _put_ref(self, doc: dict, *, session: ClientSession | None = None) -> None:
        stored = deepcopy(doc)
        stored["env"] = self.env_name
        ref_type = str(stored["type"])
        ref_id = str(stored["id"])
        self.refs.replace_one(
            {"env": self.env_name, "type": ref_type, "id": ref_id},
            stored,
            upsert=True,
            session=session,
        )

    def get_ref(self, ref_type: str, ref_id: str) -> dict | None:
        row = self.refs.find_one({"env": self.env_name, "type": ref_type, "id": ref_id})
        return _ref_row(row) if row else None

    def list_refs(self, ref_type: str, **filters) -> list[dict]:
        query: dict[str, Any] = {"env": self.env_name, "type": ref_type}
        query.update({key: value for key, value in filters.items() if value is not None})
        cursor = self.refs.find(query).sort([("created_at", ASCENDING), ("id", ASCENDING)])
        return [_ref_row(row) for row in cursor]

    def delete_ref(self, ref_type: str, ref_id: str) -> None:
        self.refs.delete_one({"env": self.env_name, "type": ref_type, "id": ref_id})

    def apply(
        self,
        *,
        collection: str,
        record_id: str,
        new_doc: dict | None,
        entry: dict,
        expected_head_oid: str | None,
        expected_live_oid: str | None = None,
        make_head: bool = True,
        seed_missing: bool = False,
    ) -> ApplyResult:
        atomicity = self.check_atomicity_scope()
        if not atomicity.atomic:
            raise AtomicityUnavailable(atomicity.reason)
        for attempt in range(3):
            try:
                return self._apply_once(
                    collection=collection,
                    record_id=record_id,
                    new_doc=new_doc,
                    entry=entry,
                    expected_head_oid=expected_head_oid,
                    expected_live_oid=expected_live_oid,
                    make_head=make_head,
                    seed_missing=seed_missing,
                )
            except OperationFailure as exc:
                if attempt >= 2 or not _is_transient_transaction_error(exc):
                    raise
        raise RuntimeError("unreachable")

    def apply_many(self, *, items: list[ApplyItem], put_refs: list[dict] | None = None) -> list[ApplyResult]:
        atomicity = self.check_atomicity_scope()
        if not atomicity.atomic:
            raise AtomicityUnavailable(atomicity.reason)
        if not items:
            return []
        for attempt in range(3):
            try:
                return self._apply_many_once(items=items, put_refs=put_refs or [])
            except OperationFailure as exc:
                if attempt >= 2 or not _is_transient_transaction_error(exc):
                    raise
        raise RuntimeError("unreachable")

    def _apply_many_once(self, *, items: list[ApplyItem], put_refs: list[dict]) -> list[ApplyResult]:
        with self.client.start_session() as session:
            session.start_transaction()
            try:
                results = [self._apply_item(item, session=session) for item in items]
                for doc in put_refs:
                    self._put_ref(doc, session=session)
            except BaseException:
                session.abort_transaction()
                raise
            self._commit(session, items, results)
        return results

    def _commit(self, session: ClientSession, items: list[ApplyItem], results: list[ApplyResult]) -> None:
        """Commit, and never report a write we can't confirm. On a lost acknowledgement
        (UnknownTransactionCommitResult) retry the commit (idempotent per the transactions
        spec), then read our own history rows back to learn whether it landed."""
        lost: PyMongoError | None = None
        for _ in range(_COMMIT_ATTEMPTS):
            try:
                session.commit_transaction()
                return
            except PyMongoError as exc:
                if not _has_label(exc, "UnknownTransactionCommitResult"):
                    raise
                lost = exc
        assert lost is not None
        try:
            landed = [self._history_row_exists(item, result) for item, result in zip(items, results)]
        except PyMongoError as exc:
            raise CommitOutcomeUnknown(
                f"the database did not confirm the commit and cfgit could not check ({exc})",
                records=[_outcome_record(r) for r in results],
            ) from lost
        if all(landed):
            return  # it committed; the acknowledgement was lost on the way back
        if not any(landed):
            raise lost  # nothing landed, so retrying is safe
        raise CommitOutcomeUnknown(
            "the database reported part of an atomic commit; check every record before retrying",
            records=[_outcome_record(r) for r in results],
        )

    def _history_row_exists(self, item: ApplyItem, result: ApplyResult) -> bool:
        recorded_at = item.entry["recorded_at"]
        floor = recorded_at.replace(microsecond=(recorded_at.microsecond // 1000) * 1000)
        query = {
            "env": self.env_name,
            "collection": result.collection,
            "record_id": result.record_id,
            "seq": result.seq,
            "oid": result.oid,
            "author": item.entry.get("author"),
            # BSON dates hold milliseconds; match our own write, not an identical one by someone else
            "recorded_at": {"$gte": floor, "$lt": floor + timedelta(milliseconds=1)},
        }
        return self.history.find_one(query, projection={"_id": 1}) is not None

    def _apply_once(
        self,
        *,
        collection: str,
        record_id: str,
        new_doc: dict | None,
        entry: dict,
        expected_head_oid: str | None,
        expected_live_oid: str | None,
        make_head: bool,
        seed_missing: bool,
    ) -> ApplyResult:
        item = ApplyItem(
            collection=collection,
            record_id=record_id,
            new_doc=new_doc,
            entry=entry,
            expected_head_oid=expected_head_oid,
            expected_live_oid=expected_live_oid,
            make_head=make_head,
            seed_missing=seed_missing,
        )
        return self._apply_many_once(items=[item], put_refs=[])[0]

    def _apply_item(self, item: ApplyItem, *, session: ClientSession) -> ApplyResult:
        collection = item.collection
        record_id = item.record_id
        coll_cfg = self.project.collection(collection)
        ptr = self.heads.find_one(self._head_query(collection, record_id), session=session)
        current_head = ptr.get("head_oid") if ptr else None
        if current_head != item.expected_head_oid:
            raise StaleHead(current_head)

        if item.expected_live_oid is not None:
            live = self._get_record(collection, record_id, session=session)
            if live is None:
                raise NoSuchConfig(f"{collection}:{record_id}")
            live_oid = hash_doc(live, coll_cfg)
            if live_oid != item.expected_live_oid:
                raise StaleLive(live_oid)

        seq = int(ptr.get("head_seq", 0)) + 1 if ptr else 1
        entry = dict(item.entry)
        entry.update(
            {
                "env": self.env_name,
                "collection": collection,
                "record_id": record_id,
                "seq": seq,
            }
        )
        self.history.insert_one(entry, session=session)

        if current_head:
            self.history.update_one(
                {
                    "env": self.env_name,
                    "collection": collection,
                    "record_id": record_id,
                    "seq": ptr["head_seq"],
                    "valid_to": None,
                },
                {"$set": {"valid_to": entry["valid_from"]}},
                session=session,
            )

        if item.delete_live:
            deleted = self.db[collection].delete_one(self._runtime_query(collection, record_id), session=session)
            if deleted.deleted_count != 1:
                raise NoSuchConfig(f"{collection}:{record_id}")
        elif item.new_doc is not None:
            if item.seed_missing:
                if self._get_record(collection, record_id, session=session) is not None:
                    raise StaleLive(f"{collection}:{record_id} reappeared before restore")
                self._seed_record(collection, record_id, item.new_doc, session=session)
            else:
                self._put_record(collection, record_id, item.new_doc, session=session)

        if item.make_head:
            head_filter = self._head_query(collection, record_id)
            if ptr:
                head_filter = {
                    **head_filter,
                    "head_oid": item.expected_head_oid,
                    "head_seq": ptr["head_seq"],
                }
            result = self.heads.update_one(
                head_filter,
                {
                    "$set": {
                        "head_oid": entry["oid"],
                        "head_seq": seq,
                        "updated_at": entry["recorded_at"],
                    },
                    "$setOnInsert": {
                        "env": self.env_name,
                        "collection": collection,
                        "record_id": record_id,
                    },
                },
                upsert=not ptr,
                session=session,
            )
            if ptr and result.matched_count != 1:
                raise StaleHead(item.expected_head_oid)

        return ApplyResult(
            collection=collection,
            record_id=record_id,
            seq=seq,
            oid=entry["oid"],
            head_oid=entry["oid"],
        )

    def add_tag(self, *, collection: str, record_id: str, seq: int, tag: str) -> None:
        result = self.history.update_one(
            {"env": self.env_name, "collection": collection, "record_id": record_id, "seq": seq},
            {"$addToSet": {"tags": tag}},
        )
        if result.matched_count == 0:
            raise NoSuchConfig(f"{collection}:{record_id}@{seq}")

    def remove_tag(self, *, collection: str, record_id: str, seq: int, tag: str) -> None:
        self.history.update_one(
            {"env": self.env_name, "collection": collection, "record_id": record_id, "seq": seq},
            {"$pull": {"tags": tag}},
        )

    def list_pending(self) -> list[dict]:
        return list(self.history.find({"env": self.env_name, "pending": True}))

    def reconcile(self) -> ReconcileReport:
        return ReconcileReport(rolled_forward=[], rolled_back=[])

    def ensure_schema(self) -> None:
        self.history.create_index(
            [("env", ASCENDING), ("collection", ASCENDING), ("record_id", ASCENDING), ("oid", ASCENDING)],
        )
        self.history.create_index(
            [("env", ASCENDING), ("collection", ASCENDING), ("record_id", ASCENDING), ("seq", ASCENDING)],
            unique=True,
        )
        self.history.create_index([("env", ASCENDING), ("recorded_at", ASCENDING)])
        self.history.create_index([("env", ASCENDING), ("valid_from", ASCENDING)])
        self.history.create_index([("env", ASCENDING), ("valid_to", ASCENDING)])
        self.history.create_index([("tags", ASCENDING)])
        self.heads.create_index(
            [("env", ASCENDING), ("collection", ASCENDING), ("record_id", ASCENDING)],
            unique=True,
        )
        if self.project.branches.enabled:
            self.refs.create_index(
                [("env", ASCENDING), ("type", ASCENDING), ("id", ASCENDING)],
                unique=True,
            )
            self.refs.create_index([("env", ASCENDING), ("type", ASCENDING), ("branch", ASCENDING), ("created_at", ASCENDING)])
            self.refs.create_index([("env", ASCENDING), ("type", ASCENDING), ("status", ASCENDING), ("updated_at", ASCENDING)])

    def check_runtime_invariant(self, collection: str | None = None) -> list[str]:
        names = [collection] if collection else [c.name for c in self.project.collections]
        violations: list[str] = []
        for name in names:
            coll = self.project.collection(name)
            pipeline = [
                {"$match": coll.live_when},
                {"$group": {"_id": f"${coll.id_field}", "n": {"$sum": 1}}},
                {"$match": {"_id": {"$ne": None}, "n": {"$gt": 1}}},
                {"$sort": {"_id": 1}},
            ]
            for row in self.db[name].aggregate(pipeline):
                violations.append(f"{name}:{row['_id']} ({row['n']} live records)")
        return violations

    def write_concern_warning(self) -> str | None:
        """A warning when writes are acknowledged by the primary alone (w:0/1): a failover can
        then roll back a write cfgit already reported as committed. The connection string wins;
        otherwise the cluster default (which MongoDB reports even when implicit). None when it
        is majority or cannot be read."""
        w = self.runtime_client.write_concern.document.get("w")
        source = "the connection string"
        if w is None:
            try:
                reply = self.runtime_client.admin.command("getDefaultRWConcern")
            except Exception:  # noqa: BLE001 - needs a privilege some users lack; stay quiet
                return None
            w = (reply.get("defaultWriteConcern") or {}).get("w")
            source = f"the cluster's {reply.get('defaultWriteConcernSource', 'default')} default"
        if w in (0, 1):
            return (
                f"MongoDB acknowledges writes from the primary alone (w:{w}, from {source}): a failover can "
                "roll back a write cfgit already reported as committed. Add w=majority to the connection "
                "string (e.g. ...?replicaSet=rs0&w=majority)."
            )
        return None

    def check_atomicity_scope(self) -> AtomicityReport:
        runtime_cluster = self._cluster_name(self.runtime_client)
        history_cluster = self._cluster_name(self.history_client)
        same_client = self.runtime_client is self.history_client
        runtime_txn = self._supports_transactions(self.runtime_client)
        history_txn = self._supports_transactions(self.history_client)
        ok = same_client and runtime_txn and history_txn
        if ok:
            reason = "ok"
        elif not same_client:
            reason = (
                "runtime and cfgit history use separate Mongo clients; v1 requires one URI/client "
                "so live writes and history writes share a transaction"
            )
        else:
            reason = "Mongo deployment is not a replica set or sharded cluster"
        return AtomicityReport(
            atomic=ok,
            runtime_cluster=runtime_cluster,
            history_cluster=history_cluster,
            reason=reason,
        )

    def backend_name(self) -> str:
        return "mongo"

    def supports_transactions(self) -> bool:
        return self._supports_transactions(self.history_client)

    def authenticated_principal(self) -> str | None:
        try:
            status = self.runtime_client.admin.command("connectionStatus")
            users = ((status.get("authInfo") or {}).get("authenticatedUsers") or [])
            if users:
                user = users[0]
                name = str(user.get("user") or "").strip()
                db = str(user.get("db") or "").strip()
                if name and db:
                    return f"{name}@{db}"
                if name:
                    return name
        except Exception:
            pass
        parsed = urlsplit(self.runtime_uri)
        username = unquote(parsed.username or "").strip()
        auth_source = ""
        if parsed.query:
            for part in parsed.query.split("&"):
                key, _, value = part.partition("=")
                if key.lower() == "authsource":
                    auth_source = unquote(value)
                    break
        if username and auth_source:
            return f"{username}@{auth_source}"
        return username or None

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    # the per-store document id `cfg promote` never copies between envs
    storage_id_field = "_id"

    def prepare_insert(self, collection: str, doc: dict[str, Any]) -> dict[str, Any]:
        """Give a new doc its `_id` up front when `_id` is hashed (not in ignore_fields), so the
        version cfgit records matches what Mongo stores."""
        coll = self.project.collection(collection)
        if "_id" in doc or "_id" not in strip_for_hash({"_id": None}, coll):
            return doc
        from bson import ObjectId

        return {"_id": ObjectId(), **doc}

    def extended_json_hooks(self) -> dict[str, Any]:
        """Builders for Extended JSON wrappers that need BSON types (see cfg.core.codec)."""
        import base64

        from bson import Binary, Decimal128, ObjectId

        def binary(raw: dict[str, Any]) -> Binary:
            return Binary(base64.b64decode(raw["base64"]), int(str(raw.get("subType", "00")), 16))

        # $uuid as binary subtype 4: encodes without a client uuidRepresentation setting
        def uuid_binary(raw: str) -> Binary:
            import uuid

            return Binary(uuid.UUID(raw).bytes, 4)

        return {"$oid": ObjectId, "$numberDecimal": Decimal128, "$binary": binary, "$uuid": uuid_binary}

    def _runtime_query(self, collection: str, record_id: str) -> dict[str, Any]:
        coll = self.project.collection(collection)
        return {coll.id_field: record_id, **coll.live_when}

    def _head_query(self, collection: str, record_id: str) -> dict[str, Any]:
        return {"env": self.env_name, "collection": collection, "record_id": record_id}

    def _raise_env_mismatch_if_history_exists(
        self,
        collection: str,
        record_id: str,
        current_query: dict[str, Any],
    ) -> None:
        history_query = {key: value for key, value in current_query.items() if key != "env"}
        history_envs = self.history.distinct("env", history_query)
        if self.env_name in {str(env) for env in history_envs or []}:
            return
        head_envs = []
        if set(history_query) == {"collection", "record_id"}:
            head_envs = self.heads.distinct("env", history_query)
            if self.env_name in {str(env) for env in head_envs or []}:
                return
        other_envs = _other_env_names(history_envs, head_envs, current=self.env_name)
        if other_envs:
            raise HistoryEnvMismatch(
                history_env_mismatch_message(
                    collection=collection,
                    record_id=record_id,
                    current_env=self.env_name,
                    other_envs=other_envs,
                )
            )

    def _get_record(self, collection: str, record_id: str, *, session: ClientSession | None) -> dict | None:
        docs = list(self.db[collection].find(self._runtime_query(collection, record_id), session=session).limit(2))
        if len(docs) > 1:
            raise AmbiguousConfig(f"{collection}:{record_id}")
        return docs[0] if docs else None

    def _put_record(
        self,
        collection: str,
        record_id: str,
        doc: dict,
        *,
        session: ClientSession | None,
    ) -> None:
        coll = self.project.collection(collection)
        current = self._get_record(collection, record_id, session=session)
        if current is None:
            raise NoSuchConfig(f"{collection}:{record_id}")

        # ignored content keeps its live value (it is never hashed, diffed or written)
        effective = preserve_ignored(self._runtime_doc(collection, record_id, doc), current, coll)
        for path in coll.secret_fields:
            if _get_path(effective, path) is None:
                secret_value = _get_path(current, path)
                if secret_value is not None:
                    _set_path(effective, path, secret_value)

        protected = {"_id", *coll.ignore_fields}
        set_doc = {k: v for k, v in effective.items() if k not in protected}
        unset_doc = {
            k: ""
            for k in current
            if k not in protected and k not in effective
        }
        update: dict[str, Any] = {}
        if set_doc:
            update["$set"] = set_doc
        if unset_doc:
            update["$unset"] = unset_doc
        if not update:
            return

        result = self.db[collection].update_one(
            self._runtime_query(collection, record_id),
            update,
            session=session,
        )
        if result.matched_count == 0:
            raise NoSuchConfig(f"{collection}:{record_id}")

    def _seed_record(
        self,
        collection: str,
        record_id: str,
        doc: dict,
        *,
        session: ClientSession | None,
    ) -> None:
        if self._get_record(collection, record_id, session=session) is not None:
            raise AmbiguousConfig(f"{collection}:{record_id}")
        self.db[collection].insert_one(
            self._runtime_doc(collection, record_id, doc),
            session=session,
        )

    def _runtime_doc(self, collection: str, record_id: str, doc: dict) -> dict[str, Any]:
        coll = self.project.collection(collection)
        effective = deepcopy(doc)
        effective[coll.id_field] = record_id
        for key, configured_value in coll.live_when.items():
            effective[key] = configured_value
        return effective

    def _cluster_name(self, client: MongoClient) -> str:
        hello = client.admin.command("hello")
        hosts = ",".join(sorted(str(host) for host in hello.get("hosts", [])))
        return str(hello.get("setName") or hello.get("msg") or hello.get("me") or hosts or "standalone")

    def _supports_transactions(self, client: MongoClient) -> bool:
        hello = client.admin.command("hello")
        return bool(hello.get("setName") or hello.get("msg") == "isdbgrid")


def _history_row(row: dict[str, Any], *, with_doc: bool) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "_id" and (with_doc or key != "doc")}


def _ref_row(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != "_id"}


def _other_env_names(*env_lists: Any, current: str) -> list[str]:
    seen: set[str] = set()
    for envs in env_lists:
        for env in envs or []:
            if env is None:
                continue
            name = str(env)
            if name and name != current:
                seen.add(name)
    return sorted(seen)


def _get_path(doc: dict[str, Any], dotted: str) -> Any:
    cur: Any = doc
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(doc: dict[str, Any], dotted: str, value: Any) -> None:
    cur: Any = doc
    parts = dotted.split(".")
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


_COMMIT_ATTEMPTS = 3


def _has_label(exc: Exception, label: str) -> bool:
    has_error_label = getattr(exc, "has_error_label", None)
    return bool(callable(has_error_label) and has_error_label(label))


def _outcome_record(result: ApplyResult) -> dict:
    return {"collection": result.collection, "record_id": result.record_id, "seq": result.seq, "oid": result.oid}


def _is_transient_transaction_error(exc: OperationFailure) -> bool:
    has_error_label = getattr(exc, "has_error_label", None)
    if callable(has_error_label) and has_error_label("TransientTransactionError"):
        return True
    details = getattr(exc, "details", None) or {}
    return "TransientTransactionError" in details.get("errorLabels", [])
