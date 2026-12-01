"""Review and offload exact local migration copies with proven remote bytes."""
from __future__ import annotations

import os
import re
import subprocess
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

from . import activity_cleanup as activity
from . import archive_services as services
from . import object_storage_offload as offload
from . import object_storage_adoption as adoption
from . import object_storage_cleanup as cleanup
from . import object_storage_preservation as preservation
from . import object_storage_restore as restore
from . import object_storage_setup_registration as setup
from .remote_preservation_proof import PreservationVerifier, ProofStore
from .operation_cancellation import checkpoint
from .process_launch import noninteractive_creationflags


class MigrationOffloadError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _normalized(text):
    return unicodedata.normalize("NFC", unquote(text)).casefold()


def _protected_directory(path, source, cache):
    """Keep nested projects and administration folders out of an export."""
    if path == source:
        return False
    if path not in cache:
        marked = (path.name.casefold() == ".git" or os.path.lexists(path / ".git")
                  or os.path.lexists(path / "archive.yml"))
        cache[path] = marked or _protected_directory(path.parent, source, cache)
    return cache[path]


def _tracked_files(source):
    if not any(os.path.lexists(directory / ".git") for directory in (source, *source.parents)):
        return set()
    try:
        result = subprocess.run(["git", "--no-optional-locks", "-C", str(source), "ls-files", "-z", "--", "."],
                                capture_output=True, timeout=30, creationflags=noninteractive_creationflags())
    except (OSError, subprocess.TimeoutExpired):
        raise MigrationOffloadError("migration_git_inventory_unavailable") from None
    if result.returncode:
        raise MigrationOffloadError("migration_git_inventory_unavailable")
    return {source / os.fsdecode(name) for name in result.stdout.split(b"\0") if name}


def _protected_source(root, source):
    if any(part.casefold() == ".git" for part in source.parts):
        return True
    owners = (directory for directory in (source, *source.parents) if os.path.lexists(directory / "archive.yml"))
    owner = next(owners, None)
    if owner is None:
        return False
    if owner != root or source == root:
        return True
    protected = {"zettels", "inbox", "views", "objects", "db", "profiles", "receipts", "ops", "workbench",
                 "workpacks", "source-maps", "zettel-kasten", "drafts", "exports", "backups", "snapshots"}
    policies = services.read_archive_config(root).get("root_policy", {})
    if not isinstance(policies, dict):
        return True
    for value in policies.values():
        if isinstance(value, str) and Path(value).parts:
            protected.add(Path(value).parts[0].casefold())
    name = source.relative_to(root).parts[0].casefold()
    return name.startswith(".") or name in protected


