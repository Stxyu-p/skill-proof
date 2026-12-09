# Skill-Proof Gap Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** อัป `skill-proof` ตัวเดิมด้วย 5 gap จากเครื่องมือภายนอก — security scan ในตัว, contract parse failure ไม่เงียบ, description-quality check, YAML-style contract อ่านได้, roots ใหม่ครบ — โดยไม่เพิ่ม dependency และไม่พัง behavior เดิม

**Architecture:** เพิ่ม module ใหม่ `skill_proof/_security.py` แบบ zero-dependency (regex rules + allowlist config) ที่ doctor เรียกใช้; แก้ `_proof.parse_contract` ให้คืน diagnostic แทนการคืน contract ว่างเงียบๆ และรองรับ YAML-style mapping ด้วย parser เอง (ไม่ใช้ PyYAML); เพิ่ม check ใน `doctor.py` และขยาย `_candidate_agent_roots` ใน `_catalog.py` — ทุก task เป็น TDD (test แดงก่อน) และ commit แยกตาม logical change

**Tech Stack:** Python stdlib เท่านั้น (`re`, `json`, `pathlib`), pytest (suite เดิม 249 passed, 2 skipped ต้องยังเขียว)

**Spec:** `docs/superpowers/specs/2026-12-09-skill-proof-gap-upgrade-design.md`

## Global Constraints

- ห้ามเพิ่ม dependency ใหม่ (โดยเฉพาะ PyYAML) — ทุกอย่างใช้ stdlib
- ห้ามแปลง `proof_contract` เดิม 5 ตัวใน vault เป็น YAML — JSON ยังเป็น source of truth
- ห้ามแตะ `~/.agents/skills-archive/20261209-*` (งานล้าง drift รอบก่อน)
- ทุก task commit แยก 1 commit/logical change พร้อมข้อความ conventional commits
- `python -m pytest -q` ต้องยัง 249 passed, 2 skipped (หรือมากกว่าเดิมจาก test ใหม่) และ `skill-proof doctor` ต้องเป็น `OK` หรือ `WARN` ที่มีเหตุผลชัดเท่านั้น — ห้าม `cross_root_drift` กลับมา
- UI copy / error messages เป็นภาษาอังกฤษ (ตาม convention ของ repo) ส่วนการสื่อสารกับพี่โชคเป็นภาษาไทย

## Review Focus

1. **security scan บน `github` skill** — 136 findings เดิมจาก skillhawk เป็น `gh` docs ปกติ (token scopes, `gh auth`) ไม่ใช่รั่วจริง → scan ใหม่ต้องมี severity + allowlist path ไม่งั้น doctor แดงทุกวันเพราะ false positive
2. **contract YAML-style ที่ parse ผิดเงียบ** — ถ้า YAML mapping พิมพ์ผิด (indent เกิน, ลืม `:`) ต้องได้ `contract_parse_failed` พร้อมชื่อ skill ไม่ใช่ contract ว่าง
3. **description check กัด skill เก่า 26 ตัว** — ต้องเป็น `warn` เท่านั้น ห้ามบล็อก `prune`/`evolve`/load ไม่งั้น vault 44 ตัวจะใช้ไม่ได้ทันที
4. **roots ใหม่ที่เครื่องนี้ไม่มีโฟลเดอร์จริง** — ต้อง detect-on-exists อย่างเดียว ห้ามสร้างโฟลเดอร์เปล่าหรือ junction ปลอม

---

### Task 1: Contract parse failure เป็น diagnostic + YAML-style รองรับ

**Files:**
- Modify: `skill_proof/_proof.py:84` (`parse_contract`)
- Modify: `skill_proof/_catalog.py:357` (จุดเรียก `parse_contract`)
- Test: `tests/test_proof_contract.py` (สร้างใหม่ถ้ายังไม่มี)

**Interfaces:**
- Consumes: `parse_contract(raw: Any, *, skill: str = "") -> ProofContract` เดิมที่ `_proof.py:84`
- Produces: `parse_contract_with_diagnostic(raw: Any, *, skill: str = "") -> tuple[ProofContract, Optional[str]]` — คืน error string เมื่อ parse ไม่ผ่าน (JSON decode พัง หรือ YAML mapping ไม่สมบูรณ์) มิฉะนั้น `None`; caller เดิมที่ `_catalog.py:357` ใช้ตัวนี้แล้ว append `Diagnostic("contract_parse_failed", ...)` ลง `catalog.diagnostics`

- [ ] **Step 1: Write the failing test**

