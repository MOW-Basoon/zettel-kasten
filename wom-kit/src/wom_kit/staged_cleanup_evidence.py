"""Local evidence for one reviewed set of staged originals.

The cleanup writer owns open handles and validates the actual bytes in all
three copies. This module binds each path to its own capture, never to
another file with the same bytes. No network, upload or archive writes.
"""
from __future__ import annotations

import hashlib
import html
import os
import re
import stat
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

from . import activity_cleanup as activity
from . import archive_services as services
from . import migration_batch_change_guard as changes
from . import object_storage_offload as offload
from . import operation_cancellation, operation_control as operations
from . import staged_operation_evidence


_MANIFEST = "objects/manifests/files.jsonl"
_SOURCES = "receipts/sources"
_GUARDED = tuple(map(Path, (
    "archive.yml", "profiles/local/remote-disposal", _MANIFEST, services.OBJET_CAPTURE_RECEIPTS_DIR, _SOURCES,
    "zettels", "inbox", services.SOURCE_FIDELITY_DRAFT_RECEIPTS_DIR,
    services.SOURCE_ROOTS_LOCAL_PROFILE, activity.ROOT, activity.LEGACY_ROOT,
    operations.ARCHIVE_JOURNAL_RELATIVE, operations.PROJECT_JOURNAL_RELATIVE,
)))
_IO_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError,
              services.ArchiveServiceError, operations.OperationControlError)
_WORD = re.compile(r"[^\W_]+")


def _file(path: Path) -> tuple[int, int, int, int, int]:
    observed = path.lstat()
    if (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1
            or getattr(observed, "st_file_attributes", 0) & 1024 or not observed.st_ino):
        raise ValueError("Not a single local regular file")
    return services._staged_cleanup_stat_identity(observed)


def _walk(directory: Path):
    """Unlike glob, an unreadable directory or a junction is not an empty result."""
    try:
        directory.lstat()
    except FileNotFoundError:
        return
    todo = [directory]
    while todo:
        current = todo.pop()
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
            raise ValueError("Unsafe directory")
        with os.scandir(current) as entries:
            for item in entries:
                path = Path(item.path)
                if item.is_dir(follow_symlinks=False):
                    todo.append(path)
                else:
                    _file(path)
                    yield path


def _note_entries(folder, snapshot):
    for path in _walk(folder):
        if path.suffix.casefold() != ".md":
            continue
        identity = _file(path)
        if identity[2] > offload._MAX_DRAFT_BYTES:
            raise ValueError("Unreadable note")
        with path.open("rb") as stream:
            raw = stream.read(identity[2] + 1)
        if len(raw) != identity[2] or _file(path) != identity:
            raise ValueError("Changed note")
        snapshot[path] = identity, hashlib.sha256(raw).digest()
        yield raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _snapshot(root: Path, ignored: Path | None):
    """Portable fallback for callers outside the Windows cleanup writer."""
    found = {}
    for relative in _GUARDED:
        path = root / relative
        if not os.path.lexists(path):
            continue
        for member in _walk(path) if path.is_dir() else (path,):
            if member != ignored:
                found[member] = _file(member), member.stat().st_ctime_ns
    return found


def _normal(value: str) -> str:
    text = unquote(unquote(html.unescape(value)))
    text = re.sub(r"\\([!#$%&'()*+,./:;<=>?@\[\]^_{|}~-])", r"\1", text)
    return unicodedata.normalize("NFC", text).casefold().replace("\\", "/")