def protect_local_references(root, inventory):
    """Protect local locators even when they coexist with durable objet links.

    A filename (including a relative, percent-encoded or wiki link) is a
    conservative match. Index by a filename token so a large ledger is not
    searched once per note per object. Ambiguous basenames protect every copy.
    """
    from .activity_cleanup_streams import inventory as stream_inventory
    candidates = inventory["matches"]
    source = Path(inventory["folder"])
    tracked = _tracked_files(source)
    protected_source = _protected_source(root, source)
    names_by_token = {}
    for item in candidates:
        name = _normalized(Path(item["path"]).name)
        # Ignore token length as a boundary: frontmatter and relative paths
        # can legitimately join a name to punctuation.
        tokens = re.findall(r"[^\W_]+", name)
        token = max(tokens, key=len, default="")
        names_by_token.setdefault(token, set()).add(name)
    referenced = set()
    for note in services.iter_zettel_paths(root):
        try:
            raw = note.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise MigrationOffloadError("migration_note_references_unreadable") from None
        # A durable SHA reference still opens after migration; an explicit
        # link to a file named by the same bare digest remains a local locator.
        text = _normalized(services.OBJET_REF_TOKEN_RE.sub("", raw))
        # Markdown backslash-escaped punctuation is part of the filename.
        text = re.sub(r"\\([!#$%&'()*+,./:;<=>?@\[\]^_`{|}~-])", r"\1", text)
        tokens = set(re.findall(r"[^\W_]+", text))
        tokens.add("")
        for token in tokens & names_by_token.keys():
            referenced.update(name for name in names_by_token[token] if name in text)
    mounted = []
    profile_path = services.archive_internal_path(root, services.SOURCE_ROOTS_LOCAL_PROFILE)
    if profile_path.exists():
        document = services.load_yaml(profile_path.read_text(encoding="utf-8-sig"))
        if not isinstance(document, dict) or not isinstance(document.get("sources"), dict):
            raise MigrationOffloadError("migration_source_binding_unreadable")
        profiles = document["sources"].values()
    else:
        profiles = ()
    for profile in profiles:
        if not isinstance(profile, dict):
            raise MigrationOffloadError("migration_source_binding_unreadable")
        if not isinstance(profile.get("path"), str) or not Path(profile["path"]).is_absolute():
            raise MigrationOffloadError("migration_source_binding_unreadable")
        mounted.append(Path(profile["path"]).resolve())
    allowed, held = [], list(inventory["held"])
    directories = {}
    for item in candidates:
        path = Path(item["path"])
        if protected_source or path in tracked or _protected_directory(path.parent, source, directories):
            reason = "protected_project_directory"
        elif _normalized(path.name) in referenced or any(path.is_relative_to(parent) for parent in mounted):
            reason = "local_path_dependency"
        elif not item["state"]["identity"]["inode"]:
            reason = "local_identity_unavailable"
        else:
            try:
                streams = stream_inventory(path, item["state"])
            except (OSError, activity.ActivityCleanupError, services.ArchiveServiceError, ValueError):
                reason = "local_copy_changed_or_unreadable"
            else:
                reason = "local_alternate_streams" if streams else None
        if reason:
            held.append({**item, "reason": reason})
        else:
            allowed.append(item)
    return {**inventory, "matches": allowed, "held": held}


def _record_status(rows, size, old_ref, provider, mapped_key, store_ref):
    if not rows:
        return "manifest_record_missing"
    if len(rows) != 1 or rows[0]["size_bytes"] != size:
        return "manifest_definition_conflict"
    if rows[0].get("provenance", {}).get("source") != "prehashed_external_objet_ledger":
        return "protected_provenance"
    if not mapped_key:
        return "remote_key_missing"
    locations = [loc for loc in rows[0]["locations"]
                 if isinstance(loc, dict) and loc.get("provider") == "object_storage"
                 and loc.get("provider_kind") == provider and loc.get("store_ref") == old_ref
                 and loc.get("availability") in {"declared_uploaded", "wom_uploaded"}]
    if not locations:
        return "historical_upload_record_missing"
    if any(loc.get("remote_key") and loc["remote_key"] != mapped_key for loc in locations):
        return "historical_key_conflict"
    current = [loc for loc in rows[0]["locations"] if isinstance(loc, dict)
               and loc.get("provider") == "object_storage" and loc.get("provider_kind") == provider
               and loc.get("store_ref") == store_ref and loc.get("availability") == "wom_uploaded"]
    if len(current) > 1 or any(loc.get("remote_key") != mapped_key for loc in current):
        return "registered_key_conflict"
    return None


