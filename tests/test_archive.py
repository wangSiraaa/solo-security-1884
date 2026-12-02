from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from museum_update.archive import (
    RED_BODY,
    RED_CLASSIFICATION,
    Archive,
    ArchiveError,
    ArchiveRejected,
    format_for_generation,
    format_info,
)


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "archive"
        self.arc = Archive(self.root)
        self.arc.register_signer("editor-wang", "wang-secret")
        self.arc.register_signer("editor-li", "li-secret")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # -- helpers --------------------------------------------------------
    def signed(self, case_id, **core):
        base = {
            "target_record_no": "REC-1",
            "target_digest": "sha256:orig",
            "effective_generation": 6,
            "collected_shift": 0,
            "collected_before_report": True,
            "signer": "editor-wang",
        }
        base.update(core)
        sig = self.arc.sign_for_case(case_id, base, signer_id=base["signer"])
        return {**base, "signature": sig}

    def make_case(self, case_id="C1", **kw):
        args = dict(
            case_id=case_id,
            actual_generation=6,
            shift=0,
            mode="cutoff",
            adjudication_expiry_shift=5,
            submission_cutoff_shift=0,
            records={"REC-1": {"digest": "sha256:orig"}},
            red_item_text="RED-ITEM-BODY-TEXT",
        )
        args.update(kw)
        return self.arc.open_case(**args)

    def red_correction(self, case_id, cid="COR-RED", shift=0, value="verified", **kw):
        return self.signed(
            case_id,
            correction_id=cid,
            field=RED_CLASSIFICATION,
            new_value=value,
            collected_shift=shift,
            **kw,
        )

    # -- format mapping -------------------------------------------------
    def test_actual_generation_selects_format(self):
        self.assertEqual(format_for_generation(5), "teaching-archive-v1")
        self.assertEqual(format_for_generation(6), "teaching-archive-v2")
        with self.assertRaises(ArchiveError):
            format_for_generation(7)
        # The newest format is v2, but gen5 may not use it.
        f5 = {f["field"]: f for f in format_info(5)["fields"]}
        self.assertFalse(f5[RED_CLASSIFICATION]["recognized"])
        self.assertEqual(f5[RED_BODY]["action"], "annotation")

    # -- intake rejections ---------------------------------------------
    def test_miscopied_record_is_rejected(self):
        self.make_case()
        bad = self.signed(
            "C1", correction_id="COR-1", field="title", new_value="X",
            target_digest="sha256:wrong",
        )
        with self.assertRaises(ArchiveRejected):
            self.arc.ingest_correction("C1", bad, shift=0)
        self.assertIn("correction_rejected", [e["kind"] for e in self.arc.replay_history("C1")])

    def test_bad_signature_is_rejected(self):
        self.make_case()
        bad = self.red_correction("C1")
        bad["new_value"] = "tampered-after-signing"
        with self.assertRaises(ArchiveRejected):
            self.arc.ingest_correction("C1", bad, shift=0)

    def test_late_arrival_is_rejected(self):
        self.make_case(adjudication_expiry_shift=3)
        corr = self.red_correction("C1", shift=4)
        with self.assertRaises(ArchiveRejected) as ctx:
            self.arc.ingest_correction("C1", corr, shift=4)
        self.assertIn("超时", str(ctx.exception))

    def test_duplicate_correction_id_and_voucher(self):
        self.make_case(adjudication_expiry_shift=9)
        corr = self.signed(
            "C1", correction_id="COR-1", field="title", new_value="X",
            voucher_id="V-1",
        )
        first = self.arc.ingest_correction("C1", corr, shift=0)
        self.assertEqual(first["disposition"], "accepted")
        again = self.arc.ingest_correction("C1", corr, shift=0)
        self.assertEqual(again["disposition"], "duplicate")
        # Same voucher, different correction id → duplicate receipt coupon.
        other = self.signed(
            "C1", correction_id="COR-2", field="title", new_value="Y",
            voucher_id="V-1",
        )
        dup = self.arc.ingest_correction("C1", other, shift=0)
        self.assertEqual(dup["disposition"], "duplicate")

    # -- the core question: which correction may enter the sealed report
    def test_gen6_recognises_red_classification_and_issues_verified(self):
        self.make_case()
        self.arc.ingest_correction("C1", self.red_correction("C1"), shift=0)
        ev = self.arc.evaluate("C1", actual_generation=6)
        self.assertEqual([i["correction_id"] for i in ev["body"]], ["COR-RED"])
        self.assertEqual(ev["verdict"], "verified")
        self.assertEqual(ev["red_item"]["classification"], "verified")
        self.assertTrue(ev["can_sign_amended"])
        self.assertEqual(ev["red_item"]["issued_text"], "RED-ITEM-BODY-TEXT")

        report = self.arc.build_report("C1", actual_generation=6, shift=0)
        self.assertEqual(report["status"], "sealed")
        self.assertEqual(report["verdict"]["verdict"], "verified")
        self.assertEqual(report["verdict"]["amended_label"], "已更")

    def test_rollback_to_gen5_that_ignores_field_must_stay_pending(self):
        self.make_case()
        self.arc.ingest_correction("C1", self.red_correction("C1"), shift=0)
        # Even though the correction was collected in time, the *actual* reader
        # generation is now 5, which does not recognise the field.
        ev = self.arc.evaluate("C1", actual_generation=5)
        self.assertEqual(ev["body"], [])
        self.assertEqual(len(ev["pending"]), 1)
        self.assertEqual(ev["verdict"], "pending_verification")
        self.assertFalse(ev["can_sign_amended"])

        report = self.arc.build_report("C1", actual_generation=5, shift=0)
        self.assertEqual(report["verdict"]["verdict"], "pending_verification")
        self.assertIsNone(report["verdict"]["amended_label"])
        with self.assertRaises(ArchiveRejected):
            self.arc.dispatch(
                "C1", report["report_id"], shift=0, recipient="client",
                actual_generation=5,
            )

    def test_same_corrections_two_generations_differ(self):
        # “两台读件器收到同一套补正”：same set, only the actual gen decides.
        self.make_case(case_id="C2")
        self.arc.ingest_correction("C2", self.red_correction("C2"), shift=0)
        self.arc.ingest_correction(
            "C2",
            self.signed("C2", correction_id="COR-TITLE", field="title",
                        new_value="NEW TITLE", collected_shift=0),
            shift=0,
        )
        g6 = self.arc.evaluate("C2", actual_generation=6)
        g5 = self.arc.evaluate("C2", actual_generation=5)
        self.assertEqual({i["correction_id"] for i in g6["body"]}, {"COR-RED", "COR-TITLE"})
        self.assertEqual({i["correction_id"] for i in g5["body"]}, {"COR-TITLE"})
        self.assertEqual(g5["verdict"], "pending_verification")

    def test_gen6_red_body_only_annotation(self):
        self.make_case()
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-BODY", field=RED_BODY,
                        new_value="NEW BODY", collected_shift=0),
            shift=0,
        )
        ev = self.arc.evaluate("C1", actual_generation=6)
        self.assertEqual(ev["body"], [])
        kinds = {i["kind"] for i in ev["appendix"]}
        self.assertIn("annotation", kinds)

    # -- client access summary excludes red body ------------------------
    def test_summary_only_never_emits_red_body(self):
        self.make_case(client_access="summary_only_no_red")
        self.arc.ingest_correction("C1", self.red_correction("C1"), shift=0)
        ev = self.arc.evaluate("C1", actual_generation=6)
        self.assertEqual(ev["verdict"], "verified_summary")
        self.assertIsNone(ev["red_item"]["issued_text"])
        self.assertTrue(ev["red_item"]["summary_only"])

    # -- cutoff mode: sealed body, late corrections append --------------
    def test_late_after_cutoff_appends_only(self):
        self.make_case(adjudication_expiry_shift=9, submission_cutoff_shift=1)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=1)
        self.assertEqual(len(report["body"]), 1)

        # Collected after cutoff, received before expiry → appendix only.
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-LATE", field="title",
                        new_value="LATE", collected_shift=2),
            shift=2,
        )
        view = self.arc.build_report("C1", actual_generation=6, shift=2)
        self.assertEqual(view["report_id"], report["report_id"])  # same sealed version
        self.assertEqual([i["correction_id"] for i in view["body"]], ["COR-RED"])
        self.assertIn("COR-LATE", {i["correction_id"] for i in view["appendix"]})
        self.assertTrue(view["read_only"])

    def test_cutoff_collected_before_but_received_after_open_appends(self):
        # Collected at shift 0 (before open) but only handed in at shift 2,
        # after the immutable submission version was fixed at shift 1.
        self.make_case(adjudication_expiry_shift=9, submission_cutoff_shift=1)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=1)
        self.assertEqual(len(report["body"]), 1)
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-EARLY", field="title",
                        new_value="EARLY", collected_shift=0),
            shift=2,
        )
        view = self.arc.build_report("C1", actual_generation=6, shift=2)
        self.assertEqual([i["correction_id"] for i in view["body"]], ["COR-RED"])
        self.assertIn("COR-EARLY", {i["correction_id"] for i in view["appendix"]})

    def test_dispatch_then_late_correction_only_appends(self):
        self.make_case(adjudication_expiry_shift=9, submission_cutoff_shift=5)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=0)
        self.arc.dispatch("C1", report["report_id"], shift=0, recipient="client",
                          actual_generation=6)

        # A reprint of already-dispatched material, and a plain late item.
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-REPRINT", field="title",
                        new_value="T2", collected_shift=1, reprint_of="RPT-C1-v1"),
            shift=6,
        )
        view = self.arc.build_report("C1", actual_generation=6, shift=6)
        self.assertTrue(view["read_only"])
        self.assertEqual([i["correction_id"] for i in view["body"]], ["COR-RED"])
        self.assertIn("COR-REPRINT", {i["correction_id"] for i in view["appendix"]})
        # Redispatch is refused: dispatch history is not rewindable.
        with self.assertRaises(ArchiveError):
            self.arc.dispatch("C1", report["report_id"], shift=6, recipient="client",
                              actual_generation=6)

    # -- draft method ---------------------------------------------------
    def test_draft_folds_pre_cutoff_and_appends_after(self):
        self.make_case(mode="draft", adjudication_expiry_shift=9, submission_cutoff_shift=2)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        d1 = self.arc.build_report("C1", actual_generation=6, shift=0)
        self.assertEqual(d1["status"], "draft")

        # Received before cutoff (shift 2) → folded into the next revision.
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-TITLE", field="title",
                        new_value="T2", collected_shift=1),
            shift=1,
        )
        d2 = self.arc.build_report("C1", actual_generation=6, shift=1)
        self.assertEqual(d2["status"], "draft")
        self.assertIn("COR-TITLE", {i["correction_id"] for i in d2["body"]})
        self.assertNotEqual(d1["report_id"], d2["report_id"])

        # After cutoff but before dispatch → appendix only at dispatch time.
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-LATE", field="title",
                        new_value="LATE", collected_shift=3),
            shift=3,
        )
        d3 = self.arc.build_report("C1", actual_generation=6, shift=3)
        self.assertIn("COR-LATE", {i["correction_id"] for i in d3["appendix"]})
        self.assertNotIn("COR-LATE", {i["correction_id"] for i in d3["body"]})

    def test_draft_appendix_not_sent_without_consent(self):
        self.make_case(mode="draft", adjudication_expiry_shift=9, submission_cutoff_shift=1)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        self.arc.build_report("C1", actual_generation=6, shift=0)
        self.arc.ingest_correction(
            "C1",
            self.signed("C1", correction_id="COR-LATE", field="title",
                        new_value="LATE", collected_shift=2),
            shift=2,
        )
        d = self.arc.build_report("C1", actual_generation=6, shift=2)
        self.assertFalse(d["appendix_sent"])
        d_sent = self.arc.build_report("C1", actual_generation=6, shift=2,
                                       consent_appendix_send=True)
        self.assertTrue(d_sent["appendix_sent"])

    # -- authorization timepoint cannot be back-filled ------------------
    def test_authorization_is_computed_not_editable(self):
        self.make_case(adjudication_expiry_shift=9, submission_cutoff_shift=4)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=3), shift=3)
        report = self.arc.build_report("C1", actual_generation=6, shift=3)
        self.assertEqual(report["authorization"]["authorized_shift"], 3)
        with self.assertRaises(ArchiveRejected):
            self.arc.reject_retroactive_authorization("C1", report["report_id"], new_shift=0)

    # -- dispatch checks ------------------------------------------------
    def test_dispatch_window_and_recipient_enforced(self):
        self.make_case(
            adjudication_expiry_shift=5,
            submission_cutoff_shift=0,
            submission_target="client-seat",
            submission_window=(1, 2),
        )
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=1)
        with self.assertRaises(ArchiveRejected):
            self.arc.dispatch("C1", report["report_id"], shift=3, recipient="client-seat",
                              actual_generation=6)  # outside window
        with self.assertRaises(ArchiveRejected):
            self.arc.dispatch("C1", report["report_id"], shift=1, recipient="other",
                              actual_generation=6)  # wrong recipient
        ok = self.arc.dispatch("C1", report["report_id"], shift=1, recipient="client-seat",
                               actual_generation=6)
        self.assertEqual(ok["status"], "dispatched")

    def test_dispatch_after_expiry_rejected(self):
        self.make_case(adjudication_expiry_shift=2, submission_cutoff_shift=0)
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=0)
        with self.assertRaises(ArchiveRejected):
            self.arc.dispatch("C1", report["report_id"], shift=3, recipient="client",
                              actual_generation=6)

    # -- evidence query -------------------------------------------------
    def test_evidence_query_records_basis_timepoint(self):
        self.make_case()
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        ev = self.arc.query_evidence("C1", "COR-RED")
        self.assertEqual(ev["basis_record_no"], "REC-1")
        self.assertEqual(ev["basis_digest"], "sha256:orig")
        self.assertEqual(ev["collected_shift"], 0)
        self.assertEqual(ev["format_at_receipt"], "teaching-archive-v2")
        full = self.arc.query_evidence("C1")
        self.assertIn("COR-RED", full)

    # -- archive verification ------------------------------------------
    def test_archive_verify_and_tamper_detection(self):
        self.make_case()
        self.arc.ingest_correction("C1", self.red_correction("C1", shift=0), shift=0)
        report = self.arc.build_report("C1", actual_generation=6, shift=0)
        self.assertTrue(self.arc.verify_archive("C1")["verified"])

        # Mutate the persisted core without re-signing → snapshot breaks.
        case = self.arc.state["cases"]["C1"]
        case["corrections"]["COR-RED"]["core"]["new_value"] = "tampered"
        self.arc.save()
        self.assertFalse(self.arc.verify_archive("C1")["verified"])
        with self.assertRaises(ArchiveRejected):
            self.arc.dispatch("C1", report["report_id"], shift=0, recipient="client",
                              actual_generation=6)

    # -- oversight view -------------------------------------------------
    def test_oversight_read_only_view(self):
        self.make_case(
            adjudication_expiry_shift=5,
            submission_target="seat",
            submission_window=(0, 5),
            material_digest="sha256:mat",
        )
        self.arc.register_gazette("sha256:mat", source="gazette-42")
        view = self.arc.oversight_report("C1", shift=2)
        self.assertTrue(view["read_only"])
        self.assertFalse(view["expired"])
        self.assertTrue(view["gazette_has_same_material"])
        self.assertTrue(view["archive_verified"])

    def test_case_opened_on_unknown_generation_refuses(self):
        with self.assertRaises(ArchiveError):
            self.arc.open_case(
                case_id="C9", actual_generation=7, shift=0, mode="cutoff",
                adjudication_expiry_shift=5, submission_cutoff_shift=0,
                records={"REC-1": {"digest": "sha256:orig"}},
            )


if __name__ == "__main__":
    unittest.main()
