# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""DB-neutral cfgit engine."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, time, timezone
import fnmatch
import hashlib
import re
import uuid
from typing import Any, Callable, TypeVar

from cfg.adapters.base import ApplyItem, AtomicityUnavailable, NoSuchConfig, StorageAdapter
from cfg.core.authz import authorize_mutation
from cfg.core.codec import decode_extended_json, encode_extended_json, type_losses, value_kind
from cfg.core.config import CollectionConfig, ProjectConfig
from cfg.core.diff import diff_values, format_diff
from cfg.core.hashing import canonical_json, hash_doc, stored_doc, strip_for_hash
from cfg.core.identity import Identity, self_asserted_identity
from cfg.core.validation import ValidationFailed, Validator, load_validator


@dataclass(frozen=True)
class RecordRef:
    collection: str
    record_id: str


@dataclass(frozen=True)
class ListOp:
    """A `cfg set` list edit: `field+=value` (append if absent) or `field-=value` (remove all)."""

    op: str  # "append" | "remove"
    value: Any


@dataclass(frozen=True)
class StatusRow:
    collection: str
    record_id: str
    state: str
    live_oid: str | None
    head_oid: str | None
    head_seq: int | None
    # when the current version took effect (head's valid_from); None if untracked
    last_changed_at: datetime | None = None


class SecretBlocked(ValueError):
    """A configured secret deny-list matched a document about to enter history."""


class TypeChangeBlocked(ValueError):
    """A write would replace a live datetime/decimal/ObjectId with a different type (usually a
    string from a JSON round-trip). Hashing renders both the same, so it is refused by default."""

    def __init__(self, type_changes: list[dict[str, str]], message: str) -> None:
        super().__init__(message)
        self.type_changes = type_changes


class BranchingDisabled(ValueError):
    """Branch/PR commands require [branches] enabled = true."""


_T = TypeVar("_T")


def _gather(tasks: list[Callable[[], _T]]) -> list[_T]:
    """Run independent, blocking adapter reads concurrently and return results in order.

    The status/ref-list path issues several store round-trips with no data dependency on
    each other (per-collection id distincts, batch heads/records, the history ref list).
    Run serially they sum one RTT each — the whole residual latency on a remote store
    (issue #31). pymongo/psycopg release the GIL during network I/O, so a thread pool turns
    that sum into ~max(single op). Falls back to serial for 0/1 task (no pool overhead).
    Exceptions propagate (first one wins), preserving the serial behavior on failure.
    """
    if len(tasks) <= 1:
        return [t() for t in tasks]
    with ThreadPoolExecutor(max_workers=min(len(tasks), 8)) as pool:
        return list(pool.map(lambda t: t(), tasks))