class _Dependencies:
    def __init__(self, paths: set[Path]):
        self._names = defaultdict(set)
        self._folders = set()
        self.held = {}
        for path in paths:
            self._add(path)
            for parent in path.parents:
                if parent.parts and parent not in self._folders:
                    self._add(parent)
                    self._folders.add(parent)

    def _add(self, path):
        name = _normal(path.name)
        self._names[max(_WORD.findall(name), key=len, default="")].add((name, path))

    def note(self, text: str, reason: str):
        # A durable objet reference stays usable through the managed copy.
        # Explicit file links next to that reference still protect the path.
        # Display labels can be filenames, but do not dereference them.
        text = re.sub(r"!?\[[^\]\r\n]*\]\(objet:sha256:[0-9a-fA-F]{64}\)", "", text)
        raw = _normal(services.OBJET_REF_TOKEN_RE.sub("", text))
        tokens = set(_WORD.findall(raw))
        tokens.add("")
        for token in tokens & self._names.keys():
            for name, target in self._names[token]:
                if name not in raw:
                    continue
                if target in self._folders:
                    # An explicit link to the directory retains its children.
                    # A link to one child does not refer to its siblings.
                    quoted = re.escape(name)
                    if not re.search(r"(?:[/(\[\"']" + quoted + r"/?|(?<![\w.-])"
                                     + quoted + r"/)(?=$|[\s\]\)}>\"'#?|])", raw):
                        continue
                self.held[target] = reason

    def reason(self, relative):
        for path in (relative, *relative.parents):
            if path in self.held:
                return self.held[path]
        return None


class CaptureEvidence:
    """Shared validation for the original intake and the exact capture row."""

    def __init__(self, root, rows):
        self.root = root
        self._rows = rows
        self._receipts = defaultdict(list)
        self._sources = {}
        _, _, _, complete, authorities = services._staged_cleanup_outer_receipt_links(
            root, archive_id=services.read_archive_id(root), on_valid_item=self._capture,
        )
        if not complete:
            raise ValueError("staged_capture_receipts_unavailable")
        self._paths = {path.name: path for path, _, _, _ in authorities}
        self._authority = {path.name: (identity, digest) for path, _, identity, digest in authorities
                           if _file(path) == identity}

    def proof(self, oid):
        names = self._receipts[oid]
        if len(names) != 1 or names[0] not in self._authority:
            return None
        source = self._rows[oid]["provenance"]
        intake = self._source_plan(source)
        if (not intake or _file(self._paths[names[0]]) != self._authority[names[0]][0]
                or _file(self.root / source["source_intake_receipt_path"]) != intake[1]):
            return None
        return activity.digest([names[0], self._authority[names[0]], intake])

    def _capture(self, filename, document, item):
        # Only the receipt that actually appended this row proves the
        # original path. A later replay of a different copy is insufficient.
        row = self._rows.get(item["object_id"])
        if row is None or item["action"] not in ("captured", "repair_appended"):
            return
        provenance = row["provenance"]
        if (document["captured_at"] == provenance.get("captured_at")
                and document["reviewed_by"] == provenance.get("captured_by")
                and document["selection_manifest_id"] == provenance.get("selection_manifest_id")
                and document["selection_manifest_sha256"] == provenance.get("selection_manifest_sha256")
                and item.get("source_staged_path") == provenance.get("source_staged_path")
                and item.get("source_intake_plan_sha256") == provenance.get("source_intake_plan_sha256")
                and item["size_bytes"] == row["size_bytes"] and item["mime"] == row["mime"]):
            self._receipts[item["object_id"]].append(filename)

    def _source_plan(self, provenance):
        name = provenance["source_intake_receipt_path"]
        relative = services.normalize_archive_relative_path(name)
        if (not relative.startswith(_SOURCES + "/") or relative != name
                or services.objet_capture_path_chain_blockers(self.root, relative)):
            return None
        if name not in self._sources:
            path = self.root / relative
            before = _file(path)
            if before[2] > activity.MAX_CONTROL_BYTES:
                return None
            doc = services._staged_cleanup_strict_json_object(path.read_bytes())
            if not doc or _file(path) != before:
                return None
            blockers = []
            services.prepare_source_intake_plan_for_draft(doc, blockers)
            if blockers:
                return None
            self._sources[name] = (services.sha256_json_value(doc), before)
        plan = self._sources[name]
        return plan if plan[0] == provenance.get("source_intake_plan_sha256") else None

