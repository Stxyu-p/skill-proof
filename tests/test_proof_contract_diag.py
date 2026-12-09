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


def test_indent_eaten_yaml_field_is_not_silent_empty() -> None:
    raw = "requirements:\n  - id: r1\nverifier: tool_result"
    _, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is not None and "demo" in err


def test_inline_flow_requirements_is_not_silent_empty() -> None:
    raw = 'requirements: [{"id":"r1","verifier":"tool_result"}]'
    _, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is not None and "demo" in err


def test_missing_verifier_yaml_is_not_silent_empty() -> None:
    raw = "requirements:\n  - id: r1\n    tool: terminal"
    _, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is not None and "demo" in err


def test_missing_verifier_json_is_not_silent_empty() -> None:
    raw = '{"requirements":[{"id":"r1","tool":"terminal"}]}'
    _, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is not None and "demo" in err


def test_expected_first_in_yaml_item_keeps_nested_exit_code() -> None:
    raw = (
        "requirements:\n"
        "  - expected:\n"
        "      exit_code: 3\n"
        "    id: r1\n"
        "    verifier: tool_result\n"
    )
    contract, err = parse_contract_with_diagnostic(raw, skill="demo")
    assert err is None
    assert len(contract.requirements) == 1
    assert contract.requirements[0].expected_exit_code == 3