class Engine:
    def __init__(
        self,
        config: ProjectConfig,
        adapter: StorageAdapter,
        *,
        env: str,
        author: str | None = None,
        identity: Identity | None = None,
        notifier: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.config = config
        # called after a successful runtime write with a change event (see _notify); never
        # allowed to fail or undo the write
        self.notifier = notifier
        self.adapter = adapter
        self.env = env
        env_cfg = config.envs[env]
        self.identity = identity or self_asserted_identity(author or "", cfg=env_cfg.identity)
        self.author = self.identity.author
        # emergency override for collection validators (`--no-validate`); audited in history
        self.skip_validation = False
        self._validators: dict[str, Validator | None] = {}

    def init(self) -> dict[str, Any]:
        self._authorize("init")
        self.adapter.ensure_schema()
        return {
            "atomic": self.adapter.check_atomicity_scope(),
            "invariant_violations": self.adapter.check_runtime_invariant(),
            "branches": {
                "enabled": self.config.branches.enabled,
                "refs_collection": self.config.branches.refs_collection if self.config.branches.enabled else None,
                "default_branch": self.config.branches.default_branch,
            },
        }

    def branch_list(self) -> list[dict[str, Any]]:
        self._ensure_branching()
        default = self.config.branches.default_branch
        rows = [
            {
                "type": "branch",
                "id": default,
                "name": default,
                "base_branch": None,
                "head_commit_id": None,
                "created_at": None,
                "updated_at": None,
                "author": None,
                "message": "runtime branch",
                "runtime_mutated": False,
            }
        ]
        rows.extend(self.adapter.list_refs("branch"))
        return sorted(rows, key=lambda row: (row["name"] != default, row["name"]))

    def branch_create(self, name: str, *, from_branch: str | None = None, message: str | None = None) -> dict[str, Any]:
        self._authorize("branch")
        self._ensure_branching()
        name = _clean_branch_name(name)
        default = self.config.branches.default_branch
        base = _clean_branch_name(from_branch or default)
        if name == default:
            raise ValueError(f"{default!r} is the runtime branch and cannot be created")
        if self.adapter.get_ref("branch", name):
            raise ValueError(f"branch already exists: {name}")
        if base != default and not self.adapter.get_ref("branch", base):
            raise NoSuchConfig(f"base branch not found: {base}")
        now = self.adapter.now()
        base_ref = None if base == default else self.adapter.get_ref("branch", base)
        doc = {
            "type": "branch",
            "id": name,
            "name": name,
            "base_branch": base,
            "base_commit_id": base_ref.get("head_commit_id") if base_ref else None,
            "head_commit_id": None,
            "author": self.author,
            "message": str(message or f"create branch {name}"),
            "created_at": now,
            "updated_at": now,
            "runtime_mutated": False,
        }
        self.adapter.put_ref(doc)
        return doc

    def branch_delete(self, name: str, *, dry_run: bool = False) -> dict[str, Any]:
        """`dry_run`: the same checks, plus what would go (its draft commits); deletes nothing."""
        self._authorize("branch")
        self._ensure_branching()
        name = _clean_branch_name(name)
        default = self.config.branches.default_branch
        if name == default:
            raise ValueError(f"{default!r} is the runtime branch and cannot be deleted")
        if not self.adapter.get_ref("branch", name):
            raise NoSuchConfig(f"branch not found: {name}")
        open_prs = self.adapter.list_refs("pr", head_branch=name, status="open")
        if open_prs:
            ids = ", ".join(str(pr["id"]) for pr in open_prs)
            raise ValueError(f"branch has open PR(s): {ids}")
        if dry_run:
            drafts = self._branch_latest_by_record(name)
            return {
                "state": "would_delete",
                "branch": name,
                "commits": len(self.adapter.list_refs("branch_commit", branch=name)),
                "records": sorted(f"{r.collection}:{r.record_id}" for r in drafts),
                "runtime_mutated": False,
            }
        self.adapter.delete_ref("branch", name)
        return {"state": "deleted", "branch": name, "runtime_mutated": False}

    def branch_current(self, name: str | None) -> dict[str, Any]:
        self._ensure_branching()
        branch = _clean_branch_name(name or self.config.branches.default_branch)
        self._require_branch(branch)
        return {"branch": branch, "runtime_mutated": False}

    def branch_commit(
        self,
        branch: str,
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        message: str,
        allow_secret: bool = False,
        allow_type_change: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """`dry_run`: run every check and return the change against what the branch holds now
        (its latest draft of the record, else main's live doc); writes no ref."""
        self._authorize("commit")
        self._ensure_branching()
        branch_ref = self._require_branch(_clean_branch_name(branch))
        if branch_ref is None:
            raise ValueError("committing to main mutates runtime; omit --branch or use cfg commit on main")
        plan = self._branch_commit_plan(
            branch_ref,
            ref,
            doc,
            message=message or ("(dry-run)" if dry_run else message),
            allow_secret=allow_secret,
            allow_type_change=allow_type_change,
        )
        if plan["state"] != "ready":
            return {key: value for key, value in plan.items() if key != "branch_ref"}
        if dry_run:
            return self._branch_commit_preview(branch_ref, ref, plan)
        self.adapter.put_ref(plan["commit"])
        updated_branch = {**branch_ref, "head_commit_id": plan["commit"]["id"], "updated_at": plan["commit"]["created_at"]}
        self.adapter.put_ref(updated_branch)
        return {
            "state": "committed",
            "branch": branch_ref["name"],
            "commit_id": plan["commit"]["id"],
            "collection": ref.collection,
            "record_id": ref.record_id,
            "oid": plan["commit"]["oid"],
            "runtime_mutated": False,
        }

    def _branch_commit_preview(self, branch_ref: dict[str, Any], ref: RecordRef, plan: dict[str, Any]) -> dict[str, Any]:
        coll = self.config.collection(ref.collection)
        latest = self._branch_latest_for_record(branch_ref["name"], ref)
        before = latest["doc"] if latest else self.adapter.get_record(ref.collection, ref.record_id) or {}
        changes = diff_values(strip_for_hash(before, coll), strip_for_hash(plan["commit"]["doc"], coll))
        return {
            "state": "would_commit",
            "branch": branch_ref["name"],
            "collection": ref.collection,
            "record_id": ref.record_id,
            "against": "branch draft" if latest else "main",
            "changes": changes,
            "text": format_diff(changes),
            "new_oid": plan["commit"]["oid"],
            "runtime_mutated": False,
        }

    def branch_commit_many(
        self,
        branch: str,
        items: list[tuple[RecordRef, dict[str, Any]]],
        *,
        message: str,
        allow_secret: bool = False,
        allow_type_change: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self._authorize("commit")
        self._ensure_branching()
        branch_ref = self._require_branch(_clean_branch_name(branch))
        if branch_ref is None:
            raise ValueError("bulk branch commit needs a non-main branch")
        message = (message or "(dry-run)") if dry_run else _require_message(message)
        if not items:
            raise ValueError("bulk branch commit needs at least one item")

        seen: set[tuple[str, str]] = set()
        plans: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        for index, (ref, doc) in enumerate(items, start=1):
            key = (ref.collection, ref.record_id)
            if key in seen:
                raise ValueError(f"duplicate record in bulk branch commit: {ref.collection}:{ref.record_id}")
            seen.add(key)
            plan = self._branch_commit_plan(
                branch_ref,
                ref,
                doc,
                message=message,
                allow_secret=allow_secret,
                allow_type_change=allow_type_change,
                bulk_index=index,
                bulk_count=len(items),
            )
            if plan["state"] in {"missing", "changed_outside_cfgit"}:
                blocked.append(_branch_plan_result(plan))
            else:
                plans.append(plan)
        if blocked:
            return {"state": "blocked", "branch": branch_ref["name"], "results": [], "failed": blocked, "runtime_mutated": False}
        if dry_run:
            previews = [
                self._branch_commit_preview(branch_ref, plan["ref"], plan) if plan["state"] == "ready"
                else _branch_plan_result(plan)
                for plan in plans
            ]
            return {"state": "dry_run", "branch": branch_ref["name"], "results": previews, "runtime_mutated": False}

        results = []
        last_commit_id = branch_ref.get("head_commit_id")
        updated_at = branch_ref.get("updated_at")
        for plan in plans:
            if plan["state"] == "noop":
                results.append(_branch_plan_result(plan))
                continue
            self.adapter.put_ref(plan["commit"])
            last_commit_id = plan["commit"]["id"]
            updated_at = plan["commit"]["created_at"]
            results.append(_branch_plan_result(plan, state="committed"))
        if last_commit_id != branch_ref.get("head_commit_id"):
            self.adapter.put_ref({**branch_ref, "head_commit_id": last_commit_id, "updated_at": updated_at})
        state = "noop" if all(item["state"] == "noop" for item in results) else "committed"
        return {"state": state, "branch": branch_ref["name"], "results": results, "runtime_mutated": False}

    def branch_log(self, branch: str, *, limit: int | None = 20) -> list[dict[str, Any]]:
        self._ensure_branching()
        branch_name = _clean_branch_name(branch)
        self._require_branch(branch_name)
        rows = self.adapter.list_refs("branch_commit", branch=branch_name)
        rows = sorted(rows, key=lambda row: row["created_at"], reverse=True)
        if limit is not None:
            rows = rows[:limit]
        return rows

    def branch_diff(self, range_expr: str) -> dict[str, Any]:
        self._ensure_branching()
        base, head = _parse_branch_range(range_expr, self.config.branches.default_branch)
        if base != self.config.branches.default_branch:
            raise ValueError("v1 branch diff supports only main..<branch>")
        self._require_branch(head)
        latest = self._branch_latest_by_record(head)
        records = []
        for ref, commit in sorted(latest.items(), key=lambda item: (item[0].collection, item[0].record_id)):
            coll = self.config.collection(ref.collection)
            base_doc = self._main_doc(ref)
            left = strip_for_hash(base_doc or {}, coll)
            right = strip_for_hash(commit["doc"], coll)
            changes = diff_values(left, right)
            if changes:
                records.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "base_oid": hash_doc(base_doc, coll) if base_doc else None,
                        "branch_oid": commit["oid"],
                        "commit_id": commit["id"],
                        "changes": changes,
                    }
                )
        return {"range": f"{base}..{head}", "records": records, "runtime_mutated": False}

    def pr_create(
        self,
        *,
        base: str,
        head: str,
        message: str,
    ) -> dict[str, Any]:
        self._authorize("pr")
        self._ensure_branching()
        default = self.config.branches.default_branch
        base = _clean_branch_name(base)
        head = _clean_branch_name(head)
        if base != default:
            raise ValueError("v1 PRs can target only main")
        branch_ref = self._require_branch(head)
        if branch_ref is None:
            raise ValueError("PR head must be a non-main branch")
        commits = self.branch_log(head, limit=None)
        if not commits:
            raise ValueError(f"branch has no commits: {head}")
        latest = self._branch_latest_by_record(head)
        now = self.adapter.now()
        pr_id = f"pr_{uuid.uuid4().hex[:12]}"
        doc = {
            "type": "pr",
            "id": pr_id,
            "status": "open",
            "base_branch": base,
            "head_branch": head,
            "head_commit_id": branch_ref.get("head_commit_id"),
            "commit_ids": [row["id"] for row in commits],
            "records": [
                {
                    "collection": ref.collection,
                    "record_id": ref.record_id,
                    "commit_id": commit["id"],
                    "oid": commit["oid"],
                }
                for ref, commit in sorted(latest.items(), key=lambda item: (item[0].collection, item[0].record_id))
            ],
            "message": _require_message(message),
            "author": self.author,
            "created_at": now,
            "updated_at": now,
            "runtime_mutated": False,
        }
        self.adapter.put_ref(doc)
        return doc

    def pr_list(self, *, status: str | None = None) -> list[dict[str, Any]]:
        self._ensure_branching()
        filters = {"status": status} if status else {}
        return self.adapter.list_refs("pr", **filters)

    def pr_show(self, pr_id: str) -> dict[str, Any]:
        self._ensure_branching()
        pr = self.adapter.get_ref("pr", pr_id)
        if not pr:
            raise NoSuchConfig(f"PR not found: {pr_id}")
        return pr

    def pr_close(self, pr_id: str) -> dict[str, Any]:
        self._authorize("pr")
        self._ensure_branching()
        pr = self.pr_show(pr_id)
        if pr["status"] != "open":
            raise ValueError(f"PR is not open: {pr_id}")
        now = self.adapter.now()
        closed = {**pr, "status": "closed", "closed_at": now, "updated_at": now, "runtime_mutated": False}
        self.adapter.put_ref(closed)
        return closed

    def pr_merge(self, pr_id: str, *, message: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        """`dry_run`: every merge check (stale, drift, validation) and each record's change against
        live, without writing runtime, history or the PR."""
        self._authorize("merge")
        self._ensure_branching()
        if not dry_run:
            self._ensure_atomic("merge")
        pr = self.pr_show(pr_id)
        if pr["status"] != "open":
            raise ValueError(f"PR is not open: {pr_id}")
        if pr["base_branch"] != self.config.branches.default_branch:
            raise ValueError("v1 PR merge supports only main as base")
        branch_ref = self._require_branch(pr["head_branch"])
        if branch_ref is None:
            raise ValueError("PR head branch is main")
        if branch_ref.get("head_commit_id") != pr.get("head_commit_id"):
            return {"state": "stale", "reason": "the branch got new commits after this PR was opened",
                    "pr": pr_id, "runtime_mutated": False}
        latest = self._branch_latest_by_record(pr["head_branch"])
        if not latest:
            raise ValueError("PR has no records to merge")

        items: list[ApplyItem] = []
        expected_results: list[dict[str, Any]] = []
        merge_events: list[dict[str, Any]] = []
        previews: list[dict[str, Any]] = []
        for ref, commit in sorted(latest.items(), key=lambda item: (item[0].collection, item[0].record_id)):
            coll = self.config.collection(ref.collection)
            live = self.adapter.get_record(ref.collection, ref.record_id)
            if live is None:
                raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
            head = self.adapter.get_head(ref.collection, ref.record_id)
            expected_head = head.get("oid") if head else None
            expected_live = hash_doc(live, coll)
            base_head = (commit.get("meta") or {}).get("base_head_oid")
            if expected_head != base_head:
                return {
                    "state": "stale",
                    "reason": "main moved after this record was committed on the branch, so the draft is based on an older version",
                    "collection": ref.collection,
                    "record_id": ref.record_id,
                    "head_oid": expected_head,
                    "branch_base_oid": base_head,
                    "runtime_mutated": False,
                }
            if head and expected_live != expected_head:
                return {
                    "state": "changed_outside_cfgit",
                    "collection": ref.collection,
                    "record_id": ref.record_id,
                    "live_oid": expected_live,
                    "head_oid": expected_head,
                    "runtime_mutated": False,
                }
            validation_meta = self._validation_meta(
                ref, _with_live_secrets(commit["doc"], live, coll), coll, message=message or pr["message"]
            )
            entry = self._entry(
                ref,
                commit["doc"],
                coll,
                message=message or pr["message"],
                op="merge",
                parent_oid=expected_head,
                meta={
                    "source_pr_id": pr_id,
                    "source_branch": pr["head_branch"],
                    "source_branch_commit_id": commit["id"],
                    "source_branch_oid": commit["oid"],
                    **validation_meta,
                },
            )
            next_seq = int(head.get("seq", 0)) + 1 if head else 1
            previews.append({
                "collection": ref.collection,
                "record_id": ref.record_id,
                "state": "would_merge",
                "changes": diff_values(strip_for_hash(live, coll), strip_for_hash(commit["doc"], coll)),
            })
            merge_events.append(self._change_event(ref, live, commit["doc"], coll, next_seq, entry["oid"]))
            items.append(
                ApplyItem(
                    collection=ref.collection,
                    record_id=ref.record_id,
                    new_doc=commit["doc"],
                    entry=entry,
                    expected_head_oid=expected_head,
                    expected_live_oid=expected_live,
                    make_head=True,
                )
            )
            expected_results.append(
                {
                    "collection": ref.collection,
                    "record_id": ref.record_id,
                    "seq": next_seq,
                    "oid": entry["oid"],
                }
            )

        if dry_run:
            return {"state": "would_merge", "pr": pr_id, "results": previews, "runtime_mutated": False}
        now = self.adapter.now()
        merged_pr = {
            **pr,
            "status": "merged",
            "merged_at": now,
            "updated_at": now,
            "merge_results": expected_results,
            "runtime_mutated": True,
        }
        if len(expected_results) == 1:
            merged_pr["merge_result"] = expected_results[0]
        results = self.adapter.apply_many(items=items, put_refs=[merged_pr])
        self._notify("merge", message or pr["message"], merge_events)
        result_docs = [
            {"collection": r.collection, "record_id": r.record_id, "seq": r.seq, "oid": r.oid}
            for r in results
        ]
        out: dict[str, Any] = {"state": "merged", "pr": pr_id, "results": result_docs, "runtime_mutated": True}
        if len(result_docs) == 1:
            out.update(result_docs[0])
        return out

    def status(self, ref: RecordRef | None = None) -> list[StatusRow]:
        refs = [ref] if ref else self._all_refs(include_history=True)
        live_by_ref, head_by_ref = self._batch_live_and_heads(refs)
        rows: list[StatusRow] = []
        for item in refs:
            coll = self.config.collection(item.collection)
            key = (item.collection, item.record_id)
            live = live_by_ref.get(key)
            head = head_by_ref.get(key)
            live_oid = hash_doc(live, coll) if live else None
            head_oid = head.get("oid") if head else None
            head_seq = head.get("seq") if head else None
            if live is None and head is None:
                state = "not_found"
            elif live is None:
                # a tombstone head means cfgit deleted it (`cfg rm`); otherwise it vanished out of band
                state = "deleted" if head.get("op") == "delete" else "missing"
            elif head is None:
                state = "new"
            elif live_oid != head_oid:
                state = "changed_outside_cfgit"
            else:
                state = "clean"
            last_changed_at = (head.get("valid_from") or head.get("recorded_at")) if head else None
            if isinstance(last_changed_at, datetime):
                last_changed_at = _as_utc(last_changed_at)
            rows.append(
                StatusRow(item.collection, item.record_id, state, live_oid, head_oid, head_seq, last_changed_at)
            )
        return sorted(rows, key=lambda r: (r.collection, r.record_id))

    def _batch_live_and_heads(
        self, refs: list[RecordRef]
    ) -> tuple[dict[tuple[str, str], dict], dict[tuple[str, str], dict]]:
        """Fetch live docs and heads for many refs with as few round-trips as the adapter
        allows. If the adapter exposes batch get_records/get_heads, use one query per
        collection; otherwise fall back to per-record reads so any adapter still works.

        This is what keeps `cfg status` (and the UI's /api/state on launch) from doing a
        per-record N+1 against a remote store.
        """
        live_by_ref: dict[tuple[str, str], dict] = {}
        head_by_ref: dict[tuple[str, str], dict] = {}
        by_collection: dict[str, list[str]] = {}
        for item in refs:
            by_collection.setdefault(item.collection, []).append(item.record_id)

        batch_records = getattr(self.adapter, "get_records", None)
        batch_heads = getattr(self.adapter, "get_heads", None)
        if callable(batch_records) and callable(batch_heads):
            # One get_records + one get_heads per collection, all independent — run them
            # concurrently so their round-trips overlap instead of summing (issue #31).
            colls = list(by_collection)
            tasks: list[Callable[[], dict]] = []
            for collection in colls:
                ids = by_collection[collection]
                tasks.append(lambda c=collection, i=ids: batch_records(c, i))
                tasks.append(lambda c=collection, i=ids: batch_heads(c, i))
            results = _gather(tasks)
            for idx, collection in enumerate(colls):
                for rid, live in results[2 * idx].items():
                    live_by_ref[(collection, rid)] = live
                for rid, head in results[2 * idx + 1].items():
                    head_by_ref[(collection, rid)] = head
            return live_by_ref, head_by_ref

        for item in refs:
            live = self.adapter.get_record(item.collection, item.record_id)
            if live is not None:
                live_by_ref[(item.collection, item.record_id)] = live
            head = self.adapter.get_head(item.collection, item.record_id)
            if head is not None:
                head_by_ref[(item.collection, item.record_id)] = head
        return live_by_ref, head_by_ref

    def import_records(
        self,
        ref: RecordRef | None,
        *,
        message: str,
        allow_secret: bool = False,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        self._authorize("import")
        if not dry_run:
            self._ensure_atomic("import")
        refs = [ref] if ref else self._all_refs(include_history=False)
        results: list[dict[str, Any]] = []
        for item in refs:
            if self.adapter.get_head(item.collection, item.record_id):
                results.append({"collection": item.collection, "record_id": item.record_id, "state": "exists"})
                continue
            live = self.adapter.get_record(item.collection, item.record_id)
            if live is None:
                results.append({"collection": item.collection, "record_id": item.record_id, "state": "missing"})
                continue
            coll = self.config.collection(item.collection)
            meta = self._secret_meta(live, coll, allow_secret=allow_secret, message=message)
            entry = self._entry(item, live, coll, message=message, op="import", parent_oid=None, meta=meta)
            if dry_run:
                results.append({"collection": item.collection, "record_id": item.record_id,
                                "state": "would_import", "oid": entry["oid"]})
                continue
            result = self.adapter.apply(
                collection=item.collection,
                record_id=item.record_id,
                new_doc=None,
                entry=entry,
                expected_head_oid=None,
                expected_live_oid=None,
                make_head=True,
            )
            results.append({"collection": item.collection, "record_id": item.record_id, "state": "imported", "seq": result.seq, "oid": result.oid})
        return results

    def export_records(self, ref: RecordRef | None = None) -> dict[str, Any]:
        """Read-only snapshot of live documents into a portable, re-importable artifact.

        With a ref, exports that one record; without, exports every configured collection's live
        records. Each item carries its live doc plus the current cfgit head seq/oid (or null if
        untracked), so the snapshot records exactly which version it represents. Writes nothing.
        """
        refs = [ref] if ref else self._all_refs(include_history=False)
        live_by_ref, head_by_ref = self._batch_live_and_heads(refs)
        items: list[dict[str, Any]] = []
        for item in sorted(refs, key=lambda r: (r.collection, r.record_id)):
            live = live_by_ref.get((item.collection, item.record_id))
            if live is None:
                continue
            head = head_by_ref.get((item.collection, item.record_id))
            items.append(
                {
                    "record": f"{item.collection}:{item.record_id}",
                    "collection": item.collection,
                    "record_id": item.record_id,
                    "head_seq": head.get("seq") if head else None,
                    "head_oid": head.get("oid") if head else None,
                    "doc": encode_extended_json(live),
                }
            )
        # v2: docs are Extended JSON ({"$date": ...}) so datetimes survive the round-trip
        return {"version": 2, "kind": "cfgit-export", "count": len(items), "items": items}

    def doctor(self, ref: RecordRef | None = None, *, large_field_bytes: int = 20000) -> dict[str, Any]:
        """Read-only preflight. Walks live records and reports what would trip an
        import/commit BEFORE anything is written: secret-deny matches (grouped by
        field path), oversized fields, and id values that are not unique under
        live_when. Writes nothing. Returns a structured report plus paste-ready
        config snippets so the user can fix .cfg.toml in one pass.
        """
        refs = [ref] if ref else self._all_refs(include_history=False)
        # group secret hits by (collection, field path) so 200 docs with the same
        # schema field collapse to one actionable line.
        secret_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        large_groups: dict[tuple[str, str], dict[str, Any]] = {}
        invariant_violations = self.adapter.check_runtime_invariant(ref.collection if ref else None)
        live_by_ref, _ = self._batch_live_and_heads(refs)
        scanned = 0
        invalid: list[dict[str, Any]] = []
        for item in refs:
            live = live_by_ref.get((item.collection, item.record_id))
            if live is None:
                continue
            scanned += 1
            coll = self.config.collection(item.collection)
            try:
                validator = self.validator(coll)
                problems = validator(live) if validator else []
            except Exception as exc:  # report a broken validator instead of crashing doctor
                problems = [f"validator could not be loaded: {exc.__class__.__name__}: {exc}"]
            if problems:
                invalid.append({"collection": item.collection, "record_id": item.record_id, "problems": problems})
            scan = stored_doc(live, coll)  # same view the secret scan + storage use
            for match in _secret_matches(scan, self.config.secrets.block_fields, self.config.secrets.block_values):
                # normalize list indices so foo[0].bar and foo[3].bar group together
                norm = re.sub(r"\[\d+\]", "[]", match["path"])
                key = (item.collection, norm, match["kind"])
                g = secret_groups.setdefault(key, {"collection": item.collection, "path": norm,
                                                    "kind": match["kind"], "pattern": match["pattern"],
                                                    "count": 0, "example": item.record_id})
                g["count"] += 1
            for path, value in _walk_doc(scan):
                size = len(value) if isinstance(value, (str, bytes)) else 0
                if size >= large_field_bytes:
                    norm = re.sub(r"\[\d+\]", "[]", path)
                    key = (item.collection, norm)
                    g = large_groups.setdefault(key, {"collection": item.collection, "path": norm,
                                                       "count": 0, "max_bytes": 0, "example": item.record_id})
                    g["count"] += 1
                    g["max_bytes"] = max(g["max_bytes"], size)
        secrets = sorted(secret_groups.values(), key=lambda g: (g["collection"], g["path"]))
        large = sorted(large_groups.values(), key=lambda g: (-g["max_bytes"], g["collection"]))
        # build paste-ready fix snippets per collection. Roll each secret path UP to its
        # secret-bearing container so 9 sub-paths under ...openai_api_key collapse to the
        # one container that, stripped, removes them all. Detailed paths stay in
        # secret_blocks for transparency; suggestions stay short and pasteable.
        suggestions: dict[str, dict[str, list[str]]] = {}
        for g in secrets:
            container = _secret_container(g["path"], self.config.secrets.block_fields)
            sf = suggestions.setdefault(g["collection"], {}).setdefault("secret_fields", [])
            if container not in sf:
                sf.append(container)
        for g in large:
            ig = suggestions.setdefault(g["collection"], {}).setdefault("ignore_fields", [])
            if g["path"] not in ig:
                ig.append(g["path"])
        # drop any suggested secret_field that is a child of another suggested one
        for entry in suggestions.values():
            sf = entry.get("secret_fields")
            if sf:
                entry["secret_fields"] = [p for p in sf
                                          if not any(p != q and p.startswith(q + ".") for q in sf)]
        ok = not secrets and not large and not invariant_violations and not invalid
        return {
            "ok": ok,
            "scanned": scanned,
            "validation_failures": sorted(invalid, key=lambda r: (r["collection"], r["record_id"])),
            "secret_blocks": secrets,
            "large_fields": large,
            "key_issues": invariant_violations,
            "suggestions": suggestions,
            "large_field_bytes": large_field_bytes,
        }

    def adopt(self, ref: RecordRef, *, message: str, allow_secret: bool = False) -> dict[str, Any]:
        self._authorize("adopt")
        self._ensure_atomic("adopt")
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        coll = self.config.collection(ref.collection)
        live_oid = hash_doc(live, coll)
        head = self.adapter.get_head(ref.collection, ref.record_id)
        if head and head.get("oid") == live_oid:
            return {"state": "clean", "oid": live_oid, "seq": head.get("seq")}
        meta = {
            "bypass_detected_oid": live_oid,
            **self._secret_meta(live, coll, allow_secret=allow_secret, message=message),
        }
        entry = self._entry(
            ref,
            live,
            coll,
            message=message,
            op="adopt",
            parent_oid=head.get("oid") if head else None,
            meta=meta,
        )
        result = self.adapter.apply(
            collection=ref.collection,
            record_id=ref.record_id,
            new_doc=None,
            entry=entry,
            expected_head_oid=head.get("oid") if head else None,
            expected_live_oid=None,
            make_head=True,
        )
        return {"state": "adopted", "oid": result.oid, "seq": result.seq}

    def commit(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        message: str,
        allow_secret: bool = False,
        allow_type_change: bool = False,
        base_live_oid: str | None = None,
        extra_meta: dict[str, Any] | None = None,
        decode: bool = True,
    ) -> dict[str, Any]:
        """`base_live_oid` is the live hash `doc` was derived from (see `build_commit_doc`); if
        live moved since, the commit refuses (state `stale_base`) instead of overwriting the
        newer version. `decode=False` when `doc` already holds native values (built from live)."""
        self._authorize("commit")
        self._ensure_atomic("commit")
        coll = self.config.collection(ref.collection)
        if decode:
            doc = self.decode_doc(doc)
        doc = self._with_record_identity(ref, doc, coll)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        head = self.adapter.get_head(ref.collection, ref.record_id)
        expected_head = head.get("oid") if head else None
        expected_live = hash_doc(live, coll)
        if head and expected_live != expected_head:
            return {"state": "changed_outside_cfgit", "live_oid": expected_live, "head_oid": expected_head}
        if base_live_oid is not None and base_live_oid != expected_live:
            # another write landed after `doc` was built from live; rebuilding it is the fix
            return {"state": "stale_base", "live_oid": expected_live, "base_live_oid": base_live_oid}
        new_oid = hash_doc(doc, coll)
        if head and new_oid == expected_head:
            return {"state": "noop", "oid": new_oid, "seq": head.get("seq")}
        meta = self._secret_meta(doc, coll, allow_secret=allow_secret, message=message)
        meta.update(self._type_change_meta(live, doc, coll, allow_type_change=allow_type_change, message=message))
        meta.update(self._validation_meta(ref, _with_live_secrets(doc, live, coll), coll, message=message))
        meta.update(extra_meta or {})
        notify_op = "promote" if "promoted_from" in meta else "commit"
        entry = self._entry(ref, doc, coll, message=message, op="commit", parent_oid=expected_head, meta=meta)
        result = self.adapter.apply(
            collection=ref.collection,
            record_id=ref.record_id,
            new_doc=doc,
            entry=entry,
            expected_head_oid=expected_head,
            expected_live_oid=expected_live,
            make_head=True,
        )
        self._notify(notify_op, message, [self._change_event(ref, live, doc, coll, result.seq, result.oid)],
                     from_env=(meta.get("promoted_from") or {}).get("env"))
        return _with_text_date_warnings({"state": "committed", "oid": result.oid, "seq": result.seq}, live, doc)

    def commit_preview(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        allow_secret: bool = False,
        allow_type_change: bool = False,
        decode: bool = True,
    ) -> dict[str, Any]:
        """Dry-run of `commit` on the main-branch path: same guard order, no write.

        Returns `changed_outside_cfgit` / `noop` exactly as `commit` would, so the operator
        sees a refusal *before* attempting the write; otherwise returns `would_commit` with the
        field-level delta. Runs the secret scan so a `SecretBlocked` surfaces here too.
        """
        self._authorize("commit")
        coll = self.config.collection(ref.collection)
        if decode:
            doc = self.decode_doc(doc)
        doc = self._with_record_identity(ref, doc, coll)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        head = self.adapter.get_head(ref.collection, ref.record_id)
        expected_head = head.get("oid") if head else None
        expected_live = hash_doc(live, coll)
        if head and expected_live != expected_head:
            return {"state": "changed_outside_cfgit", "live_oid": expected_live, "head_oid": expected_head}
        new_oid = hash_doc(doc, coll)
        if head and new_oid == expected_head:
            return {"state": "noop", "oid": new_oid, "seq": head.get("seq")}
        # secret policy must fire in preview too, so it is not a surprise at commit time
        self._secret_meta(doc, coll, allow_secret=allow_secret, message="(dry-run)")
        type_meta = self._type_change_meta(live, doc, coll, allow_type_change=allow_type_change, message="(dry-run)")
        validation_meta = self._validation_meta(ref, _with_live_secrets(doc, live, coll), coll, message="(dry-run)")
        changes = diff_values(strip_for_hash(live, coll), strip_for_hash(doc, coll))
        return _with_text_date_warnings({
            "state": "would_commit",
            "type_changes": type_meta.get("type_changes", []),
            "validation_problems": validation_meta.get("validation_problems", []),
            "changes": changes,
            "text": format_diff(changes),
            "new_oid": new_oid,
            "head_oid": expected_head,
        }, live, doc)

    def build_commit_doc(
        self,
        ref: RecordRef,
        assignments: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        return self.build_commit_doc_with_base(ref, assignments)[0]

    def build_commit_doc_with_base(
        self,
        ref: RecordRef,
        assignments: list[tuple[str, Any]],
    ) -> tuple[dict[str, Any], str]:
        """Fetch the LIVE document and apply dotted-path assignments (a `ListOp` value edits a
        list in place), returning the full candidate doc for commit()/commit_preview() plus
        the live hash it was built from. Basing on live (not HEAD) means a drifted record makes
        the subsequent commit refuse; passing the hash as `commit(base_live_oid=...)` also
        refuses if live moved in between, so concurrent list edits cannot drop each other."""
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        doc = deepcopy(live)
        for path, value in assignments:
            if isinstance(value, ListOp):
                _apply_list_op(doc, path, ListOp(value.op, self._decode_value(value.value)))
            else:
                _set_dotted(doc, path, self._decode_value(value))
        return doc, hash_doc(live, self.config.collection(ref.collection))

    def commit_many(
        self,
        items: list[tuple[RecordRef, dict[str, Any]]],
        *,
        message: str,
        allow_secret: bool = False,
        allow_type_change: bool = False,
    ) -> dict[str, Any]:
        """Commit multiple full documents as one operator intent.

        The current adapter contract is per-record atomic (`apply()`), so this method does
        not pretend the whole batch is one database transaction. It does, however, preflight
        every target before writing anything. Existing drift, missing records, duplicate
        targets, and secret-policy failures block the entire batch up front.
        """
        self._authorize("commit")
        self._ensure_atomic("commit")
        message = _require_message(message)
        if not items:
            raise ValueError("bulk commit needs at least one item")

        seen: set[tuple[str, str]] = set()
        plans: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        total = len(items)
        for index, (ref, doc) in enumerate(items, start=1):
            key = (ref.collection, ref.record_id)
            if key in seen:
                raise ValueError(f"duplicate record in bulk commit: {ref.collection}:{ref.record_id}")
            seen.add(key)
            plan = self._commit_plan(
                ref,
                doc,
                message=message,
                allow_secret=allow_secret,
                allow_type_change=allow_type_change,
                bulk_index=index,
                bulk_count=total,
            )
            if plan["state"] in {"missing", "changed_outside_cfgit"}:
                blocked.append(_plan_result(plan))
            else:
                plans.append(plan)

        if blocked:
            return {"state": "blocked", "results": [], "failed": blocked}

        results: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        try:
            return self._apply_commit_plans(plans, results, events)
        finally:
            # whatever landed (even on a partial/cancelled batch) is announced once
            self._notify("commit", message, events)

    def _apply_commit_plans(
        self,
        plans: list[dict[str, Any]],
        results: list[dict[str, Any]],
        events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for offset, plan in enumerate(plans):
            if plan["state"] == "noop":
                results.append(_plan_result(plan))
                continue
            try:
                result = self.adapter.apply(
                    collection=plan["ref"].collection,
                    record_id=plan["ref"].record_id,
                    new_doc=plan["doc"],
                    entry=plan["entry"],
                    expected_head_oid=plan["expected_head"],
                    expected_live_oid=plan["expected_live"],
                    make_head=True,
                )
            except KeyboardInterrupt:
                # A cancel between per-record writes: each apply() is atomic, so already-committed
                # records are durable. Return a clean partial report (what landed, what did not)
                # instead of dying silently and leaving the operator guessing about DB state.
                pending = [_plan_result(p) for p in plans[offset:]]
                return {
                    "state": "partial",
                    "cancelled": True,
                    "results": results,
                    "failed": [],
                    "pending": pending,
                }
            except Exception as exc:
                failed = [
                    {
                        "collection": plan["ref"].collection,
                        "record_id": plan["ref"].record_id,
                        "state": "failed",
                        "error": str(exc),
                        "error_type": exc.__class__.__name__,
                    }
                ]
                pending = [_plan_result(p) for p in plans[offset + 1:]]
                return {
                    "state": "partial",
                    "results": results,
                    "failed": failed,
                    "pending": pending,
                }
            results.append(
                {
                    "collection": result.collection,
                    "record_id": result.record_id,
                    "state": "committed",
                    "seq": result.seq,
                    "oid": result.oid,
                }
            )
            coll = self.config.collection(plan["ref"].collection)
            events.append(self._change_event(plan["ref"], plan["live"], plan["doc"], coll, result.seq, result.oid))

        state = "noop" if all(item["state"] == "noop" for item in results) else "committed"
        return {"state": state, "results": results}

    def _commit_plan(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        message: str,
        allow_secret: bool,
        allow_type_change: bool = False,
        bulk_index: int | None = None,
        bulk_count: int | None = None,
    ) -> dict[str, Any]:
        coll = self.config.collection(ref.collection)
        doc = self._with_record_identity(ref, self.decode_doc(doc), coll)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            return {"ref": ref, "state": "missing"}
        head = self.adapter.get_head(ref.collection, ref.record_id)
        expected_head = head.get("oid") if head else None
        expected_live = hash_doc(live, coll)
        if head and expected_live != expected_head:
            return {
                "ref": ref,
                "state": "changed_outside_cfgit",
                "live_oid": expected_live,
                "head_oid": expected_head,
            }
        new_oid = hash_doc(doc, coll)
        if head and new_oid == expected_head:
            return {"ref": ref, "state": "noop", "oid": new_oid, "seq": head.get("seq")}
        meta = self._secret_meta(doc, coll, allow_secret=allow_secret, message=message)
        meta.update(self._type_change_meta(live, doc, coll, allow_type_change=allow_type_change, message=message))
        meta.update(self._validation_meta(ref, _with_live_secrets(doc, live, coll), coll, message=message))
        if bulk_index is not None and bulk_count is not None:
            meta = {**meta, "bulk_commit": {"index": bulk_index, "count": bulk_count}}
        entry = self._entry(ref, doc, coll, message=message, op="commit", parent_oid=expected_head, meta=meta)
        return {
            "ref": ref,
            "doc": doc,
            "live": live,
            "entry": entry,
            "expected_head": expected_head,
            "expected_live": expected_live,
            "state": "ready",
        }

    def _branch_commit_plan(
        self,
        branch_ref: dict[str, Any],
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        message: str,
        allow_secret: bool,
        allow_type_change: bool = False,
        bulk_index: int | None = None,
        bulk_count: int | None = None,
    ) -> dict[str, Any]:
        coll = self.config.collection(ref.collection)
        doc = self._with_record_identity(ref, self.decode_doc(doc), coll)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            return {"branch_ref": branch_ref, "ref": ref, "state": "missing"}
        head = self.adapter.get_head(ref.collection, ref.record_id)
        expected_head = head.get("oid") if head else None
        expected_seq = head.get("seq") if head else None
        expected_live = hash_doc(live, coll)
        if head and expected_live != expected_head:
            return {
                "branch_ref": branch_ref,
                "ref": ref,
                "state": "changed_outside_cfgit",
                "live_oid": expected_live,
                "head_oid": expected_head,
            }
        latest = self._branch_latest_for_record(branch_ref["name"], ref)
        parent_oid = latest.get("oid") if latest else expected_head
        new_oid = hash_doc(doc, coll)
        if new_oid == parent_oid:
            return {
                "branch_ref": branch_ref,
                "ref": ref,
                "state": "noop",
                "oid": new_oid,
                "commit_id": latest.get("id") if latest else None,
            }
        meta = {
            "identity": self.identity.history_meta(),
            "base_head_oid": expected_head,
            "base_head_seq": expected_seq,
            "base_live_oid": expected_live,
            "runtime_mutated": False,
            **self._secret_meta(doc, coll, allow_secret=allow_secret, message=message),
            **self._type_change_meta(live, doc, coll, allow_type_change=allow_type_change, message=message),
            **self._validation_meta(ref, _with_live_secrets(doc, live, coll), coll, message=message),
        }
        if bulk_index is not None and bulk_count is not None:
            meta["bulk_commit"] = {"index": bulk_index, "count": bulk_count}
        now = self.adapter.now()
        commit_id = f"bc_{uuid.uuid4().hex[:16]}"
        return {
            "branch_ref": branch_ref,
            "ref": ref,
            "state": "ready",
            "commit": {
                "type": "branch_commit",
                "id": commit_id,
                "branch": branch_ref["name"],
                "collection": ref.collection,
                "record_id": ref.record_id,
                "oid": new_oid,
                "parent_oid": parent_oid,
                "parent_commit_id": latest.get("id") if latest else None,
                "doc": stored_doc(doc, coll),
                "message": _require_message(message),
                "author": self.author,
                "created_at": now,
                "updated_at": now,
                "meta": meta,
                "runtime_mutated": False,
            },
        }

    def add(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        *,
        message: str,
        allow_secret: bool = False,
        dry_run: bool = False,
        extra_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a record: insert the live doc and record its first version (op "add") in one
        transaction. Refuses if a live doc with this id exists. A record previously removed with
        `cfg rm` can be added again; its history continues from the tombstone."""
        self._authorize("add")
        if not dry_run:
            self._ensure_atomic("add")
        message = (message or "(dry-run)") if dry_run else _require_message(message)
        coll = self.config.collection(ref.collection)
        doc = self._new_record_doc(ref, self.decode_doc(doc), coll)
        # head before live: a concurrent add that commits between the two reads then shows up
        # as "already exists", never as a head without a live doc
        head = self.adapter.get_head(ref.collection, ref.record_id)
        if self.adapter.get_record(ref.collection, ref.record_id) is not None:
            raise ValueError(
                f"{ref.collection}:{ref.record_id} already exists; change it with cfg commit / cfg set"
            )
        if head and head.get("op") != "delete":
            raise ValueError(
                f"{ref.collection}:{ref.record_id} has cfgit history but no live doc (deleted outside "
                f"cfgit); bring a version back with cfg restore {ref.collection}:{ref.record_id} @<seq>"
            )
        expected_head = head.get("oid") if head else None
        meta = self._secret_meta(doc, coll, allow_secret=allow_secret, message=message)
        meta.update(self._validation_meta(ref, doc, coll, message=message))
        meta.update(extra_meta or {})
        entry = self._entry(ref, doc, coll, message=message, op="add", parent_oid=expected_head, meta=meta)
        if dry_run:
            return _with_text_date_warnings({
                "state": "would_add",
                "oid": entry["oid"],
                "doc": entry["doc"],
                "parent_oid": expected_head,
                "changes": diff_values({}, strip_for_hash(doc, coll)),
            }, None, doc)
        result = self.adapter.apply(
            collection=ref.collection,
            record_id=ref.record_id,
            new_doc=doc,
            entry=entry,
            expected_head_oid=expected_head,
            expected_live_oid=None,
            make_head=True,
            seed_missing=True,
        )
        notify_op = "promote" if "promoted_from" in (extra_meta or {}) else "add"
        self._notify(notify_op, message, [self._change_event(ref, None, doc, coll, result.seq, result.oid)],
                     from_env=((extra_meta or {}).get("promoted_from") or {}).get("env"))
        return _with_text_date_warnings({"state": "added", "oid": result.oid, "seq": result.seq}, None, doc)

    def rm(self, ref: RecordRef, *, message: str, dry_run: bool = False) -> dict[str, Any]:
        """Delete a record's live doc and record a tombstone version (op "delete") carrying
        the last doc, in one transaction. `cfg restore <record> @<seq>` re-inserts it."""
        self._authorize("rm")
        if not dry_run:
            self._ensure_atomic("rm")
        message = (message or "(dry-run)") if dry_run else _require_message(message)
        coll = self.config.collection(ref.collection)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        if live is None:
            raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        head = self.adapter.get_head(ref.collection, ref.record_id)
        expected_head = head.get("oid") if head else None
        expected_live = hash_doc(live, coll)
        if head and expected_live != expected_head:
            return {"state": "changed_outside_cfgit", "live_oid": expected_live, "head_oid": expected_head}
        entry = self._entry(
            ref, live, coll, message=message, op="delete", parent_oid=expected_head,
            meta={"deleted_oid": expected_live},
        )
        # distinct from every content oid, so a tombstone head never matches a live doc
        entry["oid"] = hashlib.sha256(f"delete:{expected_live}".encode()).hexdigest()
        if dry_run:
            return {"state": "would_delete", "last_oid": expected_live, "head_seq": head.get("seq") if head else None}
        [result] = self.adapter.apply_many(
            items=[
                ApplyItem(
                    collection=ref.collection,
                    record_id=ref.record_id,
                    new_doc=None,
                    entry=entry,
                    expected_head_oid=expected_head,
                    expected_live_oid=expected_live,
                    make_head=True,
                    delete_live=True,
                )
            ]
        )
        self._notify("delete", message, [self._change_event(ref, live, None, coll, result.seq, result.oid)])
        return {"state": "deleted", "oid": result.oid, "seq": result.seq, "last_oid": expected_live}

    def _new_record_doc(self, ref: RecordRef, doc: dict[str, Any], coll: CollectionConfig) -> dict[str, Any]:
        """The doc exactly as it will be stored: id field and `live_when` values filled in,
        plus any insert-time fields the adapter needs (e.g. a Mongo `_id` that is not ignored)."""
        out = self._with_record_identity(ref, doc, coll)
        prepare = getattr(self.adapter, "prepare_insert", None)
        return prepare(ref.collection, out) if callable(prepare) else out

    def _with_record_identity(self, ref: RecordRef, doc: dict[str, Any], coll: CollectionConfig) -> dict[str, Any]:
        """Fill in the id field and `live_when` values. The adapter writes them on every write
        anyway, so hashing them now keeps the record clean: a doc that left out its id used to
        be committed without it while live kept it, which read as drift right after the write.
        A doc that contradicts them is refused."""
        out = dict(doc)
        if out.get(coll.id_field, ref.record_id) != ref.record_id:
            raise ValueError(f"doc {coll.id_field}={out.get(coll.id_field)!r} does not match record id {ref.record_id!r}")
        out[coll.id_field] = ref.record_id
        for key, value in coll.live_when.items():
            if key in out and out[key] != value:
                raise ValueError(f"doc {key}={out[key]!r} would not be live (live_when expects {value!r})")
            out[key] = value
        return out

    def restore(
        self, ref: RecordRef, target_ref: str, *, message: str, dry_run: bool = False, discard_drift: bool = False
    ) -> dict[str, Any]:
        """`discard_drift`: overwrite a live doc that was changed outside cfgit (otherwise a
        drifted record refuses). The discarded live doc is kept in the restore entry's
        `meta.discarded_drift` (secret fields stripped), so the out-of-band change stays on record."""
        self._authorize("restore")
        target = self.resolve_ref(ref, target_ref)
        if dry_run:
            return self._restore_preview(ref, target, target_ref, message=message, discard_drift=discard_drift)
        self._ensure_atomic("restore")
        return self._restore_one(ref, target, message=message, restored_from=target_ref, discard_drift=discard_drift)

    def _restore_preview(
        self, ref: RecordRef, target: dict[str, Any], target_ref: str, *, message: str, discard_drift: bool = False
    ) -> dict[str, Any]:
        """Single-record restore preview: the same checks `_restore_one` makes, plus the
        field-level changes live would undergo. Writes nothing."""
        if target.get("op") == "delete":
            raise ValueError(
                f"{target_ref} is a delete (tombstone), not a version with content; "
                f"restore the version before it, or remove the record with cfg rm"
            )
        live = self.adapter.get_record(ref.collection, ref.record_id)
        head = self.adapter.get_head(ref.collection, ref.record_id)
        if live is None:
            if not (head and head.get("op") == "delete"):
                raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
        elif head and not discard_drift:
            coll = self.config.collection(ref.collection)
            live_oid = hash_doc(live, coll)
            if live_oid != head.get("oid"):  # same answer the real restore gives
                return {"state": "changed_outside_cfgit", "live_oid": live_oid, "head_oid": head.get("oid")}
        result = self._restore_many([(ref, target)], message=message, dry_run=True, source=target_ref, extra=[],
                                    discard_drift=discard_drift)
        coll = self.config.collection(ref.collection)
        before = version_content({"doc": live}, coll) if live is not None else {}
        result["changes"] = diff_values(before, version_content(target, coll))
        return result

    def restore_system_as_of(
        self,
        when: datetime,
        *,
        message: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self._authorize("restore_system")
        if not dry_run:
            self._ensure_atomic("restore_system")
        targets: list[tuple[RecordRef, dict[str, Any]]] = []
        missing: list[dict[str, Any]] = []
        for ref in self._all_refs(include_history=True):
            rows = self.adapter.query_history(
                collection=ref.collection,
                record_id=ref.record_id,
                as_of_valid=when,
                limit=1,
                order="desc",
                with_doc=True,
            )
            if rows:
                targets.append((ref, rows[0]))
            else:
                missing.append({"collection": ref.collection, "record_id": ref.record_id, "state": "did_not_exist"})
        return self._restore_many(
            targets,
            message=message,
            dry_run=dry_run,
            source=f"as-of {when.isoformat()}",
            extra=missing,
        )

    def restore_system_tag(
        self,
        tag: str,
        *,
        message: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self._authorize("restore_system")
        if not dry_run:
            self._ensure_atomic("restore_system")
        rows = self.adapter.query_history(tag=tag, limit=None, order="desc", with_doc=True)
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["collection"], row["record_id"])
            if key not in latest or int(row["seq"]) > int(latest[key]["seq"]):
                latest[key] = row
        if not latest:
            raise NoSuchConfig(f"tag not found: {tag}")
        targets = [
            (RecordRef(collection, record_id), row)
            for (collection, record_id), row in sorted(latest.items())
        ]
        tagged_keys = set(latest)
        known_keys = {(ref.collection, ref.record_id) for ref in self._all_refs(include_history=True)}
        uncovered = [
            {"collection": collection, "record_id": record_id, "state": "not_in_tag", "tag": tag}
            for collection, record_id in sorted(known_keys - tagged_keys)
        ]
        return self._restore_many(
            targets,
            message=message,
            dry_run=dry_run,
            source=f"tag:{tag}",
            extra=uncovered,
        )

    def _restore_one(
        self,
        ref: RecordRef,
        target: dict[str, Any],
        *,
        message: str,
        restored_from: str,
        seed_missing: bool = False,
        events: list[dict[str, Any]] | None = None,
        discard_drift: bool = False,
    ) -> dict[str, Any]:
        """`events`: collect the change event instead of notifying (a system restore sends one)."""
        if target.get("op") == "delete":
            raise ValueError(
                f"{restored_from} is a delete (tombstone), not a version with content; "
                f"restore the version before it, or remove the record with cfg rm"
            )
        coll = self.config.collection(ref.collection)
        live = self.adapter.get_record(ref.collection, ref.record_id)
        head = self.adapter.get_head(ref.collection, ref.record_id)
        if live is None and not seed_missing:
            if not (head and head.get("op") == "delete"):
                raise NoSuchConfig(f"{ref.collection}:{ref.record_id}")
            seed_missing = True  # restoring a version of a record `cfg rm` deleted re-inserts it
        expected_head = head.get("oid") if head else None
        expected_live = hash_doc(live, coll) if live is not None else None
        drifted = live is not None and head is not None and expected_live != expected_head
        if drifted and not discard_drift:
            return {"state": "changed_outside_cfgit", "live_oid": expected_live, "head_oid": expected_head}
        if live is not None and not drifted and head and head.get("oid") == target.get("oid"):
            return {"state": "unchanged", "oid": head.get("oid"), "seq": head.get("seq")}
        doc = target["doc"]
        validation_meta = self._validation_meta(ref, _with_live_secrets(doc, live, coll), coll, message=message)
        meta: dict[str, Any] = {"restored_from": restored_from, **validation_meta}
        if drifted:
            # expected_live stays the drifted hash, so a change landing after this read still refuses
            meta["discarded_drift"] = {"live_oid": expected_live, "doc": stored_doc(live, coll)}
        entry = self._entry(
            ref,
            doc,
            coll,
            message=message,
            op="restore",
            parent_oid=expected_head,
            meta=meta,
        )
        result = self.adapter.apply(
            collection=ref.collection,
            record_id=ref.record_id,
            new_doc=doc,
            entry=entry,
            expected_head_oid=expected_head,
            expected_live_oid=expected_live,
            make_head=True,
            seed_missing=seed_missing,
        )
        event = self._change_event(ref, live, doc, coll, result.seq, result.oid)
        if events is None:
            self._notify("restore", message, [event])
        else:
            events.append(event)
        out = {
            "state": "restored_deleted" if seed_missing else "restored",
            "oid": result.oid,
            "seq": result.seq,
        }
        if drifted:
            out["discarded_live_oid"] = expected_live
        return out

    def _restore_many(
        self,
        targets: list[tuple[RecordRef, dict[str, Any]]],
        *,
        message: str,
        dry_run: bool,
        source: str,
        extra: list[dict[str, Any]],
        discard_drift: bool = False,
    ) -> dict[str, Any]:
        blocked: list[dict[str, Any]] = []
        plan: list[tuple[RecordRef, dict[str, Any], str, bool]] = []
        results: list[dict[str, Any]] = list(extra)

        for ref, target in targets:
            coll = self.config.collection(ref.collection)
            live = self.adapter.get_record(ref.collection, ref.record_id)
            head = self.adapter.get_head(ref.collection, ref.record_id)
            expected_head = head.get("oid") if head else None
            expected_live = hash_doc(live, coll) if live is not None else None
            seed_missing = live is None
            if live is not None and head and expected_live != expected_head and not discard_drift:
                blocked.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "changed_outside_cfgit",
                        "live_oid": expected_live,
                        "head_oid": expected_head,
                    }
                )
                continue
            if target.get("op") == "delete":
                # the record was deleted at the target point; a system restore never deletes,
                # so report it and leave the record as it is (use `cfg rm` to delete it)
                results.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "unchanged" if live is None else "deleted_at_target",
                        "seq": target.get("seq"),
                        "oid": target.get("oid"),
                    }
                )
                continue
            if live is not None and expected_head == target["oid"] and expected_live == expected_head:
                results.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "unchanged",
                        "seq": head.get("seq") if head else None,
                        "oid": expected_head,
                    }
                )
                continue
            try:
                self._validation_meta(ref, _with_live_secrets(target["doc"], live, coll), coll, message=message)
            except ValidationFailed as exc:
                blocked.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "validation_failed",
                        "problems": exc.problems,
                        "seq": target.get("seq"),
                    }
                )
                continue
            plan.append((ref, target, f"{ref.collection}:{ref.record_id}@{target['seq']}", seed_missing))

        if blocked:
            return {"state": "blocked", "source": source, "blocked": blocked, "results": results}

        if dry_run:
            preview = [
                {
                    "collection": ref.collection,
                    "record_id": ref.record_id,
                    "state": "would_seed" if seed_missing else "would_restore",
                    "from": restored_from,
                    "oid": target["oid"],
                    "seq": target["seq"],
                }
                for ref, target, restored_from, seed_missing in plan
            ]
            return {"state": "dry_run", "source": source, "results": results + preview}

        failed: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        try:
            return self._apply_restore_plan(plan, results, failed, events, message=message, source=source)
        finally:
            self._notify("restore", message, events)

    def _apply_restore_plan(
        self,
        plan: list[tuple[RecordRef, dict[str, Any], str, bool]],
        results: list[dict[str, Any]],
        failed: list[dict[str, Any]],
        events: list[dict[str, Any]],
        *,
        message: str,
        source: str,
    ) -> dict[str, Any]:
        for ref, target, restored_from, seed_missing in plan:
            try:
                result = self._restore_one(
                    ref,
                    target,
                    message=message,
                    restored_from=restored_from,
                    seed_missing=seed_missing,
                    events=events,
                )
                results.append({"collection": ref.collection, "record_id": ref.record_id, **result})
            except Exception as exc:
                failed.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "failed",
                        "error": str(exc),
                        "error_type": exc.__class__.__name__,
                        "from": restored_from,
                    }
                )
        if failed:
            return {
                "state": "partial",
                "source": source,
                "results": results,
                "failed": failed,
                "resume_token": {
                    "source": source,
                    "pending": failed,
                    "hint": "rerun the same restore command; records already at target are skipped",
                },
            }
        return {"state": "restored", "source": source, "results": results}

    def resolve_ref(self, ref: RecordRef, value: str) -> dict[str, Any]:
        if value in ("=HEAD", "HEAD"):
            head = self.adapter.get_head(ref.collection, ref.record_id)
            if not head:
                raise NoSuchConfig(f"no HEAD for {ref.collection}:{ref.record_id}")
            return head
        if value in ("=live", "live"):
            live = self.adapter.get_record(ref.collection, ref.record_id)
            if not live:
                raise NoSuchConfig(f"no live record for {ref.collection}:{ref.record_id}")
            coll = self.config.collection(ref.collection)
            return {"doc": live, "oid": hash_doc(live, coll), "seq": None}
        if value.startswith("@{") and value.endswith("}"):
            when = _parse_when(value[2:-1])
            rows = self.adapter.query_history(
                collection=ref.collection,
                record_id=ref.record_id,
                as_of_valid=when,
                limit=1,
                order="desc",
                with_doc=True,
            )
        elif value.startswith("@"):
            seq = int(value[1:])
            rows = self.adapter.query_history(collection=ref.collection, record_id=ref.record_id, ref=f"@{seq}", with_doc=True)
        elif value.startswith("tag:"):
            rows = self.adapter.query_history(collection=ref.collection, record_id=ref.record_id, tag=value[4:], with_doc=True)
        else:
            rows = self.adapter.query_history(collection=ref.collection, record_id=ref.record_id, ref=value, with_doc=True)
        if not rows:
            raise NoSuchConfig(_ref_not_found_message(value))
        if len(rows) > 1:
            raise ValueError(f"ambiguous ref: {value}")
        return rows[0]

    def diff(self, ref: RecordRef, a: str, b: str) -> list[dict[str, Any]]:
        coll = self.config.collection(ref.collection)
        return diff_values(version_content(self.resolve_ref(ref, a), coll), version_content(self.resolve_ref(ref, b), coll))

    def log(
        self,
        ref: RecordRef,
        *,
        limit: int | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """History of one record, newest first. Each entry is the stored history row (without
        the full doc) plus `changes`: the field-level diff against the previous version
        ([{path, op, before, after}], ignored fields excluded). A first version, and a version
        after a tombstone, diff against an empty doc; a tombstone (`cfg rm`) shows every field
        removed.
        See docs/HISTORY_CONTRACT.md for the stable fields."""
        coll = self.config.collection(ref.collection)
        # one extra row so the oldest returned entry still has its previous version to diff
        fetch = None if since is not None or limit is None else limit + 1
        rows = self.adapter.query_history(
            collection=ref.collection,
            record_id=ref.record_id,
            limit=fetch,
            order="desc",
            with_doc=True,
        )
        if since is not None:
            cutoff = _as_utc(since)
            keep = [row for row in rows if _as_utc(row["recorded_at"]) >= cutoff]
            if limit is not None:
                keep = keep[:limit]
        else:
            keep = rows[:limit] if limit is not None else rows
        entries = []
        for index, row in enumerate(keep):
            prev = rows[index + 1] if index + 1 < len(rows) else None
            before = {} if prev is None or prev.get("op") == "delete" else strip_for_hash(prev.get("doc") or {}, coll)
            after = {} if row.get("op") == "delete" else strip_for_hash(row.get("doc") or {}, coll)
            entry = {
                key: _as_utc(value) if isinstance(value, datetime) else value
                for key, value in row.items()
                if key != "doc"
            }
            entry["changes"] = diff_values(before, after)
            entries.append(entry)
        return entries

    def recent_history(self, *, limit: int | None = 50) -> list[dict[str, Any]]:
        rows = self.adapter.query_history(limit=None, order="desc", with_doc=False)
        rows = sorted(rows, key=lambda row: (row.get("recorded_at"), row["collection"], row["record_id"], row["seq"]), reverse=True)
        return rows[:limit] if limit is not None else rows

    def tag_list(self) -> list[dict[str, Any]]:
        """Every tag in this env with how many record versions carry it, sorted by name."""
        return self.adapter.list_tags()

    def tag(self, name: str, *, force: bool = False) -> list[dict[str, Any]]:
        """Label every record's current version. A tag name already in use is refused unless
        `force`: reusing it silently moves the rollback point `restore --tag` goes back to."""
        self._authorize("tag")
        if not force and self.adapter.query_history(tag=name, limit=1, order="desc", with_doc=False):
            raise ValueError(
                f"tag {name!r} already exists; pick a new name, or pass force to add the current "
                f"versions to it (restore --tag then uses each record's newest tagged version)"
            )
        tagged: list[dict[str, Any]] = []
        for ref in self._all_refs(include_history=True):
            head = self.adapter.get_head(ref.collection, ref.record_id)
            if not head:
                tagged.append(
                    {
                        "collection": ref.collection,
                        "record_id": ref.record_id,
                        "state": "skipped_no_head",
                    }
                )
                continue
            self.adapter.add_tag(collection=ref.collection, record_id=ref.record_id, seq=head["seq"], tag=name)
            item = {"collection": ref.collection, "record_id": ref.record_id, "state": "tagged", "oid": head["oid"]}
            live = self.adapter.get_record(ref.collection, ref.record_id)
            if head.get("op") != "delete" and live is not None and hash_doc(live, self.config.collection(ref.collection)) != head["oid"]:
                # the tag marks the last recorded version, not what is live; a restore to this
                # tag will meet that drift
                item["drifted"] = True
            tagged.append(item)
        return tagged

    def _entry(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        coll: CollectionConfig,
        *,
        message: str,
        op: str,
        parent_oid: str | None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        message = _require_message(message)
        now = self.adapter.now()
        stored = stored_doc(doc, coll)
        oid = hash_doc(stored, coll)
        return {
            "collection": ref.collection,
            "record_id": ref.record_id,
            "env": self.env,
            "seq": None,
            "oid": oid,
            "parent_oid": parent_oid,
            "doc": stored,
            "message": message,
            "author": self.author,
            "recorded_at": now,
            "valid_from": now,
            "valid_to": None,
            "valid_from_estimated": False,
            "op": op,
            "git_shas": [],
            "tags": [],
            "meta": self._history_meta(meta),
        }

    def _all_refs(self, *, include_history: bool) -> list[RecordRef]:
        refs: set[tuple[str, str]] = set()
        # The per-collection live-id lookups and the history ref list are independent
        # round-trips; run them concurrently so they overlap instead of summing (issue #31).
        colls = [coll.name for coll in self.config.collections]
        tasks: list[Callable[[], list]] = [
            lambda c=name: [(c, rid) for rid in self.adapter.list_record_ids(c)] for name in colls
        ]
        # Prefer the cheap two-field history ref list; fall back to query_history for adapters
        # that don't implement it (it materializes every non-doc field of every history row).
        list_history_refs = getattr(self.adapter, "list_history_refs", None)
        if include_history:
            if callable(list_history_refs):
                tasks.append(lambda: list(list_history_refs()))
            else:
                tasks.append(
                    lambda: [
                        (row["collection"], row["record_id"])
                        for row in self.adapter.query_history(limit=None, order="asc", with_doc=False)
                    ]
                )
        for pairs in _gather(tasks):
            refs.update(pairs)
        return [RecordRef(collection, record_id) for collection, record_id in refs]

    def _main_doc(self, ref: RecordRef) -> dict[str, Any] | None:
        head = self.adapter.get_head(ref.collection, ref.record_id)
        if head:
            return head["doc"]
        return self.adapter.get_record(ref.collection, ref.record_id)

    def _branch_latest_by_record(self, branch: str) -> dict[RecordRef, dict[str, Any]]:
        by_record: dict[RecordRef, list[dict[str, Any]]] = {}
        rows = self.adapter.list_refs("branch_commit", branch=branch)
        for row in rows:
            by_record.setdefault(RecordRef(row["collection"], row["record_id"]), []).append(row)
        latest: dict[RecordRef, dict[str, Any]] = {}
        for ref, commits in by_record.items():
            parent_ids = {row.get("parent_commit_id") for row in commits if row.get("parent_commit_id")}
            candidates = [row for row in commits if row["id"] not in parent_ids]
            if not candidates:
                candidates = commits
            latest[ref] = sorted(candidates, key=lambda row: (row["created_at"], row["id"]))[-1]
        return latest

    def _branch_latest_for_record(self, branch: str, ref: RecordRef) -> dict[str, Any] | None:
        return self._branch_latest_by_record(branch).get(ref)

    def _authorize(self, action: str) -> None:
        authorize_mutation(self.config.envs[self.env], identity=self.identity, action=action)

    def _ensure_atomic(self, action: str) -> None:
        report = self.adapter.check_atomicity_scope()
        if report.atomic:
            return
        raise AtomicityUnavailable(
            f"{self.adapter.backend_name()} cannot safely run {action}: {report.reason}. "
            "Use a transactional deployment with runtime and cfgit history co-located."
        )

    def _ensure_branching(self) -> None:
        if not self.config.branches.enabled:
            raise BranchingDisabled(
                "branching is not enabled. Add [branches] enabled = true and run cfg init."
            )

    def _require_branch(self, name: str) -> dict[str, Any] | None:
        default = self.config.branches.default_branch
        if name == default:
            return None
        branch = self.adapter.get_ref("branch", name)
        if not branch:
            raise NoSuchConfig(f"branch not found: {name}")
        return branch

    def _secret_meta(
        self,
        doc: dict[str, Any],
        coll: CollectionConfig,
        *,
        allow_secret: bool,
        message: str,
    ) -> dict[str, Any]:
        scan_doc = stored_doc(doc, coll)
        matches = _secret_matches(scan_doc, self.config.secrets.block_fields, self.config.secrets.block_values)
        if not matches:
            return {}
        if self.config.secrets.on_match == "refuse" and not allow_secret:
            # group by normalized path so list-index/duplicate hits collapse, and
            # give the exact secret_fields lines to paste — one fix pass, not N.
            seen: dict[str, str] = {}
            for item in matches:
                norm = re.sub(r"\[\d+\]", "[]", item["path"])
                seen.setdefault(norm, item["kind"])
            paths = sorted(seen)
            shown = ", ".join(f"{p} ({seen[p]})" for p in paths[:8])
            more = f" and {len(paths) - 8} more" if len(paths) > 8 else ""
            snippet = ", ".join(f'"{p}"' for p in paths)
            raise SecretBlocked(
                f"secret-like content refused in {len(paths)} field(s): {shown}{more}. "
                f"These are stripped from history if you add them to this collection's "
                f"secret_fields:\n  secret_fields = [{snippet}]\n"
                f"Run `cfg doctor` to see every collection at once, or rerun with "
                f"--allow-secret if this is intentional."
            )
        return {
            "allow_secret": bool(allow_secret),
            "allow_secret_author": self.author if allow_secret else None,
            "allow_secret_identity": self.identity.history_meta() if allow_secret else None,
            "allow_secret_reason": _require_message(message) if allow_secret else None,
            "secret_matches": matches,
            "secret_policy": self.config.secrets.on_match,
        }

    def _decode_value(self, value: Any) -> Any:
        hooks_fn = getattr(self.adapter, "extended_json_hooks", None)
        return decode_extended_json(value, hooks_fn() if callable(hooks_fn) else None)

    def decode_doc(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Decode Extended JSON wrappers (`{"$date": ...}` etc.) at every depth, using the
        adapter's hooks for driver-specific types."""
        hooks_fn = getattr(self.adapter, "extended_json_hooks", None)
        return decode_extended_json(doc, hooks_fn() if callable(hooks_fn) else None)

    def _type_change_meta(
        self,
        live: dict[str, Any],
        doc: dict[str, Any],
        coll: CollectionConfig,
        *,
        allow_type_change: bool,
        message: str,
    ) -> dict[str, Any]:
        losses = type_losses(strip_for_hash(live, coll), strip_for_hash(doc, coll))
        if not losses:
            return {}
        if not allow_type_change:
            shown = ", ".join(f"{x['path']} ({x['before_type']} -> {x['after_type']})" for x in losses[:8])
            more = f" and {len(losses) - 8} more" if len(losses) > 8 else ""
            raise TypeChangeBlocked(
                losses,
                f"write would change the type of {len(losses)} live field(s): {shown}{more}. "
                f"Hashes treat these as equal, so the change would be invisible in diffs. "
                f'Send these values as Extended JSON ({{"$date": "..."}}, {{"$numberDecimal": "..."}}, '
                f'{{"$oid": "..."}}; `cfg show <record> =live` and `cfg export` emit them), or rerun with '
                f"--allow-type-change (allow_type_change) if this is intentional."
            )
        return {
            "allow_type_change": True,
            "allow_type_change_author": self.author,
            "allow_type_change_reason": _require_message(message),
            "type_changes": losses,
        }

    def _change_event(
        self,
        ref: RecordRef,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        coll: CollectionConfig,
        seq: int,
        oid: str,
    ) -> dict[str, Any]:
        changes = diff_values(
            strip_for_hash(before, coll) if before else {},
            strip_for_hash(after, coll) if after else {},
        )
        return {
            "record": f"{ref.collection}:{ref.record_id}",
            "collection": ref.collection,
            "record_id": ref.record_id,
            "seq": seq,
            "oid": oid,
            "changed_paths": [c["path"] for c in changes],
            "changes": changes,
        }

    def _notify(
        self, op: str, message: str, events: list[dict[str, Any]], *, from_env: str | None = None
    ) -> None:
        """Hand one change event per write operation to the notifier (fail-open: a failing
        notifier never affects the write, which has already committed)."""
        notify = self.config.envs[self.env].notify
        if self.notifier is None or notify is None or not events:
            return
        records = [e for e in events if not notify.collections or e["collection"] in notify.collections]
        if not records:
            return
        if not notify.include_values:
            records = [{k: v for k, v in e.items() if k != "changes"} for e in records]
        event = {
            "env": self.env,
            "op": op,
            "author": self.author,
            "message": message,
            "at": self.adapter.now(),
            "count": len(records),
            "records": records,
        }
        if from_env:
            event["from_env"] = from_env  # promote: where the version came from
        try:
            self.notifier(event)
        except Exception:  # noqa: BLE001 - notifications are best effort by contract
            pass

    def validator(self, coll: CollectionConfig) -> Validator | None:
        if coll.name not in self._validators:
            self._validators[coll.name] = load_validator(coll, self.config.path.parent)
        return self._validators[coll.name]

    def _validation_meta(
        self,
        ref: RecordRef,
        doc: dict[str, Any],
        coll: CollectionConfig,
        *,
        message: str,
    ) -> dict[str, Any]:
        if not (coll.validate_schema or coll.validate_python):
            return {}
        try:
            validator = self.validator(coll)
            problems = validator(doc) if validator else []
        except Exception as exc:  # a validator that cannot load must not block --no-validate
            if not self.skip_validation:
                raise ValidationFailed(
                    f"{ref.collection}:{ref.record_id}",
                    [f"validator could not be loaded: {exc.__class__.__name__}: {exc}"],
                ) from exc
            problems = [f"validator could not be loaded: {exc.__class__.__name__}: {exc}"]
        if not problems:
            return {}
        if not self.skip_validation:
            raise ValidationFailed(f"{ref.collection}:{ref.record_id}", problems)
        return {
            "validation_skipped": True,
            "validation_skipped_by": self.author,
            "validation_skipped_reason": _require_message(message),
            "validation_problems": problems,
        }

    def _history_meta(self, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        out = {"identity": self.identity.history_meta()}
        out.update(meta or {})
        return out


def _with_live_secrets(doc: dict[str, Any], live: dict[str, Any] | None, coll: CollectionConfig) -> dict[str, Any]:
    """The doc as the adapter will write it: history docs have `secret_fields` stripped, and
    the adapter carries the live values over, so validate with those values back in."""
    if not live or not coll.secret_fields:
        return doc
    from cfg.core.paths import carry_missing

    out = deepcopy(doc)
    # exactly what the adapters carry over (missing or null, in each list element too)
    for path in coll.secret_fields:
        carry_missing(out, live, path)
    return out


def version_content(row: dict[str, Any], coll: CollectionConfig) -> dict[str, Any]:
    """A version's comparable content; a tombstone (`cfg rm`) is an absent doc."""
    return {} if row.get("op") == "delete" else strip_for_hash(row.get("doc") or {}, coll)


_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$")


def _with_text_date_warnings(result: dict[str, Any], live: dict[str, Any] | None, doc: dict[str, Any]) -> dict[str, Any]:
    """Flag ISO date-time strings going into fields that do not already hold text. The type
    guard protects fields that are dates live; a NEW field (or a create) has nothing to compare
    against, so `"2026-12-20T00:00:00Z"` would quietly be stored as a string. Warn, don't refuse:
    some fields really are text."""
    found: list[str] = []

    def walk(new: Any, old: Any, path: str) -> None:
        if isinstance(new, dict):
            for key, value in new.items():
                walk(value, old.get(key) if isinstance(old, dict) else None, f"{path}.{key}" if path else str(key))
        elif isinstance(new, str) and not isinstance(old, str) and _ISO_DATETIME.match(new):
            found.append(path)

    walk(doc, live or {}, "")
    if found:
        result["warnings"] = [
            {"path": path, "warning": 'looks like a date but is stored as text; send {"$date": "<iso>"} to store a date'}
            for path in found
        ]
    return result


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _require_message(message: str) -> str:
    text = str(message or "").strip()
    if not text:
        raise ValueError("message must be non-empty")
    return text


def _set_dotted(doc: dict[str, Any], path: str, value: Any) -> None:
    """Set a value at a dotted path, creating intermediate dicts. Supports list indices as
    `a.b[0]` or `a.b.0` (the index must already exist in a list). Mutates `doc` in place."""
    parts = _split_path(path)
    if not parts:
        raise ValueError("empty field path")
    cur: Any = doc
    for i, (key, is_index) in enumerate(parts):
        last = i == len(parts) - 1
        if is_index:
            if not isinstance(cur, list):
                raise ValueError(f"{path}: expected a list at index [{key}]")
            idx = int(key)
            if idx < 0 or idx >= len(cur):
                raise ValueError(f"{path}: list index [{idx}] out of range")
            if last:
                cur[idx] = value
            else:
                cur = cur[idx]
        else:
            if not isinstance(cur, dict):
                raise ValueError(f"{path}: cannot set field {key!r} on a non-object")
            if last:
                cur[key] = value
            else:
                if key not in cur:
                    cur[key] = {}
                elif not isinstance(cur[key], (dict, list)):
                    raise ValueError(
                        f"{path}: {key!r} is a scalar; refusing to overwrite it with an object"
                    )
                cur = cur[key]


def promoted_doc(
    source_doc: dict[str, Any],
    target_live: dict[str, Any] | None,
    coll: CollectionConfig,
    *,
    storage_id_field: str | None = "_id",
) -> dict[str, Any]:
    """The doc `cfg promote` writes to the target env: the source's versioned content, with
    everything env-local taken from the target instead. Ignored fields, `secret_fields` and
    `promote_ignore` paths keep the target's values (or stay absent when creating)."""
    out = strip_for_hash(source_doc, coll)
    if storage_id_field:
        # a storage id (Mongo `_id`) is never the source's; add assigns a new one
        out.pop(storage_id_field, None)
        if target_live is not None and storage_id_field in target_live:
            out[storage_id_field] = deepcopy(target_live[storage_id_field])
    if target_live is not None:
        hashed = strip_for_hash(target_live, coll)
        for key, value in target_live.items():
            if key not in hashed:
                out[key] = deepcopy(value)
    for path in (*coll.ignore_paths, *coll.secret_fields, *coll.promote_ignore):
        if "[]" in path:   # every list element (cfg.core.paths): the target's value per element
            from cfg.core.paths import drop_path, get_at, locations, set_at

            drop_path(out, path)
            for loc in locations(target_live, path) if target_live is not None else ():
                set_at(out, loc, deepcopy(get_at(target_live, loc)[1]))
            continue
        value = _get_dotted(target_live, path) if target_live is not None else _MISSING
        if value is _MISSING:
            _drop_dotted(out, path)
        else:
            _set_dotted(out, path, deepcopy(value))
    return out


def _drop_dotted(doc: dict[str, Any], path: str) -> None:
    parent_path, _, last = path.rpartition(".")
    parent = _get_dotted(doc, parent_path) if parent_path else doc
    if isinstance(parent, dict):
        parent.pop(last, None)


def _apply_list_op(doc: dict[str, Any], path: str, op: ListOp) -> None:
    """`+=` appends each value that is not already present, `-=` removes every match. A list
    value means its elements (`orgs+=["a","b"]` adds a and b), never a nested list."""
    if op.op not in {"append", "remove"}:
        raise ValueError(f"unknown list op: {op.op!r}")
    values = op.value if isinstance(op.value, list) else [op.value]
    current = _get_dotted(doc, path)
    if current is _MISSING or current is None:
        if op.op == "append":
            fresh: list[Any] = []
            for value in values:
                if not any(_same_value(item, value) for item in fresh):
                    fresh.append(value)
            _set_dotted(doc, path, fresh)
        return
    if not isinstance(current, list):
        raise ValueError(f"{path}: {'+=' if op.op == 'append' else '-='} needs an array, found {type(current).__name__}")
    if op.op == "append":
        for value in values:
            if not any(_same_value(item, value) for item in current):
                current.append(value)
    else:
        current[:] = [item for item in current if not any(_same_value(item, value) for value in values)]


_MISSING = object()


def _same_value(a: Any, b: Any) -> bool:
    """List-op equality: the same kind (so True never matches 1) and the same canonical value as
    hashing sees it (naive vs aware datetimes, Decimal vs Decimal128, bytes vs Binary, nested
    true vs 1 all compare the way the stored version would)."""
    if value_kind(a) != value_kind(b):
        return False
    return canonical_json(a) == canonical_json(b)


def _get_dotted(doc: dict[str, Any], path: str) -> Any:
    cur: Any = doc
    for key, is_index in _split_path(path):
        if is_index:
            if not isinstance(cur, list) or int(key) >= len(cur):
                return _MISSING
            cur = cur[int(key)]
        else:
            if not isinstance(cur, dict) or key not in cur:
                return _MISSING
            cur = cur[key]
    return cur


def _split_path(path: str) -> list[tuple[str, bool]]:
    """Parse `a.b[0].c` into [(a,False),(b,False),(0,True),(c,False)]. (key, is_index)."""
    out: list[tuple[str, bool]] = []
    for segment in str(path).split("."):
        if not segment:
            raise ValueError(f"invalid field path: {path!r}")
        # split trailing [n] indices off a key, e.g. "b[0][1]"
        m = re.match(r"^([^\[\]]*)((?:\[\d+\])*)$", segment)
        if not m:
            raise ValueError(f"invalid field path segment: {segment!r}")
        name, indices = m.group(1), m.group(2)
        if name:
            out.append((name, False))
        elif not indices:
            raise ValueError(f"invalid field path segment: {segment!r}")
        for idx in re.findall(r"\[(\d+)\]", indices):
            out.append((idx, True))
    return out


_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


def _clean_branch_name(name: str) -> str:
    value = str(name or "").strip()
    if not value:
        raise ValueError("branch name must be non-empty")
    if value in {".", ".."} or value.endswith("/") or value.endswith("."):
        raise ValueError(f"invalid branch name: {value}")
    if ".." in value or "//" in value or "@{" in value:
        raise ValueError(f"invalid branch name: {value}")
    if not _BRANCH_NAME_RE.match(value):
        raise ValueError(f"invalid branch name: {value}")
    return value


def _secret_matches(
    doc: dict[str, Any],
    field_patterns: tuple[str, ...],
    value_patterns: tuple[str, ...],
) -> list[dict[str, str]]:
    if not field_patterns and not value_patterns:
        return []
    matches: list[dict[str, str]] = []
    compiled = [(pattern, re.compile(pattern)) for pattern in value_patterns]
    for path, value in _walk_doc(doc):
        basename = path.rsplit(".", 1)[-1].split("[", 1)[0]
        # a credential-looking NAME only matters when the value could hold a credential:
        # `pixels_per_token = 4096` is a number, not a secret (bytes/binary still count)
        name_rules = () if value is None or isinstance(value, (bool, int, float, datetime)) else field_patterns
        for pattern in name_rules:
            if fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(basename, pattern):
                matches.append({"path": path, "kind": "field", "pattern": pattern})
                break
        if isinstance(value, str):
            for pattern, regex in compiled:
                if regex.search(value):
                    matches.append({"path": path, "kind": "value", "pattern": pattern})
                    break
    return matches


def _secret_container(path: str, field_patterns: tuple[str, ...]) -> str:
    """Roll a dotted path up to its shallowest secret-bearing segment, so a stripping
    suggestion covers the whole subtree. For
    `cached_schema...properties.openai_api_key.type` with a `*api_key*` pattern, returns
    `cached_schema...properties.openai_api_key` (stripping that removes all its children).
    If no segment matches a field pattern (e.g. a value-only match), returns path as-is."""
    segments = path.split(".")
    for i, seg in enumerate(segments):
        base = seg.split("[", 1)[0]
        if any(fnmatch.fnmatchcase(base, pat) for pat in field_patterns):
            return ".".join(segments[: i + 1])
    return path


def _plan_result(plan: dict[str, Any]) -> dict[str, Any]:
    ref = plan["ref"]
    result = {"collection": ref.collection, "record_id": ref.record_id, "state": plan["state"]}
    for key in ("oid", "seq", "live_oid", "head_oid"):
        if key in plan:
            result[key] = plan[key]
    return result


def _branch_plan_result(plan: dict[str, Any], *, state: str | None = None) -> dict[str, Any]:
    ref = plan["ref"]
    result = {
        "collection": ref.collection,
        "record_id": ref.record_id,
        "state": state or plan["state"],
        "runtime_mutated": False,
    }
    if plan.get("commit"):
        result["commit_id"] = plan["commit"]["id"]
        result["oid"] = plan["commit"]["oid"]
    for key in ("oid", "commit_id", "live_oid", "head_oid"):
        if key in plan and key not in result:
            result[key] = plan[key]
    return result


def _ref_not_found_message(value: str) -> str:
    if value.isdecimal():
        return f"ref not found: {value} (sequence refs use @{value}; bare values are oid prefixes)"
    return f"ref not found: {value}"


def _parse_branch_range(value: str, default_branch: str) -> tuple[str, str]:
    raw = str(value or "").strip()
    if ".." not in raw:
        raise ValueError("branch range must look like main..<branch>")
    base, head = raw.split("..", 1)
    return _clean_branch_name(base or default_branch), _clean_branch_name(head)


def _walk_doc(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        out: list[tuple[str, Any]] = []
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            out.extend(_walk_doc(child, path))
        return out
    if isinstance(value, list):
        out = []
        for index, child in enumerate(value):
            out.extend(_walk_doc(child, f"{prefix}[{index}]"))
        return out
    return [(prefix, value)]


def _parse_when(raw: str) -> datetime:
    value = raw.strip()
    date_only = len(value) == 10 and value[4] == "-" and value[7] == "-"
    if date_only:
        dt = datetime.combine(datetime.fromisoformat(value).date(), time.max)
    else:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