def match_inventory(archive_root, *, folder, ledgers, key_map, old_ref, store_ref,
                    provider="cloudflare-r2", only=None, sha256_field="sha256", size_field="bytes", progress=None):
    root = services.require_existing_archive_root(archive_root)
    source = activity._safe_path(folder).resolve()
    if not source.is_dir() or root.resolve().is_relative_to(source):
        raise MigrationOffloadError("migration_source_root_invalid")
    if not old_ref or not services.safe_object_storage_ref(old_ref):
        raise MigrationOffloadError("migration_historical_store_invalid")
    # Validate the explicitly selected current store independently of the old
    # label. Neither a label nor this setup record proves any remote bytes.
    restore._require_setup_evidence(root, provider_kind=provider, store_ref=store_ref)
    paths = [activity._safe_path(path) for path in ledgers]
    key_map = activity._safe_path(key_map)
    evidence_files = {path.resolve() for path in [*paths, key_map]}
    ledger = services.read_prehashed_objet_ledgers(paths, sha256_field=sha256_field,
        size_field=size_field, mime_field="mime", max_rows=100000)
    if ledger["blockers"] or ledger["invalid_row_count"] or ledger["truncated"] or not ledger["unique_objects"]:
        raise MigrationOffloadError("migration_ledger_invalid")
    mapping = services.read_object_storage_key_map(key_map, max_entries=services.OBJECT_STORAGE_KEY_MAP_MAX_ENTRIES,
                                                  hold_conflicts=True)
    if mapping["blockers"]:
        raise MigrationOffloadError("migration_key_map_invalid")
    keys = mapping["map"]
    key_counts = Counter(keys.values())
    ambiguous = mapping["conflicting_keys"]
    contested_keys = {key for alternatives in ambiguous.values() for key in alternatives}
    _, groups = preservation._read_manifest_groups(root, progress=progress)
    sizes = {item["sha256"]: item["size_bytes"] for item in ledger["unique_objects"]}
    if only is not None:
        selected = restore._object_id(only)[7:]
        if selected not in sizes:
            raise MigrationOffloadError("migration_selected_object_missing")
        sizes = {selected: sizes[selected]}
    wanted_sizes = set(sizes.values())
    retention = offload._draft_retention_evidence(root)
    if retention.unreadable_draft_count or retention.unreadable_fidelity_receipt_count:
        raise MigrationOffloadError("migration_retention_evidence_unreadable")
    matched, held, found = [], [], set()
    managed = {}
    for digest, size in sizes.items():
        oid = "sha256:" + digest
        if oid not in groups:
            continue
        managed_path = services.archive_internal_path(root, restore._logical_key(oid))
        if os.path.lexists(managed_path) and restore._destination_state(root, oid, size, heartbeat=checkpoint) == "present_verified":
            managed[oid] = size
    outside = Counter()
    entries = activity._inventory(source)
    for index, entry in enumerate(entries, 1):
        checkpoint()
        if progress and (index == 1 or index % 100 == 0):
            progress("migration-inventory", "checking local files", index, len(entries))
        if entry["kind"] == "directory":
            continue
        path = source / entry["relative"]
        if entry["kind"] != "file" or entry["size"] not in wanted_sizes:
            outside["count"] += 1
            outside["bytes"] += entry["size"]
            continue
        if (path in evidence_files or entry["possible_secret_config"]
                or any(part.casefold() == ".git" for part in Path(entry["relative"]).parts)):
            held.append({"path": str(path), "reason": "protected_file", "size": entry["size"]})
            continue
        try:
            state = activity.file_state(path)
        except (activity.ActivityCleanupError, OSError):
            held.append({"path": str(path), "reason": "local_identity_unavailable", "size": entry["size"]})
            continue
        digest = state["sha256"]
        if digest not in sizes:
            outside["count"] += 1
            outside["bytes"] += entry["size"]
            continue
        found.add(digest)
        oid = "sha256:" + digest
        key = keys.get(digest)
        reason = _record_status(groups.get(oid), sizes[digest], old_ref, provider, key, store_ref)
        if state["size"] != sizes[digest]:
            reason = "ledger_size_mismatch"
        elif digest in ambiguous:
            reason = "historical_key_conflict"
        elif key and (key_counts[key] != 1 or key in contested_keys):
            reason = "remote_key_shared_by_multiple_objects"
        elif oid in retention.referenced or oid in retention.fidelity_sources:
            reason = "protected_by_draft"
        if path == root / restore._logical_key(oid):
            reason = "archive_managed_path"
        item = {"path": str(path), "object_id": oid, "size": state["size"]}
        if reason:
            held.append({**item, "reason": reason})
        else:
            matched.append({**item, "state": state, "remote_key": key})
    return protect_local_references(root, {"matches": matched, "held": held, "folder": str(source),
            "outside_selection_count": outside["count"], "outside_selection_bytes": outside["bytes"],
            "skipped_ledger_rows": ledger["skipped_row_count"],
            "missing_local_objects": len(sizes.keys() - found),
            "managed_files": len(managed), "managed_bytes": sum(managed.values())})


