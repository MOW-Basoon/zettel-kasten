"""Review and offload exact local migration copies with proven remote bytes."""
from __future__ import annotations

import glob
import os
import re
import stat
import subprocess
import unicodedata
from collections import Counter
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from urllib.parse import unquote

from . import activity_cleanup as activity
from . import captured_copy_selection as paired
from . import archive_services as services
from . import object_storage_offload as offload
from . import object_storage_adoption as adoption
from . import object_storage_cleanup as cleanup
from . import object_storage_preservation as preservation
from . import object_storage_restore as restore
from . import object_storage_setup_registration as setup
from . import migration_review_control as single_control
from . import migration_verification
from . import migration_single_git_review as single_git
from . import migration_batch_git_review as batch_git
from .migration_progress import ByteProgress, CopyProgress
from .remote_preservation_proof import PreservationVerifier, ProofStore
from .operation_cancellation import checkpoint
from .process_launch import noninteractive_creationflags


class MigrationOffloadError(ValueError):
    def __init__(self, code, *, git_report=None):
        self.code = code
        self.git_report = git_report
        super().__init__(code)


def _normalized(text):
    return unicodedata.normalize("NFC", unquote(text)).casefold()


def _git_admin_directory(directory):
    """Recognize Git's administration layout even outside a directory named .git."""
    def present(name):
        try:
            (directory / name).lstat()
        except FileNotFoundError:
            return False
        return True

    try:
        # A bare or separate Git directory has HEAD, objects and refs. Linked
        # worktree admin directories instead point to their common repository.
        if present("HEAD"):
            return any(present(name) for name in ("objects", "refs", "packed-refs", "commondir", "gitdir"))
        return ((present("objects") and present("refs"))
                or (present("commondir") and present("gitdir")))
    except OSError:
        # A partially unreadable directory cannot be ruled out as Git-owned.
        return True


def _protected_directory(path, source, cache):
    """Keep nested projects and administration folders out of an export."""
    if path not in cache:
        if path == source:
            cache[path] = "git" if any(_git_admin_directory(p) for p in (source, *source.parents)) else None
            return cache[path]
        parent = _protected_directory(path.parent, source, cache)
        if parent == "archive" or os.path.lexists(path / "archive.yml"):
            cache[path] = "archive"
        elif (parent == "git" or path.name.casefold() == ".git" or os.path.lexists(path / ".git")
              or _git_admin_directory(path)):
            cache[path] = "git"
        else:
            cache[path] = None
    return cache[path]


