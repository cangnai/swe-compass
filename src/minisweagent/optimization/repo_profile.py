"""Repository architecture & dependency profiler executed inside the task environment."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import zlib
from dataclasses import asdict, dataclass
from typing import Any

from minisweagent import Environment
from minisweagent.environments.local import LocalEnvironment

PROFILE_PREFIX = "REPO_PROFILE_METADATA "

_PROBE_SCRIPT = r"""
import json, os, re
from collections import Counter
from pathlib import Path

EXCLUDED = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist", ".next",
}
INFRA_FILES = {
    "Dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml",
    "compose.yaml", "Makefile", "alembic.ini", "schema.sql", ".env.example",
    "Procfile", "Jenkinsfile",
}
TEST_MARKERS = {"pytest.ini", "tox.ini", "noxfile.py", "conftest.py", "jest.config.js", "vitest.config.ts"}
MANIFEST_FILES = (
    "pyproject.toml", "requirements.txt", "setup.cfg", "setup.py",
    "package.json", "go.mod", "Cargo.toml", "pom.xml",
)

def parse_dependencies(root: Path, max_deps: int) -> tuple[list[str], list[str]]:
    manifests = []
    deps = []
    for name in MANIFEST_FILES:
        path = root / name
        if not path.is_file():
            continue
        manifests.append(name)
        text = path.read_text(encoding="utf-8", errors="replace")
        if name == "requirements.txt":
            for line in text.splitlines():
                line = line.split("#", 1)[0].strip()
                if line and not line.startswith("-"):
                    deps.append(re.split(r"[<>=!~;\s\[]", line, maxsplit=1)[0])
        elif name == "pyproject.toml":
            try:
                import tomllib
                data = tomllib.loads(text)
                for dep in data.get("project", {}).get("dependencies", []) or []:
                    deps.append(re.split(r"[<>=!~;\s\[]", str(dep), maxsplit=1)[0])
                poetry_deps = data.get("tool", {}).get("poetry", {}).get("dependencies", {}) or {}
                for k in poetry_deps:
                    if k.lower() != "python":
                        deps.append(str(k))
            except Exception:
                pass
        elif name == "package.json":
            try:
                data = json.loads(text)
                for section in ("dependencies", "devDependencies"):
                    for k in (data.get(section) or {}):
                        deps.append(str(k))
            except Exception:
                pass
        elif name == "go.mod":
            for m in re.finditer(r"^\s*([a-zA-Z0-9._/-]+)\s+v[\d.]+", text, re.M):
                deps.append(m.group(1))
    seen = []
    for d in deps:
        d = d.strip()
        if d and d not in seen:
            seen.append(d)
        if len(seen) >= max_deps:
            break
    return manifests, seen

def detect_services(root: Path) -> list[str]:
    services = []
    for name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        path = root / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        in_services = False
        for line in text.splitlines():
            if re.match(r"^services:\s*$", line):
                in_services = True
                continue
            if in_services:
                if line and not line.startswith((" ", "\t", "#")):
                    break
                m = re.match(r"^  ([a-zA-Z0-9_.-]+):\s*$", line)
                if m:
                    services.append(m.group(1))
    return services[:15]

def main(max_entries: int, max_deps: int) -> None:
    cwd = Path.cwd().resolve()
    root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)
    top_dirs, top_files, infra, tests = [], [], [], []
    for child in sorted(root.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
        if child.name in EXCLUDED or child.is_symlink():
            continue
        if child.is_dir():
            if len(top_dirs) < max_entries:
                top_dirs.append(child.name + "/")
            if child.name in {"tests", "test", "spec"}:
                tests.append(child.name + "/")
            if child.name in {"migrations", "db", "database", "services", "deploy", "k8s", "helm"}:
                infra.append(child.name + "/")
        else:
            if len(top_files) < max_entries:
                top_files.append(child.name)
            if child.name in INFRA_FILES:
                infra.append(child.name)
            if child.name in TEST_MARKERS:
                tests.append(child.name)
    lang_counts = Counter()
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED]
        for fname in filenames:
            scanned += 1
            ext = Path(fname).suffix.lower()
            if ext in {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".sql", ".yml", ".yaml"}:
                lang_counts[ext] += 1
            if scanned >= 3000:
                break
        if scanned >= 3000:
            break
    manifests, deps = parse_dependencies(root, max_deps)
    services = detect_services(root)
    payload = {
        "version": 1,
        "root": str(root),
        "top_dirs": top_dirs,
        "top_files": top_files,
        "languages": dict(lang_counts.most_common(6)),
        "manifests": manifests,
        "dependencies": deps,
        "infra": sorted(set(infra)),
        "services": services,
        "tests": sorted(set(tests)),
    }
    print("REPO_PROFILE_METADATA " + json.dumps(payload, ensure_ascii=False))