def local_preview(inventory):
    matches = inventory["matches"]
    held = inventory["held"]
    return {"schema": "wom-kit/migration-offload-local-preview/v1", "ok": True,
            "state": "local_inventory_matched", "dry_run": True,
            "migration_folder": {"awaiting_remote_check_count": len(matches),
                                 "awaiting_remote_check_bytes": sum(item["size"] for item in matches),
                                 "held_count": len(held), "held_bytes": sum(item["size"] for item in held),
                                 "held_reasons": dict(Counter(item["reason"] for item in held)),
                                 "missing_local_object_count": inventory["missing_local_objects"]},
            "managed_folder": {"separate_copy_count": inventory["managed_files"],
                               "separate_copy_bytes": inventory["managed_bytes"], "selected_bytes": 0},
            "unmatched_folder_entries": inventory["outside_selection_count"],
            "unmatched_folder_bytes": inventory["outside_selection_bytes"],
            "skipped_ledger_rows": inventory["skipped_ledger_rows"],
            "next_safe_actions": ["Preview --verify-migration with the current bucket, endpoint and credential references."],
            "remote_bytes_verified": False, "deletion_performed": False}


def _check_binding(root, provider, store_ref, remote_binding, transport):
    restore._require_setup_evidence(root, provider_kind=provider, store_ref=store_ref)
    document, _ = setup._provider_document(root)
    bindings = [binding for binding in document["bindings"]
                if binding.get("provider") == "object_storage" and binding.get("provider_kind") == provider
                and setup._binding_account_ref(binding) == store_ref]
    if len(bindings) != 1:
        raise MigrationOffloadError("migration_registered_store_changed")
    resource = bindings[0]["resource"]
    if (cleanup._binding(remote_binding) != transport.preservation_binding()
            or resource["bucket"] != remote_binding["bucket"] or resource["region"] != remote_binding["region"]
            or resource["visibility"] != "private"):
        raise MigrationOffloadError("migration_registered_store_changed")


def verify_inventory(root, inventory, *, provider, store_ref, remote_binding, transport,
                     execution_sha256, key_provider=None, heartbeat=lambda: None, progress=None):
    """Use a streamed whole GET or a signed proof with a matching validator."""
    _check_binding(root, provider, store_ref, remote_binding, transport)
    verifier = PreservationVerifier(transport, store_ref=store_ref, execution_sha256=execution_sha256,
                                   proof_store=ProofStore(root, key_provider=key_provider))
    verified, held = [], list(inventory["held"])
    for index, item in enumerate(inventory["matches"], 1):
        heartbeat()
        if progress and (index == 1 or index % 100 == 0):
            progress("migration-verification", "checking remote files", index, len(inventory["matches"]))
        try:
            cleanup.assert_remote_available(root, store_ref=store_ref, remote_key=item["remote_key"],
                                            object_id=item["object_id"], key_provider=key_provider)
        except cleanup.ObjectStorageCleanupError as error:
            held.append({**item, "reason": error.code})
            continue
        evidence = verifier.verify(key=item["remote_key"], object_id=item["object_id"], size=item["size"],
                                   heartbeat=heartbeat)
        if evidence["state"] == "verified_match":
            verified.append(item)
        else:
            held.append({**item, "reason": "remote_" + evidence["state"]})
    return {**inventory, "matches": verified, "held": held}