def _tracked_files(source, *, path=None):
    """Keep tracked files from every enclosing worktree, even across nested markers."""
    from .migration_project_evidence import _environment_supported
    tracked = set()
    try:
        _environment_supported()
        # A completely empty administrative directory cannot own an ordinary
        # Git index. Fail closed before launching Git for any inner worktrees.
        # Only the separate full scope review can release this hold. Repeat
        # the ordinary live checks below if no such marker was observed.
        for directory in (source, *source.parents):
            git_dir = directory / ".git"
            try:
                marker = os.lstat(git_dir)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(marker.st_mode) and not (
                    getattr(marker, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                with os.scandir(git_dir) as entries:
                    if next(entries, None) is None:
                        raise MigrationOffloadError("migration_git_inventory_unavailable")
        for directory in (source, *source.parents):
            try:
                marker = os.lstat(directory / ".git")
            except FileNotFoundError:
                continue
            if (not (stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode)) or
                    getattr(marker, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise MigrationOffloadError("migration_git_inventory_unavailable")
            tracked.update(_worktree_tracked_files(directory, path or source))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise MigrationOffloadError("migration_git_inventory_unavailable") from None
    return tracked


def _worktree_tracked_files(directory, target):
    unavailable = "migration_git_inventory_unavailable"
    env = services.wom_kit_project_update_git_environment()

    def git(*args):
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
             "-C", str(directory), *args], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=30, creationflags=noninteractive_creationflags(),
        )

    layout = git("rev-parse", "--show-toplevel", "--path-format=absolute", "--git-path", "index")
    lines = layout.stdout.splitlines()
    if layout.returncode or len(lines) != 2 or not directory.samefile(Path(os.fsdecode(lines[0]))):
        raise MigrationOffloadError(unavailable)
    index = Path(os.fsdecode(lines[1]))
    if not index.is_absolute() or os.path.lexists(str(index) + ".lock"):
        raise MigrationOffloadError(unavailable)
    head = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head.returncode not in (0, 1):
        raise MigrationOffloadError(unavailable)
    if head.returncode == 1:
        branch = git("symbolic-ref", "-q", "HEAD")
        ref = os.fsdecode(branch.stdout.rstrip(b"\r\n"))
        if (branch.returncode or not ref.startswith("refs/heads/")
                or git("show-ref", "--verify", "--quiet", ref).returncode != 1):
            raise MigrationOffloadError(unavailable)
    try:
        index_info = os.lstat(index)
    except FileNotFoundError:
        if head.returncode == 0:
            raise MigrationOffloadError(unavailable) from None
    else:
        if (not stat.S_ISREG(index_info.st_mode) or
                getattr(index_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise MigrationOffloadError(unavailable)
    # Stage-only entries and files staged for removal both remain protected.
    tree = ["--with-tree=HEAD"] if head.returncode == 0 else []
    relative = target.relative_to(directory)
    specs = [":(icase,literal)" + relative.as_posix()]
    for ancestor in relative.parents:
        if ancestor.parts:
            # A wildcard matches immediate entries with this prefix without
            # traversing the sibling trees. Filter their exact names below.
            escaped = glob.escape(ancestor.as_posix().replace("\\", "\\\\"))
            specs.append(":(icase,glob)" + escaped + "*")
    result = git("ls-files", "-z", *tree, "--", *specs)
    if result.returncode:
        raise MigrationOffloadError(unavailable)
    entries = (directory / os.fsdecode(name) for name in result.stdout.split(b"\0") if name)
    ancestors = set(target.parents)
    return {path for path in entries if path.is_relative_to(target) or path in ancestors}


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


def protect_local_references(root, inventory, *, progress=None):
    """Protect local locators even when they coexist with durable objet links.

    A filename (including a relative, percent-encoded or wiki link) is a
    conservative match. Index by a filename token so a large ledger is not
    searched once per note per object. Ambiguous basenames protect every copy.
    """
    from .activity_cleanup_streams import inventory as stream_inventory
    candidates = inventory["matches"]
    source = Path(inventory["folder"])
    try:
        tracked = _tracked_files(source)
    except MigrationOffloadError:
        tracked = None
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
    if progress:
        progress("migration-note-links", "start checking local links in notes", 0, None)
    for number, note in enumerate(services.iter_zettel_paths(root), 1):
        if progress and number % 250 == 0:
            progress("migration-note-links", f"checked {number} notes", number, None)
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
    checks = CopyProgress(progress, "migration-copy-streams", candidates, "checking file links and alternate streams")
    for item in candidates:
        path = Path(item["path"])
        nested = _protected_directory(path.parent, source, directories)
        if protected_source or nested == "archive":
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
            held.append({**item, "reason": reason,
                         **({"remote_check_only": True} if reason in {
                             "local_path_dependency", "local_alternate_streams"} else {})})
        elif item["state"].get("link_count", 1) != 1:
            held.append({**item, "reason": "migration_copy_has_multiple_file_links", "remote_check_only": True})
        elif tracked is None or path in tracked or any(p in tracked for p in path.parents) or nested == "git":
            git_reason = "migration_git_inventory_unavailable" if tracked is None else "protected_project_directory"
            held.append({**item, "reason": git_reason, "remote_check_only": True})
        else:
            allowed.append(item)
        checks.advance(item)
    result = {**inventory, "matches": allowed, "held": held}
    if tracked is None:
        result["git_protection"] = {"state": "unavailable", "reason_code": "migration_git_inventory_unavailable"}
    return result


def _record_status(rows, size, old_ref, provider, mapped_key, store_ref):
    if not rows:
        return "manifest_record_missing"
    if len(rows) != 1 or rows[0]["size_bytes"] != size:
        return "manifest_definition_conflict"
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
    # Local retention never authenticates a key. Establish the entire mapping
    # first so a draft cannot accidentally mask a conflict or a missing key.
    provenance = rows[0].get("provenance")
    if not isinstance(provenance, dict) or provenance.get("source") != "prehashed_external_objet_ledger":
        return "protected_provenance"
    return None


def match_inventory(archive_root, *, folder, ledgers, key_map, old_ref, store_ref,
                    provider="cloudflare-r2", only=None, sha256_field="sha256", size_field="bytes", progress=None,
                    review_copy=None, related_worktrees=(), git_scope_complete=False, writers_quiescent=False):
    root = services.require_existing_archive_root(archive_root)
    source = activity._safe_path(folder).resolve()
    candidate = None
    if review_copy is not None:
        if not only or not Path(review_copy).is_absolute():
            raise MigrationOffloadError("migration_git_review_scope_invalid")
        candidate = activity._safe_path(review_copy).resolve(strict=True)
        if not candidate.is_relative_to(source) or candidate == source:
            raise MigrationOffloadError("migration_git_review_scope_invalid")
    elif ((related_worktrees and only is not None) or git_scope_complete or writers_quiescent):
        raise MigrationOffloadError("migration_git_review_scope_invalid")
    if len(related_worktrees) > 64 or any(not Path(p).is_absolute() for p in related_worktrees):
        raise MigrationOffloadError("migration_git_review_scope_invalid")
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
    unreadable_retention = retention.unreadable_draft_count or retention.unreadable_fidelity_receipt_count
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
        if candidate is not None and path != candidate:
            outside["count"] += 1
            outside["bytes"] += entry["size"]
            continue
        if entry["kind"] != "file" or entry["size"] not in wanted_sizes:
            outside["count"] += 1
            outside["bytes"] += entry["size"]
            continue
        if (path in evidence_files or entry["possible_secret_config"]
                or any(part.casefold() == ".git" for part in Path(entry["relative"]).parts)):
            held.append({"path": str(path), "reason": "protected_file", "size": entry["size"]})
            continue
        try:
            state = activity.file_state(path, allow_link_group=candidate is not None or only is None)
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
        elif reason in (None, "protected_provenance"):
            if unreadable_retention:
                reason = "migration_retention_evidence_unreadable"
            elif oid in retention.referenced or oid in retention.fidelity_sources:
                reason = "protected_by_draft"
        if path == root / restore._logical_key(oid):
            reason = "archive_managed_path"
        item = {"path": str(path), "object_id": oid, "size": state["size"]}
        if reason in {"protected_provenance", "protected_by_draft"}:
            provenance = groups[oid][0].get("provenance")
            if isinstance(provenance, dict) and provenance.get("source") == "b4_local_objet_capture":
                item["formal_capture"] = True
        if reason in {"protected_provenance", "protected_by_draft", "migration_retention_evidence_unreadable"}:
            held.append({**item, "state": state, "remote_key": key,
                         "reason": reason, "remote_check_only": True})
        elif reason:
            held.append({**item, "reason": reason})
        else:
            matched.append({**item, "state": state, "remote_key": key})
    inventory = protect_local_references(root, {"matches": matched, "held": held, "folder": str(source),
            "outside_selection_count": outside["count"], "outside_selection_bytes": outside["bytes"],
            "skipped_ledger_rows": ledger["skipped_row_count"],
            "missing_local_objects": len(sizes.keys() - found),
            "managed_files": len(managed), "managed_bytes": sum(managed.values())})
    if candidate is not None:
        inventory["single_copy_requested"] = True
        if len(inventory["matches"]) != 0:
            # This mode exclusively re-reviews a file actually held by the Git boundary.
            raise MigrationOffloadError("migration_git_review_hold_required")
        _review_held_copy(root.resolve(), source, candidate, related_worktrees or (), inventory)
    elif only is None:
        batch_git.classify(root.resolve(), source, inventory, tuple(sorted(set(map(Path, related_worktrees)))))
    if candidate is None and inventory.get("git_protection") and paired.captures(inventory):
        from . import captured_copy_git
        captured_copy_git.classify(root.resolve(), source, inventory, related_worktrees or ())
    return inventory


def _review_held_copy(root, source, candidate, related, inventory):
    from .migration_project_evidence import scope_report
    held = inventory["held"]
    if len(held) != 1 or not held[0].get("remote_check_only"):
        report = scope_report()
        report["gaps"].append({"path": candidate.relative_to(source).as_posix(),
                               "reason": held[0]["reason"] if len(held) == 1 else "exact_migration_copy_unmatched"})
        inventory["git_scope_review"] = report
        return
    existing_hold = held[0]["reason"]
    try:
        if len(related) > 64 or any(not Path(p).is_absolute() for p in related):
            raise ValueError("migration_git_review_scope_invalid")
        repos = tuple(sorted({Path(p) for p in related}))
        candidate_state = held[0]["state"]
        identity = {**candidate_state["identity"], "size": candidate_state["size"],
                    "link_count": candidate_state.get("link_count", 1)}
        observation = single_git.observe(root, source, candidate, repos,
                                         candidate_identity=identity)
    except (OSError, ValueError, RuntimeError) as error:
        reason = _single_hold_reason(error)
        if existing_hold == "migration_git_inventory_unavailable":
            held[0]["reason"] = reason
        inventory["git_protection"] = {"state": "unavailable", "reason_code": held[0]["reason"]}
        report = getattr(error, "report", None) or scope_report()
        if not report["gaps"]:
            report["gaps"].append({"path": candidate.relative_to(source).as_posix(), "reason": reason})
        inventory["git_scope_review"] = report
        return
    if existing_hold != "migration_git_inventory_unavailable":
        report = observation["evidence"]["report"]
        report["decision"] = "held"
        report["gaps"].append({"path": candidate.relative_to(source).as_posix(), "reason": existing_hold})
        inventory["git_scope_review"] = report
        return
    selected = {key: val for key, val in held[0].items() if key not in {"reason", "remote_check_only"}}
    inventory.update(single_copy_evidence=observation, git_scope_review=observation["evidence"]["report"],
                     matches=[selected], held=[],
                     git_protection={"state": "independently_reviewed", "reason_code": "exact_copy_untracked"})


def local_preview(inventory):
    held = inventory["held"]
    matches = [*inventory["matches"], *(item for item in held if item.get("remote_check_only"))]
    unique = {item["object_id"]: item["size"] for item in matches}
    return {"schema": "wom-kit/migration-offload-local-preview/v1", "ok": True,
            "remote_read_budget": {
                "unique_object_count": len(unique), "maximum_full_read_bytes": sum(unique.values()),
                "excludes_transient_retries": True,
                "local_hold_count": len(matches) - len(inventory["matches"]),
                "reuse_requires_current_validator_and_bound_proof": True,
                "size_only_is_content_proof": False,
                "full_read_reason": "no_authenticated_proof_or_current_version_not_confirmed",
            },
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
            **_git_diagnostic(inventory),
            "next_safe_actions": ["Preview --verify-migration with the current bucket, endpoint and credential references.",
                                  *_git_actions(inventory)],
            "remote_bytes_verified": False, "deletion_performed": False}


def _git_diagnostic(inventory):
    result = {"git_protection": inventory["git_protection"]} if "git_protection" in inventory else {}
    if review := inventory.get("pair_git_review"):
        result["pair_git_review"] = {key: review[key] for key in ("candidate_count", "eligible_count", "held_count", "held_reasons")}
        gaps = review.get("scope", {}).get("gaps", [])
        result["pair_git_review"]["gap_reasons"] = dict(Counter(gap["reason"] for gap in gaps))
    if "git_batch_review" in inventory:
        result["git_batch_review"] = inventory["git_batch_review"]
    if "git_scope_review" in inventory:
        result["git_scope_review"] = inventory["git_scope_review"]
    if inventory.get("single_copy_evidence") and inventory["matches"]:
        item, = inventory["matches"]
        result["reviewed_copy"] = str(Path(item["path"]).relative_to(inventory["folder"]))
        result["reviewed_object_id"] = item["object_id"]
    return result


def _git_actions(inventory):
    if paired.captures(inventory) and not inventory["matches"]:
        if inventory.get("single_copy_requested"):
            return ["A standalone Git review cannot release a formal capture. Preview --verify-migration "
                    "with the same --only and without --review-git-copy for paired review."]
        actions = ["Keep both copies for paired review. If the managed copy was removed, restore it with "
                   "object-storage-restore before reviewing the pair. Restore does not recreate the migration path."]
        if inventory.get("git_protection") and not inventory.get("pair_git_evidence"):
            actions.append("Git evidence is incomplete. Both copies stay in place. Inspect pair_git_review before "
                           "a large read. Verify the installed project and any related worktrees, then repeat the "
                           "preview. Leave Git metadata intact. Remote verification alone cannot release this hold.")
        return actions
    if inventory.get("git_batch_review", {}).get("eligible_count"):
        return ["Review the eligible copy count and bytes. Keep files with unresolved Git or filesystem evidence in place."]
    if "git_protection" not in inventory:
        return []
    if inventory["git_protection"]["state"] == "independently_reviewed":
        return ["Check the exact single-copy target and eligible bytes before approving cleanup."]
    if inventory.get("single_copy_requested"):
        return ["Keep the copy and examine the identified Git scope gaps before repeating this review."]
    return ["Keep the source files and Git metadata in place. Remote verification can proceed.",
            "To diagnose the deletion hold, use git -C <migration-folder> rev-parse --show-toplevel "
            "and git --no-optional-locks -C <migration-folder> ls-files -- .",
            "For one file beneath an empty project Git marker, use --only with --review-git-copy "
            "<absolute-file>. WOM inspects current repositories and worktrees. Supply any additional "
            "known worktrees with --related-git-worktree."]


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
                     execution_sha256, key_provider=None, heartbeat=lambda: None, progress=None,
                     persist_proofs=True, io_metrics=None):
    """Use a streamed whole GET or a signed proof with a matching validator."""
    _check_binding(root, provider, store_ref, remote_binding, transport)
    proofs = migration_verification.VerificationProofs(root, inventory, provider=provider,
                                                       persist=persist_proofs, key_provider=key_provider)
    verifier = PreservationVerifier(transport, store_ref=store_ref, execution_sha256=execution_sha256,
                                    proof_store=proofs, retry_transient_reads=True)
    verified = []
    held = [item for item in inventory["held"] if not item.get("remote_check_only")]
    candidates = migration_verification.candidates(inventory)
    outcomes = Counter()
    missing_validator = 0
    # An immutable observation within this review can cover multiple physical
    # names for the same object. Apply still verifies each copy before removal.
    batch_reads = {}
    verified_bytes = duplicate_count = duplicate_bytes = 0
    from .migration_progress import RemoteProgress
    report = RemoteProgress(progress, candidates) if progress else None
    verifier.read_progress = report

    def pulse():
        heartbeat()
        if report:
            report.heartbeat()

    for item in candidates:
        pulse()
        try:
            cleanup.assert_remote_available(root, store_ref=store_ref, remote_key=item["remote_key"],
                                            object_id=item["object_id"], key_provider=key_provider)
        except cleanup.ObjectStorageCleanupError as error:
            state = reason = error.code
        else:
            key = (item["remote_key"], item["object_id"], item["size"])
            state = batch_reads.get(key)
            if state is None:
                evidence = verifier.verify(key=item["remote_key"], object_id=item["object_id"], size=item["size"],
                                           heartbeat=pulse, require_current=True)
                state = evidence["state"]
                if evidence.get("method") == "whole_get" and not evidence["proof"]["etag"]:
                    missing_validator += 1
                batch_reads[key] = state
            else:
                duplicate_count += 1
                duplicate_bytes += item["size"]
            reason = "remote_" + state
        outcomes[state] += 1
        if state == "verified_match":
            verified_bytes += item["size"]
        if item.get("remote_check_only"):
            held.append({**item, "remote_state": state})
        elif state == "verified_match":
            verified.append(item)
        else:
            held.append({**item, "reason": reason, "remote_state": state})
        if report:
            report.advance(item["size"] if state == "verified_match" else 0)
    if report:
        report.finish()
    if io_metrics is not None:
        io_metrics.update(verifier.metrics(), duplicate_lookup_count=duplicate_count, duplicate_lookup_bytes=duplicate_bytes,
                          proof_storage=proofs.storage, proof_storage_reason=proofs.reason,
                          proof_missing_strong_validator_count=missing_validator,
                          proof_write_skipped_count=proofs.skipped,
                          proof_write_failure_count=verifier.proof_write_failure_count - proofs.skipped,
                          **migration_verification.retry_report(inventory, held, execution_sha256))
    return {**inventory, "matches": verified, "held": held, "remote_outcomes": dict(outcomes),
            "remote_verified_count": outcomes["verified_match"], "remote_verified_bytes": verified_bytes}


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
    if inventory.get("single_copy_requested"):
        scope["single_copy_key_map"] = str(activity._safe_path(args.migration_key_map).resolve(strict=True))
    batch = bool(inventory.get("batch_git_evidence"))
    if batch:
        key_map = activity._safe_path(args.migration_key_map).resolve(strict=True)
        scope["batch_key_map"] = str(key_map)
        scope["batch_key_map_sha256"] = _key_map_sha256(key_map)
    if paired.captures(inventory) and not inventory.get("single_copy_requested"):
        pair_map = activity._safe_path(args.migration_key_map).resolve(strict=True)
        scope.update(pair_key_map=str(pair_map), pair_key_map_sha256=_key_map_sha256(pair_map))
    review_digest = activity.digest({"scope": scope, "inventory": inventory})
    preview = {**local_preview(inventory), "plan_sha256": review_digest, "next_safe_actions": [
        "Run the same verification with --approve, --reviewed-by and --expected-manifest-sha256 set to this plan.",
        *_git_actions(inventory)]}
    if args.dry_run:
        single = bool(inventory.get("single_copy_requested"))
        persist = not single and not batch and _archive_selection_storage_available(root, inventory)
        preview.update(paired.preview(root, inventory, persist))
        if preview.get("paired_review", {}).get("selection_blocker") and not single:
            preview["next_safe_actions"].append(
                "Private paired review is unavailable. Check Windows user storage outside the project "
                "before a large read. Keep both copies.")
        proofs = migration_verification.VerificationProofs(root, inventory, provider=args.provider_kind, persist=persist)
        items = migration_verification.objects(inventory)
        preview["remote_read_budget"].update(proofs.budget(items, remote=remote, store_ref=args.registered_store_ref))
        if destination := getattr(args, "private_plan_output", None):
            migration_verification.private_index(root, scope["folder"], destination, review_digest, items)
            preview.update(private_plan_written=True, writes_performed=True)
            preview["next_safe_actions"].append(
                "Keep the index private and omit --private-plan-output from the approval command.")
        else:
            preview["next_safe_actions"].append(
                "To identify read failures privately, repeat this dry-run with --private-plan-output <new-file> "
                "outside both folders and keep the index for this plan only.")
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
        single = bool(inventory.get("single_copy_requested"))
        persist = not single and not batch and _archive_selection_storage_available(root, inventory)
        metrics = {}
        checked = verify_inventory(root, inventory, provider=args.provider_kind, store_ref=args.registered_store_ref,
                                   remote_binding=remote, transport=transport_factory(), execution_sha256=review_digest,
                                   heartbeat=checkpoint, progress=progress, persist_proofs=persist, io_metrics=metrics)
        if batch and checked["matches"]:
            batch_git.reassess(root.resolve(), Path(scope["folder"]), checked)
        selected = checked["matches"]
        if single and selected:
            try:
                item, = selected
                single_git.revalidate(root.resolve(), Path(scope["folder"]), Path(item["path"]),
                                      inventory["single_copy_evidence"])
            except (OSError, ValueError, RuntimeError) as error:
                reason = _single_hold_reason(error)
                checked["git_protection"] = {"state": "unavailable", "reason_code": reason}
                report = getattr(error, "report", None)
                if report is None:
                    report = {**checked["git_scope_review"], "decision": "held",
                              "gaps": [{"path": Path(item["path"]).relative_to(scope["folder"]).as_posix(),
                                        "reason": reason}]}
                checked["git_scope_review"] = report
                checked["held"].append({**item, "reason": reason,
                                        "remote_state": "verified_match"})
                selected = checked["matches"] = []
        selection_digest = None
        schema = "wom-kit/migration-offload-verified/v1"
        if persist or ((single or batch) and selected):
            needed = _pending_locations(root, {item["object_id"]: item["remote_key"] for item in selected}, scope)
            document = {"schema": schema, "scope": scope, "review_sha256": review_digest,
                        "inventory": checked, "adoption_required": needed}
            if len(activity.encoded(document)) + 128 > cleanup.MAX_DOCUMENT:
                raise MigrationOffloadError("migration_selection_too_large")
            selection_digest = activity.digest(document)
            directory = _selection_directory(selection_digest)
            if batch:
                single_control.save(root, selection_digest, "batch-selection", document)
            elif single:
                single_control.save(root, selection_digest, "selection", document)
            else:
                _write_verified_key_map(root, needed, directory)
                cleanup._save_signed(root, directory + "/selection.json", document)
        held = checked["held"]
        next_actions = (["Preview --apply-migration with the selection SHA-256, the registered --store-ref and the same connection."]
                        if selected else ["No standalone migration removal is ready. Keep the held copies in place."])
        pair_digest, blocker = paired.issue(root, scope, checked, review_digest, selection_digest if persist else None)
        if pair_digest:
            next_actions.append(
                "For registered formal captures preview --apply-migration <paired_selection_sha256> "
                "--include-managed --dry-run with the current registered --store-ref and the same connection. "
                "Review held reasons and both copies before separate approval.")
        elif blocker and not single:
            next_actions.append("Keep both copies. Check paired_selection_blocker, the remote results and "
                                "private storage before repeating --verify-migration --dry-run.")
        if metrics.get("retry_item_ranges"):
            next_actions.append(
                "Keep unreadable copies. Match retry_item_ranges (inclusive) to item_number in the private index "
                "with the same plan SHA-256. If needed, recreate that index with --dry-run --private-plan-output "
                "<new-file>. Recheck each object_id with --verify-migration --only instead of --all-sessions, "
                "then review the full set again. Reuse requires a matching current validator.")
        return {"schema": schema, "ok": True, "state": "remote_review_complete",
                "selection_sha256": selection_digest or pair_digest, "deletion_performed": False, "remote_io": metrics,
                "paired_selection_sha256": pair_digest, "paired_selection_blocker": blocker,
                "paired_only": bool(pair_digest and not selection_digest),
                "migration_folder": {"verified_count": len(selected), "verified_bytes": sum(i["size"] for i in selected),
                    "remote_outcomes": checked["remote_outcomes"],
                    "remote_verified_count": checked["remote_verified_count"], "remote_verified_bytes": checked["remote_verified_bytes"],
                    "held_count": len(held), "held_bytes": sum(i["size"] for i in held),
                    "held_reasons": dict(Counter(i["reason"] for i in held)),
                    "missing_local_object_count": checked["missing_local_objects"]},
                "managed_folder": preview["managed_folder"],
                **_git_diagnostic(checked), "next_safe_actions": [*next_actions, *_git_actions(checked)]}

    return _execute_exact_human_approved_write(root, binding.context(archive_id=archive_id, reviewer_claim=reviewer), review)


def _archive_selection_storage_available(root, inventory):
    try:
        if inventory.get("git_protection") and _tracked_files(root, path=root / "profiles" / "local"):
            raise MigrationOffloadError("migration_private_selection_not_ignored")
        _require_private_path(root, "profiles/local/migration-offload/selection.json")
        return True
    except MigrationOffloadError:
        if not inventory.get("git_protection") or inventory["matches"]:
            raise
        return False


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


def _key_map_sha256(path):
    return adoption._plain_file_sha256(path, max_bytes=adoption._MAX_KEY_MAP_BYTES,
                                      code="migration_key_map_invalid")


def _pending_locations(root, selected, scope, *, progress=None):
    _, groups = preservation._read_manifest_groups(root, progress=progress)
    pending = {}
    if progress:
        progress("migration-location-receipts", "start checking registered locations", 0, len(selected))
    for index, (oid, key) in enumerate(selected.items(), 1):
        rows = groups.get(oid, ())
        location = restore._remote_location(rows[0], provider_kind=scope["provider"],
                    store_ref=scope["store"], archive_root=root) if len(rows) == 1 else None
        if location is None or location["remote_key"] != key:
            pending[oid] = key
        if progress and (index % 100 == 0 or index == len(selected)):
            progress("migration-location-receipts", "checked registered locations", index, len(selected))
    return pending


def _connect_verified_locations(root, selected, needed, directory, scope, reviewer, factory):
    """Finish the separate adoption decision before asking to delete local files."""
    pending = _pending_locations(root, selected, scope)
    if not pending:
        return
    if pending != needed:
        raise MigrationOffloadError("migration_adoption_selection_changed")
    if "single_copy_key_map" in scope:
        key_map = activity._safe_path(scope["single_copy_key_map"])
        only = scope["selection"]
    else:
        key_map = services.archive_internal_path(root, directory + "/verified-key-map.jsonl")
        only = None
    plan = adoption.plan_object_storage_formal_adoption(root, key_map_path=key_map, only=only,
        provider_kind=scope["provider"], store_ref=scope["store"])
    if {spec.object_id: spec.remote_key for spec in plan.specs} != pending:
        raise MigrationOffloadError("migration_adoption_selection_changed")
    if plan.adoption_specs:
        result = adoption.execute_object_storage_formal_adoption(plan, reviewer_claim=reviewer, transport_factory=factory)
        if not result.get("ok"):
            raise MigrationOffloadError("migration_adoption_incomplete")


def cleanup_selection(root, args, factory, *, progress=None, progress_hook=None):
    """Only durable, signed, byte-verified selections can enter the local writer."""
    from .exact_human_approval_windows import ExactHumanApprovalOperation
    from .exact_human_approval_workflow import _execute_exact_human_approved_write
    root = services.require_existing_archive_root(root)
    digest = args.apply_migration
    directory = _selection_directory(digest)
    relative = directory + "/selection.json"
    record = None
    batch = False
    if getattr(args, "include_managed", False):
        record = paired.load(root, digest)
    elif not os.path.lexists(services.archive_internal_path(root, relative)):
        record = single_control.read(root, digest, "selection", optional=True)
        if record is None:
            record = single_control.read(root, digest, "batch-selection", optional=True)
            batch = record is not None
    external = record is not None
    if not external:
        _require_private_path(root, relative)
        record = cleanup._load_signed(root, relative)
    if not getattr(args, "include_managed", False) and (
            record.get("schema") != "wom-kit/migration-offload-verified/v1" or activity.digest(record) != digest):
        raise MigrationOffloadError("migration_selection_invalid")
    scope, inventory = record["scope"], record["inventory"]
    remote = {"service": "s3", "endpoint_host": args.endpoint_host, "bucket": args.bucket, "region": args.region or "auto"}
    # Only the read-only inspector can work from the signed local selection
    # without connection arguments. Keep the full binding on every write.
    local_inspection = (getattr(args, "inspect_pair_outcome", None) is not None
                        and getattr(args, "include_managed", False) and args.dry_run and not args.approve)
    if (scope["archive_id"] != services.read_archive_id(root) or scope["store"] != args.store_ref
            or scope["provider"] != args.provider_kind
            or (not local_inspection and (scope["remote"] != remote
                or scope["credential_refs"] != [args.access_key_id_ref, args.secret_access_key_ref]))):
        raise MigrationOffloadError("migration_selection_scope_changed")
    if getattr(args, "include_managed", False):
        from .captured_copy_offload import run
        return run(root, args, record, factory, progress=progress, progress_hook=progress_hook)
    targets = inventory["matches"]
    evidence = inventory.get("single_copy_evidence")
    if (external != (bool(evidence) or batch) or bool(evidence) != bool(scope.get("single_copy_key_map")) or
            batch != bool(inventory.get("batch_git_evidence")) or batch != bool(scope.get("batch_key_map"))):
        raise MigrationOffloadError("migration_selection_invalid")
    if batch and (evidence or scope["selection"] != "all_sessions" or not targets):
        raise MigrationOffloadError("migration_selection_scope_changed")
    prepare = bool(getattr(args, "prepare_migration_locations", False))
    report = getattr(args, "migration_location_report", None)
    if (prepare or report) and (not batch or record.get("parent_selection_sha256")):
        raise MigrationOffloadError("migration_preparation_requires_parent_batch")
    if report:
        from .migration_location_preparation import read_report
        return read_report(root, digest, report, targets, getattr(args, "migration_item_ref", None))
    if batch and _key_map_sha256(activity._safe_path(scope["batch_key_map"])) != scope["batch_key_map_sha256"]:
        raise MigrationOffloadError("migration_selection_scope_changed")
    selected = {item["object_id"]: item["remote_key"] for item in targets}
    if prepare:
        from .migration_location_preparation import prepare as prepare_batch
        return prepare_batch(root, args, factory, record, digest, progress=progress)
    if evidence:
        if (len(targets) != 1 or evidence["candidate"] != targets[0]["path"] or
                scope["selection"] != targets[0]["object_id"]):
            raise MigrationOffloadError("migration_selection_invalid")
        candidate = Path(evidence["candidate"])
        try:
            single_git.revalidate(root.resolve(), Path(scope["folder"]), candidate, evidence)
        except (OSError, ValueError, RuntimeError) as error:
            raise MigrationOffloadError(_single_hold_reason(error), git_report=getattr(error, "report", None)) from None
        # Do not start a separate adoption decision for a changed file. A
        # signed completion or missing-after-intent is reconciled by the writer.
        if _existing_deletion_receipt(root, "", digest, candidate, external=True) is None:
            try:
                current = activity.file_state(candidate)
            except (OSError, ValueError):
                raise MigrationOffloadError("migration_local_copy_changed") from None
            if current != targets[0]["state"]:
                raise MigrationOffloadError("migration_local_copy_changed")
    preview = {"schema": "wom-kit/migration-offload-cleanup/v1", "state": "verified_selection",
        "ok": True, "dry_run": True, "selection_sha256": digest, "planned_object_count": len(targets),
        "planned_local_bytes_freed": sum(i["size"] for i in targets),
        "managed_folder_selected_bytes": 0, "held_count": len(inventory["held"]),
        "held_reasons": dict(Counter(item["reason"] for item in inventory["held"])),
        "next_safe_actions": ["Check the selected count and bytes, then use --approve with this selection SHA-256 and your reviewer label."]
                             if targets else ["Review the held reasons before repeating remote verification."]}
    if args.dry_run or not targets:
        if batch and record.get("parent_selection_sha256"):
            from .migration_location_preparation import held_breakdown
            preview.update(held_breakdown(root, record))
        if evidence:
            preview["reviewed_copy"] = str(candidate.relative_to(scope["folder"]))
            preview["reviewed_object_id"] = scope["selection"]
        return preview
    if os.name != "nt":
        raise MigrationOffloadError("object_storage_offload_platform_unsupported")
    reviewer = services.safe_project_intake_actor_id(args.reviewed_by)
    if reviewer is None or args.expected_manifest_sha256 != digest:
        raise MigrationOffloadError("migration_selection_approval_required")
    from .operation_approval_binding import plan_digest_approval_binding
    operation = ExactHumanApprovalOperation.migration_local_offload
    binding = plan_digest_approval_binding(operation, digest)

    registration_metrics = None
    if batch:
        pending = _pending_locations(root, selected, scope, progress=progress)
        if record.get("parent_selection_sha256") and pending:
            raise MigrationOffloadError("migration_ready_locations_changed")
        if pending:
            from .migration_location_preparation import prepare as prepare_batch
            registered = prepare_batch(root, args, factory, record, digest, pending, progress=progress, explicit=False)
            if registered["state"] != "all_locations_registered":
                return registered
            registration_metrics = registered["remote_io"]
    else:
        _connect_verified_locations(root, selected, record["adoption_required"], directory, scope, reviewer, factory)

    def apply(claim):
        cleanup._authorize(root, operation=operation.value, reviewed_by=reviewer, exact_human_approval_claim=claim,
                           expected_plan_sha256=digest, expected_exact_approval_plan_sha256=binding.plan_sha256,
                           expected_exact_approval_target_binding_sha256=binding.target_binding_sha256)
        outside = (0, 0)
        if batch:
            from .migration_location_preparation import outside_ready
            outside = outside_ready(root, record.get("parent_selection_sha256"), record, progress)
        result = _remove_verified_copies(root, scope, inventory, directory, digest, factory, progress=progress,
                                         parent_selection=record.get("parent_selection_sha256"), outside=outside)
        if registration_metrics is not None:
            result["registration_remote_io"] = registration_metrics
        return result

    return _execute_exact_human_approved_write(root, binding.context(archive_id=scope["archive_id"],
                                             reviewer_claim=reviewer), apply)


def _single_hold_reason(error):
    reason = str(error)
    return reason if re.fullmatch(r"migration_git_review_[a-z_]+", reason) else "migration_git_review_evidence_unavailable"


def _revalidate_git_for_deletion(source, path, *, root=None, evidence=None, batch_guard=None):
    from .legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError
    if batch_guard is not None:
        try:
            batch_guard.check(path)
        except (OSError, ValueError, RuntimeError):
            raise LegacyCleanupBoundDeleteError("migration_git_review_evidence_changed") from None
        return
    if evidence is not None:
        try:
            single_git.revalidate(root.resolve(), source, path, evidence)
        except (OSError, ValueError, RuntimeError) as error:
            raise LegacyCleanupBoundDeleteError(_single_hold_reason(error)) from None
        return
    try:
        tracked = _tracked_files(path.parent, path=path)
    except MigrationOffloadError as error:
        raise LegacyCleanupBoundDeleteError(error.code) from None
    if tracked or _protected_directory(path.parent, source, {}):
        raise LegacyCleanupBoundDeleteError("protected_project_directory")


def _remove_verified_copies(root, scope, inventory, directory, digest, factory, *, progress=None, parent_selection=None,
                            outside=(0, 0)):
    from .operation_target_leases import TargetLeases
    from .exact_operation_manifest import exact_operation_writer_lock
    from .legacy_cleanup_bound_delete import LegacyCleanupBoundDeleteError, _delete_exact_approved_file
    source = Path(scope["folder"])
    transport = factory()
    targets = inventory["matches"]
    retained = Counter()
    independent = inventory.get("single_copy_evidence")
    batch = inventory.get("batch_git_evidence")
    receipt_selection = parent_selection or digest
    proofs = None if independent or batch else ProofStore(root)
    if batch:
        from .migration_remote_proof import MigrationProofStore
        from .migration_location_preparation import cleanup_failure, cleanup_report
        proofs = MigrationProofStore(root, project=Path(batch["project"]), provider=scope["provider"])
    verifier = PreservationVerifier(transport, store_ref=scope["store"], execution_sha256=digest,
                                    proof_store=proofs, retry_transient_reads=True)
    failures = []

    git_events = {}
    git_failure = None

    def hold(item, reason, stage="cleanup_local_review", remote=None):
        retained[reason] += 1
        if batch:
            row = cleanup_failure(receipt_selection, item, reason, stage, remote)
            if reason == "migration_git_review_evidence_changed" and git_failure:
                detail, event_path = git_failure
                row.update(detail)
                if event_path:
                    event_id = str(start // 128 + 1)
                    git_events[event_id] = str(event_path)
                    row["git_event_id"] = event_id
            failures.append(row)

    deleted = freed = already = checked_bytes = 0
    total_bytes = sum(item["size"] for item in targets) if progress else 0
    for start in range(0, len(targets), 128):
        checkpoint()
        if progress:
            message = ByteProgress(f"removed {deleted} copies, {freed} bytes", checked_bytes, total_bytes)
            progress("migration-local-cleanup", message, start, len(targets))
        git_failure = None
        chunk = targets[start:start + 128]
        if progress:
            checked_bytes += sum(item["size"] for item in chunk)
        leases = [("object", item["object_id"]) for item in chunk]
        with (TargetLeases(root, leases, heartbeat=checkpoint),
              exact_operation_writer_lock(root, heartbeat=checkpoint), ExitStack() as monitors):
            if activity._directory_state(source) != scope["folder_state"]:
                raise MigrationOffloadError("migration_source_root_changed")
            remaining = []
            for item in chunk:
                path = Path(item["path"])
                if not path.is_relative_to(source) or path == source:
                    raise MigrationOffloadError("migration_selection_invalid")
                prefix = directory + "/" + activity.digest(item)[7:]
                if batch:
                    status, _ = _batch_copy_state(root, receipt_selection, item)
                    if status == "absent_after_recorded_cleanup":
                        already += 1
                    elif status:
                        hold(item, status)
                    else:
                        remaining.append(item)
                    continue
                receipt = _existing_deletion_receipt(root, prefix, receipt_selection, path, external=bool(independent))
                if receipt is not None:
                    if receipt != {"selection": receipt_selection, "item": activity.digest(item)}:
                        raise MigrationOffloadError("migration_receipt_invalid")
                    if os.path.lexists(path):
                        hold(item, "replacement_after_completion")
                    else:
                        already += 1
                    continue
                remaining.append(item)
            if not remaining:
                continue
            guard = None
            if batch:
                from .migration_batch_change_guard import BatchGuard, diagnostic
                if progress:
                    progress("migration-git-review", "start checking Git scope before cleanup", start, len(targets))
                phase = "baseline_comparison"
                try:
                    group = batch_git.checked_group(root.resolve(), source, batch)
                    phase = "watch_start"
                    guard = BatchGuard(group, progress=progress)
                    monitors.enter_context(guard)
                    # Bind fresh ownership, local references and drafts while the
                    # monitors are armed. Only previously selected removals are allowed.
                    group = batch_git.checked_group(root.resolve(), source, batch)
                    guard.seal(group)
                except (OSError, ValueError, RuntimeError) as error:
                    git_failure = diagnostic(phase, error, guard)
                    for item in remaining:
                        hold(item, "migration_git_review_evidence_changed")
                    continue
            _, groups = preservation._read_manifest_groups(root, progress=progress)
            if progress:
                progress("migration-drafts", "start checking draft dependencies", None, None)
            draft = offload._draft_retention_evidence(root)
            if draft.unreadable_draft_count or draft.unreadable_fidelity_receipt_count:
                raise MigrationOffloadError("migration_retention_evidence_unreadable")
            pending = []
            for item in remaining:
                oid, path = item["object_id"], Path(item["path"])
                if not os.path.lexists(path) or oid in draft.referenced or oid in draft.fidelity_sources:
                    hold(item, "missing_or_protected")
                    continue
                rows = groups.get(oid, [])
                remote = (restore._remote_location(rows[0], provider_kind=scope["provider"],
                          store_ref=scope["store"], archive_root=root) if len(rows) == 1 else None)
                if (not remote or remote["remote_key"] != item["remote_key"] or
                        _record_status(rows, item["size"], scope["old_store"], scope["provider"], item["remote_key"], scope["store"])):
                    hold(item, "manifest_changed")
                    continue
                pending.append(item)
            checked = protect_local_references(root, {"matches": pending, "held": [], "folder": str(source)},
                                               progress=progress)
            if batch and pending:
                batch_git.reconsider(group, checked)
            if independent and pending:
                # A previously eligible copy must still pass all non-Git local
                # protections, then match the exact Git evidence that was signed.
                _review_held_copy(root.resolve(), source, Path(independent["candidate"]),
                                  independent["related_worktrees"], checked)
                if checked["matches"] and checked.get("single_copy_evidence") != independent:
                    checked["held"].extend({**item, "reason": "migration_git_review_evidence_changed"}
                                           for item in checked["matches"])
                    checked["matches"] = []
            for item in checked["held"]:
                hold(item, item["reason"])
            _check_binding(root, scope["provider"], scope["store"], scope["remote"], transport)
            checks = CopyProgress(progress, "migration-cleanup-batch", checked["matches"],
                                  "checking remote content and Git protection before deletion")
            for item in checked["matches"]:
                checkpoint()
                path = Path(item["path"])
                if guard:
                    try:
                        guard.check()
                    except (OSError, ValueError, RuntimeError) as error:
                        git_failure = diagnostic("change_detection", error, guard)
                        hold(item, "migration_git_review_evidence_changed")
                        checks.advance(item)
                        continue
                try:
                    cleanup.assert_remote_available(root, store_ref=scope["store"], remote_key=item["remote_key"],
                                                    object_id=item["object_id"])
                except cleanup.ObjectStorageCleanupError as error:
                    hold(item, error.code, "cleanup_remote_availability")
                    checks.advance(item)
                    continue
                # Each removal checks its own validator or obtains a fresh whole GET.
                fresh = verifier.verify(key=item["remote_key"], object_id=item["object_id"],
                                        size=item["size"], heartbeat=checkpoint, require_current=True)
                if fresh["state"] != "verified_match":
                    hold(item, "remote_" + fresh["state"], "cleanup_remote_verification", fresh)
                    checks.advance(item)
                    continue
                prefix = directory + "/" + activity.digest(item)[7:]
                receipt = {"selection": receipt_selection, "item": activity.digest(item)}
                if independent:
                    single_control.save(root, digest, "intent", receipt)
                elif batch:
                    _batch_receipt(root, receipt_selection, item, "intent", receipt)
                else:
                    cleanup._save_signed(root, prefix + "-intent.json", receipt)
                try:
                    _delete_exact_approved_file(source, path, item["state"], expected_streams=[],
                                               revalidate_deletion=partial(_revalidate_git_for_deletion, source, path,
                                                       root=root, evidence=independent, batch_guard=guard))
                except Exception as error:
                    if not os.path.lexists(item["path"]):
                        raise MigrationOffloadError("migration_local_outcome_requires_review") from error
                    if isinstance(error, LegacyCleanupBoundDeleteError) and (error.code in {
                        "migration_git_inventory_unavailable", "protected_project_directory"
                    } or error.code.startswith("migration_git_review_")):
                        if guard:
                            git_failure = diagnostic("before_deletion", error, guard)
                        hold(item, error.code, "cleanup_deletion")
                    else:
                        hold(item, "local_copy_changed_or_in_use", "cleanup_deletion")
                    checks.advance(item)
                    continue
                if independent:
                    single_control.save(root, digest, "done", receipt)
                elif batch:
                    guard.retired.add(path)
                    _batch_receipt(root, receipt_selection, item, "done", receipt)
                else:
                    cleanup._save_signed(root, prefix + "-done.json", receipt)
                deleted += 1
                freed += item["size"]
                checks.advance(item)
    if progress:
        message = ByteProgress(f"done removing {deleted} copies, {freed} bytes", checked_bytes, total_bytes)
        progress("migration-local-cleanup", message, len(targets), len(targets))
    result = {"schema": "wom-kit/migration-offload-cleanup/v1", "ok": not retained, "remote_io": verifier.metrics(),
            "state": "review_required" if retained else "complete", "deleted_count": deleted,
            "local_bytes_freed": freed, "already_absent_after_intent": already,
            "held_reasons": dict(retained), "managed_folder_selected_bytes": 0}
    if batch:
        return cleanup_report(root, receipt_selection, digest, batch["project"], result, outside, failures,
                              git_events=git_events)
    return result


def _batch_receipt(root, digest, item, kind, document=None, *, reader=None):
    # Two physical copies of one object require two independent journals.
    binding = activity.digest([digest, activity.digest(item)])
    name = "batch-" + kind
    if document is None:
        if reader is not None:
            return reader(binding, name)
        return single_control.read(root, binding, name, optional=True)
    single_control.save(root, binding, name, document)


def _batch_copy_state(root, parent, item, *, reader=None):
    receipt = _batch_receipt(root, parent, item, "done", reader=reader)
    expected = {"selection": parent, "item": activity.digest(item)}
    if receipt is not None and receipt != expected:
        raise MigrationOffloadError("migration_receipt_invalid")
    try:
        info = activity._safe_path(item["path"]).lstat()
    except FileNotFoundError:
        if receipt is not None:
            return "absent_after_recorded_cleanup", None
        # An intent can precede a failed unlink. A missing path alone does
        # not identify who removed it or how much space WOM reclaimed.
        intent = _batch_receipt(root, parent, item, "intent", reader=reader)
        if intent is None:
            return "migration_absent_without_cleanup_receipt", None
        if intent != expected:
            raise MigrationOffloadError("migration_receipt_invalid")
        return "migration_absent_after_unconfirmed_intent", None
    except (OSError, ValueError):
        return "migration_local_copy_unreadable", None
    return ("replacement_after_completion" if receipt is not None else None), info


def _existing_deletion_receipt(root, prefix, digest, path, *, external):
    if external:
        done = single_control.read(root, digest, "done", optional=True)
        if done is not None or os.path.lexists(path):
            return done
        return single_control.read(root, digest, "intent", optional=True)
    for suffix in ("-done.json", "-intent.json"):
        if suffix == "-intent.json" and os.path.lexists(path):
            return None
        relative = prefix + suffix
        if services.archive_internal_path(root, relative).exists():
            return cleanup._load_signed(root, relative)
    return None
