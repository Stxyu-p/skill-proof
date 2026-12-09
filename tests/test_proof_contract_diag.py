"""Tests for proof contract parsing diagnostics (Task 1 of gap-upgrade plan)."""
from __future__ import annotations

from skill_proof._proof import parse_contract_with_diagnostic


def test_yaml_style_contract_parses() -> None:
    raw = "{\n  \"schema_version\": \"x\",\n  \"requirements\": []\n}"
    contract, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is None
    yaml_raw = "schema_version: x\nrequirements: []"
    contract2, err2 = parse_contract_with_diagnostic(yaml_raw, skill="demo")
    assert err2 is None


def test_broken_contract_reports_error_not_silent_empty() -> None:
    contract, err = parse_contract_with_diagnostic("{not json", skill="demo")
    assert err is not None and "demo" in err