class EvidenceIndex(CaptureEvidence):
    """One scan per command. A change or loss of monitoring is sticky."""

    def __init__(self, root: Path, folder: Path, *, resumed_operations=(), reconciliation=None):
        self.root = root
        self.folder = folder
        self._watch = None
        self._closed = False
        self._changed = False
        self._ignore = None
        self._resumed = frozenset(resumed_operations)
        self.review = staged_operation_evidence.Review(root)
        self._receipts = defaultdict(list)
        self._sources = {}
        self._mounted = []
        self._note_directories = {}
        self._blocked = "staged_evidence_unavailable"
        try:
            relative = folder.relative_to(root)
            if (not relative.parts or not root.is_absolute() or root.resolve(strict=True) != root
                    or folder.resolve(strict=True) != folder or not folder.is_dir()
                    or relative.parts[0].casefold() in services.OBJET_CAPTURE_INTERNAL_PREFIXES
                    or services.objet_capture_path_chain_blockers(root, relative.as_posix())):
                return
            active = operation_cancellation.ACTIVE.get()
            if active is not None:
                self._ignore = active[0].journal_path
            if any(services.objet_capture_path_chain_blockers(root, path.as_posix()) for path in _GUARDED):
                return
            if os.name == "nt":
                # Arm before the first read. Draining the small notification
                # buffer per item avoids N full scans of a large archive.
                self._watch = changes._Watch(changes._api(), root)
            else:
                self._baseline = _snapshot(root, self._ignore)
            self._blocked = "staged_operation_evidence_unavailable"
            self._review_operations()
            if reconciliation and reconciliation[2]:
                sha, expected, progress = reconciliation

                def report(*args):
                    # Drain notifications during long receipt scans. Even one lost
                    # notification invalidates the rest of this preview or write.
                    if not self.unchanged():
                        raise ValueError("staged_migration_path_unverified")
                    progress(*args)

                reconciliation = sha, expected, report
            self.review.finish(reconciliation)
            if self.review.holds:
                if all(item["reason_code"] != "unreadable_journal" for item in self.review.holds):
                    self._blocked = "staged_unfinished_operation"
                return
            self._load(relative)
        except operation_cancellation.OperationCancelled:
            self.close()
            raise
        except _IO_ERRORS:
            pass
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if not self._closed:
            self.review.close()
        if not self._closed and self._watch is not None:
            self._watch.close()
        self._closed = True

    def unchanged(self) -> bool:
        if self._closed or self._changed:
            return False
        try:
            if self._watch is None:
                self._changed = _snapshot(self.root, self._ignore) != self._baseline
            else:
                for action, path in self._watch.changes():
                    if path == self._ignore:
                        continue
                    # Windows may deliver a directory-only last-write event
                    # for a draft closed before the watch was armed. Check
                    # the actual notes again. File events remain sticky.
                    if action == 3 and path in self._note_directories:
                        directory, expected = self._note_directories[path]
                        if directory == activity._directory_state(path):
                            current = {}
                            for _ in _note_entries(path, current):
                                pass
                            if current == expected and directory == activity._directory_state(path):
                                continue
                    relative = path.relative_to(self.root)
                    if (any(relative.is_relative_to(p) or (action != 3 and p.is_relative_to(relative))
                            for p in _GUARDED)
                            or path in self.review.watched
                            or (action != 3 and any(p.is_relative_to(path) for p in self.review.watched))):
                        self._changed = True
            if not self.review.unchanged():
                self._changed = True
        except _IO_ERRORS:
            self._changed = True
        return not self._changed

    def _load(self, folder: Path):
        self._blocked = "staged_manifest_unavailable"
        archive_id = services.read_archive_id(self.root)
        if services.objet_capture_path_chain_blockers(self.root, _MANIFEST):
            return
        records, canonical, complete, authority = services._staged_cleanup_strict_object_manifest(self.root, archive_id)
        if not complete or authority is None or _file(authority[0]) != authority[2]:
            return
        self._rows = {row["object_id"]: row for row in records
                      if isinstance(row.get("object_id"), str) and row["object_id"] in canonical}
        self._claims = Counter()
        for row in records:
            provenance = row.get("provenance")
            source = provenance.get("source_staged_path") if isinstance(provenance, dict) else None
            if isinstance(source, str) and Path(source).is_relative_to(folder):
                self._claims[Path(source)] += 1
        self._dependencies = _Dependencies(set(self._claims))
        for path in self.review.protected:
            if path.is_relative_to(self.folder):
                self._dependencies.held[path.relative_to(self.root)] = "staged_migration_dependency"
        self._blocked = "staged_capture_receipts_unavailable"
        super().__init__(self.root, self._rows)
        self._blocked = "staged_links_unavailable"
        self._notes()
        self._blocked = "staged_operation_evidence_unavailable"
        try:
            unknown_intent = self._pending_intent()
        except _IO_ERRORS:
            unknown_intent = True
        if unknown_intent:
            self.review.hold(None, "unverified_local_intent")
            self._blocked = "staged_unfinished_operation"
            return
        self._blocked = None

    def _notes(self):
        for directory in ("zettels", "inbox"):
            draft = directory == "inbox"
            folder = self.root / directory
            snapshot = {}
            try:
                identity = activity._directory_state(folder)
            except FileNotFoundError:
                continue
            for content in _note_entries(folder, snapshot):
                boundary = services.parse_approval_zettel_content_boundary(content)
                if boundary["state"] != "readable":
                    raise ValueError("Unreadable note")
                reason = "staged_draft_path_dependency" if draft else "local_path_dependency"
                fields = boundary["frontmatter"]
                self._dependencies.note(boundary["body"], reason)
                self._dependencies.note(str(fields), reason)
                projection = fields.get("source_fidelity")
                if draft and projection is not None:
                    plan = projection["creation_plan_sha256"]
                    if not services.SHA256_RE.fullmatch(plan):
                        raise ValueError("Unreadable draft source")
                    receipt = f"{services.SOURCE_FIDELITY_DRAFT_RECEIPTS_DIR}/{plan}.json"
                    if services.objet_capture_path_chain_blockers(self.root, receipt):
                        raise ValueError("Unsafe draft source")
                    source = self.root / receipt
                    if _file(source)[2] > offload._MAX_FIDELITY_RECEIPT_BYTES:
                        raise ValueError("Unreadable draft source")
                    doc = services._staged_cleanup_strict_json_object(source.read_bytes())
                    if not services._source_fidelity_private_receipt_shape_valid(doc):
                        raise ValueError("Invalid draft source")
                    self._dependencies.note(str(doc), reason)
            self._note_directories[folder] = identity, snapshot
        profile = self.root / services.SOURCE_ROOTS_LOCAL_PROFILE
        try:
            profile.lstat()
        except FileNotFoundError:
            return
        if services.objet_capture_path_chain_blockers(self.root, services.SOURCE_ROOTS_LOCAL_PROFILE):
            raise ValueError("Unsafe source root")
        _file(profile)
        services.require_yaml()
        try:
            bindings = services.load_approval_yaml_without_duplicate_keys(profile.read_text(encoding="utf-8-sig"))
        except services.yaml.YAMLError as error:
            raise ValueError("Invalid source root bindings") from error
        for mount in bindings["sources"].values():
            path = Path(mount["path"])
            if not path.is_absolute():
                raise ValueError("Invalid source root")
            self._mounted.append(path.resolve())

    def _review_operations(self):
        # Check the whole archive once before reading candidate bytes. Only
        # a terminal output with separately verified effects can narrow a hold.
        try:
            cancelled = set()
            journals = operations._bounded_operation_journal_paths(self.root, cancellation_refs=cancelled)
        except _IO_ERRORS:
            self.review.hold(None, "unreadable_journal")
            return
        for ref in sorted(cancelled):
            self.review.hold(ref, "operation_cancel_record")
        for path in journals:
            if path == self._ignore or "op:sha256:" + path.stem in cancelled:
                continue
            try:
                record = operations._read_journal(path, self.root)[-1]
            except _IO_ERRORS:
                self.review.hold("op:sha256:" + path.stem, "unreadable_journal")
                continue
            kind = record["operation_kind"]
            if record["terminal"] and not record.get("recovery_required") and kind != "object_storage_offload":
                continue
            if kind in {"archive_index", "archive_index_health", "staged_cleanup_check"}:
                continue
            ref = record.get("operation_ref")
            try:
                # Keep the exact, authenticated interrupted-cleanup exception.
                if kind == "activity_cleanup":
                    from .staged_cleanup import recovered

                    binding = (ref, record["run_id"], record["control_digest"])
                    if binding in self._resumed or recovered(self.root, binding):
                        continue
                self.review.reconcile(record)
            except _IO_ERRORS:
                self.review.hold(ref, "unverified_operation_evidence")

    def _pending_intent(self):
        for name in (activity.ROOT, activity.LEGACY_ROOT):
            for path in _walk(self.root / name):
                if path.name != "intent.json":
                    continue
                if path.parent.parent != self.root / name:
                    return True
                journal = activity.Journal(self.root, path.parent.name)
                intent = journal.read("intent")
                if intent is None:
                    return True
                if journal.read("completed") is not None:
                    continue
                if intent["activity_id"] != path.parent.name:
                    return True
                # The original item may live outside the archive, while an
                # unfinished capture still needs its own internal staging tree.
                pending = Path("staging/incoming") / ("activity-" + intent["activity_id"])
                self._dependencies.held[pending] = "staged_unfinished_operation"
                for item in intent["items"]:
                    target = Path(item["path"])
                    if not target.is_absolute() or ".." in target.parts:
                        return True
                    if target.is_relative_to(self.folder):
                        self._dependencies.held[target.relative_to(self.root)] = "staged_unfinished_operation"
        return False

    def check(self, path: Path, object_id: str, size: int) -> tuple[str | None, str | None]:
        if self._closed:
            return "staged_evidence_changed", None
        if self._blocked:
            return self._blocked, None
        try:
            if not path.is_absolute():
                path = self.root / path
            relative = path.relative_to(self.root)
            if object_id in self.review.protected_objects:
                return "staged_migration_dependency", None
            row = self._rows.get(object_id)
            if not row or type(size) is not int or row["size_bytes"] != size:
                return "staged_manifest_missing_or_ambiguous", None
            source = row["provenance"]
            if (not path.is_relative_to(self.folder) or source.get("source") != "b4_local_objet_capture"
                    or source.get("approved_object_id") != object_id
                    or source.get("source_staged_path") != relative.as_posix()
                    or self._claims[relative] != 1
                    or ".." in relative.parts
                    or services.objet_capture_path_chain_blockers(self.root, relative.as_posix())):
                return "staged_capture_path_mismatch", None
            receipts = self._receipts[object_id]
            if len(receipts) != 1 or receipts[0] not in self._authority:
                return "staged_capture_receipt_missing_or_ambiguous", None
            receipt = receipts[0]
            intake = self._source_plan(source)
            if intake is None:
                return "staged_source_receipt_invalid", None
            if reason := self._dependencies.reason(relative):
                return reason, None
            if any(path.is_relative_to(p) for p in self._mounted):
                return "local_path_dependency", None
            key = row["logical_key"]
            local = [loc for loc in row["locations"] if isinstance(loc, dict) and loc.get("provider") == "local"]
            if (len(local) != 1 or local[0].get("path") != key or local[0].get("availability") != "available"
                    or services.objet_capture_path_chain_blockers(self.root, key)):
                return "staged_managed_copy_unavailable", None
            managed = _file(self.root / key)
            candidate = _file(path)
            if managed[:2] == candidate[:2] or managed[2] != size or candidate[2] != size:
                return "staged_copy_identity_mismatch", None
            return None, activity.digest([row, receipt, self._authority[receipt], intake, managed])
        except _IO_ERRORS:
            return "staged_evidence_unavailable", None


def build(root: Path, folder: Path, *, resumed_operations=(), reconciliation=None) -> EvidenceIndex:
    return EvidenceIndex(root, folder, resumed_operations=resumed_operations, reconciliation=reconciliation)
