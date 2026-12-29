"""Pre-submission verification gate: diff validation, Python AST syntax check and security scan."""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import subprocess
import zlib
from dataclasses import asdict, dataclass, field
from typing import Any

from minisweagent import Environment
from minisweagent.environments.local import LocalEnvironment

VERIFY_PREFIX = "VERIFY_GATE_METADATA "

_SECURITY_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "hardcoded_api_key",
        re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,})\b"),
        "Potential hardcoded API key or cloud access token",
    ),
    (
        "private_key_block",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        "Embedded private key material",
    ),
    (
        "shell_true",
        re.compile(r"\bsubprocess\.(?:run|Popen|call|check_call|check_output)\([^)]*shell\s*=\s*True"),
        "subprocess invocation with shell=True may allow command injection",
    ),
    (
        "unsafe_eval_exec",
        re.compile(r"(?<![.\w])(?:eval|exec)\s*\("),
        "Dynamic eval()/exec() call introduced in patch",
    ),
    (
        "unsafe_yaml_load",
        re.compile(r"\byaml\.load\s*\((?![^)]*Loader\s*=\s*(?:yaml\.)?SafeLoader)[^)]*\)"),
        "Unsafe yaml.load() without SafeLoader",
    ),
)

_SYNTAX_AND_DIFF_SCRIPT = r"""
import ast, json, shutil, subprocess
from pathlib import Path

def run(args):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")

def main(check_syntax: bool, run_linter: bool):
    in_git = run(["git", "rev-parse", "--is-inside-work-tree"]).returncode == 0
    if not in_git:
        print("VERIFY_GATE_METADATA " + json.dumps({"in_git": False, "changed_files": [], "syntax_errors": [], "lint_errors": [], "diff": ""}))
        return
    unstaged = run(["git", "diff", "--name-only"]).stdout.splitlines()
    staged = run(["git", "diff", "--cached", "--name-only"]).stdout.splitlines()
    changed = sorted({p.strip() for p in (*unstaged, *staged) if p.strip()})
    diff_text = run(["git", "diff"]).stdout
    if not diff_text.strip():
        diff_text = run(["git", "diff", "--cached"]).stdout
    syntax_errors = []
    py_files = []
    for rel in changed:
        path = Path(rel)
        if path.suffix == ".py" and path.is_file():
            py_files.append(rel)
            if check_syntax:
                try:
                    ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
                except SyntaxError as exc:
                    syntax_errors.append({"file": rel, "line": exc.lineno, "message": exc.msg})
    lint_errors = []
    if run_linter and py_files and shutil.which("ruff"):
        res = run(["ruff", "check", "--quiet", *py_files])
        if res.returncode != 0:
            lint_errors = [line for line in res.stdout.splitlines()[:20] if line.strip()]
    payload = {
        "in_git": True,
        "changed_files": changed,
        "syntax_errors": syntax_errors,
        "lint_errors": lint_errors,
        "diff": diff_text[:200000],
    }
    print("VERIFY_GATE_METADATA " + json.dumps(payload, ensure_ascii=False))

main(CHECK_SYNTAX, RUN_LINTER)
"""


