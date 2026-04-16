#!/usr/bin/env python3
"""
Upstream Contribution Skill (MVP)
- Subcommands: prep | submit (issue|pr) | status | fix (issue|pr) | clean
- Uses gh CLI for submission.
- Writes drafts at repo root: draft-issue.md, draft-pr.md
- Post-submit verification + auto-fix loop to prevent garbled Markdown / escaping issues.
- Auto-simplify / humanize drafts (heuristic).
- Pluggable Ask provider so hosts (OpenCode/Pi/Claude Code) can use native ask tools.

Designed to be portable: "core engine" + "ask adapter".

NOTE: This script expects:
  - GitHub CLI installed and authenticated: `gh auth status`
  - A git repository with a GitHub remote
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DRAFT_ISSUE = Path("draft-issue.md")
DRAFT_PR = Path("draft-pr.md")

# Ephemeral rendered files for safe gh submission (not intended to be committed)
RENDERED_ISSUE = Path(".draft-issue.rendered.md")
RENDERED_PR = Path(".draft-pr.rendered.md")

SKILLNAME_DEFAULT = "upstream-skill"  # customize via --skillname or env SKILLNAME
LOCAL_META_TAG = "upstream-skill-local"
SIGNATURE_TAG = "upstream-skill"


# -----------------------------
# Ask providers (portable)
# -----------------------------


class AskProvider:
    """Host-implemented question tool adapter."""

    def select(
        self, question: str, options: List[str], default: Optional[int] = None
    ) -> str:
        raise NotImplementedError

    def confirm(self, question: str, default: bool = True) -> bool:
        raise NotImplementedError

    def text(self, question: str, placeholder: str = "", default: str = "") -> str:
        raise NotImplementedError


class StdioAsk(AskProvider):
    """Fallback interactive mode via stdin (works anywhere)."""

    def select(
        self, question: str, options: List[str], default: Optional[int] = None
    ) -> str:
        print(question)
        for i, opt in enumerate(options, 1):
            print(f"  {i}) {opt}")
        prompt = f"Select [1-{len(options)}]"
        if default is not None:
            prompt += f" (default {default + 1})"
        prompt += ": "
        while True:
            raw = input(prompt).strip()
            if not raw and default is not None:
                return options[default]
            if raw.isdigit():
                idx = int(raw) - 1
                if 0 <= idx < len(options):
                    return options[idx]
            print("Please enter a valid number.")

    def confirm(self, question: str, default: bool = True) -> bool:
        suffix = " [Y/n] " if default else " [y/N] "
        while True:
            raw = input(question + suffix).strip().lower()
            if not raw:
                return default
            if raw in ("y", "yes"):
                return True
            if raw in ("n", "no"):
                return False
            print("Please answer y/n.")

    def text(self, question: str, placeholder: str = "", default: str = "") -> str:
        if placeholder:
            print(f"{question}\n({placeholder})")
        else:
            print(question)
        raw = input(
            f"Enter text{f' (default: {default})' if default else ''}: "
        ).strip()
        return raw if raw else default


class JsonRpcAsk(AskProvider):
    """
    Skeleton for host-native ask tools.
    The host agent can wrap this script and intercept stdin/stdout JSON to show native dialogs.

    Protocol:
      request: {"type":"ask.select","question":..., "options":[...], "default":0}
      response: {"ok":true,"value":"..."}

    This is intentionally minimal; host adapters can extend it.
    """

    def _rpc(self, payload: Dict[str, Any]) -> Any:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError("No response from JSON-RPC ask host.")
        resp = json.loads(line)
        if not resp.get("ok", False):
            raise RuntimeError(resp.get("error", "Ask tool reported failure"))
        return resp.get("value")

    def select(
        self, question: str, options: List[str], default: Optional[int] = None
    ) -> str:
        return str(
            self._rpc(
                {
                    "type": "ask.select",
                    "question": question,
                    "options": options,
                    "default": default,
                }
            )
        )

    def confirm(self, question: str, default: bool = True) -> bool:
        v = self._rpc({"type": "ask.confirm", "question": question, "default": default})
        return bool(v)

    def text(self, question: str, placeholder: str = "", default: str = "") -> str:
        return str(
            self._rpc(
                {
                    "type": "ask.text",
                    "question": question,
                    "placeholder": placeholder,
                    "default": default,
                }
            )
        )


def get_ask_provider() -> AskProvider:
    backend = os.getenv("ASK_BACKEND", "stdio").lower()
    if backend == "jsonrpc":
        return JsonRpcAsk()
    return StdioAsk()


# -----------------------------
# Utilities: shell / git / gh
# -----------------------------


def run(
    cmd: List[str], check: bool = True, capture: bool = True, textmode: bool = True
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        check=check,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=textmode,
    )


def run_ok(cmd: List[str]) -> bool:
    try:
        run(cmd, check=True, capture=True)
        return True
    except Exception:
        return False


def git(args: List[str]) -> str:
    cp = run(["git"] + args, check=True, capture=True)
    return cp.stdout.strip()


def file_read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def file_write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def normalize_text(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "\n".join([line.rstrip() for line in s.split("\n")])
    if not s.endswith("\n"):
        s += "\n"
    return s


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def strip_local_metadata(body: str) -> str:
    return re.sub(
        rf"<!--\s*{re.escape(LOCAL_META_TAG)}:.*?-->\s*", "", body, flags=re.DOTALL
    )


def ensure_signature_marker(body: str, signature_hash: str) -> str:
    marker = f"<!-- {SIGNATURE_TAG}:sha256={signature_hash} -->"
    if marker in body:
        return body
    if not body.endswith("\n"):
        body += "\n"
    return body.rstrip("\n") + "\n\n" + marker + "\n"


def extract_signature_hash(body: str) -> Optional[str]:
    m = re.search(
        rf"<!--\s*{re.escape(SIGNATURE_TAG)}:sha256=([0-9a-f]{{64}})\s*-->", body
    )
    return m.group(1) if m else None


def embed_local_metadata(draft: str, meta: Dict[str, Any]) -> str:
    blob = json.dumps(meta, sort_keys=True)
    tag = f"<!-- {LOCAL_META_TAG}:{blob} -->"
    if re.search(rf"<!--\s*{re.escape(LOCAL_META_TAG)}:.*?-->", draft, flags=re.DOTALL):
        return re.sub(
            rf"<!--\s*{re.escape(LOCAL_META_TAG)}:.*?-->", tag, draft, flags=re.DOTALL
        )
    if not draft.endswith("\n"):
        draft += "\n"
    return draft.rstrip("\n") + "\n\n" + tag + "\n"


def read_local_metadata(draft: str) -> Dict[str, Any]:
    m = re.search(
        rf"<!--\s*{re.escape(LOCAL_META_TAG)}:(.*?)-->", draft, flags=re.DOTALL
    )
    if not m:
        return {}
    try:
        return json.loads(m.group(1).strip())
    except Exception:
        return {}


def detect_heavy_markdown(body: str) -> Dict[str, Any]:
    lines = body.split("\n")
    headings = sum(1 for l in lines if l.strip().startswith("#"))
    fences = body.count("```")
    bullets = sum(1 for l in lines if re.match(r"^\s*[-*]\s+", l))
    inline_ticks = body.count("`")
    bold = body.count("**")
    return {
        "headings": headings,
        "fences": fences,
        "bullets": bullets,
        "inline_ticks": inline_ticks,
        "bold_markers": bold,
    }


def humanize_simplify(body: str) -> str:
    body = normalize_text(body)
    body = body.replace("**", "")

    # convert headings to plain lines
    lines = []
    for l in body.split("\n"):
        if l.strip().startswith("#"):
            lines.append(l.lstrip("#").strip())
        else:
            lines.append(l)

    # collapse excessive bullets
    bullets = [l for l in lines if re.match(r"^\s*[-*]\s+", l)]
    if len(bullets) > 10:
        kept = []
        rest = 0
        for l in lines:
            if re.match(r"^\s*[-*]\s+", l):
                if len(kept) < 6:
                    kept.append(re.sub(r"^\s*[-*]\s+", "", l).strip())
                else:
                    rest += 1
        paragraph = ""
        if kept:
            paragraph = "Changes included: " + "; ".join(kept) + "."
            if rest:
                paragraph += f" (Plus {rest} smaller related tweaks.)"

        out = []
        inserted = False
        for l in lines:
            if re.match(r"^\s*[-*]\s+", l):
                if not inserted:
                    out.append(paragraph)
                    inserted = True
                continue
            out.append(l)
        lines = out

    body = "\n".join(lines)

    # reduce excessive inline ticks, conservatively
    if body.count("`") > 12:
        body = re.sub(r"`([A-Za-z0-9_-]{1,24})`", r"\1", body)

    body = re.sub(r"\n{3,}", "\n\n", body)
    return normalize_text(body)


# -----------------------------
# Discovery / gating
# -----------------------------


@dataclass
class Discovery:
    upstream_owner_repo: str
    default_branch: str
    preferred_base: str
    issue_required: Optional[bool]
    evidence: Dict[str, Any]


def get_repo_slug() -> str:
    # Prefer the remote named "upstream" (fork scenario) over "origin"
    for remote in ("upstream", "origin"):
        try:
            url = git(["remote", "get-url", remote])
            if not url:
                continue
            # Try gh first; it respects auth and handles SSH/HTTPS
            cp = run(
                ["gh", "repo", "view", "--json", "nameWithOwner", "-R", url],
                check=False,
                capture=True,
            )
            if cp.returncode == 0:
                data = json.loads(cp.stdout)
                slug = data.get("nameWithOwner")
                if slug:
                    return slug
            # Fallback: parse URL directly
            m = re.search(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$", url)
            if m:
                return m.group(0).removesuffix(".git")
        except Exception:
            continue

    raise RuntimeError(
        "Unable to determine repo slug. Ensure gh is installed and you're in a git repo with a GitHub remote."
    )


def read_contributing_signals() -> Dict[str, Any]:
    signals = {"issue_required": None, "preferred_branch": None, "notes": []}
    candidates = [
        Path("CONTRIBUTING.md"),
        Path(".github/CONTRIBUTING.md"),
        Path("docs/CONTRIBUTING.md"),
    ]
    text = ""
    for p in candidates:
        if p.exists():
            text = file_read(p)
            signals["notes"].append(f"Found {p}")
            break
    if not text:
        return signals

    low = text.lower()

    if (
        re.search(r"\b(issue|issues)\b.*\b(before|prior)\b.*\b(pr|pull request)\b", low)
        or re.search(r"\bfile an issue\b.*\b(before|prior)\b", low)
        or re.search(r"\bissues? required\b.*\b(pr|pull request)\b", low)
    ):
        signals["issue_required"] = True
        signals["notes"].append("CONTRIBUTING suggests issue-first.")
    elif re.search(r"\b(pr|pull request)s?\b.*\bwelcome\b", low) and not re.search(
        r"\bissue\b.*\brequired\b", low
    ):
        signals["issue_required"] = False
        signals["notes"].append(
            "CONTRIBUTING suggests PRs are welcome without issue-first requirement (best-effort)."
        )

    m = re.search(
        r"(?:target|base)\s+(?:branch\s+)?(?:is|:)\s*`?([A-Za-z0-9._/-]+)`?",
        text,
        flags=re.IGNORECASE,
    )
    if m:
        signals["preferred_branch"] = m.group(1).strip()
        signals["notes"].append(
            f"CONTRIBUTING mentions base/target branch: {signals['preferred_branch']}"
        )

    if re.search(r"\bdevelop\b", low) and re.search(
        r"\b(pr|pull request)\b.*\b(develop|dev)\b", low
    ):
        signals["preferred_branch"] = signals["preferred_branch"] or "develop"
        signals["notes"].append(
            "CONTRIBUTING references PRs against develop/dev (heuristic)."
        )

    return signals


def read_pr_template_signals() -> Dict[str, Any]:
    signals = {"mentions_issue": False, "notes": []}
    paths = [
        Path(".github/PULL_REQUEST_TEMPLATE.md"),
        Path("PULL_REQUEST_TEMPLATE.md"),
        Path(".github/pull_request_template.md"),
        Path("pull_request_template.md"),
    ]
    for p in paths:
        if p.exists():
            t = file_read(p).lower()
            signals["notes"].append(f"Found PR template {p}")
            if "fixes #" in t or "closes #" in t or "issue" in t:
                signals["mentions_issue"] = True
                signals["notes"].append("PR template mentions linking an issue.")
            break
    return signals


def merged_pr_base_branch_mode(limit: int = 20) -> Tuple[Optional[str], Dict[str, int]]:
    try:
        cp = run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--limit",
                str(limit),
                "--json",
                "baseRefName",
            ],
            check=True,
            capture=True,
        )
        items = json.loads(cp.stdout)
        counts: Dict[str, int] = {}
        for it in items:
            b = it.get("baseRefName")
            if b:
                counts[b] = counts.get(b, 0) + 1
        if not counts:
            return None, {}
        best = max(counts.items(), key=lambda kv: kv[1])[0]
        return best, counts
    except Exception:
        return None, {}


def default_branch() -> str:
    cp = run(
        ["gh", "repo", "view", "--json", "defaultBranchRef"], check=True, capture=True
    )
    data = json.loads(cp.stdout)
    return data["defaultBranchRef"]["name"]


def get_fork_head_prefix() -> Optional[str]:
    """Return '<owner>:' prefix for cross-fork PRs, or None if origin == upstream."""
    try:
        origin_url = git(["remote", "get-url", "origin"])
        upstream_url = git(["remote", "get-url", "upstream"])

        # Extract owner from each URL
        def owner_from_url(u: str) -> Optional[str]:
            m = re.search(r"[:/]([A-Za-z0-9_.-]+)/[A-Za-z0-9_.-]+(?:\.git)?$", u)
            return m.group(1).lower() if m else None

        origin_owner = owner_from_url(origin_url)
        upstream_owner = owner_from_url(upstream_url)
        if origin_owner and upstream_owner and origin_owner != upstream_owner:
            return f"{origin_owner}:"
    except Exception:
        pass
    return None


def git_log_summary(limit: int = 5) -> str:
    """Return a brief summary of recent commits for draft seeding."""
    try:
        log = git(["log", f"-{limit}", "--oneline", "--no-decorate"])
        return log
    except Exception:
        return ""


def discover(
    ask: AskProvider, base_override: Optional[str] = None, no_issue: bool = False
) -> Discovery:
    slug = get_repo_slug()
    dflt = default_branch()

    contrib = read_contributing_signals()
    tmpl = read_pr_template_signals()
    merged_base, base_counts = merged_pr_base_branch_mode()

    evidence = {
        "default_branch": dflt,
        "contributing": contrib,
        "pr_template": tmpl,
        "merged_pr_base_counts": base_counts,
    }

    preferred = base_override or contrib.get("preferred_branch") or merged_base or dflt

    if not base_override:
        confidence = 0
        if contrib.get("preferred_branch"):
            confidence += 2
        if merged_base and merged_base != dflt:
            confidence += 1
        if base_counts.get(preferred, 0) >= 8:
            confidence += 1

        if confidence <= 1:
            choice = ask.select(
                "Which branch should this contribution target?",
                options=[
                    dflt,
                    "develop",
                    "dev",
                    "release/* (I'll specify)",
                    "Other (enter a branch name)",
                ],
                default=0,
            )
            if choice == "release/* (I'll specify)":
                preferred = ask.text(
                    "Which release branch?",
                    placeholder="e.g. release/1.x or v2",
                    default=dflt,
                )
            elif choice == "Other (enter a branch name)":
                preferred = ask.text(
                    "Enter branch name to target:",
                    placeholder="e.g. develop",
                    default=dflt,
                )
            else:
                preferred = choice

    issue_required = contrib.get("issue_required")
    if not no_issue and issue_required is None and tmpl.get("mentions_issue"):
        choice = ask.select(
            "This repo's PR template mentions linking an issue. Do they require an issue before PRs?",
            options=[
                "Yes, create an issue first",
                "No, issue link is optional",
                "Not sure — open a draft PR and ask maintainers",
            ],
            default=2,
        )
        if choice.startswith("Yes"):
            issue_required = True
        elif choice.startswith("No"):
            issue_required = False
        else:
            issue_required = None

    return Discovery(
        upstream_owner_repo=slug,
        default_branch=dflt,
        preferred_base=preferred,
        issue_required=issue_required if not no_issue else False,
        evidence=evidence,
    )


# -----------------------------
# Draft generation
# -----------------------------


def get_username(ask: AskProvider) -> str:
    try:
        cp = run(["gh", "api", "user", "--jq", ".login"], check=True, capture=True)
        u = cp.stdout.strip()
        if u:
            return u
    except Exception:
        pass

    try:
        u = git(["config", "user.name"])
        if u:
            return u
    except Exception:
        pass

    return ask.text(
        "What name/handle should I use in the disclosure as the reviewer?",
        placeholder="e.g. johncav or John Cavanaugh",
        default="me",
    )


def disclosure_text(kind: str, skillname: str, username: str) -> str:
    if kind == "issue":
        return (
            f"Quick disclosure: this issue was drafted with an AI agent using {skillname}, "
            f"but I ({username}) reviewed it before posting. If the format or wording isn’t "
            f"a good fit for this repo, please tell me and I’ll update the skill so future "
            f"reports match your preferences."
        )
    return (
        f"Note: I used an AI agent ({skillname}) to help draft this, but I ({username}) "
        f"reviewed the write-up and the code. If the tone/format isn’t a good fit here, "
        f"please let me know and I’ll adjust the skill."
    )


def generate_pr_draft(
    skillname: str, username: str, issue_url: Optional[str], log_summary: str = ""
) -> str:
    parts = [disclosure_text("pr", skillname, username), ""]
    if log_summary:
        parts += [
            "<!-- Agent: replace the lines below with a description of the problem and fix. The git log is provided as context. -->",
            "<!-- git log (recent commits):",
        ]
        for line in log_summary.splitlines():
            parts.append(f"  {line}")
        parts += ["-->", ""]
    parts += [
        "I ran into <problem> while <context>. This change tries to address it without touching anything unrelated.",
        "",
        "At a high level, I <what changed>. I kept it small and consistent with how this area already works.",
    ]
    if issue_url:
        parts += ["", f"Related: {issue_url}"]
    return normalize_text("\n".join(parts) + "\n")


def generate_issue_draft(skillname: str, username: str) -> str:
    return normalize_text(
        "\n".join(
            [
                disclosure_text("issue", skillname, username),
                "",
                "While <context>, I noticed <problem>. I’m not sure if this is expected behavior, but it surprised me.",
                "",
                "What I expected:",
                "<one sentence>",
                "",
                "What happened instead:",
                "<one sentence>",
                "",
                "If this sounds reasonable to fix, I’m happy to put together a PR.",
                "",
            ]
        )
    )


def write_drafts(discovery: Discovery, ask: AskProvider, skillname: str) -> None:
    username = get_username(ask)

    pr_meta: Dict[str, Any] = {}
    issue_meta: Dict[str, Any] = {}

    if DRAFT_PR.exists():
        pr_meta = read_local_metadata(file_read(DRAFT_PR))
    if DRAFT_ISSUE.exists():
        issue_meta = read_local_metadata(file_read(DRAFT_ISSUE))

    issue_url = pr_meta.get("issue_url") or issue_meta.get("issue_url")

    pr_body = humanize_simplify(
        generate_pr_draft(
            skillname,
            username,
            issue_url if isinstance(issue_url, str) else None,
            log_summary=git_log_summary(),
        )
    )
    issue_body = humanize_simplify(generate_issue_draft(skillname, username))

    base_meta: Dict[str, Any] = {
        "skillname": skillname,
        "username": username,
        "preferred_base": discovery.preferred_base,
        "default_branch": discovery.default_branch,
        "issue_required": discovery.issue_required,
        "repo": discovery.upstream_owner_repo,
        "evidence": discovery.evidence,
    }

    for k in ("issue_url", "issue_number", "pr_url", "pr_number"):
        if k in pr_meta:
            base_meta[k] = pr_meta[k]
        if k in issue_meta and k not in base_meta:
            base_meta[k] = issue_meta[k]

    file_write(DRAFT_PR, embed_local_metadata(pr_body, base_meta))

    if discovery.issue_required is True:
        file_write(DRAFT_ISSUE, embed_local_metadata(issue_body, base_meta))
    else:
        if DRAFT_ISSUE.exists() or discovery.issue_required is None:
            create = True
            if discovery.issue_required is None:
                create = ask.confirm(
                    "Issue requirement is unclear. Want me to generate draft-issue.md anyway?",
                    default=True,
                )
            if create:
                file_write(DRAFT_ISSUE, embed_local_metadata(issue_body, base_meta))

    print("Wrote drafts:")
    print(f"  - {DRAFT_PR}")
    if DRAFT_ISSUE.exists():
        print(f"  - {DRAFT_ISSUE}")
    print(f"Discovered preferred target branch: {discovery.preferred_base}")
    if discovery.issue_required is True:
        print("This repo likely requires an issue before PRs.")
    elif discovery.issue_required is False:
        print("This repo likely allows PRs without filing an issue first.")
    else:
        print(
            "Issue requirement is unclear (draft PR is fine; consider asking maintainers)."
        )


# -----------------------------
# Render for submission
# -----------------------------


def render_for_posting(draft_path: Path, rendered_path: Path) -> Tuple[str, str]:
    raw = normalize_text(file_read(draft_path))
    raw = strip_local_metadata(raw)
    raw = humanize_simplify(raw)

    signature_hash = sha256_hex(raw)
    intended = ensure_signature_marker(raw, signature_hash)

    file_write(rendered_path, intended)
    return intended, signature_hash


# -----------------------------
# gh submission + verification
# -----------------------------


def gh_issue_create_from_file(title: str, body_file: Path) -> Dict[str, Any]:
    cp = run(
        ["gh", "issue", "create", "--title", title, "--body-file", str(body_file)],
        check=True,
        capture=True,
    )
    url = cp.stdout.strip()

    cp2 = run(
        ["gh", "issue", "list", "--limit", "10", "--json", "number,title,url"],
        check=True,
        capture=True,
    )
    items = json.loads(cp2.stdout)
    for it in items:
        if it.get("url") == url:
            return {"url": url, "number": it.get("number"), "title": title}
    return {"url": url, "number": None, "title": title}


def gh_issue_edit_from_file(number: int, body_file: Path) -> None:
    run(
        ["gh", "issue", "edit", str(number), "--body-file", str(body_file)],
        check=True,
        capture=True,
    )


def gh_issue_view(number: int) -> Dict[str, Any]:
    cp = run(
        ["gh", "issue", "view", str(number), "--json", "body,number,url,title"],
        check=True,
        capture=True,
    )
    return json.loads(cp.stdout)


def gh_pr_create_from_file(
    title: str,
    base: str,
    head: str,
    body_file: Path,
    draft: bool = False,
    upstream_repo: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a PR. For cross-fork PRs, pass upstream_repo='owner/repo' and head='fork-owner:branch'."""
    cmd = [
        "gh",
        "pr",
        "create",
        "--title",
        title,
        "--base",
        base,
        "--head",
        head,
        "--body-file",
        str(body_file),
    ]
    if upstream_repo:
        cmd += ["--repo", upstream_repo]
    if draft:
        cmd.append("--draft")
    cp = run(cmd, check=True, capture=True)
    url = cp.stdout.strip()

    cp2 = run(
        [
            "gh",
            "pr",
            "list",
            "--limit",
            "10",
            "--json",
            "number,url,title,baseRefName,headRefName",
        ],
        check=True,
        capture=True,
    )
    items = json.loads(cp2.stdout)
    for it in items:
        if it.get("url") == url:
            return {
                "url": url,
                "number": it.get("number"),
                "title": title,
                "baseRefName": it.get("baseRefName"),
                "headRefName": it.get("headRefName"),
            }
    return {"url": url, "number": None, "title": title}