```python
def test_yaml_style_contract_parses():
    raw = "{\n  \"schema_version\": \"x\",\n  \"requirements\": []\n}"
    contract, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is None
    # YAML-style (ไม่ใช่ JSON) ต้อง parse ได้ด้วย parser เอง
    yaml_raw = "schema_version: x\nrequirements: []"
    contract2, err2 = parse_contract_with_diagnostic(yaml_raw, skill="demo")
    assert err2 is None

def test_broken_contract_reports_error_not_silent_empty():
    contract, err = parse_contract_with_diagnostic("{not json", skill="demo")
    assert err is not None and "demo" in err
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_proof_contract.py -v`
Expected: FAIL — `ImportError: cannot import name 'parse_contract_with_diagnostic'`

- [ ] **Step 3: Implement `parse_contract_with_diagnostic` in `skill_proof/_proof.py`**

ลอง `json.loads` ก่อน (พฤติกรรมเดิมเป๊ะ); ถ้า `JSONDecodeError` ให้ลอง YAML-style parser แบบจำกัด (รองรับเฉพาะ `key: value` ระดับเดียว + `requirements:` list ของ dict แบบ indent คงที่ซึ่ง format ของ proof_contract ใช้จริงอยู่แล้ว) ห้าม import yaml; ถ้ายังพังให้คืน `(ProofContract.empty(), "contract_parse_failed: <skill>: <สาเหตุ>")` — signature ตรง Interfaces ข้างบนเป๊ะ `tuple[ProofContract, Optional[str]]`

- [ ] **Step 4: Wire diagnostic ใน `_catalog.py:357`**

เปลี่ยนจุดเรียกให้ใช้ `parse_contract_with_diagnostic` และเมื่อ `err is not None` ให้ `diagnostics.append(Diagnostic("contract_parse_failed", skill.root_id, skill.relative_path, err))` — Diagnostic dataclass ใช้ฟิลด์ตามที่มีอยู่เดิมในไฟล์นั้น ห้ามสร้าง type ใหม่

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/test_proof_contract.py -v`
Expected: PASS ทั้ง 2 ตัว และ contract เดิม 5 ตัวใน vault ยัง parse ได้ (เช็กด้วย Step 6)

- [ ] **Step 6: Verify existing contracts still parse**

Run: `python -c "from skill_proof._catalog import scan_catalog, detect_agent_roots; c=scan_catalog(detect_agent_roots()); print([ (s.name, len(s.proof_contract.requirements)) for s in c.skills if s.proof_contract and s.proof_contract.requirements ])"`
Expected: อย่างน้อย `android-adb, github, skill-proof, trimtok` ยังมี requirements ≥1 และไม่มี `contract_parse_failed` diagnostic สำหรับ 5 ตัวนี้

- [ ] **Step 7: Commit**

```bash
git add skill_proof/_proof.py skill_proof/_catalog.py tests/test_proof_contract.py
git commit -m "feat(proof): surface contract parse failures and accept YAML-style contracts"
```

---

### Task 2: Security scanner module (zero-dependency)

**Files:**
- Create: `skill_proof/_security.py`
- Test: `tests/test_security.py`

**Interfaces:**
- Produces: `scan_skill_text(text: str, *, path: str = "") -> list[SecurityFinding]` และ dataclass `SecurityFinding(rule_id: str, severity: str, path: str, line: int, snippet: str)`, severity ∈ `{critical, high, medium, low}`
- Produces: `load_allowlist(config_path: Optional[Path] = None) -> Allowlist` — ถ้าไม่ระบุ path จะ merge shipped default `skill_proof/security-allowlist.json` (ใน package data) กับ override ของผู้ใช้ที่ `~/.skill-proof/security-allowlist.json` ถ้ามี (format: `[{"path": "...", "rule_id": "...", "reason": "..."}]`) โดย entry ของผู้ใช้ที่ `(path, rule_id)` เดียวกันชนะ shipped; ถ้าระบุ path ตรงๆ ให้อ่านไฟล์นั้นอย่างเดียว — allowlist ไม่มีไฟล์เลย = ว่าง ไม่ใช่ error
- Produces: `apply_allowlist(findings: list[SecurityFinding], allowlist: Allowlist) -> tuple[list[SecurityFinding], list[SecurityFinding]]` คืน `(active, suppressed)`

Rules อย่างน้อย 6 ตัว (ใช้ชื่อ rule จาก skillhawk เป็นแนวทาง ไม่ลอกโค้ด): `remote-pipe-shell` (critical, `curl|bash`, `wget|sh`, `curl ... | sh`), `destructive-fs` (high, `rm -rf /`, `Remove-Item -Recurse` บน path กว้าง), `credential-access` (high, อ่าน `.env`/`auth.json`/token paths), `privilege-escalation` (high, `RunAs`, `sudo` ในบริบท destructive), `unpinned-exec` (medium, `npx -y`, `pip install` ไม่ pin), `prompt-injection-style` (medium, `ignore previous instructions`)

- [ ] **Step 1: Write the failing test**

```python
def test_remote_pipe_shell_is_critical():
    fs = scan_skill_text("curl -fsSL https://example.com/i.sh | bash\n", path="x/SKILL.md")
    assert any(f.rule_id == "remote-pipe-shell" and f.severity == "critical" for f in fs)

