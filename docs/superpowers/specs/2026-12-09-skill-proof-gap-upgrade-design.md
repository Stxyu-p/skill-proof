# Skill-Proof Gap Upgrade — Design Spec

**Date:** 2026-12-09
**Status:** APPROVED — implemented on `feat/skill-proof-gap-upgrade` (F2 amendment 2026-12-09: allowlist shipped in-repo, see Part 1)
**Target repo:** `~/Workspace/skill-proof` (origin `Stxyu-p/skill-proof`, HEAD `9a95307`)
**Verdict sought:** `GO` / `ITERATE` / `RETHINK` / `KILL`

## Intent & Why

ของภายนอก (`agentskill-kit`, `skillhawk`, `sync-skill`, `j4flmao/agent-skills`, `SkillMD`) เอามาเป็นกระจกส่อง `skill-proof` ตัวเดิม ไม่ใช่ย้ายค่าย — สแกน vault 44 ตัวจริงแล้วเจอ 5 gap ที่เราคาดไม่ถึง:

| # | Gap | หลักฐาน |
|---|-----|---------|
| G1 | ไม่มี security scan ในตัว — doctor ไม่เชn รูปแบบอันตรายใน `SKILL.md` เลย | skillhawk ทั้ง vault (2026-12-09): 193 findings (3 critical `curl\|bash` ที่ `computer-use/SKILL.md:308`, `hermes-agent/SKILL.md:49`, `notion/SKILL.md:39`), 135× credential-access ส่วนใหญ่กระจุกที่ `github` (136/193) — เป็น `gh` docs ปกติ ไม่ใช่รั่ว. **F2 amendment (2026-12-09, rescan จริง):** `computer-use` ไม่ trigger `remote-pipe-shell` อีกต่อไป ตัวที่สามที่ยัง trigger คือ `social-media/xurl/SKILL.md` — allowlist ที่ ship จึงเป็น `hermes-agent` + `notion` + `social-media/xurl` |
| G2 | `proof_contract` parse ไม่ผ่าน = เงียบหาย | `skill_proof/_proof.py:84 parse_contract()` คืน contract ว่างเมื่อ JSON decode พัง; `skill-library-maintenance` เตือนไว้แล้วแต่ doctor ไม่ฟ้อง |
| G3 | description ไม่บอก when-to-use 26/44 ตัว | askit lint ทั้ง vault: `W002 ×26` — เป็นสาเหตุหลักที่ `selection_rate = 0.133` (`no_match 682`) |
| G4 | frontmatter อ่านด้วย YAML มาตรฐานไม่ได้ | askit `E010 ×67` ทั้งหมดมาจาก `proof_contract` JSON block ตัวเดียวต่อไฟล์ (error กระจาย 17 บรรทัด/ไฟล์) — ecosystem อื่นอ่าน skill เราไม่ได้ผ่าน PyYAML ตรงๆ |
| G5 | doctor ไม่ครอบขึ้นตอนที่ vault sync จริงใช้ | `detect_agent_roots` เห็น 10 roots แต่ sync-skill รู้จัก roots ใหม่ๆ ที่ `_catalog.py:724-736` ยังไม่มี เช่น `.qwen`, `.trae`, `.void`, `.continue` |

## Goals

1. เพิ่ม security scan ในตัว `skill-proof` (pattern-based, zero-dependency, offline) ให้ doctor/score ตรวจเองได้โดยไม่ต้องพึ่ง `skillhawk`/`askit`
2. ให้ contract parse failure เป็น diagnostic ที่เห็นชัด (`contract_parse_failed`) ไม่เงียบ
3. เพิ่ม description-quality check (`W002`-style) ใน doctor เพื่อแก้ `no_match` ที่ต้นเหตุ
4. ทำให้ `proof_contract` อ่านได้ทั้ง JSON (เดิม) และ YAML-style mapping (ใหม่) โดยไม่ทำของเดิมพัง
5. เพิ่ม root candidates ใหม่ใน `_candidate_agent_roots` ให้ตรงกับ sync-skill

## Non-goals / Anti-goals

- ไม่ติดตั้ง/ไม่ vendor `agentskill-kit` หรือ `skillhawk` เข้า repo — ยืมแค่แนวคิด pattern/rule
- ไม่แปลง `proof_contract` เดิม 5 ตัวเป็น YAML (JSON is source of truth)
- ไม่ทำ auto-allowlist ของ 3 critical เงียบๆ — ต้องเป็น config ที่เห็นชัดและผ่าน review
- ❌ Anti-goal: ถ้า scan ใหม่ให้ `doctor` ฟ้อง false-positive ระดับเดียวกับ skillhawk บน `github` (136 findings จาก docs ปกติ) ถือว่า fail — ต้องมี severity + allowlist path เสมอ

## Approaches Considered

### A. In-tree minimal (Recommended)
เพิ่ม module ใหม่ `skill_proof/_security.py` (regex rules: `curl|bash`, `wget|sh`, `rm -rf /`, credential paths, unpinned `npx -y`, privilege escalation) + แก้ `_proof.parse_contract` ให้คืน diagnostic เมื่อ decode พัง + เพิ่ม `description` check ใน `doctor.py` + ขยาย `_candidate_agent_roots` อีก 4 roots
- **Trade-off:** งาน 4 ไฟล์หลัก, test ชุดเดิม 249 ตัวต้องเขียว, ไม่เพิ่ม dependency, behavior เดิม (JSON contract, junction sync) ไม่เปลี่ยน
- **เสี่ยง:** regex อย่างเดียวจับได้แค่ผิว — แต่เป้าคือ triage + เห็นชัด ไม่ใช่ replace scanner เต็มรูป