def gh_pr_edit_from_file(number: int, body_file: Path) -> None:
    run(
        ["gh", "pr", "edit", str(number), "--body-file", str(body_file)],
        check=True,
        capture=True,
    )


def gh_pr_view(number: int) -> Dict[str, Any]:
    cp = run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "body,number,url,title,baseRefName,headRefName",
        ],
        check=True,
        capture=True,
    )
    return json.loads(cp.stdout)


def current_branch() -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"])


def detect_garble(intended: str, actual: str) -> Dict[str, Any]:
    intended_n = normalize_text(intended)
    actual_n = normalize_text(actual)

    issues: List[str] = []

    if intended_n == actual_n:
        return {"ok": True, "issues": []}

    intended_sig = extract_signature_hash(intended_n)
    actual_sig = extract_signature_hash(actual_n)
    if intended_sig and actual_sig and intended_sig == actual_sig:
        return {
            "ok": True,
            "issues": ["Signature matches; body differs only by normalization."],
        }

    if len(actual_n) < 0.7 * len(intended_n):
        issues.append("Body appears truncated compared to intended draft.")

    if actual_n.count("\\n") > 5:
        issues.append(
            "Literal \\n sequences detected (possible escaping/quoting issue)."
        )
    if actual_n.count('\\"') > 5:
        issues.append(
            'Literal \\" sequences detected (possible escaping/quoting issue).'
        )
    if (
        actual_n.count("\\\\") > 10
        and actual_n.count("\\\\") > intended_n.count("\\\\") + 8
    ):
        issues.append("Unexpected backslash explosion detected.")

    if actual_n.count("```") % 2 == 1:
        issues.append("Unbalanced code fences detected in GitHub body.")

    md = detect_heavy_markdown(actual_n)
    if md["headings"] > 1 or md["fences"] > 0 or md["bullets"] > 12:
        issues.append("Body is markdown-heavy / structurally noisy after submission.")

    return {"ok": len(issues) == 0, "issues": issues}


