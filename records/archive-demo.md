# 教学档案：同一套补正，哪份更正能写进已封的保全报告

本记录由 `scripts/archive_demo.py` 实际执行 CLI 生成；状态来自持久 archive-state.json。

## 自动核对点

- ✅ 已派送记录不可追回且只有一条
- ✅ 派送后正文锁定（重放报告只读）
- ✅ 留档可核对
- ✅ 抄错与超时均留拒件记录

## 实际命令与输出

### 实启第六代可办的签单格式

`$ python3 -m museum_update --state-dir <state> archive-format 6`

```text
实际在役代次 6 → 签单格式 teaching-archive-v2（实读件格式 v2）
项目允许情况:
  - title: 允许更正
  - summary.text: 允许更正
  - red_item.classification: 允许更正
  - red_item.body: 只准具名旁注
```

### 旧第五代格式：红件分类只准旁注/不认可

`$ python3 -m museum_update --state-dir <state> archive-format 5`

```text
实际在役代次 5 → 签单格式 teaching-archive-v1（旧读件格式 v1）
项目允许情况:
  - title: 允许更正
  - summary.text: 允许更正
  - red_item.classification: 本代次不认可（只能待核）
  - red_item.body: 只准具名旁注
```

### 按实启代次开卷（cutoff：开审即定不可变版本）

`$ python3 -m museum_update --state-dir <state> archive-open /workspace/state/archive-demo/files/case.json`

```text
🗂️ 开卷 CASE-88：实启代次 6 → 格式 teaching-archive-v2，方法 cutoff，红件 27 字。
```

### 更正人用自己的密钥签出目标档/原记录号/修改项/有效代次/是否在报告前收齐

`$ python3 -m museum_update --state-dir <state> archive-sign CASE-88 /workspace/state/archive-demo/files/corr.json --out /workspace/state/archive-demo/files/corr.signed.json`

```text
已签出 /workspace/state/archive-demo/files/corr.signed.json
```

### 收妥有效更正

`$ python3 -m museum_update --state-dir <state> archive-ingest CASE-88 /workspace/state/archive-demo/files/corr.signed.json --shift 0 --generation 6`

```text
✅ 收妥更正 COR-RED；收件临界拍 sha256:1196a9e61b2663beb…
```

### 抄错原记录摘要 → 明确拒件

`$ python3 -m museum_update --state-dir <state> archive-ingest CASE-88 /workspace/state/archive-demo/files/corr-miscopied.json --shift 0 --generation 6`

```text
⛔ 拒件: 目标档摘要与原件不符（抄错）
```

`$ python3 -m museum_update --state-dir <state> archive-sign CASE-88 /workspace/state/archive-demo/files/corr-late.json --out /workspace/state/archive-demo/files/late.signed.json`

```text
已签出 /workspace/state/archive-demo/files/late.signed.json
```

### 已过裁决过期时点收件 → 明确拒件

`$ python3 -m museum_update --state-dir <state> archive-ingest CASE-88 /workspace/state/archive-demo/files/late.signed.json --shift 6 --generation 6`

```text
⛔ 拒件: 超时报出：第 6 班已过裁决过期时点第 5 班
```

### 实启第六代：红件分类更正进正文，可签已更

`$ python3 -m museum_update --state-dir <state> archive-evaluate CASE-88 --generation 6`

```text
实际在役代次 6（格式 teaching-archive-v2），截止第 1 班
结论: 已验  可否签已更: 是
红件: class=verified 
正文:
  + COR-RED red_item.classification=verified (editor-wang)
附卷/旁注:
  （无）
待核:
  （无）
```

### 若实际回退到不认可该字段的组件：报告待核，不得签已更

`$ python3 -m museum_update --state-dir <state> archive-evaluate CASE-88 --generation 5`

```text
实际在役代次 5（格式 teaching-archive-v1），截止第 1 班
结论: 待核  可否签已更: 否
红件: class=pending 
正文:
  （无）
附卷/旁注:
  （无）
待核:
  ? COR-RED red_item.classification: 实际在役代次 5 不认可该更正字段
```

### 按开审版本成报告（已验）

`$ python3 -m museum_update --state-dir <state> archive-build CASE-88 --generation 6 --shift 1`

```text
📄 报告 RPT-CASE-88-v1 status=sealed 结论=已验 正文=1 附卷=0 待核=0
```

### 回退代次下派送 → 拒件

`$ python3 -m museum_update --state-dir <state> archive-dispatch CASE-88 RPT-CASE-88-v1 --shift 1 --recipient client-seat --generation 5`

```text
⛔ 拒件: 当前实际在役代次不认可报告所依据的更正：报告待核，不得签已更
```

### 实启第六代下派送成功；此后不可追回

`$ python3 -m museum_update --state-dir <state> archive-dispatch CASE-88 RPT-CASE-88-v1 --shift 1 --recipient client-seat --generation 6`

```text
📮 已派送 RPT-CASE-88-v1 给 client-seat（第 1 班，代次 6），此后为不可追回历史。
```

`$ python3 -m museum_update --state-dir <state> archive-sign CASE-88 /workspace/state/archive-demo/files/corr-reprint.json --out /workspace/state/archive-demo/files/reprint.signed.json`

```text
已签出 /workspace/state/archive-demo/files/reprint.signed.json
```

### 确已外发后再来的晚件收妥（不自动发出）

`$ python3 -m museum_update --state-dir <state> archive-ingest CASE-88 /workspace/state/archive-demo/files/reprint.signed.json --shift 2 --generation 6`