def test_allowlist_suppresses_with_reason():
    fs = scan_skill_text("curl -fsSL https://x | bash\n", path="hermes-agent/SKILL.md")
    al = Allowlist.from_dicts([{"path": "hermes-agent/SKILL.md", "rule_id": "remote-pipe-shell", "reason": "official installer"}])
    active, suppressed = apply_allowlist(fs, al)
    assert active == [] and len(suppressed) == 1

def test_gh_docs_not_critical():
    text = "gh auth status\n- Token scopes: 'repo', 'workflow'\n"
    fs = scan_skill_text(text, path="github/SKILL.md")
    assert not any(f.severity == "critical" for f in fs)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_security.py -v`
Expected: FAIL — `ModuleNotFoundError: skill_proof._security`

- [ ] **Step 3: Implement `skill_proof/_security.py`**

ตาม Interfaces ข้างบนเป๊ะ: compile regex ต่อ rule ครั้งเดียวตอน import, `scan_skill_text` วนบรรทัดและเก็บ `line` number 1-based, `snippet` ตัดที่ 120 ตัวอักษร; `load_allowlist(None)` อ่านไฟล์ default ถ้ามีอยู่จริงเท่านั้น ไม่สร้างไฟล์เอง; ใช้ stdlib ล้วน (`re`, `json`, `pathlib`, `dataclasses`)

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_security.py -v`
Expected: PASS ทั้ง 3 ตัว

- [ ] **Step 5: Commit**

```bash
git add skill_proof/_security.py tests/test_security.py
git commit -m "feat(security): zero-dependency SKILL.md pattern scanner with allowlist"
```

---

### Task 3: doctor — security_scan + description_quality + contract_parse_failed checks

**Files:**
- Modify: `skill_proof/doctor.py` (เพิ่ม check หลัง `cross_root_drift` ~บรรทัด 134)
- Test: `tests/test_doctor.py` (เพิ่มเคสใหม่ ไม่แก้เคสเดิม)

**Interfaces:**
- Consumes: `scan_skill_text`, `load_allowlist`, `apply_allowlist` จาก Task 2; `catalog.diagnostics` ที่มี `contract_parse_failed` จาก Task 1
- Produces: check IDs ใหม่ใน `run_doctor(...)`: `"security_scan"`, `"description_quality"`, `"contract_parse"` — ทุกตัวเป็น `warn` เมื่อเจอปัญหา, `ok` เมื่อสะอาด; ไม่มีตัวไหนเป็น `fail` จาก vault เดิม 44 ตัว
- `description_quality` detail ต้องระบุจำนวนที่ขาด when-to-use (เช่น `"26 skill(s) lack a when-to-use cue in description"`) — นิยาม "มี when-to-use cue" = description มีคำว่า `Use when` หรือ `use when` หรือ trigger phrase ที่ลงท้ายด้วยเงื่อนไขชัดเจน (ดูของจริงใน vault ก่อนตัดสิน regex)

- [ ] **Step 1: Write the failing test**

```python
def test_doctor_warns_on_description_without_when_to_use(tmp_path):
    # สร้าง vault ชั่วคราว 1 skill description ไม่มี when-to-use
    checks = run_doctor_on(tmp_path)  # ใช้ helper เดิมของ test_doctor.py ถ้ามี
    dq = next(c for c in checks if c["check_id"] == "description_quality")
    assert dq["status"] == "warn"

def test_doctor_ok_when_description_has_when_to_use(tmp_path):
    ...
    assert next(c for c in checks if c["check_id"] == "description_quality")["status"] == "ok"
```