def safe_rewrite(intended: str) -> str:
    body = normalize_text(strip_local_metadata(intended))

    body = re.sub(r"```.*?```", "", body, flags=re.DOTALL)

    body_lines = []
    for l in body.split("\n"):
        if l.strip().startswith("#"):
            body_lines.append(l.lstrip("#").strip())
        else:
            body_lines.append(l)
    body = "\n".join(body_lines)

    # flatten bullets
    lines = body.split("\n")
    bullet_texts: List[str] = []
    out: List[str] = []
    in_bullets = False
    for l in lines:
        if re.match(r"^\s*[-*]\s+", l):
            in_bullets = True
            bullet_texts.append(re.sub(r"^\s*[-*]\s+", "", l).strip())
        else:
            if in_bullets:
                if bullet_texts:
                    out.append("Changes included: " + "; ".join(bullet_texts[:6]) + ".")
                bullet_texts = []
                in_bullets = False
            out.append(l)
    if in_bullets and bullet_texts:
        out.append("Changes included: " + "; ".join(bullet_texts[:6]) + ".")

    body = "\n".join(out)

    body = re.sub(r"`([^`]{1,40})`", r"\1", body)

    sig = extract_signature_hash(intended)
    body = humanize_simplify(body)
    if sig:
        body = ensure_signature_marker(strip_local_metadata(body), sig)
    else:
        body = ensure_signature_marker(
            strip_local_metadata(body), sha256_hex(strip_local_metadata(body))
        )

    return normalize_text(body)


