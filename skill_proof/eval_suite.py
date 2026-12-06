"""Deterministic Golden Routing Regression Suite (CI/CD for Skills).

Replays a curated set of real bilingual queries against the live Skill Proof
catalog in <100ms (100% offline, zero LLM, zero audit pollution) and computes
exact before/after regressions for governed skill evolution.
"""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any, Mapping, Optional, Sequence

from . import _catalog, _ranking, core, vault as _vault

DEFAULT_SUITE_FILENAME = "golden_queries.json"


def default_suite_path(state_dir: Optional[pathlib.Path | str] = None) -> pathlib.Path:
    from . import evolve

    base = pathlib.Path(state_dir).expanduser().resolve() if state_dir else evolve.default_state_dir()
    return base / DEFAULT_SUITE_FILENAME


def load_suite(source: pathlib.Path | str | Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Load golden routing test cases from a JSON/JSONL file or in-memory sequence."""
    if not isinstance(source, (str, pathlib.Path)):
        raw_items = list(source)
    else:
        path = pathlib.Path(source).expanduser()
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            return []
        if text.startswith("[") or text.startswith("{"):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                raw_items = parsed.get("cases") or parsed.get("queries") or []
            elif isinstance(parsed, list):
                raw_items = parsed
            else:
                raise ValueError(f"unsupported golden suite JSON shape in {path}")
        else:
            raw_items = [json.loads(line) for line in text.splitlines() if line.strip()]

    cases: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items, 1):
        if not isinstance(item, Mapping):
            raise ValueError(f"golden case #{idx} must be an object")
        query = str(item.get("query") or "").strip()
        if not query:
            raise ValueError(f"golden case #{idx} requires non-empty 'query'")
        should_abstain = bool(item.get("should_abstain", False))
        expected_skill = item.get("expected_skill")
        if expected_skill is None or str(expected_skill).strip() == "":
            expected_skill = None
            should_abstain = True
        else:
            expected_skill = str(expected_skill).strip()
        expected_ref = item.get("expected_reference")
        expected_ref = str(expected_ref).strip() if expected_ref else None
        cases.append(
            {
                "id": str(item.get("id") or f"case-{idx:03d}"),
                "query": query,
                "expected_skill": expected_skill,
                "expected_reference": expected_ref,
                "should_abstain": should_abstain,
                "tags": [str(t) for t in (item.get("tags") or [])],
            }
        )
    return cases


def run_eval_suite(
    suite: pathlib.Path | str | Sequence[Mapping[str, Any]],
    *,
    roots: Optional[Mapping[str, pathlib.Path | str]] = None,
    vault_dir: Optional[pathlib.Path | str] = None,
    min_score: float = 0.28,
    min_margin: float = 0.05,
) -> dict[str, Any]:
    """Execute golden routing cases offline against the specified catalog."""
    cases = load_suite(suite)
    if roots is not None:
        resolved_roots = {k: pathlib.Path(v).expanduser() for k, v in roots.items()}
    elif vault_dir is not None:
        resolved_roots = {"vault": pathlib.Path(vault_dir).expanduser().resolve()}
    else:
        resolved_roots = {"vault": _vault.get_vault_root().resolve()}

    started = time.perf_counter()
    catalog = _catalog.scan_catalog(resolved_roots)
    user_syns = _ranking.load_user_synonyms()
    synonyms = {**_ranking.DEFAULT_SYNONYMS, **user_syns} if user_syns else None

    primary_names = [s.name for s in catalog.skills]
    primary_norms = {s.normalized_name for s in catalog.skills}
    alias_names = [
        a
        for s in catalog.skills
        for a in s.aliases
        if "-" in a and len(a) >= 4 and _catalog.normalize_identifier(a) not in primary_norms
    ]
    known_names = tuple(dict.fromkeys((*primary_names, *alias_names)))

    total = len(cases)
    passed = 0
    pos_total = 0
    pos_passed = 0
    abstain_total = 0
    abstain_passed = 0
    ref_total = 0
    ref_passed = 0
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    for case in cases:
        query = case["query"]
        explicit = _catalog.extract_explicit_skill_names(query, known_names=known_names)
        sel = _ranking.select_skill(
            catalog,
            query,
            explicit_names=explicit,
            min_score=min_score,
            min_margin=min_margin,
            synonyms=synonyms,
        )
        actual_skill = sel.selected.skill.name if sel.selected is not None else None
        actual_ref = sel.selected.recommended_reference if sel.selected is not None else None
        actual_score = sel.selected.score if sel.selected is not None else None

        exp_skill = case["expected_skill"]
        exp_ref = case["expected_reference"]
        should_abstain = case["should_abstain"]

        if should_abstain:
            abstain_total += 1
            skill_ok = sel.status in ("no_match", "ambiguous") and actual_skill is None
            if skill_ok:
                abstain_passed += 1
            ref_ok = True
        else:
            pos_total += 1
            skill_ok = (
                sel.status == "selected"
                and actual_skill is not None
                and _catalog.normalize_identifier(actual_skill) == _catalog.normalize_identifier(exp_skill or "")
            )
            if skill_ok:
                pos_passed += 1
            if exp_ref is not None:
                ref_total += 1
                ref_ok = actual_ref == exp_ref
                if ref_ok:
                    ref_passed += 1
            else:
                ref_ok = True

        case_ok = skill_ok and ref_ok
        if case_ok:
            passed += 1
        row = {
            "id": case["id"],
            "query": query,
            "ok": case_ok,
            "expected_skill": exp_skill,
            "actual_skill": actual_skill,
            "expected_reference": exp_ref,
            "actual_reference": actual_ref,
            "status": sel.status,
            "reason": sel.reason,
            "score": actual_score,
        }
        results.append(row)
        if not case_ok:
            failures.append(row)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "suite_source": str(suite) if isinstance(suite, (str, pathlib.Path)) else "<memory>",
        "skill_count": len(catalog.skills),
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "accuracy": round(passed / total, 4) if total else 1.0,
        "positive_total": pos_total,
        "positive_passed": pos_passed,
        "recall": round(pos_passed / pos_total, 4) if pos_total else 1.0,
        "abstain_total": abstain_total,
        "abstain_passed": abstain_passed,
        "abstain_accuracy": round(abstain_passed / abstain_total, 4) if abstain_total else 1.0,
        "reference_total": ref_total,
        "reference_passed": ref_passed,
        "reference_accuracy": round(ref_passed / ref_total, 4) if ref_total else 1.0,
        "elapsed_ms": elapsed_ms,
        "failures": failures,
        "results": results,
    }


def compare_eval(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Compare two run_eval_suite results and flag regressions or improvements."""
    before_map = {r["id"]: r for r in (before.get("results") or [])}
    after_map = {r["id"]: r for r in (after.get("results") or [])}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []

    for cid, b_row in before_map.items():
        a_row = after_map.get(cid)
        if a_row is None:
            continue
        if b_row["ok"] and not a_row["ok"]:
            regressions.append(
                {
                    "id": cid,
                    "query": a_row["query"],
                    "expected_skill": a_row["expected_skill"],
                    "before_skill": b_row["actual_skill"],
                    "after_skill": a_row["actual_skill"],
                    "after_status": a_row["status"],
                }
            )
        elif not b_row["ok"] and a_row["ok"]:
            improvements.append(
                {
                    "id": cid,
                    "query": a_row["query"],
                    "expected_skill": a_row["expected_skill"],
                    "before_skill": b_row["actual_skill"],
                    "after_skill": a_row["actual_skill"],
                }
            )

    return {
        "before_accuracy": before.get("accuracy", 0.0),
        "after_accuracy": after.get("accuracy", 0.0),
        "accuracy_delta": round(float(after.get("accuracy", 0.0)) - float(before.get("accuracy", 0.0)), 4),
        "before_recall": before.get("recall", 0.0),
        "after_recall": after.get("recall", 0.0),
        "recall_delta": round(float(after.get("recall", 0.0)) - float(before.get("recall", 0.0)), 4),
        "before_abstain_accuracy": before.get("abstain_accuracy", 0.0),
        "after_abstain_accuracy": after.get("abstain_accuracy", 0.0),
        "regressions": regressions,
        "improvements": improvements,
        "regressed": len(regressions) > 0,
    }