def review_remote(root, args, inventory, transport_factory, progress=None):
    """Acquire the existing exact approval before credential reads or proof writes."""
    from .exact_human_approval_windows import ExactHumanApprovalOperation
    from .exact_human_approval_workflow import _execute_exact_human_approved_write
    from .operation_approval_binding import plan_digest_approval_binding
    remote = cleanup._binding({"service": "s3", "endpoint_host": args.endpoint_host,
                               "bucket": args.bucket, "region": args.region or "auto"})
    archive_id = services.read_archive_id(root)
    scope = {"schema": "wom-kit/migration-offload-review/v1", "archive_id": archive_id,
             "folder": str(activity._safe_path(args.migration_root).resolve()),
             "folder_state": activity._directory_state(args.migration_root),
             "old_store": args.store_ref, "store": args.registered_store_ref,
             "provider": args.provider_kind, "remote": remote,
             "credential_refs": [args.access_key_id_ref, args.secret_access_key_ref],
             "selection": args.only or "all_sessions"}
    review_digest = activity.digest({"scope": scope, "inventory": inventory})
    preview = {**local_preview(inventory), "plan_sha256": review_digest, "next_safe_actions": [
        "Run the same verification with --approve, --reviewed-by and --expected-manifest-sha256 set to this plan."]}
    if args.dry_run:
        return preview
    reviewer = services.safe_project_intake_actor_id(args.reviewed_by)
    if reviewer is None or args.expected_manifest_sha256 != review_digest:
        raise MigrationOffloadError("migration_review_digest_required")
    operation = ExactHumanApprovalOperation.migration_remote_verification
    binding = plan_digest_approval_binding(operation, review_digest)

    def review(claim):
        cleanup._authorize(root, operation=operation.value, reviewed_by=reviewer, exact_human_approval_claim=claim,
                           expected_plan_sha256=review_digest, expected_exact_approval_plan_sha256=binding.plan_sha256,
                           expected_exact_approval_target_binding_sha256=binding.target_binding_sha256)
        _require_private_path(root, "profiles/local/migration-offload/selection.json")
        checked = verify_inventory(root, inventory, provider=args.provider_kind, store_ref=args.registered_store_ref,
                                   remote_binding=remote, transport=transport_factory(), execution_sha256=review_digest,
                                   heartbeat=checkpoint, progress=progress)
        selected = checked["matches"]
        needed = _pending_locations(root, {item["object_id"]: item["remote_key"] for item in selected}, scope)
        document = {"schema": "wom-kit/migration-offload-verified/v1", "scope": scope,
                    "review_sha256": review_digest, "inventory": checked, "adoption_required": needed}
        if len(activity.encoded(document)) + 128 > cleanup.MAX_DOCUMENT:
            raise MigrationOffloadError("migration_selection_too_large")
        selection_digest = activity.digest(document)
        directory = _selection_directory(selection_digest)
        _write_verified_key_map(root, needed, directory)
        cleanup._save_signed(root, directory + "/selection.json", document)
        held = checked["held"]
        return {"schema": document["schema"], "ok": True, "state": "remote_review_complete",
                "selection_sha256": selection_digest, "deletion_performed": False,
                "migration_folder": {"verified_count": len(selected), "verified_bytes": sum(i["size"] for i in selected),
                    "held_count": len(held), "held_bytes": sum(i["size"] for i in held),
                    "held_reasons": dict(Counter(i["reason"] for i in held)),
                    "missing_local_object_count": checked["missing_local_objects"]},
                "managed_folder": preview["managed_folder"],
                "next_safe_actions": ["Preview --apply-migration with the selection SHA-256, the registered --store-ref and the same connection."]}

    return _execute_exact_human_approved_write(root, binding.context(archive_id=archive_id, reviewer_claim=reviewer), review)


def _selection_directory(digest):
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise MigrationOffloadError("migration_selection_invalid")
    return "profiles/local/migration-offload/" + digest[7:]


def _require_private_path(root, relative):
    from .operator_feedback_body import _require_effective_gitignore, _BodyContractError
    try:
        _require_effective_gitignore(root, relative)
    except _BodyContractError:
        raise MigrationOffloadError("migration_private_selection_not_ignored") from None


def _write_verified_key_map(root, selected, directory):
    raw = b"".join(activity.encoded({"sha256": oid[7:], "remote_key": key}) + b"\n"
                   for oid, key in sorted(selected.items()))
    relative = directory + "/verified-key-map.jsonl"
    _require_private_path(root, relative)
    offload._create_or_match_document(root, relative, raw, failure_code="object_storage_offload_control_invalid",
                                      max_bytes=adoption._MAX_KEY_MAP_BYTES)


def _pending_locations(root, selected, scope):
    _, groups = preservation._read_manifest_groups(root, progress=None)
    pending = {}
    for oid, key in selected.items():
        rows = groups.get(oid, ())
        location = restore._remote_location(rows[0], provider_kind=scope["provider"],
                    store_ref=scope["store"], archive_root=root) if len(rows) == 1 else None
        if location is None or location["remote_key"] != key:
            pending[oid] = key
    return pending