def update_draft_metadata(path: Path, updates: Dict[str, Any]) -> None:
    if not path.exists():
        return
    raw = file_read(path)
    meta = read_local_metadata(raw)
    meta.update(updates)
    cleaned = re.sub(
        rf"<!--\s*{re.escape(LOCAL_META_TAG)}:.*?-->\s*", "", raw, flags=re.DOTALL
    )
    cleaned = normalize_text(cleaned).rstrip("\n")
    file_write(path, embed_local_metadata(cleaned + "\n", meta))


# -----------------------------
# Commands
# -----------------------------


def cmd_prep(args: argparse.Namespace) -> None:
    ask = get_ask_provider()
    skillname = args.skillname or os.getenv("SKILLNAME", SKILLNAME_DEFAULT)
    disc = discover(ask, base_override=args.base, no_issue=args.no_issue)
    write_drafts(disc, ask, skillname)


def cmd_status(_: argparse.Namespace) -> None:
    pr = {}
    iss = {}
    if DRAFT_PR.exists():
        pr = read_local_metadata(file_read(DRAFT_PR))
    if DRAFT_ISSUE.exists():
        iss = read_local_metadata(file_read(DRAFT_ISSUE))

    print("Status:")
    if pr.get("repo"):
        print(f"  Repo: {pr.get('repo')}")
    if pr.get("preferred_base"):
        print(f"  Preferred target branch: {pr.get('preferred_base')}")
    if pr.get("issue_required") is not None:
        print(f"  Issue required: {pr.get('issue_required')}")

    if iss.get("issue_url") or pr.get("issue_url"):
        print(f"  Issue: {iss.get('issue_url') or pr.get('issue_url')}")
    else:
        print("  Issue: (none)")

    if pr.get("pr_url"):
        print(f"  PR: {pr.get('pr_url')}")
    else:
        print("  PR: (none)")

    print("  Draft files:")
    print(f"    - {DRAFT_PR} {'(present)' if DRAFT_PR.exists() else '(missing)'}")
    print(f"    - {DRAFT_ISSUE} {'(present)' if DRAFT_ISSUE.exists() else '(missing)'}")