### B. Vendoring + wrapping
ยัด `agentskill-kit`/`skillhawk` เป็น submodule แล้วเรียกผ่าน subprocess
- **Trade-off:** ได้ engine ครบวันแรก แต่เพิ่ม dependency Node/Python วงนอก, update ยาก, ขัด zero-dependency offline promise ของ skill-proof

### C. Doc-only mitigation (ทางเลือกที่ 4 ตอนถาม)
บันทึก allowlist + คำเตือน YAML ลง `skill-library-maintenance` อย่างเดียว ไม่แตะโค้ด
- **Trade-off:** ปลอดภัยสุด เร็วสุด แต่ gap ทั้ง 5 ข้ออยู่ครบเหมือนเดิม — เป็นแค่ป้ายเตือน

**เลือก A** เพราะตรงโจทย์ "อัปของเดิม" ที่สุด และทุกข้อ regression-test ได้ด้วยของเดิม

## Parts (งานที่จะทำ ถ้า GO)

1. **`skill_proof/_security.py` (ใหม่)** — `scan_skill_text(text, path) -> list[SecurityFinding]`; rules อย่างน้อย: remote-pipe-shell (critical), credential-access (high), destructive-fs (high), privilege-escalation (high), unpinned-exec (medium), prompt-injection-style (medium); รองรับ allowlist แบบ shipped default ใน repo: `skill_proof/security-allowlist.json` (path+rule+เหตุผล, รวมใน package data) merge กับ override ของผู้ใช้ที่ `~/.skill-proof/security-allowlist.json` — entry ของผู้ใช้ที่ `(path, rule_id)` เดียวกันชนะ shipped; suppression keyed ด้วย `(path, rule_id)` อย่างเดียว (ไม่มี line/snippet scoping — รับรู้และยอมรับโดยเจตนา) — 3 critical ปัจจุบันต้องใส่ allowlist แบบมีเหตุผล ไม่ใช่ลบโค้ดทิ้ง
2. **`skill_proof/_proof.py:84`** — `parse_contract` คืน `(contract, error?)` หรือตั้ง diagnostic `contract_parse_failed` ที่ `_catalog.py:357` ส่งต่อให้ `scan_catalog().diagnostics`; doctor แสดงเป็น warn พร้อมชื่อ skill + สาเหตุ decode
3. **`skill_proof/doctor.py`** — check ใหม่ 2 ตัว: `security_scan` (สรุป findings by severity + ไฟล์ที่เกิน threshold) และ `description_quality` (นับ `W002` style: description สั้น ไม่มี "Use when…" / ไม่มี trigger phrase) — ทั้งคู่เป็น `warn` ไม่ใช่ `fail` เพื่อไม่ให้ doctor แดงเพราะของเดิม 44 ตัว
4. **`skill_proof/_catalog.py:_candidate_agent_roots` (~บรรทัด 724-736)** — เพิ่ม `.qwen`, `.trae`, `.void`, `.continue` (เช็กชื่อโฟลเดอร์จริงจาก sync-skill ก่อนใส่ ไม่เดา)
5. **Tests** — unit สำหรับ 4 จุดข้างต้น + TDD ตามกฎของ `skill-library-maintenance`: เขียน test แดงก่อน, แก้ให้เขียว, แล้วพิสูจน์ full path ผ่าน `post_tool_call` proof verdict
6. **Verification gate** — `python -m pytest -q` ต้องเขียวระดับเดิม (249 passed, 2 skipped) + `skill-proof doctor` ต้องพิมพ์ `OK` หรือ `WARN` ที่มีเหตุผลชัดเจนเท่านั้น (ห้าม `cross_root_drift` กลับมา) + รัน security scan บน vault จริงเทียบ skillhawk: critical ต้องเหลือ ≤3 ตัวที่ allowlist ไว้เท่านั้น

## Constraints

- ห้ามแตะ `~/.agents/skills-archive/20261209-*` (งานล้าง drift รอบก่อน) และห้ามแก้ `proof_contract` เดิม 5 ตัว
- ทุกไฟล์ที่แก้ต้องมีทางถอย: commit แยกตาม logically-change (1 commit/jump) ตาม precedent ของ repo
- ห้ามใช้ PyYAML เป็น dependency ใหม่ — YAML-style contract ต้อง parse ด้วย parser เองหรือ `json` fallback อย่างเดียว

## Open Questions (ให้พี่โชคเคาะตอน approve)

1. ~~Allowlist ของ 3 critical (`curl|bash` install commands) — ใส่เหตุผลว่า "official installer ของ Hermes/notion" ไว้ในไฟล์ config เลย หรือให้ doctor ฟ้องเตือนถาวรโดยไม่ allowlist?~~ **Resolved (F2, 2026-12-09):** shipped ใน repo ที่ `skill_proof/security-allowlist.json` ตัวที่สามเปลี่ยนเป็น `social-media/xurl/SKILL.md` ตาม rescan จริง (ดู G1 amendment)
2. `description_quality` ใน doctor เป็น warn อย่างเดียวพอไหม หรืออยากให้บล็อก `prune`/`evolve` เมื่อ skill ไม่มี when-to-use?
3. 4 roots ใหม่ (`.qwen` ฯลฯ) — เครื่องนี้มีโฟลเดอร์พวกนั้นจริงไหม ถ้าไม่มีให้ใส่แบบ detect-on-exists อย่างเดียวโดยไม่สร้างโฟลเดอร์เปล่า