main(MAX_ENTRIES, MAX_DEPS)
"""


@dataclass
class RepoProfileConfig:
    enabled: bool = False
    python: str = "python"
    max_entries: int = 25
    max_deps: int = 20
    max_chars: int = 1800

    def __post_init__(self) -> None:
        if not self.python or self.max_entries < 1 or self.max_deps < 1 or self.max_chars < 256:
            raise ValueError("Invalid RepoProfileConfig limits")


class RepoProfile:
    """Collects a static, cache-friendly repository architecture & dependency summary once per task."""

    def __init__(self, config: RepoProfileConfig):
        self.config = config
        self.profile: dict[str, Any] = {}
        self.setup: dict[str, Any] = {}

    def collect(self, env: Environment) -> dict[str, Any]:
        if not self.config.enabled:
            return {}
        wrapped = env
        while hasattr(wrapped, "wrapped"):
            wrapped = wrapped.wrapped
        quote = subprocess.list2cmdline if os.name == "nt" and isinstance(wrapped, LocalEnvironment) else shlex.join
        script = _PROBE_SCRIPT.replace("MAX_ENTRIES", str(self.config.max_entries)).replace(
            "MAX_DEPS", str(self.config.max_deps)
        )
        encoded = base64.b64encode(zlib.compress(script.encode("utf-8"))).decode("ascii")
        runner = f"import base64,zlib; exec(zlib.decompress(base64.b64decode('{encoded}')).decode('utf-8'))"
        self.setup = env.execute({"command": quote([self.config.python, "-c", runner])})
        if self.setup.get("returncode") != 0 or self.setup.get("exception_info"):
            return {}
        for line in reversed(str(self.setup.get("output", "")).splitlines()):
            if line.startswith(PROFILE_PREFIX):
                try:
                    data = json.loads(line.removeprefix(PROFILE_PREFIX))
                except json.JSONDecodeError:
                    return {}
                if isinstance(data, dict) and data.get("version") == 1:
                    self.profile = data
                    return data
        return {}

    def prompt(self) -> str:
        if not self.config.enabled or not self.profile:
            return ""
        p = self.profile
        lines = ["<repository_profile>"]
        lines.append(f"Root: {p.get('root', '')}")
        if p.get("top_dirs"):
            lines.append("Top directories: " + ", ".join(p["top_dirs"]))
        if p.get("top_files"):
            lines.append("Top files: " + ", ".join(p["top_files"]))
        if p.get("languages"):
            langs = ", ".join(f"{ext}({cnt})" for ext, cnt in p["languages"].items())
            lines.append(f"Languages: {langs}")
        if p.get("manifests"):
            lines.append("Manifests: " + ", ".join(p["manifests"]))
        if p.get("dependencies"):
            lines.append("Key dependencies: " + ", ".join(p["dependencies"]))
        if p.get("services"):
            lines.append("Compose services: " + ", ".join(p["services"]))
        if p.get("infra"):
            lines.append("Infra & DB configs: " + ", ".join(p["infra"]))
        if p.get("tests"):
            lines.append("Test markers: " + ", ".join(p["tests"]))
        lines.append("</repository_profile>")
        text = "\n".join(lines)
        if len(text) > self.config.max_chars:
            text = text[: self.config.max_chars - 24] + "\n...</repository_profile>"
        return "\n" + text

    def serialize(self) -> dict[str, Any]:
        return {"config": asdict(self.config), "profile": self.profile, "setup": self.setup}