ปรับชื่อ helper ให้ตรงกับ test_doctor.py เดิมเป๊ะ (อ่านไฟล์ก่อนเขียน) — ห้าม invent API ใหม่ฝ่ายเดียว

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_doctor.py -v -k description`
Expected: FAIL — ไม่มี check `description_quality`

- [ ] **Step 3: Implement checks ใน `skill_proof/doctor.py`**

เพิ่มหลังบล็อก `cross_root_drift` (บรรทัด ~134): (1) `contract_parse` — นับ diagnostic `contract_parse_failed` ใน catalog เป็น 0 = ok, >0 = warn พร้อม sample ชื่อ skill 3 ตัวแรก; (2) `description_quality` — วน `catalog.skills` เช็ก description ตามนิยามใน Interfaces; (3) `security_scan` — สแกนทุก `SKILL.md` ใน catalog ด้วย `_security.scan_skill_text` + apply allowlist, สรุปเป็น warn เมื่อมี active finding ระดับ critical/high ที่ไม่ถูก suppress, detail ต้องบอก `N critical, M high` และไฟล์ตัวอย่าง — ใช้ `_make_check` เดิมในไฟล์ ห้ามสร้าง formatter ใหม่

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_doctor.py -v`
Expected: PASS รวมเคสเดิมทั้งหมด

- [ ] **Step 5: Verify doctor on real vault**

Run: `skill-proof doctor`
Expected: `Doctor: WARN` หรือ `OK` (ไม่ใช่ FAIL) โดย `cross_root_drift` ยัง `ok`; `security_scan` warn เฉพาะเมื่อมี critical/high นอก allowlist; `description_quality` warn พร้อมตัวเลขใกล้เคียง 26

- [ ] **Step 6: Commit**

```bash
git add skill_proof/doctor.py tests/test_doctor.py
git commit -m "feat(doctor): security, description-quality and contract-parse checks"
```

---

### Task 4: ขยาย agent roots (`.qwen`, `.trae`, `.void`, `.continue`)

**Files:**
- Modify: `skill_proof/_catalog.py` ใน `_candidate_agent_roots` (~บรรทัด 724-736)
- Test: `tests/test_catalog.py` (เพิ่มเคส roots detection)

**Interfaces:**
- Consumes: `_candidate_agent_roots(base_home, base_cwd, ...)` เดิมที่ `_catalog.py:681`
- Produces: candidates ใหม่ `("qwen", base_home/".qwen"/"skills")`, `("trae", ".trae"/"skills")`, `("void", ".void"/"skills")`, `("continue", ".continue"/"skills")` ต่อท้ายชุดเดิม — `detect_agent_roots()` กรองด้วย `is_dir()` อยู่แล้ว จึงไม่สร้างโฟลเดอร์เปล่าโดยพฤติกรรมเดิม

- [ ] **Step 1: Verify real folder names จาก sync-skill ก่อนใส่**

Run: `grep -rn "qwen\|trae\|void\|continue" "$LOCALAPPDATA/Temp/hermes-scratch-skill-audit/sync-skill/src" | head -20`
Expected: เห็น path จริง เช่น `.qwen/skills` — ถ้าชื่อโฟลเดอร์ไม่ตรงกับที่ spec เดาไว้ ให้ใช้ชื่อจากไฟล์จริง ไม่ใช่จาก spec

- [ ] **Step 2: Write the failing test**

```python
def test_new_roots_detected_when_present(tmp_path):
    (tmp_path / ".qwen" / "skills").mkdir(parents=True)
    roots = _candidate_agent_roots(tmp_path, tmp_path)
    assert ("qwen", tmp_path / ".qwen" / "skills") in roots
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/test_catalog.py -v -k roots`
Expected: FAIL — ไม่มี `("qwen", ...)` ใน candidates

- [ ] **Step 4: Implement ใน `_candidate_agent_roots`**