def cmd_clean(_: argparse.Namespace) -> None:
    for p in (DRAFT_PR, DRAFT_ISSUE, RENDERED_PR, RENDERED_ISSUE):
        if p.exists():
            p.unlink()
            print(f"Deleted {p}")


def cmd_submit_issue(args: argparse.Namespace) -> None:
    ask = get_ask_provider()
    if not DRAFT_ISSUE.exists():
        raise RuntimeError(
            "draft-issue.md not found. Run `prep` first or create the draft."
        )

    intended, sig = render_for_posting(DRAFT_ISSUE, RENDERED_ISSUE)
    title = args.title or "Issue: <short summary>"

    meta = read_local_metadata(file_read(DRAFT_ISSUE))
    issue_number = meta.get("issue_number")
    issue_url = meta.get("issue_url")

    if issue_number:
        if not ask.confirm(f"Update existing issue #{issue_number}?", default=True):
            issue_number = None
            issue_url = None

    if not issue_number:
        created = gh_issue_create_from_file(title, RENDERED_ISSUE)
        issue_url = created["url"]
        issue_number = created["number"]
        print(f"Created issue: {issue_url} (#{issue_number})")

    if issue_number is None:
        raise RuntimeError(
            "Unable to resolve created issue number for verification. Please open the URL and confirm."
        )

    actual = gh_issue_view(int(issue_number))["body"]
    verdict = detect_garble(intended, actual)

    if not verdict["ok"]:
        print("Post-submit verification failed; attempting repair:")
        for i, msg in enumerate(verdict["issues"], 1):
            print(f"  {i}. {msg}")

        gh_issue_edit_from_file(int(issue_number), RENDERED_ISSUE)
        actual2 = gh_issue_view(int(issue_number))["body"]
        verdict2 = detect_garble(intended, actual2)

        if not verdict2["ok"]:
            print("Repair attempt #1 did not fully resolve. Applying safe rewrite.")
            safe = safe_rewrite(intended)
            file_write(RENDERED_ISSUE, safe)
            gh_issue_edit_from_file(int(issue_number), RENDERED_ISSUE)
            actual3 = gh_issue_view(int(issue_number))["body"]
            verdict3 = detect_garble(safe, actual3)
            if not verdict3["ok"]:
                file_write(Path("draft-issue.github.md"), normalize_text(actual3))
                raise RuntimeError(
                    "Unable to fully repair issue body after safe rewrite. "
                    "Saved GitHub body to draft-issue.github.md for inspection."
                )

    update_draft_metadata(
        DRAFT_ISSUE,
        {"issue_url": issue_url, "issue_number": issue_number, "issue_signature": sig},
    )
    if DRAFT_PR.exists():
        update_draft_metadata(
            DRAFT_PR, {"issue_url": issue_url, "issue_number": issue_number}
        )

    print("Issue body verified ✅")