def is_valid_unified_diff(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    has_git_header = bool(re.search(r"^diff --git \S+ \S+", stripped, re.M))
    has_file_headers = bool(re.search(r"^--- ", stripped, re.M) and re.search(r"^\+\+\+ ", stripped, re.M))
    has_hunk = bool(re.search(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", stripped, re.M))
    return has_hunk and (has_git_header or has_file_headers)


def scan_diff_security(diff_text: str, *, ignore_test_files: bool = True) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    current_file = ""
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            continue
        if raw_line.startswith("+++ "):
            current_file = raw_line[4:].strip()
            continue
        if not raw_line.startswith("+") or raw_line.startswith("+++"):
            continue
        if ignore_test_files and re.search(r"(?:^|/)(?:tests?|test_[^/]+|[^/]+_test\.py)(?:/|$)", current_file):
            continue
        added = raw_line[1:]
        for rule_name, pattern, message in _SECURITY_RULES:
            if pattern.search(added):
                findings.append(
                    {"file": current_file or "<patch>", "rule": rule_name, "message": message, "line": added[:160]}
                )
    return findings[:20]


@dataclass
class VerificationConfig:
    enabled: bool = False
    python: str = "python"
    require_valid_diff: bool = False
    check_python_syntax: bool = True
    run_security_scan: bool = True
    run_linter: bool = False
    ignore_test_files_in_security: bool = True
    max_gate_blocks: int = 2

    def __post_init__(self) -> None:
        if not self.python or self.max_gate_blocks < 0:
            raise ValueError("Invalid VerificationConfig settings")


@dataclass
class VerificationReport:
    passed: bool
    bypassed: bool
    checks: dict[str, str]
    failures: list[dict[str, Any]] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)

    def feedback_message(self) -> str:
        lines = [
            "[VERIFICATION_GATE BLOCKED SUBMISSION] Pre-submission verification failed.",
            "Fix the following issues before calling COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT again:",
        ]
        for idx, item in enumerate(self.failures, start=1):
            lines.append(f"{idx}. [{item.get('check')}] {item.get('detail')}")
        return "\n".join(lines)

    def serialize(self) -> dict[str, Any]:
        return asdict(self)


class VerificationGate:
    """Runs diff, syntax, lint, and lightweight security checks before allowing final submission."""

    def __init__(self, config: VerificationConfig):
        self.config = config
        self.blocks = 0
        self.history: list[dict[str, Any]] = []

    def _inspect_env(self, env: Environment) -> dict[str, Any]:
        wrapped = env
        while hasattr(wrapped, "wrapped"):
            wrapped = wrapped.wrapped
        quote = subprocess.list2cmdline if os.name == "nt" and isinstance(wrapped, LocalEnvironment) else shlex.join
        script = _SYNTAX_AND_DIFF_SCRIPT.replace("CHECK_SYNTAX", repr(self.config.check_python_syntax)).replace(
            "RUN_LINTER", repr(self.config.run_linter)
        )
        encoded = base64.b64encode(zlib.compress(script.encode("utf-8"))).decode("ascii")
        runner = f"import base64,zlib; exec(zlib.decompress(base64.b64decode('{encoded}')).decode('utf-8'))"
        res = env.execute({"command": quote([self.config.python, "-c", runner])})
        if res.get("returncode") != 0 or res.get("exception_info"):
            return {}
        for line in reversed(str(res.get("output", "")).splitlines()):
            if line.startswith(VERIFY_PREFIX):
                try:
                    data = json.loads(line.removeprefix(VERIFY_PREFIX))
                except json.JSONDecodeError:
                    return {}
                if isinstance(data, dict):
                    return data
        return {}

    def verify(self, env: Environment, *, submission: str = "") -> VerificationReport:
        checks: dict[str, str] = {}
        failures: list[dict[str, Any]] = []

        if self.config.require_valid_diff:
            if is_valid_unified_diff(submission):
                checks["diff_format"] = "passed"
            else:
                checks["diff_format"] = "failed"
                failures.append(
                    {
                        "check": "diff_format",
                        "detail": "Submission is not a valid non-empty unified diff (expected diff/---/+++ and @@ hunks).",
                    }
                )

        env_info: dict[str, Any] = {}
        if self.config.check_python_syntax or self.config.run_security_scan or self.config.run_linter:
            env_info = self._inspect_env(env)

        changed_files = env_info.get("changed_files", [])
        if self.config.check_python_syntax:
            if not env_info.get("in_git"):
                checks["python_syntax"] = "skipped_not_git"
            elif env_info.get("syntax_errors"):
                checks["python_syntax"] = "failed"
                for err in env_info["syntax_errors"]:
                    failures.append(
                        {
                            "check": "python_syntax",
                            "detail": f"{err['file']}:{err['line']} SyntaxError: {err['message']}",
                        }
                    )
            else:
                checks["python_syntax"] = "passed"

        if self.config.run_linter:
            if not env_info.get("in_git"):
                checks["linter"] = "skipped_not_git"
            elif env_info.get("lint_errors"):
                checks["linter"] = "failed"
                for line in env_info["lint_errors"]:
                    failures.append({"check": "linter", "detail": line})
            else:
                checks["linter"] = "passed"

        if self.config.run_security_scan:
            diff_source = env_info.get("diff") or (submission if is_valid_unified_diff(submission) else "")
            if not diff_source:
                checks["security_scan"] = "skipped_no_diff"
            else:
                findings = scan_diff_security(
                    diff_source, ignore_test_files=self.config.ignore_test_files_in_security
                )
                if findings:
                    checks["security_scan"] = "failed"
                    for f in findings:
                        failures.append(
                            {
                                "check": "security_scan",
                                "detail": f"{f['file']} ({f['rule']}): {f['message']} -> {f['line']}",
                            }
                        )
                else:
                    checks["security_scan"] = "passed"

        passed = not failures
        bypassed = False
        if not passed:
            if self.blocks < self.config.max_gate_blocks:
                self.blocks += 1
            else:
                bypassed = True

        report = VerificationReport(
            passed=passed,
            bypassed=bypassed,
            checks=checks,
            failures=failures,
            changed_files=changed_files,
        )
        self.history.append(report.serialize())
        return report

    def serialize(self) -> dict[str, Any]:
        return {"config": asdict(self.config), "blocks": self.blocks, "history": self.history}
