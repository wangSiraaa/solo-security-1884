"""Correction intake and sealed report issuance for the teaching archive.

This module models the second half of the brief: after a terminal has actually
booted a signed new program, corrections (补正/更正) arrive at the teaching
archive desk.  The archive must decide *which* correction may be written into an
already sealed preservation report, under the sign-off format that the
*actually in-service* reader generation supports — never inferred from the
newest repository tag.

Design summary
---------------
* Every industry format (:data:`FORMAT_SCHEMAS`) lists, per field, whether the
  field may be *corrected* in place or only carries a signed marginal note
  (旁注).
* A correction is a signed record naming its target document, original record
  number, modified field, effective generation and whether it was collected
  before the prior report was produced.
* The reader generation that is *actually booted* selects the applicable format
  (:func:`format_for_generation`).  A correction whose field that generation
  does not recognise can never be applied: the report stays 待核 and must not be
  signed 已更.
* Old reports are preserved byte-for-byte.  Corrections that arrive after a
  sealed submission cutoff, or after dispatch, are only ever appended to the
  volume (附卷); they are never silently folded into a sealed/dispatched body.
* Dispatch is irreversible and only succeeds when the receipt snapshot
  (收件临界拍) and the report snapshot still verify.
* A report's authorization timepoint is *computed* from the corrections that
  were actually received in time.  There is deliberately no API that can move
  the authorization date without matching evidence.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .errors import CtlError
from .security import canonical_json, sha256_bytes, sign_payload, verify_signature
from .store import utc_now


# ---------------------------------------------------------------------------
# Formats and generation → format mapping
# ---------------------------------------------------------------------------

#: Per-format field policy.  ``"correct"`` means an in-place correction is
#: allowed; ``"annotation"`` means the item may only carry a signed marginal
#: note and never changes the sealed body value.
FORMAT_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "teaching-archive-v1": {
        "label": "旧读件格式 v1",
        "fields": {
            "title": "correct",
            "summary.text": "correct",
            "red_item.classification": "annotation",
            "red_item.body": "annotation",
        },
    },
    "teaching-archive-v2": {
        "label": "实读件格式 v2",
        "fields": {
            "title": "correct",
            "summary.text": "correct",
            "red_item.classification": "correct",
            "red_item.body": "annotation",
        },
    },
}

#: Which format the *actually in-service* generation is allowed to sign with.
#: Note this is keyed by concrete generation, not by "latest repo tag".
GENERATION_FORMAT: Dict[int, str] = {
    5: "teaching-archive-v1",
    6: "teaching-archive-v2",
}

#: Fields a given generation's reader component actually recognises.  The
#: correction field ``red_item.classification`` is only understood from
#: generation 6 onwards; a rollback to generation 5 must leave such a correction
#: pending rather than applying it.  ``red_item.body`` is always recognised but
#: is annotation-only in every format, so it lands as a named marginal note.
RECOGNIZED_FIELDS: Dict[int, frozenset[str]] = {
    5: frozenset({"title", "summary.text", "red_item.body"}),
    6: frozenset({"title", "summary.text", "red_item.classification", "red_item.body"}),
}

RED_CLASSIFICATION = "red_item.classification"
RED_BODY = "red_item.body"


class ArchiveError(CtlError):
    """A recoverable archive/report error."""


class ArchiveRejected(ArchiveError):
    """An intake step stopped at an explicit rejection (拒件)."""

    def __init__(self, message: str, record: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.record = record or {}


def format_for_generation(generation: int) -> str:
    """Return the sign-off format the actual generation must use.

    Raises :class:`ArchiveError` when there is no permitted format, which is the
    "nobody may be accepted" outcome — we must not fall back to the newest tag.
    """
    try:
        return GENERATION_FORMAT[int(generation)]
    except (KeyError, ValueError, TypeError) as exc:
        raise ArchiveError(
            f"实际在役代次 {generation!r} 没有可办的签单格式；不得凭最新仓库标签推定受理"
        ) from exc


def format_info(generation: int) -> Dict[str, Any]:
    """Describe which fields may be corrected vs annotated for ``generation``."""
    name = format_for_generation(generation)
    schema = FORMAT_SCHEMAS[name]
    recognized = RECOGNIZED_FIELDS.get(int(generation), frozenset())
    fields = []
    for field, action in schema["fields"].items():
        fields.append(
            {
                "field": field,
                "action": action,
                "recognized": field in recognized,
                "usable": field in recognized and action == "correct",
            }
        )
    return {
        "generation": int(generation),
        "format": name,
        "label": schema["label"],
        "fields": fields,
    }


# ---------------------------------------------------------------------------
# Tiny durable store (same atomic-write discipline as store.Store)
# ---------------------------------------------------------------------------

DEFAULT_STATE_NAME = "archive-state.json"


def _default_state() -> Dict[str, Any]:
    return {
        "schema": "museum-archive-state/v1",
        "next_seq": 1,
        "signers": {},
        "cases": {},
        "gazette": [],
        "dispatch_history": [],
    }


class ArchiveStore:
    def __init__(self, root: str | Path | None = None):
        if root is None:
            root = os.environ.get("MUSEUM_ARCHIVE_DIR") or (Path.cwd() / "archive-state")
        self.root = Path(root).resolve()
        self.state_path = self.root / DEFAULT_STATE_NAME
        self.journal_path = self.root / "archive-journal.jsonl"

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def load(self) -> Dict[str, Any]:
        if not self.state_path.is_file():
            return _default_state()
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self, state: Dict[str, Any]) -> None:
        self.ensure_dirs()
        state["saved_at"] = utc_now()
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    def append_journal(self, event: Dict[str, Any]) -> None:
        self.ensure_dirs()
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------

_CORE_FIELDS = (
    "correction_id",
    "target_record_no",
    "target_digest",
    "field",
    "new_value",
    "effective_generation",
    "collected_shift",
    "collected_before_report",
    "signer",
    "voucher_id",
    "reprint_of",
)


def correction_core(core: Dict[str, Any]) -> Dict[str, Any]:
    """Return only the immutable, signed fields of a correction."""
    return {key: core.get(key) for key in _CORE_FIELDS if key in core}


def correction_snapshot(core: Dict[str, Any]) -> str:
    """The receipt critical snapshot (收件临界拍) of a correction."""
    return sha256_bytes(canonical_json(correction_core(core)))


# ---------------------------------------------------------------------------
# The archive engine
# ---------------------------------------------------------------------------


class Archive:
    """Stateful correction/report engine backed by :class:`ArchiveStore`."""

    def __init__(self, root: str | Path | None = None):
        self.store = ArchiveStore(root)
        self.state = self.store.load()

    # -- plumbing -------------------------------------------------------
    def save(self) -> None:
        self.store.save(self.state)

    def _seq(self) -> int:
        seq = int(self.state.get("next_seq", 1))
        self.state["next_seq"] = seq + 1
        return seq

    def _event(self, case: Dict[str, Any], kind: str, message: str, **details: Any) -> Dict[str, Any]:
        seq = self._seq()
        event = {
            "seq": seq,
            "at": utc_now(),
            "shift": details.pop("shift", case.get("opened_shift", 0)),
            "kind": kind,
            "message": message,
            "details": details,
        }
        case.setdefault("events", []).append(event)
        self.store.append_journal({"case": case.get("case_id"), **event})
        return event

    def _case(self, case_id: str) -> Dict[str, Any]:
        try:
            return self.state["cases"][case_id]
        except KeyError as exc:
            raise ArchiveError(f"未知案卷: {case_id}") from exc

    # -- case opening ---------------------------------------------------
    def open_case(
        self,
        *,
        case_id: str,
        actual_generation: int,
        shift: int = 0,
        mode: str = "cutoff",
        adjudication_expiry_shift: Optional[int] = None,
        client_access: str = "full",
        submission_target: Optional[str] = None,
        submission_window: Optional[Tuple[int, int]] = None,
        submission_cutoff_shift: Optional[int] = None,
        records: Optional[Dict[str, Any]] = None,
        red_item_text: str = "",
        material_digest: Optional[str] = None,
    ) -> Dict[str, Any]:
        if mode not in ("cutoff", "draft"):
            raise ArchiveError("mode 只能是 cutoff（开审即定不可变版本）或 draft（待批稿）")
        if client_access not in ("full", "summary_only_no_red"):
            raise ArchiveError("client_access 只能是 full 或 summary_only_no_red")
        if case_id in self.state["cases"]:
            raise ArchiveError(f"案卷已存在: {case_id}")

        format_name = format_for_generation(actual_generation)
        if adjudication_expiry_shift is None:
            adjudication_expiry_shift = shift  # caller must raise it explicitly
        if submission_cutoff_shift is None:
            submission_cutoff_shift = shift

        record_map: Dict[str, Any] = {}
        for record_no, value in (records or {}).items():
            if isinstance(value, str):
                record_map[str(record_no)] = {"digest": value}
            else:
                record_map[str(record_no)] = dict(value)

        case: Dict[str, Any] = {
            "case_id": case_id,
            "format": format_name,
            "opened_generation": int(actual_generation),
            "opened_shift": int(shift),
            "mode": mode,
            "adjudication_expiry_shift": int(adjudication_expiry_shift),
            "client_access": client_access,
            "submission_target": submission_target,
            "submission_window": list(submission_window) if submission_window else None,
            "submission_cutoff_shift": int(submission_cutoff_shift),
            "submission_version": 1 if mode == "cutoff" else None,
            "records": record_map,
            "red_item_text": red_item_text,
            "material_digest": material_digest
            or sha256_bytes(canonical_json({"case_id": case_id, "records": record_map, "red": red_item_text})),
            "corrections": {},
            "reports": {},
            "draft_report_id": None,
            "sealed_report_id": None,
            "dispatch_seq": None,
            "dispatch_shift": None,
            "events": [],
        }
        self.state["cases"][case_id] = case
        self._event(
            case,
            "case_opened",
            f"开审：实启代次 {actual_generation} 对应签单格式 {format_name}，采用 {mode} 方法。",
            shift=int(shift),
            format=format_name,
            mode=mode,
        )
        self.save()
        return case

    # -- signer registry -------------------------------------------------
    def register_signer(self, signer_id: str, secret: str) -> None:
        """Register (or rotate) a corrector's signing key.

        A correction only verifies against the key of the person who signed it,
        so a miscopied or forged correction cannot be accepted just because the
        case itself is known.
        """
        if not signer_id or not secret:
            raise ArchiveError("signer_id 与 secret 均不能为空")
        self.state.setdefault("signers", {})[signer_id] = secret
        self.save()

    # -- signing helpers ------------------------------------------------
    def sign_for_case(self, case_id: str, core: Dict[str, Any], *, signer_id: str) -> str:
        """Sign a correction core with the corrector's own key.

        The case must exist (to confirm the record/format context), but the key
        belongs to the named corrector, not the archive.
        """
        self._case(case_id)
        try:
            secret = self.state["signers"][signer_id]
        except KeyError as exc:
            raise ArchiveError(f"未登记的更正人: {signer_id}") from exc
        return sign_payload(secret, correction_core(core))

    def verify_correction_signature(self, core: Dict[str, Any], signature: str) -> bool:
        signer = core.get("signer")
        secret = self.state.get("signers", {}).get(signer)
        if not secret:
            return False
        payload = dict(correction_core(core))
        payload["signature"] = signature
        return verify_signature(secret, payload)

    # -- correction intake ---------------------------------------------
    def ingest_correction(
        self,
        case_id: str,
        signed: Dict[str, Any],
        *,
        shift: int,
        actual_generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Verify and durably record one correction, or stop at a 拒件.

        ``signed`` must contain the immutable ``core`` fields plus a
        ``signature``.  The outcome is one of:

        * ``accepted``  — held for report-time evaluation;
        * ``duplicate`` — a second copy of an already-received voucher;
        * ``rejected``  — bad signature, miscopied record, or late arrival.

        Rejections are persisted with an explicit reason; nothing is silently
        dropped and nothing is auto-applied to a sealed report.
        """
        case = self._case(case_id)
        core = correction_core(signed)
        signature = signed.get("signature", "")
        correction_id = str(core.get("correction_id") or "")
        if not correction_id:
            raise ArchiveRejected("更正缺少 correction_id")

        # Duplicate correction id → idempotent duplicate, never applied twice.
        existing = case["corrections"].get(correction_id)
        if existing is not None:
            return self._reject(case, core, shift, "duplicate", "同一更正号重复送达", existing=existing)

        # Duplicate claim voucher → duplicate receipt coupon, not a new claim.
        voucher = core.get("voucher_id")
        if voucher:
            for other in case["corrections"].values():
                if other["core"].get("voucher_id") == voucher:
                    return self._reject(
                        case,
                        core,
                        shift,
                        "duplicate",
                        "重复领取凭联：同一凭联号已用于另一更正",
                        duplicate_of=other["core"]["correction_id"],
                    )

        # Signature / miscopy checks.
        if not self.verify_correction_signature(core, signature):
            return self._reject(case, core, shift, "rejected", "签名无效（抄错或未签）")

        record_no = str(core.get("target_record_no") or "")
        record = case["records"].get(record_no)
        if record is None:
            return self._reject(case, core, shift, "rejected", f"原记录号不存在: {record_no}")
        if core.get("target_digest") and record.get("digest") != core.get("target_digest"):
            return self._reject(case, core, shift, "rejected", "目标档摘要与原件不符（抄错）")

        collected_shift = int(core.get("collected_shift", shift))
        if collected_shift > shift:
            return self._reject(case, core, shift, "rejected", "收妥时点晚于当前时点")
        # Late arrival: after the adjudication expiry the entry point refuses.
        if shift > int(case["adjudication_expiry_shift"]):
            return self._reject(
                case,
                core,
                shift,
                "rejected",
                f"超时报出：第 {shift} 班已过裁决过期时点第 {case['adjudication_expiry_shift']} 班",
            )
        if not core.get("signer"):
            return self._reject(case, core, shift, "rejected", "旁注/更正必须具名")

        gen = int(actual_generation) if actual_generation is not None else case["opened_generation"]
        try:
            receipt_format = format_for_generation(gen)
        except ArchiveError:
            receipt_format = None

        seq = self._seq()
        reprint_of = core.get("reprint_of")
        is_reprint = bool(reprint_of)
        record_entry: Dict[str, Any] = {
            "core": core,
            "signature": signature,
            "snapshot_digest": correction_snapshot(core),
            "received_seq": seq,
            "received_at": utc_now(),
            "receipt_shift": int(shift),
            "receipt_format": receipt_format,
            "receipt_generation": gen,
            "disposition": "reprint" if is_reprint else "accepted",
            "reprint_of": reprint_of,
            "evidence": {
                "correction_id": correction_id,
                "basis_record_no": record_no,
                "basis_digest": record.get("digest"),
                "collected_shift": collected_shift,
                "received_shift": int(shift),
                "signer": core.get("signer"),
                "format_at_receipt": receipt_format,
                "generation_at_receipt": gen,
                "field": core.get("field"),
            },
        }
        case["corrections"][correction_id] = record_entry
        self._event(
            case,
            "correction_received",
            f"收妥更正 {correction_id}（{core.get('field')}，更正人 {core.get('signer')}）。",
            shift=int(shift),
            correction_id=correction_id,
            collected_shift=collected_shift,
        )
        self.save()
        return {
            "correction_id": correction_id,
            "disposition": record_entry["disposition"],
            "snapshot_digest": record_entry["snapshot_digest"],
            "received_seq": seq,
        }

    def _reject(
        self,
        case: Dict[str, Any],
        core: Dict[str, Any],
        shift: int,
        kind: str,
        reason: str,
        **extra: Any,
    ) -> Dict[str, Any]:
        seq = self._seq()
        rejection = {
            "seq": seq,
            "at": utc_now(),
            "shift": int(shift),
            "kind": kind,
            "correction_id": core.get("correction_id"),
            "reason": reason,
            **extra,
        }
        case.setdefault("rejections", []).append(rejection)
        self._event(
            case,
            "correction_rejected" if kind == "rejected" else "correction_duplicate",
            f"拒件（{kind}）：{reason}",
            shift=int(shift),
            correction_id=core.get("correction_id"),
            reason=reason,
        )
        self.save()
        if kind == "duplicate":
            return {"correction_id": core.get("correction_id"), "disposition": "duplicate", "reason": reason}
        raise ArchiveRejected(reason, rejection)

    # -- evaluation (shared by queries and report building) ------------
    def _classify(
        self,
        case: Dict[str, Any],
        actual_generation: int,
        *,
        body_cutoff_shift: int,
        body_basis: str,
        dispatched: bool,
    ) -> Dict[str, Any]:
        """Split accepted corrections into body / appendix / pending.

        ``body_basis`` is ``"collected"`` for a sealed submission version and
        ``"received"`` for a draft.  A sealed version only combines corrections
        that were *both* collected and received by the opening cutoff (i.e.
        already in hand at open); a draft folds material actually received
        before the cutoff.  Anything later — and anything received after
        dispatch — is only an appendix.
        """
        format_name = format_for_generation(actual_generation)
        schema = FORMAT_SCHEMAS[format_name]
        recognized = RECOGNIZED_FIELDS.get(int(actual_generation), frozenset())

        body: List[Dict[str, Any]] = []
        appendix: List[Dict[str, Any]] = []
        pending: List[Dict[str, Any]] = []

        for cid, rec in case["corrections"].items():
            if rec.get("disposition") not in ("accepted", "reprint"):
                continue
            core = rec["core"]
            field = core.get("field")
            collected = int(core.get("collected_shift", 0))
            received = int(rec.get("receipt_shift", collected))
            # A sealed version only folds material already in hand at open:
            # both collection and receipt must fall within the cutoff, and the
            # corrector must have attested the correction was collected before
            # the report was produced.
            attested = core.get("collected_before_report", True) is not False
            if body_basis == "collected":
                in_time = (
                    collected <= body_cutoff_shift
                    and received <= body_cutoff_shift
                    and attested
                )
            else:
                in_time = received <= body_cutoff_shift

            base = {
                "correction_id": cid,
                "field": field,
                "value": core.get("new_value"),
                "signer": core.get("signer"),
                "collected_shift": collected,
                "received_shift": received,
            }

            # Reprints of already-dispatched material only ever append.
            if rec.get("disposition") == "reprint":
                appendix.append({**base, "inclusion": "appendix", "kind": "reprint",
                                 "note_by": core.get("signer"),
                                 "reason": "确已外发后再来的晚件，只能附卷"})
                continue

            # Post-cutoff or post-dispatch → appendix only.
            if not in_time or (
                dispatched and int(rec.get("received_seq", 0)) > int(case.get("dispatch_seq") or 0)
            ):
                appendix.append({**base, "inclusion": "appendix", "kind": "late",
                                 "note_by": core.get("signer"),
                                 "reason": "在本次提交截止后才收妥，附在卷后"})
                continue

            # Actual generation must recognise the field.
            if field not in recognized:
                pending.append({**base, "inclusion": "pending",
                                "reason": f"实际在役代次 {actual_generation} 不认可该更正字段"})
                continue

            action = schema["fields"].get(field)
            if action == "correct":
                body.append({**base, "inclusion": "body"})
            elif action == "annotation":
                # Named marginal note (具名旁注) — never an in-place body change.
                appendix.append({**base, "inclusion": "annotation", "kind": "annotation",
                                 "note_by": core.get("signer"),
                                 "reason": "该格式只准加具名旁注"})
            else:
                pending.append({**base, "inclusion": "pending",
                                "reason": "该签单格式未允许此项目"})

        return {
            "format": format_name,
            "generation": int(actual_generation),
            "body_basis": body_basis,
            "body": body,
            "appendix": appendix,
            "pending": pending,
        }

    def _verdict(
        self,
        case: Dict[str, Any],
        classified: Dict[str, Any],
        client_access: str,
    ) -> Dict[str, Any]:
        body_red = next((i for i in classified["body"] if i["field"] == RED_CLASSIFICATION), None)
        pending_red = any(i["field"] == RED_CLASSIFICATION for i in classified["pending"])

        red_item = {
            "classification": "unverified",
            "issued_text": None,
            "summary_only": client_access == "summary_only_no_red",
        }

        if pending_red:
            red_item["classification"] = "pending"
            verdict, label, amended = "pending_verification", "待核", None
        elif body_red is not None:
            red_item["classification"] = str(body_red["value"])
            if client_access == "summary_only_no_red":
                verdict, label = "verified_summary", "已验（仅摘要，不发红件实文）"
                amended = "已更"
            else:
                verdict, label = "verified", "已验"
                amended = "已更"
                red_item["issued_text"] = case.get("red_item_text", "")
        else:
            verdict, label, amended = "issued", "已出", None

        return {
            "verdict": verdict,
            "verdict_label": label,
            "amended_label": amended,
            "can_sign_amended": amended is not None,
            "red_item": red_item,
        }

    def evaluate(
        self,
        case_id: str,
        *,
        actual_generation: int,
        cutoff_shift: Optional[int] = None,
        client_access: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only: which corrections would enter the report for a generation.

        This is how the archive answers "两台读件器收到同一套补正，哪份更正能
        写进已封的保全报告": the actually in-service generation decides.
        """
        case = self._case(case_id)
        cutoff = (
            int(cutoff_shift)
            if cutoff_shift is not None
            else int(case.get("submission_cutoff_shift", case["opened_shift"]))
        )
        access = client_access or case["client_access"]
        dispatched = case.get("dispatch_seq") is not None
        basis = "collected" if case["mode"] == "cutoff" else "received"
        classified = self._classify(
            case,
            int(actual_generation),
            body_cutoff_shift=cutoff,
            body_basis=basis,
            dispatched=dispatched,
        )
        verdict = self._verdict(case, classified, access)
        return {**classified, **verdict, "cutoff_shift": cutoff, "client_access": access}

    # -- report building ------------------------------------------------
    def build_report(
        self,
        case_id: str,
        *,
        actual_generation: int,
        shift: int,
        cutoff_shift: Optional[int] = None,
        client_access: Optional[str] = None,
        consent_appendix_send: bool = False,
    ) -> Dict[str, Any]:
        """Compose or refresh the report for the actual generation at ``shift``.

        * ``cutoff`` mode seals an immutable body version once; later
          corrections only append to the volume.
        * ``draft`` mode rewrites a 待批稿 revision until dispatch; corrections
          received before handover are folded in, later ones append.
        """
        case = self._case(case_id)
        dispatched = case.get("dispatch_seq") is not None

        if case["mode"] == "cutoff":
            body_cutoff = int(case.get("submission_cutoff_shift", case["opened_shift"]))
        else:
            # Draft: material received up to the submission cutoff may be
            # folded in; verification of the newest evidence happens then.
            body_cutoff = (
                int(cutoff_shift)
                if cutoff_shift is not None
                else int(case.get("submission_cutoff_shift", shift))
            )

        access = client_access or case["client_access"]
        basis = "collected" if case["mode"] == "cutoff" else "received"
        classified = self._classify(
            case,
            int(actual_generation),
            body_cutoff_shift=body_cutoff,
            body_basis=basis,
            dispatched=dispatched,
        )
        verdict = self._verdict(case, classified, access)

        # Authorization is *computed* from the corrections actually folded in.
        # There is no path to pass an earlier date in.
        included = classified["body"]
        auth_shift = max((int(i["collected_shift"]) for i in included), default=int(case["opened_shift"]))
        authorization = {
            "authorized_shift": auth_shift,
            "computed": True,
            "basis_correction_ids": [i["correction_id"] for i in included],
            "note": "授权时点由实际收妥的更正推导；不接受仅改日期倒补授权",
        }

        appendix_sent = bool(consent_appendix_send) and bool(classified["appendix"])
        body_snapshot = sha256_bytes(
            canonical_json(
                {
                    "case_id": case_id,
                    "format": classified["format"],
                    "generation": classified["generation"],
                    "body": [
                        {"correction_id": i["correction_id"],
                         "snapshot": case["corrections"][i["correction_id"]]["snapshot_digest"]}
                        for i in included
                    ],
                    "verdict": verdict["verdict"],
                    "authorization": authorization,
                }
            )
        )

        report_core = {
            "case_id": case_id,
            "mode": case["mode"],
            "format": classified["format"],
            "generation": classified["generation"],
            "created_shift": int(shift),
            "body_cutoff_shift": body_cutoff,
            "client_access": access,
            "body": included,
            "appendix": classified["appendix"],
            "appendix_sent": appendix_sent,
            "pending": classified["pending"],
            "authorization": authorization,
            "verdict": verdict,
            "ingest_snapshot": body_snapshot,
        }

        if dispatched:
            report_id = case.get("sealed_report_id") or case.get("draft_report_id")
            report = case["reports"][report_id]
            # Dispatched body is immutable: return a read view with current appendix.
            view = dict(report)
            view["appendix"] = classified["appendix"]
            view["appendix_sent"] = appendix_sent
            view["read_only"] = True
            view["note"] = "报告已派送；其后更正只能附卷，正文不可改写"
            return view

        if case["mode"] == "cutoff" and case.get("sealed_report_id"):
            # Body already sealed; only appendix may grow.
            report = case["reports"][case["sealed_report_id"]]
            view = dict(report)
            view["appendix"] = classified["appendix"]
            view["appendix_sent"] = appendix_sent
            view["read_only"] = True
            view["note"] = "本案提交版本已封存；新更正附在卷后，未经同意不自动发出"
            return view

        if case["mode"] == "cutoff":
            version = 1
            report_id = f"RPT-{case_id}-v{version}"
            status = "sealed"
        else:
            # Keep every draft revision for history; only the newest is live.
            if case.get("draft_report_id"):
                old = case["reports"].get(case["draft_report_id"])
                if old is not None and old["status"] == "draft":
                    old["status"] = "superseded"
            version = int(case.get("draft_version", 0)) + 1
            case["draft_version"] = version
            report_id = f"RPT-{case_id}-draft-v{version}"
            status = "draft"

        report = {
            "report_id": report_id,
            "version": version,
            "status": status,
            "sealed": status == "sealed",
            **report_core,
            "created_at": utc_now(),
        }
        case["reports"][report_id] = report
        if case["mode"] == "cutoff":
            case["sealed_report_id"] = report_id
        else:
            case["draft_report_id"] = report_id
        self._event(
            case,
            "report_built",
            f"生成报告 {report_id}：{verdict['verdict_label']}；正文 {len(included)} 项，"
            f"附卷 {len(classified['appendix'])} 项，待核 {len(classified['pending'])} 项。",
            shift=int(shift),
            report_id=report_id,
            verdict=verdict["verdict"],
            body=len(included),
            appendix=len(classified["appendix"]),
            pending=len(classified["pending"]),
        )
        self.save()
        return report

    # -- dispatch (irreversible) ---------------------------------------
    def dispatch(
        self,
        case_id: str,
        report_id: str,
        *,
        shift: int,
        recipient: str,
        actual_generation: int,
        consent_appendix_send: bool = False,
    ) -> Dict[str, Any]:
        case = self._case(case_id)
        try:
            report = case["reports"][report_id]
        except KeyError as exc:
            raise ArchiveError(f"未知报告: {report_id}") from exc

        if report.get("status") == "dispatched" or case.get("dispatch_seq") is not None:
            raise ArchiveError("报告已派送：派送历史不可追回，不能再派送或改写")
        if int(shift) > int(case["adjudication_expiry_shift"]):
            raise ArchiveRejected(
                f"超时派送：第 {shift} 班已过裁决过期时点第 {case['adjudication_expiry_shift']} 班"
            )
        window = case.get("submission_window")
        if window and not (int(window[0]) <= int(shift) <= int(window[1])):
            raise ArchiveRejected(f"不在允许提交时窗 {window} 内（当前第 {shift} 班）")
        if case.get("submission_target") and recipient != case["submission_target"]:
            raise ArchiveRejected(
                f"提交对象不符：应提交给 {case['submission_target']}，收到 {recipient}"
            )

        # Re-verify with the *actually in-service* generation at handover.
        # A rollback to a reader that does not recognise the field must leave
        # the report 待核 — it may not be signed 已更.
        basis = "collected" if case["mode"] == "cutoff" else "received"
        recomputed = self._classify(
            case,
            int(actual_generation),
            body_cutoff_shift=int(report["body_cutoff_shift"]),
            body_basis=basis,
            dispatched=False,
        )
        recomputed_verdict = self._verdict(case, recomputed, report["client_access"])
        if recomputed_verdict["verdict"] == "pending_verification":
            raise ArchiveRejected("当前实际在役代次不认可报告所依据的更正：报告待核，不得签已更")
        sealed_ids = [i["correction_id"] for i in report.get("body", [])]
        current_ids = [i["correction_id"] for i in recomputed["body"]]
        if sorted(sealed_ids) != sorted(current_ids):
            raise ArchiveRejected(
                "当前实际在役代次下正文项与已封版本不一致；须先重新生成报告，不能直接派送"
            )

        # Verify the receipt critical snapshots and the report snapshot.
        for item in report.get("body", []):
            rec = case["corrections"][item["correction_id"]]
            if correction_snapshot(rec["core"]) != rec["snapshot_digest"]:
                raise ArchiveRejected(f"更正 {item['correction_id']} 的收件临界拍无法验证")
        if report.get("ingest_snapshot") and self._report_snapshot(case, report) != report["ingest_snapshot"]:
            raise ArchiveRejected("报告收件临界拍无法验证：正文或依据已被改动")

        seq = self._seq()
        report["status"] = "dispatched"
        report["sealed"] = True
        report["verdict"] = recomputed_verdict
        report["dispatch"] = {
            "shift": int(shift),
            "recipient": recipient,
            "at": utc_now(),
            "seq": seq,
            "generation": int(actual_generation),
            "appendix_sent": bool(consent_appendix_send),
            "body_snapshot": report["ingest_snapshot"],
        }
        case["dispatch_seq"] = seq
        case["dispatch_shift"] = int(shift)
        case["dispatch_recipient"] = recipient
        self.state["dispatch_history"].append(
            {
                "case_id": case_id,
                "report_id": report_id,
                "shift": int(shift),
                "recipient": recipient,
                "at": utc_now(),
                "body_snapshot": report["ingest_snapshot"],
            }
        )
        self._event(
            case,
            "report_dispatched",
            f"报告 {report_id} 已派送给 {recipient}；此后为不可追回历史。",
            shift=int(shift),
            report_id=report_id,
            recipient=recipient,
        )
        self.save()
        return report

    def _report_snapshot(self, case: Dict[str, Any], report: Dict[str, Any]) -> str:
        return sha256_bytes(
            canonical_json(
                {
                    "case_id": report["case_id"],
                    "format": report["format"],
                    "generation": report["generation"],
                    "body": [
                        {"correction_id": i["correction_id"],
                         "snapshot": case["corrections"][i["correction_id"]]["snapshot_digest"]}
                        for i in report.get("body", [])
                    ],
                    "verdict": report.get("verdict", {}).get("verdict"),
                    "authorization": report.get("authorization"),
                }
            )
        )

    # -- evidence / oversight / history --------------------------------
    def query_evidence(self, case_id: str, correction_id: Optional[str] = None) -> Dict[str, Any]:
        """Which correction was approved on which evidence at which timepoint."""
        case = self._case(case_id)
        if correction_id is not None:
            rec = case["corrections"].get(correction_id)
            if rec is None:
                raise ArchiveError(f"未知更正: {correction_id}")
            return rec["evidence"]
        return {cid: rec["evidence"] for cid, rec in case["corrections"].items()}

    def verify_archive(self, case_id: str) -> Dict[str, Any]:
        """Recompute every receipt snapshot and report snapshot (可核对的留档)."""
        case = self._case(case_id)
        problems: List[str] = []
        for cid, rec in case["corrections"].items():
            if correction_snapshot(rec["core"]) != rec["snapshot_digest"]:
                problems.append(f"更正 {cid} 快照不符")
        for rid, report in case["reports"].items():
            if report.get("status") in ("sealed", "dispatched"):
                if self._report_snapshot(case, report) != report.get("ingest_snapshot"):
                    problems.append(f"报告 {rid} 快照不符")
        return {"verified": not problems, "problems": problems}

    def register_gazette(self, digest: str, *, source: str = "") -> None:
        self.state.setdefault("gazette", []).append(
            {"digest": digest, "source": source, "at": utc_now()}
        )
        self.save()

    def oversight_report(self, case_id: str, *, shift: int) -> Dict[str, Any]:
        """Read-only oversight view: expiry, window/recipient, gazette, archive."""
        case = self._case(case_id)
        gazette_digests = {g["digest"] for g in self.state.get("gazette", [])}
        archive = self.verify_archive(case_id)
        view = {
            "read_only": True,
            "case_id": case_id,
            "shift": int(shift),
            "adjudication_expiry_shift": int(case["adjudication_expiry_shift"]),
            "expired": int(shift) > int(case["adjudication_expiry_shift"]),
            "submission_target": case.get("submission_target"),
            "submission_window": case.get("submission_window"),
            "gazette_has_same_material": case.get("material_digest") in gazette_digests,
            "material_digest": case.get("material_digest"),
            "archive_verified": archive["verified"],
            "archive_problems": archive["problems"],
            "reports": [
                {"report_id": r["report_id"], "status": r["status"],
                 "verdict": r.get("verdict", {}).get("verdict_label")}
                for r in case["reports"].values()
            ],
            "dispatch_history": [
                h for h in self.state.get("dispatch_history", []) if h["case_id"] == case_id
            ],
        }
        return view

    def replay_history(self, case_id: str) -> List[Dict[str, Any]]:
        case = self._case(case_id)
        return list(case.get("events", []))

    def reject_retroactive_authorization(self, case_id: str, report_id: str, *, new_shift: int) -> None:
        """Explicitly refuse to back-fill authorization by editing a date only."""
        case = self._case(case_id)
        report = case["reports"].get(report_id)
        if report is None:
            raise ArchiveError(f"未知报告: {report_id}")
        evidence_floor = max(
            (int(case["corrections"][i["correction_id"]]["core"]["collected_shift"])
             for i in report.get("body", [])),
            default=int(case["opened_shift"]),
        )
        raise ArchiveRejected(
            f"拒绝仅改日期倒补授权：最早有据可查的收妥时点为第 {evidence_floor} 班，"
            f"不能改写为第 {new_shift} 班"
        )