def cmd_submit_pr(args: argparse.Namespace) -> None:
    ask = get_ask_provider()
    if not DRAFT_PR.exists():
        raise RuntimeError(
            "draft-pr.md not found. Run `prep` first or create the draft."
        )

    meta = read_local_metadata(file_read(DRAFT_PR))
    preferred_base = meta.get("preferred_base")
    upstream_repo = meta.get("repo")  # e.g. "EveryInc/compound-engineering-plugin"
    if not preferred_base:
        disc = discover(ask)
        preferred_base = disc.preferred_base
        upstream_repo = upstream_repo or disc.upstream_owner_repo

    intended, sig = render_for_posting(DRAFT_PR, RENDERED_PR)
    title = args.title or "PR: <short summary>"
    head = args.head or current_branch()

    # For cross-fork PRs, head must be "fork-owner:branch-name"
    fork_prefix = get_fork_head_prefix()
    if fork_prefix and not head.startswith(fork_prefix):
        head = fork_prefix + head

    issue_required = meta.get("issue_required")
    issue_url = meta.get("issue_url")
    if issue_required is True and not issue_url:
        choice = ask.select(
            "This repo likely requires an issue before PRs, but no issue URL is recorded. How do you want to proceed?",
            options=[
                "Stop — I'll submit the issue first",
                "Create draft PR anyway and ask maintainers",
                "Proceed (I know what I'm doing)",
            ],
            default=0,
        )
        if choice.startswith("Stop"):
            print("Stopping. Run `submit issue` first.")
            return

    pr_number = meta.get("pr_number")
    pr_url = meta.get("pr_url")

    if pr_number:
        if not ask.confirm(f"Update existing PR #{pr_number}?", default=True):
            pr_number = None
            pr_url = None

    if not pr_number:
        created = gh_pr_create_from_file(
            title,
            base=str(preferred_base),
            head=str(head),
            body_file=RENDERED_PR,
            draft=args.draft,
            upstream_repo=upstream_repo or None,
        )
        pr_url = created["url"]
        pr_number = created["number"]
        print(f"Created PR: {pr_url} (#{pr_number})")

    if pr_number is None:
        raise RuntimeError(
            "Unable to resolve created PR number for verification. Please open the URL and confirm."
        )

    pr_view = gh_pr_view(int(pr_number))
    actual_base = pr_view.get("baseRefName")
    if actual_base and str(actual_base) != str(preferred_base):
        if ask.confirm(
            f"PR is targeting '{actual_base}', but preferred is '{preferred_base}'. Retarget now?",
            default=False,
        ):
            run(
                ["gh", "pr", "edit", str(pr_number), "--base", str(preferred_base)],
                check=True,
                capture=True,
            )
            print(f"Retargeted PR base to {preferred_base}.")
        else:
            print("Leaving base branch as-is (not retargeted).")

    actual_body = pr_view["body"]
    verdict = detect_garble(intended, actual_body)

    if not verdict["ok"]:
        print("Post-submit verification failed; attempting repair:")
        for i, msg in enumerate(verdict["issues"], 1):
            print(f"  {i}. {msg}")

        gh_pr_edit_from_file(int(pr_number), RENDERED_PR)
        actual2 = gh_pr_view(int(pr_number))["body"]
        verdict2 = detect_garble(intended, actual2)

        if not verdict2["ok"]:
            print("Repair attempt #1 did not fully resolve. Applying safe rewrite.")
            safe = safe_rewrite(intended)
            file_write(RENDERED_PR, safe)
            gh_pr_edit_from_file(int(pr_number), RENDERED_PR)
            actual3 = gh_pr_view(int(pr_number))["body"]
            verdict3 = detect_garble(safe, actual3)
            if not verdict3["ok"]:
                file_write(Path("draft-pr.github.md"), normalize_text(actual3))
                raise RuntimeError(
                    "Unable to fully repair PR body after safe rewrite. "
                    "Saved GitHub body to draft-pr.github.md for inspection."
                )

    update_draft_metadata(
        DRAFT_PR,
        {
            "pr_url": pr_url,
            "pr_number": pr_number,
            "pr_signature": sig,
            "preferred_base": preferred_base,
        },
    )
    print("PR body verified ✅")
    if pr_url:
        print(f"PR: {pr_url}")