```text
✅ 收妥更正 COR-REPRINT；收件临界拍 sha256:f9567f258fb2fd057…
```

### 派送后重建：正文不可改写，晚件只附卷

`$ python3 -m museum_update --state-dir <state> archive-build CASE-88 --generation 6 --shift 2`

```text
📄 报告 RPT-CASE-88-v1 status=dispatched 结论=已验 正文=1 附卷=1 待核=0
   报告已派送；其后更正只能附卷，正文不可改写
```

`$ python3 -m museum_update --state-dir <state> archive-gazette sha256:mat-1 --source 公报第 42 期`

```text
已登记公报物料摘要 sha256:mat-1…
```

### 监督席只读：过期时点/提交对象/公报同物料/留档可核对

`$ python3 -m museum_update --state-dir <state> archive-oversight CASE-88 --shift 2`

```text
[只读] 案卷 CASE-88  当前第 2 班
裁决过期时点: 第 5 班
提交对象: client-seat  时窗: [0, 4]
公报同一物料: 是 (sha256:mat-1…)
留档可核对: 是
报告:
  - RPT-CASE-88-v1 status=dispatched 结论=已验
派送历史（不可追回）:
  - RPT-CASE-88-v1 → client-seat @第 1 班
```

### 按旧卷查询该更正依据哪个时点的凭件获准

`$ python3 -m museum_update --state-dir <state> archive-evidence CASE-88 COR-RED`

```text
{
  "basis_digest": "sha256:orig",
  "basis_record_no": "REC-1",
  "collected_shift": 0,
  "correction_id": "COR-RED",
  "field": "red_item.classification",
  "format_at_receipt": "teaching-archive-v2",
  "generation_at_receipt": 6,
  "received_shift": 0,
  "signer": "editor-wang"
}
```

### 历史重放

`$ python3 -m museum_update --state-dir <state> archive-history CASE-88`

```text
[
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "format": "teaching-archive-v2",
      "mode": "cutoff"
    },
    "kind": "case_opened",
    "message": "开审：实启代次 6 对应签单格式 teaching-archive-v2，采用 cutoff 方法。",
    "seq": 1,
    "shift": 0
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "collected_shift": 0,
      "correction_id": "COR-RED"
    },
    "kind": "correction_received",
    "message": "收妥更正 COR-RED（red_item.classification，更正人 editor-wang）。",
    "seq": 3,
    "shift": 0
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "correction_id": "COR-BAD",
      "reason": "目标档摘要与原件不符（抄错）"
    },
    "kind": "correction_rejected",
    "message": "拒件（rejected）：目标档摘要与原件不符（抄错）",
    "seq": 5,
    "shift": 0
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "correction_id": "COR-LATE",
      "reason": "超时报出：第 6 班已过裁决过期时点第 5 班"
    },
    "kind": "correction_rejected",
    "message": "拒件（rejected）：超时报出：第 6 班已过裁决过期时点第 5 班",
    "seq": 7,
    "shift": 6
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "appendix": 0,
      "body": 1,
      "pending": 0,
      "report_id": "RPT-CASE-88-v1",
      "verdict": "verified"
    },
    "kind": "report_built",
    "message": "生成报告 RPT-CASE-88-v1：已验；正文 1 项，附卷 0 项，待核 0 项。",
    "seq": 8,
    "shift": 1
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "recipient": "client-seat",
      "report_id": "RPT-CASE-88-v1"
    },
    "kind": "report_dispatched",
    "message": "报告 RPT-CASE-88-v1 已派送给 client-seat；此后为不可追回历史。",
    "seq": 10,
    "shift": 1
  },
  {
    "at": "2026-12-02T05:06:03+00:00",
    "details": {
      "collected_shift": 1,
      "correction_id": "COR-REPRINT"
    },
    "kind": "correction_received",
    "message": "收妥更正 COR-REPRINT（title，更正人 editor-wang）。",
    "seq": 12,
    "shift": 2
  }
]
```

### 拒绝仅改日期倒补授权

`$ python3 -m museum_update --state-dir <state> archive-reject-retro CASE-88 RPT-CASE-88-v1 --new-shift 0`

```text
⛔ 拒件: 拒绝仅改日期倒补授权：最早有据可查的收妥时点为第 0 班，不能改写为第 0 班
```

### 改用待批稿（draft）方法

`$ python3 -m museum_update --state-dir <state> archive-open /workspace/state/archive-demo/files/case-draft.json`

```text
🗂️ 开卷 CASE-99：实启代次 6 → 格式 teaching-archive-v2，方法 draft，红件 27 字。
```

`$ python3 -m museum_update --state-dir <state> archive-sign CASE-99 /workspace/state/archive-demo/files/corr.json --out /workspace/state/archive-demo/files/draft-cor.signed.json`

```text
已签出 /workspace/state/archive-demo/files/draft-cor.signed.json
```

`$ python3 -m museum_update --state-dir <state> archive-ingest CASE-99 /workspace/state/archive-demo/files/draft-cor.signed.json --shift 0 --generation 6`

```text
✅ 收妥更正 COR-RED；收件临界拍 sha256:1196a9e61b2663beb…
```

### 截止前起草待批稿

`$ python3 -m museum_update --state-dir <state> archive-build CASE-99 --generation 6 --shift 0`

```text
📄 报告 RPT-CASE-99-draft-v1 status=draft 结论=已验 正文=1 附卷=0 待核=0
```
