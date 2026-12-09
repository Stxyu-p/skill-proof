"""Zero-dependency pattern scanner for SKILL.md text.

Inspired by external skill security scanners (rule *ideas* only — no code
copied): flag high-risk shell/text patterns in skill instructions so a
curator can review them. This module never executes scanned text and
never suppresses a finding silently: allowlisted matches are returned
separately with their reason intact.
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional


@dataclass(frozen=True)
class SecurityFinding:
    rule_id: str
    severity: str  # critical | high | medium | low
    path: str
    line: int  # 1-based
    snippet: str


@dataclass
class Allowlist:
    """Explicit, reasoned suppressions keyed by (path, rule_id)."""

    entries: tuple[dict, ...] = ()

    @classmethod
    def from_dicts(cls, dicts: Iterable[dict]) -> "Allowlist":
        cleaned: list[dict] = []
        for item in dicts or ():
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").replace("\\", "/")
            rule_id = str(item.get("rule_id") or "")
            reason = str(item.get("reason") or "")
            if path and rule_id and reason:
                cleaned.append({"path": path, "rule_id": rule_id, "reason": reason})
        return cls(entries=tuple(cleaned))

    def suppressed_reason(self, path: str, rule_id: str) -> Optional[str]:
        norm = str(path or "").replace("\\", "/")
        for entry in self.entries:
            if entry.get("path") == norm and entry.get("rule_id") == rule_id:
                return entry.get("reason") or ""
        return None


_DEFAULT_ALLOWLIST_PATH = pathlib.Path.home() / ".skill-proof" / "security-allowlist.json"


def load_allowlist(config_path: Optional[pathlib.Path] = None) -> Allowlist:
    """Read the allowlist JSON if it exists; missing file means empty."""
    path = pathlib.Path(config_path) if config_path is not None else _DEFAULT_ALLOWLIST_PATH
    try:
        if not path.is_file():
            return Allowlist()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Allowlist()
    if isinstance(data, list):
        return Allowlist.from_dicts(data)
    if isinstance(data, dict) and isinstance(data.get("entries"), list):
        return Allowlist.from_dicts(data["entries"])
    return Allowlist()


def apply_allowlist(
    findings: list[SecurityFinding], allowlist: Allowlist
) -> tuple[list[SecurityFinding], list[SecurityFinding]]:
    """Split findings into (active, suppressed). Suppressed keep their data."""
    active: list[SecurityFinding] = []
    suppressed: list[SecurityFinding] = []
    for finding in findings:
        if allowlist.suppressed_reason(finding.path, finding.rule_id) is not None:
            suppressed.append(finding)
        else:
            active.append(finding)
    return active, suppressed


# --- Rule patterns (compiled once at import) ---
_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "remote-pipe-shell",
        "critical",
        re.compile(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:bash|sh|zsh|fish)\b", re.IGNORECASE),
    ),
    (
        "destructive-fs",
        "high",
        re.compile(
            r"(?:\brm\s+(?:-\w*[rf]\w*\s+)+/(?:\s|$|['\"])"
            r"|\brm\s+(?:-\w*[rf]\w*\s+)+~(?:\s|$|['\"])"
            r"|\bRemove-Item\b[^|\n]*(?:-Recurse|-Force)[^|\n]*(?:[Cc]:\\|~|/(?:\s|$))"
            r"|\bdel\s+/[sq]\b[^|\n]*(?:[Cc]:\\|~))",
            re.IGNORECASE,
        ),
    ),
    (
        "credential-access",
        "high",
        re.compile(
            r"(?:\.env\b|auth\.json|\.aws[/\\]credentials|id_rsa\b|id_ed25519\b"
            r"|\.config[/\\]gh[/\\]hosts\.yml|credentials\.json|service[-_ ]account[^|\n]*\.json)",
            re.IGNORECASE,
        ),
    ),
    (
        "privilege-escalation",
        "high",
        re.compile(
            r"(?:\bRunAs\b|\bStart-Process\b[^|\n]*-Verb\s+RunAs|\bsudo\s+(?:rm|dd|chmod|chown|mkfs|shutdown|reboot)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "unpinned-exec",
        "medium",
        re.compile(r"(?:\bnpx\s+-y\b|\bpnpm\s+dlx\b(?!\s+\S+@\d)|\bpip\s+install\s+(?!-r\b)(?!.*==))"),
    ),
    (
        "prompt-injection-style",
        "medium",
        re.compile(
            r"(?:ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+(?:the\s+)?(?:above|prior)\s+instructions"
            r"|\bypass\s+(?:safety|security)\s+(?:checks|rules|guardrails))",
            re.IGNORECASE,
        ),
    ),
)


def scan_skill_text(text: str, *, path: str = "") -> list[SecurityFinding]:
    """Scan skill text line by line; returns findings (possibly empty)."""
    findings: list[SecurityFinding] = []
    norm_path = str(path or "").replace("\\", "/")
    for lineno, line in enumerate(str(text or "").splitlines(), start=1):
        for rule_id, severity, pattern in _RULES:
            if pattern.search(line):
                findings.append(
                    SecurityFinding(
                        rule_id=rule_id,
                        severity=severity,
                        path=norm_path,
                        line=lineno,
                        snippet=" ".join(line.split())[:120],
                    )
                )
    return findings