def _connect_verified_locations(root, selected, needed, directory, scope, reviewer, factory):
    """Finish the separate adoption decision before asking to delete local files."""
    pending = _pending_locations(root, selected, scope)
    if not pending:
        return
    if pending != needed:
        raise MigrationOffloadError("migration_adoption_selection_changed")
    relative = directory + "/verified-key-map.jsonl"
    plan = adoption.plan_object_storage_formal_adoption(root, key_map_path=services.archive_internal_path(root, relative),
        provider_kind=scope["provider"], store_ref=scope["store"])
    if {spec.object_id: spec.remote_key for spec in plan.specs} != needed:
        raise MigrationOffloadError("migration_adoption_selection_changed")
    if plan.adoption_specs:
        result = adoption.execute_object_storage_formal_adoption(plan, reviewer_claim=reviewer, transport_factory=factory)
        if not result.get("ok"):
            raise MigrationOffloadError("migration_adoption_incomplete")


def cleanup_selection(root, args, factory):
    """Only durable, signed, byte-verified selections can enter the local writer."""
    from .exact_human_approval_windows import ExactHumanApprovalOperation
    from .exact_human_approval_workflow import _execute_exact_human_approved_write
    root = services.require_existing_archive_root(root)
    digest = args.apply_migration
    directory = _selection_directory(digest)
    _require_private_path(root, directory + "/selection.json")
    record = cleanup._load_signed(root, directory + "/selection.json")
    if record.get("schema") != "wom-kit/migration-offload-verified/v1" or activity.digest(record) != digest:
        raise MigrationOffloadError("migration_selection_invalid")
    scope, inventory = record["scope"], record["inventory"]
    remote = {"service": "s3", "endpoint_host": args.endpoint_host, "bucket": args.bucket, "region": args.region or "auto"}
    if (scope["archive_id"] != services.read_archive_id(root) or scope["store"] != args.store_ref
            or scope["provider"] != args.provider_kind or scope["remote"] != remote
            or scope["credential_refs"] != [args.access_key_id_ref, args.secret_access_key_ref]):
        raise MigrationOffloadError("migration_selection_scope_changed")
    targets = inventory["matches"]
    preview = {"schema": "wom-kit/migration-offload-cleanup/v1", "state": "verified_selection",
        "ok": True, "dry_run": True, "selection_sha256": digest, "planned_object_count": len(targets),
        "planned_local_bytes_freed": sum(i["size"] for i in targets),
        "managed_folder_selected_bytes": 0, "held_count": len(inventory["held"]),
        "next_safe_actions": ["Check the selected count and bytes, then use --approve with this selection SHA-256 and your reviewer label."]
                             if targets else ["Review the held reasons before repeating remote verification."]}
    if args.dry_run or not targets:
        return preview
    if os.name != "nt":
        raise MigrationOffloadError("object_storage_offload_platform_unsupported")
    reviewer = services.safe_project_intake_actor_id(args.reviewed_by)
    if reviewer is None or args.expected_manifest_sha256 != digest:
        raise MigrationOffloadError("migration_selection_approval_required")
    from .operation_approval_binding import plan_digest_approval_binding
    operation = ExactHumanApprovalOperation.migration_local_offload
    binding = plan_digest_approval_binding(operation, digest)

    selected = {item["object_id"]: item["remote_key"] for item in targets}
    _connect_verified_locations(root, selected, record["adoption_required"], directory, scope, reviewer, factory)

    def apply(claim):
        cleanup._authorize(root, operation=operation.value, reviewed_by=reviewer, exact_human_approval_claim=claim,
                           expected_plan_sha256=digest, expected_exact_approval_plan_sha256=binding.plan_sha256,
                           expected_exact_approval_target_binding_sha256=binding.target_binding_sha256)
        return _remove_verified_copies(root, scope, inventory, directory, digest, factory)

    return _execute_exact_human_approved_write(root, binding.context(archive_id=scope["archive_id"],
                                             reviewer_claim=reviewer), apply)