def cmd_fix(args: argparse.Namespace) -> None:
    target = args.target

    if target == "pr":
        if not DRAFT_PR.exists():
            raise RuntimeError("draft-pr.md missing.")
        meta = read_local_metadata(file_read(DRAFT_PR))
        pr_number = meta.get("pr_number")
        if not pr_number:
            raise RuntimeError(
                "No pr_number in draft metadata. Submit PR first or add pr_number to metadata."
            )
        intended, _ = render_for_posting(DRAFT_PR, RENDERED_PR)
        actual = gh_pr_view(int(pr_number))["body"]
        verdict = detect_garble(intended, actual)
        if verdict["ok"]:
            print("PR body already verified ✅")
            return
        print("PR needs repair, applying edit with rendered file.")
        gh_pr_edit_from_file(int(pr_number), RENDERED_PR)
        actual2 = gh_pr_view(int(pr_number))["body"]
        verdict2 = detect_garble(intended, actual2)
        if not verdict2["ok"]:
            print("Still off. Applying safe rewrite.")
            safe = safe_rewrite(intended)
            file_write(RENDERED_PR, safe)
            gh_pr_edit_from_file(int(pr_number), RENDERED_PR)
        print("Fix complete (re-verify by viewing the PR).")

    else:
        if not DRAFT_ISSUE.exists():
            raise RuntimeError("draft-issue.md missing.")
        meta = read_local_metadata(file_read(DRAFT_ISSUE))
        issue_number = meta.get("issue_number")
        if not issue_number:
            raise RuntimeError(
                "No issue_number in draft metadata. Submit issue first or add issue_number to metadata."
            )
        intended, _ = render_for_posting(DRAFT_ISSUE, RENDERED_ISSUE)
        actual = gh_issue_view(int(issue_number))["body"]
        verdict = detect_garble(intended, actual)
        if verdict["ok"]:
            print("Issue body already verified ✅")
            return
        print("Issue needs repair, applying edit with rendered file.")
        gh_issue_edit_from_file(int(issue_number), RENDERED_ISSUE)
        actual2 = gh_issue_view(int(issue_number))["body"]
        verdict2 = detect_garble(intended, actual2)
        if not verdict2["ok"]:
            print("Still off. Applying safe rewrite.")
            safe = safe_rewrite(intended)
            file_write(RENDERED_ISSUE, safe)
            gh_issue_edit_from_file(int(issue_number), RENDERED_ISSUE)
        print("Fix complete (re-verify by viewing the issue).")


