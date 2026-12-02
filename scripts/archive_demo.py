#!/usr/bin/env python3
"""End-to-end demo of the teaching-archive correction → sealed report flow.

Runs the CLI against a scratch archive state and records the factual transcript
in ``records/archive-demo.md``.  Each block corresponds to one requirement in the
brief:

1. two readers receive the same correction, but only the *actually in-service*
   generation decides whether it may be written into the sealed report;
2. an intake is stopped at an explicit 拒件 when it is miscopied, late or
   duplicated;
3. cutoff (开审即封不可变版本) and draft (待批稿) report methods, dispatch, and
   the rule that post-dispatch corrections only append;
4. oversight read-only view, evidence lookups and the computed authorization
   timepoint (no date-only back-fill).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from demo_lib import Recorder  # noqa: E402
from museum_update.archive import Archive  # noqa: E402

STATE = ROOT / "state" / "archive-demo"
OUT = ROOT / "records" / "archive-demo.md"


def write_json(path: Path, value: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def make_core(**overrides) -> dict:
    core = {
        "correction_id": "COR-RED",
        "target_record_no": "REC-1",
        "target_digest": "sha256:orig",
        "field": "red_item.classification",
        "new_value": "verified",
        "effective_generation": 6,
        "collected_shift": 0,
        "collected_before_report": True,
        "signer": "editor-wang",
    }
    core.update(overrides)
    return core


def main() -> int:
    shutil.rmtree(STATE, ignore_errors=True)
    # The Recorder sets --state-dir; route the archive to the same scratch dir.
    os.environ["MUSEUM_ARCHIVE_DIR"] = str(STATE)
    work = STATE / "files"
    work.mkdir(parents=True, exist_ok=True)

    # Register the corrector's signing key (a corrector uses their own key).
    Archive(STATE).register_signer("editor-wang", "wang-secret")
    Archive(STATE).register_signer("editor-li", "li-secret")

    case_spec = {
        "case_id": "CASE-88",
        "actual_generation": 6,
        "shift": 0,
        "mode": "cutoff",
        "adjudication_expiry_shift": 5,
        "submission_cutoff_shift": 1,
        "submission_target": "client-seat",
        "submission_window": [0, 4],
        "client_access": "full",
        "records": {"REC-1": {"digest": "sha256:orig"}},
        "red_item_text": "RED-ITEM-BODY （实文，仅客户准看时发出）",
        "material_digest": "sha256:mat-1",
    }
    spec_path = write_json(work / "case.json", case_spec)
    corr_path = write_json(work / "corr.json", make_core())
    late_path = write_json(work / "corr-late.json", make_core(
        correction_id="COR-LATE", field="title", new_value="LATE TITLE", collected_shift=3))
    reprint_path = write_json(work / "corr-reprint.json", make_core(
        correction_id="COR-REPRINT", field="title", new_value="REPRINT TITLE",
        collected_shift=1, reprint_of="RPT-CASE-88-v1"))

    rec = Recorder(
        "教学档案：同一套补正，哪份更正能写进已封的保全报告",
        "本记录由 `scripts/archive_demo.py` 实际执行 CLI 生成；状态来自持久 archive-state.json。",
    )

    # 0. Formats by actual generation.
    rec.run(["archive-format", "6"], state_dir=STATE, note="实启第六代可办的签单格式")
    rec.run(["archive-format", "5"], state_dir=STATE, note="旧第五代格式：红件分类只准旁注/不认可")

    # 1. Open case on the actually in-service generation.
    rec.run(["archive-open", str(spec_path)], state_dir=STATE, note="按实启代次开卷（cutoff：开审即定不可变版本）")
    bad_core = make_core(correction_id="COR-BAD", target_digest="sha256:WRONG")
    bad_core["signature"] = Archive(STATE).sign_for_case("CASE-88", bad_core, signer_id="editor-wang")
    bad_path = write_json(work / "corr-miscopied.json", bad_core)
    rec.run(["archive-sign", "CASE-88", str(corr_path), "--out", str(work / "corr.signed.json")],
            state_dir=STATE, note="更正人用自己的密钥签出目标档/原记录号/修改项/有效代次/是否在报告前收齐")

    # 2. Intake: one good, one miscopied (explicit rejection), one late (rejection).
    rec.run(["archive-ingest", "CASE-88", str(work / "corr.signed.json"), "--shift", "0", "--generation", "6"],
            state_dir=STATE, note="收妥有效更正")
    rec.run(["archive-ingest", "CASE-88", str(bad_path), "--shift", "0", "--generation", "6"],
            state_dir=STATE, expect=2, note="抄错原记录摘要 → 明确拒件")
    rec.run(["archive-sign", "CASE-88", str(late_path), "--out", str(work / "late.signed.json")],
            state_dir=STATE)
    rec.run(["archive-ingest", "CASE-88", str(work / "late.signed.json"), "--shift", "6", "--generation", "6"],
            state_dir=STATE, expect=2, note="已过裁决过期时点收件 → 明确拒件")

    # 3. Same corrections, two generations: only actual gen may write to body.
    rec.run(["archive-evaluate", "CASE-88", "--generation", "6"],
            state_dir=STATE, note="实启第六代：红件分类更正进正文，可签已更")
    rec.run(["archive-evaluate", "CASE-88", "--generation", "5"],
            state_dir=STATE, note="若实际回退到不认可该字段的组件：报告待核，不得签已更")

    # 4. Build + dispatch. Dispatch on gen5 must refuse; gen6 succeeds.
    rec.run(["archive-build", "CASE-88", "--generation", "6", "--shift", "1"],
            state_dir=STATE, note="按开审版本成报告（已验）")
    rec.run(["archive-dispatch", "CASE-88", "RPT-CASE-88-v1", "--shift", "1",
             "--recipient", "client-seat", "--generation", "5"],
            state_dir=STATE, expect=2, note="回退代次下派送 → 拒件")
    rec.run(["archive-dispatch", "CASE-88", "RPT-CASE-88-v1", "--shift", "1",
             "--recipient", "client-seat", "--generation", "6"],
            state_dir=STATE, note="实启第六代下派送成功；此后不可追回")

    # 5. Post-dispatch reprint / late item only appends.
    rec.run(["archive-sign", "CASE-88", str(reprint_path), "--out", str(work / "reprint.signed.json")],
            state_dir=STATE)
    rec.run(["archive-ingest", "CASE-88", str(work / "reprint.signed.json"), "--shift", "2", "--generation", "6"],
            state_dir=STATE, note="确已外发后再来的晚件收妥（不自动发出）")
    rec.run(["archive-build", "CASE-88", "--generation", "6", "--shift", "2"],
            state_dir=STATE, note="派送后重建：正文不可改写，晚件只附卷")

    # 6. Oversight, evidence, history, archive verification.
    rec.run(["archive-gazette", "sha256:mat-1", "--source", "公报第 42 期"], state_dir=STATE)
    rec.run(["archive-oversight", "CASE-88", "--shift", "2"],
            state_dir=STATE, note="监督席只读：过期时点/提交对象/公报同物料/留档可核对")
    rec.run(["archive-evidence", "CASE-88", "COR-RED"],
            state_dir=STATE, note="按旧卷查询该更正依据哪个时点的凭件获准")
    rec.run(["archive-history", "CASE-88"], state_dir=STATE, note="历史重放")
    rec.run(["archive-reject-retro", "CASE-88", "RPT-CASE-88-v1", "--new-shift", "0"],
            state_dir=STATE, expect=2, note="拒绝仅改日期倒补授权")

    # 7. Draft method on a second case: folds pre-cutoff, appends after dispatch.
    draft_spec = dict(case_spec)
    draft_spec.update(
        case_id="CASE-99",
        mode="draft",
        submission_cutoff_shift=2,
        material_digest="sha256:mat-2",
    )
    draft_path = write_json(work / "case-draft.json", draft_spec)
    rec.run(["archive-open", str(draft_path)], state_dir=STATE, note="改用待批稿（draft）方法")
    rec.run(["archive-sign", "CASE-99", str(corr_path), "--out", str(work / "draft-cor.signed.json")],
            state_dir=STATE)
    rec.run(["archive-ingest", "CASE-99", str(work / "draft-cor.signed.json"), "--shift", "0", "--generation", "6"],
            state_dir=STATE)
    rec.run(["archive-build", "CASE-99", "--generation", "6", "--shift", "0"],
            state_dir=STATE, note="截止前起草待批稿")

    # Verify persisted facts.
    arc = Archive(STATE)
    state = arc.state
    dispatch = state["dispatch_history"]
    rec.check("已派送记录不可追回且只有一条",
             len([d for d in dispatch if d["case_id"] == "CASE-88"]) == 1)
    rec.check("派送后正文锁定（重放报告只读）",
             arc.build_report("CASE-88", actual_generation=6, shift=3).get("read_only") is True)
    rec.check("留档可核对", arc.verify_archive("CASE-88")["verified"] is True)
    rec.check("抄错与超时均留拒件记录",
             len(state["cases"]["CASE-88"].get("rejections", [])) >= 2)

    rec.write(OUT)
    print(f"archive transcript written: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