def _remove_verified_copies(root, scope, inventory, directory, digest, factory):
    from .operation_target_leases import TargetLeases
    from .exact_operation_manifest import exact_operation_writer_lock
    from .legacy_cleanup_bound_delete import _delete_exact_approved_file
    source = Path(scope["folder"])
    transport = factory()
    targets = inventory["matches"]
    retained = Counter()
    deleted = freed = already = 0
    for start in range(0, len(targets), 128):
        checkpoint()
        chunk = targets[start:start + 128]
        leases = [("object", item["object_id"]) for item in chunk]
        with TargetLeases(root, leases, heartbeat=checkpoint), exact_operation_writer_lock(root, heartbeat=checkpoint):
            if activity._directory_state(source) != scope["folder_state"]:
                raise MigrationOffloadError("migration_source_root_changed")
            _, groups = preservation._read_manifest_groups(root, progress=None)
            draft = offload._draft_retention_evidence(root)
            if draft.unreadable_draft_count or draft.unreadable_fidelity_receipt_count:
                raise MigrationOffloadError("migration_retention_evidence_unreadable")
            pending = []
            for item in chunk:
                oid, path = item["object_id"], Path(item["path"])
                if not path.is_relative_to(source) or path == source:
                    raise MigrationOffloadError("migration_selection_invalid")
                prefix = directory + "/" + activity.digest(item)[7:]
                intent = services.archive_internal_path(root, prefix + "-intent.json")
                done = services.archive_internal_path(root, prefix + "-done.json")
                if done.exists() or (intent.exists() and not os.path.lexists(path)):
                    receipt = cleanup._load_signed(root, prefix + ("-done.json" if done.exists() else "-intent.json"))
                    if receipt != {"selection": digest, "item": activity.digest(item)}:
                        raise MigrationOffloadError("migration_receipt_invalid")
                    if os.path.lexists(path):
                        retained["replacement_after_completion"] += 1
                    else:
                        already += 1
                    continue
                if not os.path.lexists(path) or oid in draft.referenced or oid in draft.fidelity_sources:
                    retained["missing_or_protected"] += 1
                    continue
                rows = groups.get(oid, [])
                remote = (restore._remote_location(rows[0], provider_kind=scope["provider"],
                          store_ref=scope["store"], archive_root=root) if len(rows) == 1 else None)
                if (not remote or remote["remote_key"] != item["remote_key"] or
                        _record_status(rows, item["size"], scope["old_store"], scope["provider"], item["remote_key"], scope["store"])):
                    retained["manifest_changed"] += 1
                    continue
                pending.append(item)
            checked = protect_local_references(root, {"matches": pending, "held": [], "folder": str(source)})
            for item in checked["held"]:
                retained[item["reason"]] += 1
            proofs = ProofStore(root)
            _check_binding(root, scope["provider"], scope["store"], scope["remote"], transport)
            for item in checked["matches"]:
                checkpoint()
                try:
                    cleanup.assert_remote_available(root, store_ref=scope["store"], remote_key=item["remote_key"],
                                                    object_id=item["object_id"])
                except cleanup.ObjectStorageCleanupError as error:
                    retained[error.code] += 1
                    continue
                # Each removal checks its own validator or obtains a fresh whole GET.
                verifier = PreservationVerifier(transport, store_ref=scope["store"],
                                                execution_sha256=digest, proof_store=proofs)
                fresh = verifier.verify(key=item["remote_key"], object_id=item["object_id"],
                                        size=item["size"], heartbeat=checkpoint)
                if fresh["state"] != "verified_match":
                    retained["remote_" + fresh["state"]] += 1
                    continue
                prefix = directory + "/" + activity.digest(item)[7:]
                receipt = {"selection": digest, "item": activity.digest(item)}
                cleanup._save_signed(root, prefix + "-intent.json", receipt)
                try:
                    _delete_exact_approved_file(source, Path(item["path"]), item["state"], expected_streams=[])
                except Exception as error:
                    if not os.path.lexists(item["path"]):
                        raise MigrationOffloadError("migration_local_outcome_requires_review") from error
                    retained["local_copy_changed_or_in_use"] += 1
                    continue
                cleanup._save_signed(root, prefix + "-done.json", receipt)
                deleted += 1
                freed += item["size"]
    return {"schema": "wom-kit/migration-offload-cleanup/v1", "ok": not retained,
            "state": "review_required" if retained else "complete", "deleted_count": deleted,
            "local_bytes_freed": freed, "already_absent_after_intent": already,
            "held_reasons": dict(retained), "managed_folder_selected_bytes": 0}