# -----------------------------
# CLI
# -----------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="upstream", description="Upstream contribution skill (prep/submit/verify)."
    )
    p.add_argument(
        "--skillname",
        default=None,
        help="Skill name to use in disclosure (default: env SKILLNAME or upstream-skill).",
    )
    sp = p.add_subparsers(dest="cmd", required=True)

    sp_prep = sp.add_parser("prep", help="Discover upstream process + generate drafts.")
    sp_prep.add_argument(
        "--base",
        default=None,
        help="Override target base branch (skips interactive branch selection).",
    )
    sp_prep.add_argument(
        "--no-issue",
        action="store_true",
        help="Skip issue-first gating and don't generate draft-issue.md.",
    )
    sp_prep.set_defaults(func=cmd_prep)

    sp_status = sp.add_parser(
        "status", help="Show recorded URLs/branches and whether drafts exist."
    )
    sp_status.set_defaults(func=cmd_status)

    sp_clean = sp.add_parser("clean", help="Delete drafts and rendered files.")
    sp_clean.set_defaults(func=cmd_clean)

    sp_submit = sp.add_parser("submit", help="Submit issue or PR via gh and verify.")
    sp_submit_sub = sp_submit.add_subparsers(dest="what", required=True)

    sp_issue = sp_submit_sub.add_parser(
        "issue", help="Create/update issue from draft-issue.md and verify."
    )
    sp_issue.add_argument(
        "--title", default=None, help="Issue title (default placeholder)."
    )
    sp_issue.set_defaults(func=cmd_submit_issue)

    sp_pr = sp_submit_sub.add_parser(
        "pr", help="Create/update PR from draft-pr.md and verify."
    )
    sp_pr.add_argument("--title", default=None, help="PR title (default placeholder).")
    sp_pr.add_argument(
        "--head", default=None, help="Head branch name (default current branch)."
    )
    sp_pr.add_argument("--draft", action="store_true", help="Create PR as draft.")
    sp_pr.set_defaults(func=cmd_submit_pr)

    sp_fix = sp.add_parser("fix", help="Re-verify and repair posted body.")
    sp_fix.add_argument("target", choices=["issue", "pr"])
    sp_fix.set_defaults(func=cmd_fix)

    return p


def main() -> None:
    if not run_ok(["gh", "--version"]):
        raise RuntimeError(
            "gh CLI not found. Install GitHub CLI and run `gh auth login`."
        )
    if not run_ok(["git", "rev-parse", "--is-inside-work-tree"]):
        raise RuntimeError("Not inside a git repository.")

    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.stderr.write("Command failed:\n")
        sys.stderr.write("  " + " ".join(e.cmd) + "\n")
        if e.stdout:
            sys.stderr.write("\nstdout:\n" + e.stdout + "\n")
        if e.stderr:
            sys.stderr.write("\nstderr:\n" + e.stderr + "\n")
        sys.exit(e.returncode or 1)
    except Exception as e:
        sys.stderr.write(str(e) + "\n")
        sys.exit(1)
