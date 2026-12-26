"""Held formals retain their own Windows origins without sharing delete authority."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_captured_copy_offload as paired
from wom_kit import activity_cleanup as activity
from wom_kit import captured_copy_origin as origin
from wom_kit import cleanup_stream_guard as guard
from wom_kit import migration_review_control as control


def _zone(path):
    return Path(str(path) + ":Zone.Identifier:$DATA")


_MARK_A = b"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=https://private.invalid/a\r\n"
_MARK_B = b"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=https://private.invalid/b\r\n"


@unittest.skipUnless(os.name == "nt", "Windows origin preservation")
class OriginReviewTests(unittest.TestCase):
    def setUp(self):
        self.case = paired.CapturedCopyTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.register()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        home = patch.object(control, "_local_state_root", return_value=self.base)
        home.start()
        self.addCleanup(home.stop)

    def _request(self):
        c = self.case
        dest = self.base / "origin-review.json"
        result = c.cli(*c.args, "--dry-run", "--private-plan-output", str(dest),
                       "--preserve-windows-origin")
        self.assertNotIn("private.invalid", json.dumps(result))
        self.assertNotIn("origin_refs", json.dumps(result))
        self.assertNotIn("private.invalid", dest.read_text(encoding="utf8"))
        details = json.loads(dest.read_bytes())["items"]
        self.assertFalse(list(self.base.glob(".wom-origin-*")))
        return result, {r["object_id"]: r for r in details}

    def test_separate_origins_draft_overlap_and_no_delete_authority(self):
        c = self.case
        c.staged[0].write_bytes(c.managed[0].read_bytes())
        for index, path in enumerate(c.external):
            _zone(path).write_bytes(_MARK_A)
            _zone(c.staged[index]).write_bytes(_MARK_A if not index else _MARK_B)
        draft = c.root / "inbox" / "pending.md"
        draft.parent.mkdir(exist_ok=True)
        draft.write_text(c.note + "\nobjet:" + c.rows[0]["object_id"], encoding="utf-8")
        files = c.staged + c.external + c.managed
        before = [activity.file_state(p) for p in files]
        plan = c.verify()
        self.assertEqual(plan["held_reasons"], {"protected_by_draft": 1, guard.ZONE: 1})
        self.assertEqual(plan["windows_origin_review"]["draft_and_origin_count"], 1)
        self.assertFalse(list(self.base.rglob("paired-origin.bin")))
        calls = list(c.calls)
        result, details = self._request()
        self.assertEqual(result["planned_copy_count"], 0)
        self.assertEqual(result["held_reasons"], plan["held_reasons"])
        self.assertEqual(calls, c.calls)
        review = result["windows_origin_review"]
        self.assertEqual(review["origin_without_draft_count"], 1)
        self.assertEqual(review["draft_and_origin_count"], 1)
        self.assertEqual(review["verified_object_count"], 2, details)
        self.assertEqual(review["verified_copy_count"], 4)
        self.assertEqual(review["comparisons"], {"matching": 1, "different": 1})
        self.assertFalse(review["deletion_authorized"])
        self.assertEqual(review["marked_copies"], {"staged": 2, "migration": 2, "managed": 0})
        reasons = details[c.rows[0]["object_id"]]["hold_reasons"]
        self.assertIn(guard.ZONE, reasons)
        self.assertIn("protected_by_draft", reasons)
        self.assertEqual(before, [activity.file_state(p) for p in files])
        self.assertEqual([_zone(p).read_bytes() for p in c.staged], [_MARK_A, _MARK_B])
        self.assertEqual([_zone(p).read_bytes() for p in c.external], [_MARK_A, _MARK_A])
        sealed = list(self.base.rglob("paired-origin.bin"))
        self.assertEqual(len(sealed), 4)
        for copy in sealed:
            self.assertNotIn(b"private.invalid", copy.read_bytes())
        refs = details[c.rows[1]["object_id"]]["windows_origin"]["origin_refs"]
        self.assertNotEqual(refs["migration"], refs["staged"])
        args = dict(selection=c.args[2], reference=refs["staged"], kind="staged",
                    original_path=c.staged[1], body=c.managed[1], destination=self.base / "recovered.bin")
        for change in ({"kind": "migration"}, {"selection": "sha256:" + "0" * 64},
                       {"original_path": c.external[1]}, {"body": c.managed[0]},
                       {"reference": refs["migration"]}):
            with self.subTest(change=tuple(change)), self.assertRaises(ValueError):
                origin.restore_new(c.root, **{**args, **change})
            self.assertFalse(args["destination"].exists())
        inside = c.root / "not-a-restore-target.bin"
        with self.assertRaises(ValueError):
            origin.restore_new(c.root, **{**args, "destination": inside})
        self.assertFalse(inside.exists())
        origin.restore_new(c.root, **args)
        self.assertEqual(args["destination"].read_bytes(), c.managed[1].read_bytes())
        self.assertEqual(_zone(args["destination"]).read_bytes(), _MARK_B)
        with self.assertRaises(ValueError):
            origin.restore_new(c.root, **args)
        _, encrypted = control._location(c.root, refs["staged"], "paired-origin")
        encrypted.write_bytes(encrypted.read_bytes()[:-1])
        another = self.base / "tampered.bin"
        with self.assertRaises(ValueError):
            origin.restore_new(c.root, **{**args, "destination": another})
        self.assertFalse(another.exists())

    def test_mixed_batch_keeps_clean_plan_separate_and_contains_readback_failure(self):
        c = self.case
        _zone(c.staged[1]).write_bytes(_MARK_A)
        plan = c.verify()
        self.assertEqual(plan["planned_copy_count"], 2)
        c.cli(*c.args, "--dry-run", "--preserve-windows-origin", expect=1)
        c.cli(*c.args, "--approve", "--preserve-windows-origin", "--private-plan-output",
              str(self.base / "not-a-plan"), expect=1)
        c.cli(*c.args, "--dry-run", "--preserve-windows-origin", "--private-plan-output",
              str(c.report), expect=1)
        self.assertFalse(list(self.base.rglob("paired-origin.bin")))
        with patch.object(origin, "restore_new", side_effect=ValueError("private.invalid")):
            result, details = self._request()
        self.assertEqual(result["plan_sha256"], plan["plan_sha256"])
        self.assertEqual(result["windows_origin_review"]["incomplete_object_count"], 1)
        self.assertEqual(result["windows_origin_review"]["verified_copy_count"], 0)
        self.assertEqual(details[c.rows[1]["object_id"]]["windows_origin"]["status"],
                         "preservation_unconfirmed")
        self.assertTrue(all(p.is_file() for p in c.managed + c.external))
        self.assertEqual(_zone(c.staged[1]).read_bytes(), _MARK_A)

    def test_one_success_does_not_hide_a_mixed_stream_inventory(self):
        c = self.case
        _zone(c.external[0]).write_bytes(_MARK_A)
        _zone(c.staged[1]).write_bytes(_MARK_B)
        other = Path(str(c.staged[1]) + ":another:$DATA")
        other.write_bytes(b"preserve this too")
        self.assertEqual(c.verify()["planned_copy_count"], 0)
        result, rows = self._request()
        review = result["windows_origin_review"]
        self.assertEqual(result["held_reasons"], {guard.ZONE: 1, guard.NAMED: 1})
        self.assertEqual(review["origin_object_count"], 2)
        self.assertEqual(review["verified_object_count"], 1)
        self.assertEqual(review["incomplete_object_count"], 1)
        self.assertFalse(review["preservation_complete"])
        self.assertEqual(review["marked_copies"]["staged"], 1)
        entry = rows[c.rows[1]["object_id"]]["windows_origin"]
        self.assertEqual(entry["status"], "preservation_unconfirmed")
        self.assertEqual(entry["copies"]["staged"], guard.MIXED)
        self.assertEqual(entry["origin_refs"], {})
        self.assertEqual(other.read_bytes(), b"preserve this too")
        self.assertEqual(_zone(c.staged[1]).read_bytes(), _MARK_B)

    def test_unreadable_inventory_is_not_counted_as_a_known_origin(self):
        c = self.case
        _zone(c.external[0]).write_bytes(_MARK_A)
        c.verify()
        original = guard.stream_hold_reason

        def unreadable(path, **kwargs):
            return guard.UNKNOWN if path == c.staged[1] else original(path, **kwargs)

        with patch.object(guard, "stream_hold_reason", side_effect=unreadable):
            result, rows = self._request()
        review = result["windows_origin_review"]
        self.assertEqual(review["origin_object_count"], 1)
        self.assertEqual(review["unclassified_object_count"], 1)
        self.assertEqual(review["incomplete_object_count"], 1)
        self.assertEqual(review["verified_object_count"], 1)
        self.assertFalse(review["preservation_complete"])
        self.assertFalse(rows[c.rows[1]["object_id"]]["windows_origin"]["origin_identified"])

    def test_oversized_origin_and_other_streams_remain_held(self):
        c = self.case
        _zone(c.external[0]).write_bytes(b"x" * 65537)
        _zone(c.staged[1]).write_bytes(_MARK_A)
        Path(str(c.staged[1]) + ":another:$DATA").write_bytes(b"other")
        plan = c.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        result, _ = self._request()
        self.assertEqual(result["windows_origin_review"]["verified_copy_count"], 0)
        self.assertEqual(result["held_reasons"], {guard.ZONE: 1, guard.NAMED: 1})
        self.assertFalse(list(self.base.rglob("paired-origin.bin")))
        self.assertEqual(_zone(c.external[0]).read_bytes(), b"x" * 65537)

    def test_data_changed_during_another_copy_restore_cannot_be_marked_verified(self):
        c = self.case
        _zone(c.external[1]).write_bytes(_MARK_A)
        _zone(c.staged[1]).write_bytes(_MARK_B)
        plan = c.verify()
        restore = origin.restore_new

        def change_during_restore(root, **kwargs):
            result = restore(root, **kwargs)
            if kwargs["kind"] == "staged":
                _zone(c.external[1]).write_bytes(_MARK_B)
            return result

        with patch.object(origin, "restore_new", change_during_restore):
            result, _ = self._request()
        review = result["windows_origin_review"]
        self.assertEqual(result["plan_sha256"], plan["plan_sha256"])
        self.assertEqual(review["incomplete_object_count"], 1)
        self.assertFalse(review["preservation_complete"])
        self.assertTrue(all(p.is_file() for p in c.managed + c.external))

    def test_held_managed_origin_is_sealed_separately_from_a_missing_staged_copy(self):
        c = self.case
        _zone(c.managed[0]).write_bytes(_MARK_A)
        plan = c.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        result, rows = self._request()
        self.assertTrue(result["windows_origin_review"]["preservation_complete"])
        entry = rows[c.rows[0]["object_id"]]["windows_origin"]
        self.assertEqual(entry["relationship"], "one_marked_copy")
        self.assertEqual(entry["copies"], {"staged": "absent", "managed": "zone_identifier",
                                           "migration": "body_only"})
        self.assertEqual(set(entry["origin_refs"]), {"managed"})
        self.assertFalse(c.staged[0].exists())
        self.assertEqual(_zone(c.managed[0]).read_bytes(), _MARK_A)
