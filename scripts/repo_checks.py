"""Quality gates shared by the Git hooks (.githooks/) and CI.

Every gate lives here once, so a commit is held to the same rules on a
laptop and on GitHub. Standard library only, apart from the tools each
gate runs (ruff, mypy, pytest, pip-audit), which are dev dependencies.

Usage: python scripts/repo_checks.py <command> [options]

Hook entry points:
  pre-commit          staged changes: blocked terms and paths, secrets, lint
  commit-msg FILE     the commit message: blocked terms and trailers
  pre-push            the full gate (see PUSH_GATES), then a desktop
                      notification with the result

Individual gates:
  terms               blocked terms in files, history, or text on stdin
  secrets             likely credentials, and files that should never be committed
  lint                ruff check, including debugger calls and stray print(),
                      and ruff format --check
  typecheck           mypy
  build               dependency consistency, byte-compilation, app import,
                      single migration head
  docs                documentation agrees with the code
  audit               pip-audit, with the accepted-advisory list below
  tests               pytest against the test database, then the coverage
                      floor (fail_under in pyproject.toml)

Utilities:
  notify TITLE MSG    desktop notification (Windows, macOS, Linux)
  hash-term WORD      digest to add to the blocked-term lists
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
ZERO_SHA = "0" * 40


# --------------------------------------------------------------------------- findings


@dataclass
class Finding:
    where: str
    message: str


def report(gate: str, findings: list[Finding]) -> bool:
    if not findings:
        print(f"[ok]   {gate}")
        return True
    print(f"[FAIL] {gate}")
    for f in findings:
        print(f"         {f.where}: {f.message}")
    return False


# --------------------------------------------------------------------------- git content


@dataclass
class Blob:
    path: str
    data: bytes

    @property
    def is_binary(self) -> bool:
        return b"\0" in self.data[:8000]

    def lines(self) -> Iterator[tuple[int, str]]:
        text = self.data.decode("utf-8", "replace")
        yield from enumerate(text.splitlines(), start=1)


def git(*args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, input=stdin, capture_output=True, check=True).stdout


def read_blobs(entries: list[tuple[str, str]]) -> Iterator[Blob]:
    """(path, object id) pairs to Blobs, with one `git cat-file` process."""
    if not entries:
        return
    out = git("cat-file", "--batch", stdin="".join(f"{oid}\n" for _, oid in entries).encode())
    pos = 0
    for path, _ in entries:
        header_end = out.index(b"\n", pos)
        size = int(out[pos:header_end].split()[2])
        start = header_end + 1
        yield Blob(path, out[start : start + size])
        pos = start + size + 1


def staged_blobs() -> Iterator[Blob]:
    """Added, copied, modified or renamed files as they are in the index."""
    fields = git("diff", "--cached", "--raw", "-z", "--no-abbrev", "--diff-filter=ACMR").split(b"\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(fields) - 1:
        meta = fields[i].decode()
        i += 1
        new_oid, status = meta.split()[3], meta.split()[4]
        if status[0] in "RC":
            i += 1  # source path
        path = fields[i].decode("utf-8", "replace")
        i += 1
        if new_oid != ZERO_SHA:  # a submodule or symlink edge case: nothing to read
            entries.append((path, new_oid))
    yield from read_blobs(entries)


def tree_blobs(rev: str) -> Iterator[Blob]:
    entries: list[tuple[str, str]] = []
    for item in git("ls-tree", "-r", "-z", rev).split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        if kind == "blob" and mode != "120000":
            entries.append((path.decode("utf-8", "replace"), oid))
    yield from read_blobs(entries)


def worktree_blobs() -> Iterator[Blob]:
    """Tracked and untracked files on disk, minus anything Git ignores."""
    for raw in git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8", "replace")
        file = ROOT / path
        if file.is_file() and not file.is_symlink():
            yield Blob(path, file.read_bytes())


def select_blobs(args: argparse.Namespace) -> list[Blob]:
    if args.staged:
        return list(staged_blobs())
    if args.worktree:
        return list(worktree_blobs())
    return list(tree_blobs(args.rev))


# --------------------------------------------------------------------------- blocked terms
#
# Names of third-party tools must not appear anywhere in this repository:
# file contents, file paths, commit messages, author identities, branch
# names, pull requests or repository metadata. The terms are stored as
# SHA-256 digests so this file does not itself contain them. Text is
# lowercased and split into runs of letters and digits before matching.
# Add a term with: python scripts/repo_checks.py hash-term <word>

# Matched only as a whole word, because they are short enough to occur
# inside ordinary words.
_WORD_DIGESTS = frozenset(
    {
        "32e83e92d45d71f69dcf9d214688f0375542108631b45d344e5df2eb91c11566",
        "487b91042c7cf27a19e23ea8699f5f354b1a0c3af9e418138dc6150d830f970d",
        "de2187af3fb011708ca4ff6d21e4845236d6a6d25e7e90531b26a7923d16c73f",
        "053ea4804ef1bb33d4a3d6fb024a614b6d257cebc2bc7cd915da9c9522f37ffc",
        "c46a930815e01956b23cc75677837827d713d6042ca1f0b7f0d706cb70b4a405",
        "5d72436256ada53828b51895a94bb8489e9f1ac4fe937a8024ef1594e7045ff6",
        "57de4cf40144bdf7d00010f2f5557a7d642c2b9705309bfade167dd313e2ca93",
    }
)

# Matched anywhere inside a word (so identifiers such as fooBarTool are
# caught too), as (length, digest).
_SUBSTRING_DIGESTS = frozenset(
    {
        (6, "c857d09db23e6822e3600bc06ad8d58f92ed62bc8efd81c753f77048662cb97d"),
        (9, "c70eca6b0f88f44d81a41311647e50fda1ac454ec04ffd442b0eb4743a993131"),
        (6, "7d3194f79e645c42e4396dda38be04766810ec6a00d00aced3ffc2a0a1f1a9ef"),
        (7, "60965168ce762e949600281ba6d01fee136e5b6e8257b1f216f9025ed324474c"),
        (7, "3ea125d0bff386e6754b3782b300016fc79a9cf8f8669c0a5c3db64467ddb681"),
    }
)
_SUBSTRING_LENGTHS = sorted({length for length, _ in _SUBSTRING_DIGESTS})

# Not names, but just as unwanted: co-author trailers (this repository has
# one author) and the robot emoji that generated-content footers use.
_BLOCKED_PATTERNS = [
    (re.compile(r"(?im)^\s*co-authored-by\s*:"), "co-author trailer"),
    (re.compile("\U0001f916"), "robot emoji"),
]

_TOKEN = re.compile(r"[a-z0-9]+")
_token_cache: dict[str, bool] = {}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _token_blocked(token: str) -> bool:
    cached = _token_cache.get(token)
    if cached is not None:
        return cached
    blocked = _digest(token) in _WORD_DIGESTS or any(
        (length, _digest(token[i : i + length])) in _SUBSTRING_DIGESTS
        for length in _SUBSTRING_LENGTHS
        for i in range(len(token) - length + 1)
    )
    _token_cache[token] = blocked
    return blocked


def blocked_term_reason(text: str) -> str | None:
    if any(_token_blocked(t) for t in _TOKEN.findall(text.lower())):
        return "blocked term"
    for pattern, reason in _BLOCKED_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def scan_text_for_terms(label: str, text: str) -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        reason = blocked_term_reason(line)
        if reason:
            findings.append(Finding(f"{label}:{number}", reason))
    return findings


def scan_blobs_for_terms(blobs: Iterable[Blob]) -> list[Finding]:
    findings: list[Finding] = []
    for blob in blobs:
        reason = blocked_term_reason(blob.path)
        if reason:
            findings.append(Finding(blob.path, f"{reason} in the file path"))
        if not blob.is_binary:
            findings += [Finding(f"{blob.path}:{n}", r) for n, line in blob.lines() if (r := blocked_term_reason(line))]
    return findings


def scan_history_for_terms(rev_args: list[str]) -> list[Finding]:
    """Messages and author/committer identities of every commit in range."""
    out = git("log", "--format=%H%x00%an <%ae>%x00%cn <%ce>%x00%B%x1e", *rev_args)
    findings: list[Finding] = []
    for record in out.decode("utf-8", "replace").split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, author, committer, message = record.split("\0", 3)
        for field, text in (("author", author), ("committer", committer)):
            reason = blocked_term_reason(text)
            if reason:
                findings.append(Finding(f"commit {sha[:10]} {field}", reason))
        findings += scan_text_for_terms(f"commit {sha[:10]} message", message)
    return findings


def commit_message_body(text: str) -> str:
    """What Git will store: no comment lines, nothing below the scissors line."""
    kept = []
    for line in text.splitlines():
        if line.startswith("# ------------------------ >8 ------------------------"):
            break
        if not line.startswith("#"):
            kept.append(line)
    return "\n".join(kept)


def cmd_terms(args: argparse.Namespace) -> bool:
    findings: list[Finding] = []
    if args.message:
        text = Path(args.message).read_text(encoding="utf-8", errors="replace")
        findings += scan_text_for_terms("commit message", commit_message_body(text))
    if args.stdin:
        findings += scan_text_for_terms(args.stdin, sys.stdin.read())
    if args.history:
        findings += scan_history_for_terms(args.history.split())
    if args.staged or args.worktree or args.rev:
        findings += scan_blobs_for_terms(select_blobs(args))
    return report("blocked terms", findings)


# --------------------------------------------------------------------------- secrets

_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN[ A-Z]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key id"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b"), "GitHub token"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "Slack token"),
    (re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}\b"), "Stripe live key"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{32,}\b"), "API secret key"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "Google API key"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}"), "JSON Web Token"),
    (re.compile(r"://[^/\s:@'\"]+:([^@\s'\"]{6,})@"), "credentials in a URL"),
]

# A variable whose name says it holds a secret, given a quoted literal
# (name = "value", "name": "value") or a whole env-file line (NAME=value).
# Type annotations such as `credentials: SomeType` are not values, so the
# value must be quoted or fill the rest of an env-style line. Only a value
# that looks random is reported, so placeholders and short test passwords
# pass.
_SECRET_NAME = r"\b[a-z0-9_]*(?:secret|token|passw(?:or)?d|api_?key|private_?key|credential)[a-z0-9_]*\b"  # noqa: S105 (a detection pattern, not a secret)
_SECRET_VALUE = r"([A-Za-z0-9+/=_\-.~!@#$%^&*]{20,})"  # noqa: S105 (a detection pattern, not a secret)
_SECRET_ASSIGNMENT = re.compile(
    rf"""(?ix)
    {_SECRET_NAME} ["']? \s*[:=]\s* ["'] {_SECRET_VALUE} ["']
    | ^\s*(?:export\s+)? {_SECRET_NAME} \s*=\s* {_SECRET_VALUE} \s*$
    """
)
_PLACEHOLDER = re.compile(r"(?i)changeme|example|placeholder|dummy|sample|fake|test|xxxx|your[-_]|<|\$\{")
# Values that are fine in URLs: the local development and CI databases.
_ALLOWED_URL_PASSWORDS = {"changeme", "ci-only", "p"}
_ALLOW_MARKER = "pragma: allowlist secret"

_BLOCKED_FILE = re.compile(
    r"""(?ix)
    (?:^|/)(?:\.env(?:\.(?!example$)[^/]+)?|id_(?:rsa|dsa|ecdsa|ed25519)|\.netrc|\.pypirc)$
    | \.(?:pem|key|p12|pfx|jks|keystore)$
    """
)


def _entropy(value: str) -> float:
    counts = {c: value.count(c) for c in set(value)}
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def secret_reasons(line: str) -> list[str]:
    if _ALLOW_MARKER in line:
        return []
    reasons = []
    for pattern, reason in _SECRET_PATTERNS:
        match = pattern.search(line)
        if not match:
            continue
        if reason == "credentials in a URL" and match.group(1) in _ALLOWED_URL_PASSWORDS:
            continue
        reasons.append(reason)
    for match in _SECRET_ASSIGNMENT.finditer(line):
        value = match.group(1) or match.group(2)
        if not _PLACEHOLDER.search(value) and _entropy(value) >= 4.0:
            reasons.append("high-entropy value assigned to a secret-named variable")
    return reasons


def scan_blobs_for_secrets(blobs: Iterable[Blob]) -> list[Finding]:
    findings: list[Finding] = []
    for blob in blobs:
        if _BLOCKED_FILE.search(blob.path):
            findings.append(Finding(blob.path, "this kind of file holds credentials and must not be committed"))
            continue
        if blob.is_binary:
            continue
        for number, line in blob.lines():
            for reason in secret_reasons(line):
                findings.append(Finding(f"{blob.path}:{number}", reason))
    return findings


def cmd_secrets(args: argparse.Namespace) -> bool:
    return report("secrets", scan_blobs_for_secrets(select_blobs(args)))


# --------------------------------------------------------------------------- tool-based gates


def run_tool(gate: str, command: list[str], env: dict[str, str] | None = None) -> bool:
    """Run a command from the project root, showing its output only on failure."""
    proc = subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if proc.returncode == 0:
        print(f"[ok]   {gate}")
        return True
    print(f"[FAIL] {gate}")
    output = (proc.stdout + proc.stderr).strip().splitlines()
    for line in output[-60:]:
        print(f"         {line}")
    return False


def cmd_lint(_: argparse.Namespace) -> bool:
    # Both run even when the first fails, so one pass lists everything to fix.
    ok = run_tool("lint (ruff)", [sys.executable, "-m", "ruff", "check", "."])
    ok &= run_tool("format (ruff)", [sys.executable, "-m", "ruff", "format", "--check", "."])
    return ok


def cmd_typecheck(_: argparse.Namespace) -> bool:
    return run_tool("typecheck (mypy)", [sys.executable, "-m", "mypy"])


def cmd_build(_: argparse.Namespace) -> bool:
    """The application builds and starts: there is no wheel to build,
    because it runs from a clone, so "builds" means its installed
    dependencies are consistent, every module compiles, the app imports,
    and the migrations form one line of history."""
    ok = run_tool("build: installed dependencies are consistent", [sys.executable, "-m", "pip", "check"])
    ok &= run_tool(
        "build: every module compiles",
        [sys.executable, "-m", "compileall", "-q", "src", "alembic", "scripts", "tests"],
    )
    ok &= run_tool("build: the app imports", [sys.executable, "-c", "import src.main"])
    heads = subprocess.run([sys.executable, "-m", "alembic", "heads"], cwd=ROOT, capture_output=True, text=True)
    head_lines = [line for line in heads.stdout.splitlines() if line.strip()]
    ok &= report(
        "build: migrations have a single head",
        []
        if heads.returncode == 0 and len(head_lines) == 1
        else [Finding("alembic heads", heads.stderr.strip() or f"{len(head_lines)} heads: {head_lines}")],
    )
    return ok


# Advisories accepted after review. Add one only when the vulnerable code
# path is unreachable or no fixed release exists yet, with the reason and
# a date to revisit, for example:
#   "GHSA-xxxx-xxxx-xxxx",  # not reachable: we never call X. Revisit 2027-01-01.
ACCEPTED_ADVISORIES: list[str] = []


def cmd_audit(_: argparse.Namespace) -> bool:
    # --skip-editable: the project itself is installed in editable mode and
    # is not on PyPI, so there is no advisory data for it. --strict is not
    # used because it would turn that skip into a failure.
    command = [sys.executable, "-m", "pip_audit", "--skip-editable", "--progress-spinner", "off"]
    for advisory in ACCEPTED_ADVISORIES:
        command += ["--ignore-vuln", advisory]
    return run_tool("dependency audit (pip-audit)", command)


def _test_database_address() -> tuple[str, int]:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        env_file = ROOT / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip().upper() == "TEST_DATABASE_URL":
                    url = value.strip()
    parts = urlsplit(url)
    return parts.hostname or "127.0.0.1", parts.port or 5432


def cmd_tests(_: argparse.Namespace) -> bool:
    host, port = _test_database_address()
    try:
        with socket.create_connection((host, port), timeout=3):
            pass
    except OSError:
        return report(
            "tests (pytest)",
            [Finding(f"{host}:{port}", "the test database is not reachable. Start it with: docker compose up -d db")],
        )
    # Coverage is measured during the run but judged afterwards, as its own
    # line. --cov-report= keeps the per-file table out of pytest's output,
    # so a test failure is not pushed off the end of what run_tool shows.
    # --cov-fail-under=0 stops pytest-cov failing the run itself, because
    # the floor is checked once, below.
    ok = run_tool(
        "tests (pytest)",
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "--cov",
            "--cov-report=",
            "--cov-fail-under=0",
        ],
    )
    if not ok:
        return False  # coverage of a failing run means nothing
    return _coverage_floor()


_COVERAGE_TOTAL = re.compile(r"^TOTAL\b.*?(\d+(?:\.\d+)?)%\s*$", re.MULTILINE)


def _coverage_floor() -> bool:
    """Checks the data the test run left against fail_under in
    pyproject.toml. The per-file table (lines and branches not run) is
    shown only when the floor is not met. A pass shows just the total."""
    proc = subprocess.run(
        [sys.executable, "-m", "coverage", "report"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    total = _COVERAGE_TOTAL.search(proc.stdout)
    if proc.returncode == 0:
        print(f"[ok]   coverage floor (total {total.group(1) if total else '?'}%)")
        return True
    print("[FAIL] coverage floor (fail_under in pyproject.toml)")
    for line in (proc.stdout + proc.stderr).strip().splitlines()[-60:]:
        print(f"         {line}")
    return False


# --------------------------------------------------------------------------- docs

# Documents that README.md or docs/ name as planned but not yet written.
PLANNED_DOCS = {"docs/security.md"}

_BACKTICKED = re.compile(r"`([^`\s]+)`")
_MD_LINK = re.compile(r"\]\(([^)\s]+)\)")
_ROUTE = re.compile(r"`(GET|POST|PUT|PATCH|DELETE) (/[^`\s]*)`")
_ADR_REF = re.compile(r"\bADR (\d{4})\b")


def _top_level_dirs() -> set[str]:
    return {p.split("/", 1)[0] for p in git("ls-files").decode().splitlines() if "/" in p}


def _doc_files() -> list[Path]:
    return [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def _normalize_route(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.rstrip("/") or "/")


def cmd_docs(_: argparse.Namespace) -> bool:
    """Checks that fail when code changes and the docs do not:
    every setting is in .env.example (and nothing else is), every API
    route appears in the README or the requirements, every repository
    path and ADR the docs name exists."""
    # Imported here, not at the top, because the other gates must run even
    # when the app cannot be imported (the build gate reports that).
    sys.path.insert(0, str(ROOT))
    from src.config import Settings
    from src.main import app

    findings: list[Finding] = []

    # 1. Settings and .env.example describe the same variables.
    example = ROOT / ".env.example"
    example_keys = {
        line.split("=", 1)[0].strip().upper()
        for line in example.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    setting_keys = {name.upper() for name in Settings.model_fields}
    for key in sorted(setting_keys - example_keys):
        findings.append(Finding(".env.example", f"{key} is a setting in src/config.py but is not documented here"))
    for key in sorted(example_keys - setting_keys):
        findings.append(Finding(".env.example", f"{key} is documented here but src/config.py does not read it"))

    # 2. Every route is documented.
    doc_text = {path: path.read_text(encoding="utf-8") for path in _doc_files()}
    documented = {
        (method, _normalize_route(path)) for text in doc_text.values() for method, path in _ROUTE.findall(text)
    }
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", "")
        if not methods or not getattr(route, "include_in_schema", False):
            continue
        for method in sorted(methods - {"HEAD", "OPTIONS"}):
            if (method, _normalize_route(path)) not in documented:
                findings.append(
                    Finding("README.md / docs/requirements.md", f"`{method} {path}` is served but not documented")
                )

    # 3. Paths and ADRs the docs refer to exist.
    top = _top_level_dirs()
    adr_numbers = {p.name[:4] for p in (ROOT / "docs" / "adr").glob("[0-9][0-9][0-9][0-9]-*.md")}
    for doc, text in doc_text.items():
        label = doc.relative_to(ROOT).as_posix()
        for ref in _BACKTICKED.findall(text):
            ref = ref.rstrip(".,:;")
            if ref.split("/", 1)[0] in top and "/" in ref and ref not in PLANNED_DOCS:
                if not (ROOT / ref.split("#", 1)[0]).exists():
                    findings.append(Finding(label, f"`{ref}` does not exist"))
        for link in _MD_LINK.findall(text):
            if "://" in link or link.startswith(("#", "mailto:")):
                continue
            target = (doc.parent / link.split("#", 1)[0]).resolve()
            if target.is_relative_to(ROOT) and not target.exists():
                findings.append(Finding(label, f"link target {link} does not exist"))
        for number in _ADR_REF.findall(text):
            if number not in adr_numbers:
                findings.append(Finding(label, f"ADR {number} does not exist in docs/adr/"))

    return report("docs in sync with code", findings)


# --------------------------------------------------------------------------- notification

_WINDOWS_TOAST = """
Add-Type -AssemblyName System.Windows.Forms
$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::$env:NOTIFY_ICON
$icon.Visible = $true
$icon.ShowBalloonTip(10000, $env:NOTIFY_TITLE, $env:NOTIFY_MESSAGE, 'None')
Start-Sleep -Seconds 10
$icon.Dispose()
"""


def notify(title: str, message: str, failed: bool = False) -> None:
    """Best effort and non-blocking: a missing notifier never fails a gate.
    Title and message travel as environment variables or argv, never
    spliced into a script, so their text cannot run as code."""
    print("\a", end="", flush=True)  # terminal bell as a fallback
    try:
        if sys.platform == "win32":
            env = {
                **os.environ,
                "NOTIFY_TITLE": title,
                "NOTIFY_MESSAGE": message,
                "NOTIFY_ICON": "Error" if failed else "Information",
            }
            subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    _WINDOWS_TOAST,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                # Detached so the hook can exit while the balloon stays up.
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        elif sys.platform == "darwin":
            subprocess.Popen(
                [
                    "osascript",
                    "-e",
                    "on run argv",
                    "-e",
                    "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e",
                    "end run",
                    title,
                    message,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def cmd_notify(args: argparse.Namespace) -> bool:
    notify(args.title, args.message, failed=args.failed)
    return True


# --------------------------------------------------------------------------- hook entry points


def _blob_args(**kwargs: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "staged": False,
        "worktree": False,
        "rev": None,
        "message": None,
        "stdin": None,
        "history": None,
    }
    return argparse.Namespace(**{**defaults, **kwargs})


def lint_blobs(blobs: Iterable[Blob]) -> list[Finding]:
    """Ruff on the given content rather than the files on disk, so the
    pre-commit hook judges exactly what is being committed."""
    findings: list[Finding] = []
    for blob in blobs:
        if not blob.path.endswith(".py"):
            continue
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--output-format", "concise", "--stdin-filename", blob.path, "-"],
            cwd=ROOT,
            input=blob.data,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            for line in proc.stdout.decode("utf-8", "replace").splitlines():
                if (
                    line.strip()
                    and "fix" not in line.split(":", 1)[0]
                    and "fix available" not in line
                    and not line.startswith(("Found ", "[*]", "No fixes"))
                ):
                    findings.append(Finding(blob.path, line.strip()))
        # Content on stdin skips the format exclude list (alembic/versions)
        # unless --force-exclude is given. Exit 1 means "would reformat".
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "format", "--check", "--force-exclude", "--stdin-filename", blob.path, "-"],
            cwd=ROOT,
            input=blob.data,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 1:
            findings.append(Finding(blob.path, f"not formatted. Run `ruff format {blob.path}`, then stage it again"))
        elif proc.returncode != 0:
            error = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            findings.append(Finding(blob.path, f"ruff format failed: {error[0] if error else proc.returncode}"))
    return findings


def cmd_pre_commit(_: argparse.Namespace) -> bool:
    staged = list(staged_blobs())
    ok = report("blocked terms", scan_blobs_for_terms(staged))
    ok &= report("secrets", scan_blobs_for_secrets(staged))
    ok &= report("lint (ruff, staged content)", lint_blobs(staged))
    if not ok:
        print("\nCommit blocked. Fix the findings above, then stage and commit again.")
    return ok


def cmd_commit_msg(args: argparse.Namespace) -> bool:
    ok = cmd_terms(_blob_args(message=args.file))
    if not ok:
        print("\nCommit blocked by its message. Your message was kept in .git/COMMIT_EDITMSG.")
    return ok


def _pushed_ranges(stdin_text: str) -> tuple[list[list[str]], list[str], list[str]]:
    """From pre-push stdin: rev-list arguments per pushed ref, the
    remote ref names, and the local commits being pushed."""
    ranges, refs, tips = [], [], []
    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        _local_ref, local_sha, remote_ref, remote_sha = parts
        refs.append(remote_ref)
        if local_sha == ZERO_SHA:
            continue  # deleting a remote ref pushes no content
        tips.append(local_sha)
        if remote_sha == ZERO_SHA:
            ranges.append([local_sha, "--not", "--remotes"])
        else:
            ranges.append([f"{remote_sha}..{local_sha}"])
    return ranges, refs, tips


# Every gate CI runs, in the order a failure is cheapest to find.
PUSH_GATES: list[tuple[str, Callable[[argparse.Namespace], bool]]] = [
    ("lint", cmd_lint),
    ("typecheck", cmd_typecheck),
    ("build", cmd_build),
    ("docs", cmd_docs),
    ("audit", cmd_audit),
    ("tests", cmd_tests),
]


def cmd_pre_push(_: argparse.Namespace) -> bool:
    started = time.monotonic()
    ranges, refs, tips = _pushed_ranges(sys.stdin.read())

    findings: list[Finding] = []
    for rev_args in ranges:
        findings += scan_history_for_terms(rev_args)
    for ref in refs:
        if blocked_term_reason(ref):
            findings.append(Finding(ref, "blocked term in the branch or tag name"))
    ok = report("blocked terms (pushed commits and refs)", findings)
    for tip in tips:
        blobs = list(tree_blobs(tip))
        ok &= report(f"blocked terms ({tip[:10]} tree)", scan_blobs_for_terms(blobs))
        ok &= report(f"secrets ({tip[:10]} tree)", scan_blobs_for_secrets(blobs))

    failed: list[str] = [] if ok else ["blocked terms or secrets"]
    for name, gate in PUSH_GATES:
        if not gate(_blob_args()):
            failed.append(name)

    seconds = round(time.monotonic() - started)
    if failed:
        summary = f"Push blocked after {seconds}s. Failed: {', '.join(failed)}."
        print(f"\n{summary} Fix the findings above and push again.")
        notify("ticket_service: push blocked", summary, failed=True)
        return False
    summary = f"All checks passed in {seconds}s. Pushing."
    print(f"\n{summary}")
    notify("ticket_service: checks passed", summary)
    return True


def cmd_hash_term(args: argparse.Namespace) -> bool:
    word = args.word.lower()
    print(f'word list:      "{_digest(word)}",')
    print(f'substring list: ({len(word)}, "{_digest(word)}"),')
    return True


# --------------------------------------------------------------------------- CLI


def _add_source_options(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--staged", action="store_true", help="files as staged in the index")
    source.add_argument("--worktree", action="store_true", help="tracked and untracked files on disk")
    source.add_argument("--rev", help="files in this commit's tree")


def main(argv: list[str] | None = None) -> int:
    # Hooks and CI print file paths and messages that may not be ASCII.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pre-commit")
    p.set_defaults(func=cmd_pre_commit)
    p = sub.add_parser("commit-msg")
    p.add_argument("file")
    p.set_defaults(func=cmd_commit_msg)
    p = sub.add_parser("pre-push")
    p.set_defaults(func=cmd_pre_push)

    p = sub.add_parser("terms", help="blocked terms")
    _add_source_options(p)
    p.add_argument("--history", metavar="REVS", help='commits to check, as git log arguments, e.g. "HEAD"')
    p.add_argument("--message", metavar="FILE", help="a commit message file")
    p.add_argument("--stdin", metavar="LABEL", help="read text from stdin, reported under LABEL")
    p.set_defaults(func=cmd_terms)

    p = sub.add_parser("secrets", help="likely credentials")
    _add_source_options(p)
    p.set_defaults(func=cmd_secrets)

    for name, func in (
        ("lint", cmd_lint),
        ("typecheck", cmd_typecheck),
        ("build", cmd_build),
        ("docs", cmd_docs),
        ("audit", cmd_audit),
        ("tests", cmd_tests),
    ):
        sub.add_parser(name).set_defaults(func=func)

    p = sub.add_parser("notify")
    p.add_argument("title")
    p.add_argument("message")
    p.add_argument("--failed", action="store_true")
    p.set_defaults(func=cmd_notify)

    p = sub.add_parser("hash-term")
    p.add_argument("word")
    p.set_defaults(func=cmd_hash_term)

    args = parser.parse_args(argv)
    if args.command in ("terms", "secrets") and not any(
        getattr(args, a, None) for a in ("staged", "worktree", "rev", "history", "message", "stdin")
    ):
        args.rev = "HEAD"
    return 0 if args.func(args) else 1


if __name__ == "__main__":
    sys.exit(main())