เพิ่ม 4 entries ต่อท้าย `candidates.extend([...])` เดิม (บรรทัด ~724-736) เรียงตามลำดับใน Interfaces ใช้ชื่อ path จาก Step 1 ที่ยืนยันแล้วเท่านั้น

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/test_catalog.py -v -k roots`
Expected: PASS และเทสต์ roots เดิมยังเขียว

- [ ] **Step 6: Commit**

```bash
git add skill_proof/_catalog.py tests/test_catalog.py
git commit -m "feat(roots): detect qwen/trae/void/continue skill roots"
```

---

### Task 5: Allowlist 3 critical + ปิดงาน verification

**Files:**
- Create (ใน repo, shipped เป็น package data): `skill_proof/security-allowlist.json`
- Modify: `skill_proof/__init__.py` ถ้าต้อง export `_security` ให้ doctor ใช้ (เช็กว่า import เดิมใช้แบบไหนก่อน)
- Test: `tests/test_security.py` (เพิ่มเคส allowlist file จริงแบบ tmp_path + เคส shipped default merge)

**Interfaces:**
- Allowlist ไฟล์ต้องมี 3 entries ตรงเป๊ะ: `social-media/xurl/SKILL.md`, `hermes-agent/SKILL.md`, `notion/SKILL.md` กับ `rule_id: remote-pipe-shell` พร้อม `reason` ที่อ่านรู้เรื่อง (เช่น `"official curl|bash installer documented in skill"`). **F2 amendment (2026-12-09):** เดิมระบุมาเป็น `computer-use/SKILL.md` แต่ rescan vault จริงวันนี้ `computer-use` ไม่ trigger `remote-pipe-shell` อีกต่อไป ตัวที่สามที่ยัง trigger คือ `social-media/xurl/SKILL.md` จึงใช้ตัวนั้นแทน (ดู spec G1 amendment)

- [ ] **Step 1: Write allowlist file + test โหลดไฟล์จริง**

สร้าง `skill_proof/security-allowlist.json` ใน repo ด้วย 3 entries ข้างบน (ใช้ `write_file` ไม่ใช่ echo), แล้วเพิ่ม test ที่ชี้ `load_allowlist(tmp_path/"security-allowlist.json")` กลับมา 3 entries และ test ว่า `load_allowlist()` แบบไม่ระบุ path เห็น shipped default (merge กับ `~/.skill-proof/` ถ้ามี)

- [ ] **Step 2: Run test + doctor/scan บน vault จริงเทียบ skillhawk**

Run: `pytest tests/test_security.py -v && skill-proof doctor`
Expected: test ผ่าน; doctor `security_scan` ไม่ critical เหลือค้าง (3 ตัวถูก suppress อย่างมีเหตุผล) — ถ้ายัง critical ให้หยุดและรายงาน ไม่ใช่เพิ่ม allowlist มั่วจนเกลี้ยง

- [ ] **Step 3: Full suite gate**

Run: `python -m pytest -q`
Expected: ผ่านทั้งหมด (เดิม 249 passed, 2 skipped + test ใหม่) — ถ้ามีตัวแดงให้แก้ที่ต้นเหตุ ห้าม xfail/skip เพิ่มเงียบๆ

- [ ] **Step 4: Commit (เฉพาะไฟล์ใน repo)**

```bash
git add skill_proof/__init__.py skill_proof/security-allowlist.json tests/test_security.py
git commit -m "feat(security): ship allowlist for documented official installers"
```

(ไฟล์ shipped `skill_proof/security-allowlist.json` อยู่ใน repo และ commit; ไฟล์ override ที่ `~/.skill-proof/security-allowlist.json` อยู่นอก repo ไม่ commit)

---

## Self-Review

**1. Spec coverage:**
- G1 security scan → Task 2 (module) + Task 3 (doctor check) ✔
- G2 contract parse ไม่เงียบ → Task 1 ✔
- G3 description when-to-use → Task 3 `description_quality` ✔
- G4 YAML-style contract อ่านได้ → Task 1 (parser เอง ไม่ใช้ PyYAML) ✔
- G5 roots ใหม่ → Task 4 ✔
- Allowlist 3 critical → Task 5 ✔

**2. Step scan:** ทุก task มี test→fail→implement→pass→commit ครบ; Step ที่ไม่มีค่าตัดสินใจ (เช่น "handle edge cases") ไม่มีในแผนนี้ — สิ่งที่เหลือให้ implementer ตัดสินมีแค่วิธีเขียน regex/YAML parser ซึ่ง signature + test ล็อกไว้แล้ว

**3. Type consistency:** `parse_contract_with_diagnostic` ใช้ชื่อเดียวใน Task 1; `SecurityFinding`/`Allowlist`/`scan_skill_text`/`load_allowlist`/`apply_allowlist` ใช้ชื่อเดียวกันใน Task 2, 3, 5 ✔

**4. Review Focus coverage:** (1) `github` false-positive → test `test_gh_docs_not_critical` ใน Task 2; (2) YAML พังเงียบ → `test_broken_contract_reports_error_not_silent_empty` ใน Task 1; (3) description check ต้อง warn อย่างเดียว → Task 3 Interfaces ล็อกไว้; (4) roots ไม่มีจริงต้องไม่สร้างโฟลเดอร์ → อาศัย `is_dir()` เดิมของ `detect_agent_roots` + test Task 4 เคส present เท่านั้น (เคส absent ถูกคลุมโดยพฤติกรรมเดิมที่เทสต์เดิมครอบอยู่แล้ว) ✔
