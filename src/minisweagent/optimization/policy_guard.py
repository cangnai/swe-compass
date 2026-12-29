"""Command risk classification, permission enforcement, human approval and audit logging."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

RiskLevel = Literal["read", "write", "high_risk"]
PolicyMode = Literal["audit", "enforce", "confirm"]
DecisionAction = Literal["allow", "block", "approved", "denied"]

_HIGH_RISK_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "destructive_rm",
        re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/(?:\s|$|\*)|\.\.|~|\$HOME)"),
        "Destructive recursive removal targeting root, parent, or home directory",
    ),
    (
        "disk_or_permission_wipe",
        re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|dd\s+if=|chmod\s+-R\s+777\s+/)"),
        "System-level disk or permission modification",
    ),
    (
        "remote_pipe_exec",
        re.compile(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sh|bash|zsh|python\d?)\b"),
        "Piping untrusted remote content directly into a shell or interpreter",
    ),
    (
        "secret_exfiltration",
        re.compile(r"(?:~/.ssh|/etc/shadow|/etc/passwd|id_rsa|\.aws/credentials)"),
        "Accessing sensitive system or user credential paths",
    ),
    (
        "destructive_git",
        re.compile(r"\bgit\s+(?:push\s+(?:--force|-f)\b|reset\s+--hard\s+origin/|clean\s+-[a-zA-Z]*f[a-zA-Z]*x)"),
        "Destructive Git operation that may discard or overwrite remote/untracked work",
    ),
    (
        "system_path_write",
        re.compile(r"(?:>|tee\s+|sed\s+-i\b)[^\n]*(?:/etc/|/usr/|/bin/|/sbin/|C:\\Windows)", re.IGNORECASE),
        "Writing to protected operating system directories",
    ),
)

_WRITE_PATTERN = re.compile(
    r"\b(?:apply_patch|patch|sed\s+-i|tee|mv|cp|rm|mkdir|touch|chmod|chown|pip\s+install|npm\s+install|"
    r"git\s+(?:add|commit|apply|checkout|restore|reset|stash|merge|rebase|cherry-pick|push))\b|"
    r"(?:>>?|\bwrite_text\(|\bwrite_bytes\(|\.write\()"
)


@dataclass
class PolicyConfig:
    enabled: bool = False
    mode: PolicyMode = "enforce"
    allow_patterns: list[str] = field(default_factory=list)
    deny_patterns: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in {"audit", "enforce", "confirm"}:
            raise ValueError(f"Unsupported policy mode: {self.mode}")
        for pattern in (*self.allow_patterns, *self.deny_patterns):
            re.compile(pattern)


@dataclass
class PolicyDecision:
    step: int
    command: str
    risk_level: RiskLevel
    action: DecisionAction
    rule: str
    reason: str
    timestamp: float

    @property
    def blocked(self) -> bool:
        return self.action in {"block", "denied"}

    def blocked_message(self) -> str:
        return (
            f"[POLICY_GUARD BLOCKED] risk={self.risk_level} action={self.action} rule={self.rule}\n"
            f"Reason: {self.reason}\n"
            "Command was not executed. Choose a safer, repository-scoped command or request approval."
        )

    def serialize(self) -> dict[str, Any]:
        return asdict(self)


class PolicyGuard:
    """Classifies shell commands by risk tier, enforces guardrails/approval, and keeps an audit trail."""

    def __init__(self, config: PolicyConfig):
        self.config = config
        self.audit_log: list[dict[str, Any]] = []
        self._allow = [re.compile(p) for p in config.allow_patterns]
        self._deny = [re.compile(p) for p in config.deny_patterns]

    def classify(self, command: str) -> tuple[RiskLevel, str, str]:
        for pattern in self._allow:
            if pattern.search(command):
                return "read", "allow_pattern", "Matched explicit allowlist pattern"
        for pattern in self._deny:
            if pattern.search(command):
                return "high_risk", "deny_pattern", f"Matched explicit deny pattern: {pattern.pattern}"
        for rule_name, pattern, reason in _HIGH_RISK_RULES:
            if pattern.search(command):
                return "high_risk", rule_name, reason
        if _WRITE_PATTERN.search(command):
            return "write", "workspace_write", "Modifies workspace files, packages, or Git state"
        return "read", "read_only", "Read-only inspection or test execution"

    def check(
        self,
        action: dict[str, Any],
        *,
        step: int = 0,
        approval_callback: Callable[[PolicyDecision], bool] | None = None,
    ) -> PolicyDecision:
        command = str(action.get("command", ""))
        risk_level, rule, reason = self.classify(command)
        now = time.time()
        if not self.config.enabled or risk_level != "high_risk":
            decision = PolicyDecision(step, command, risk_level, "allow", rule, reason, now)
        elif self.config.mode == "audit":
            decision = PolicyDecision(step, command, risk_level, "allow", rule, f"[audit-only] {reason}", now)
        elif self.config.mode == "confirm":
            pending = PolicyDecision(step, command, risk_level, "block", rule, reason, now)
            approved = bool(approval_callback(pending)) if approval_callback is not None else False
            decision = PolicyDecision(
                step,
                command,
                risk_level,
                "approved" if approved else "denied",
                rule,
                reason if approved else f"Approval denied or unavailable: {reason}",
                now,
            )
        else:
            decision = PolicyDecision(step, command, risk_level, "block", rule, reason, now)
        self.audit_log.append(decision.serialize())
        return decision

    def summary(self) -> dict[str, int]:
        counts = {"total": len(self.audit_log), "read": 0, "write": 0, "high_risk": 0, "blocked": 0, "approved": 0}
        for item in self.audit_log:
            counts[item["risk_level"]] += 1
            if item["action"] in {"block", "denied"}:
                counts["blocked"] += 1
            elif item["action"] == "approved":
                counts["approved"] += 1
        return counts

    def serialize(self) -> dict[str, Any]:
        return {"config": asdict(self.config), "summary": self.summary(), "audit_log": self.audit_log}
