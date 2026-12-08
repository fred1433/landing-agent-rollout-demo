"""Rollout logic for one agent across many client deployments on Claude Managed Agents.

What is native to Managed Agents and what is ours:
- native: an agent has numbered, immutable versions; a deployment runs one version and keeps it
  when the agent changes; updating a deployment with an agent object {id, version} re-pins it;
  pause, unpause, archive; a budget copied onto every session a deployment starts.
- ours (this file): the release bundle, the two approvals, the gate between test and waves,
  the wave and rollback loops with their state file, the brand checks, the cost arithmetic.

There is no fleet-wide rollback call in the API: rolling back is one update per deployment.
Every change here is read back from the API and the version READ is what gets recorded.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Protocol
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------- backends
class Backend(Protocol):
    def list_deployments(self) -> list[dict]: ...          # every page, not only the first
    def pinned_version(self, deployment_id: str) -> int: ...
    def pin(self, deployment_id: str, version: int) -> int: ...  # returns the version read back


class StaleVersion(Exception):
    """The agent changed since it was read (the API answers 409 when `version` is out of date)."""


# ---------------------------------------------------------------- release bundle
@dataclass(frozen=True)
class Release:
    """What a deployment runs: the agent version, pinned skills, and the brand's own rules.

    Skills are pinned to an explicit version, never "latest". Brand rules are fingerprinted per
    brand so a rollback can say which rulebook the agent will read on its next run.
    """
    agent_id: str
    agent_version: int
    skills: tuple[tuple[str, str], ...] = ()               # (skill_id, version)
    brand_rules_sha: tuple[tuple[str, str], ...] = ()      # (brand_id, sha256 of its rule files)

    def __post_init__(self):
        for sid, ver in self.skills:
            if not ver or ver == "latest":
                raise ValueError(f"skill {sid} must be pinned to an explicit version, not {ver!r}")

    def fingerprint(self) -> str:
        return sha({"agent": self.agent_id, "version": self.agent_version,
                    "skills": sorted(self.skills), "rules": sorted(self.brand_rules_sha)})


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def rules_sha(folder: Path) -> str:
    """Fingerprint of one brand's rule files (name and content)."""
    files = sorted(p for p in folder.glob("*.md")) if folder.is_dir() else []
    return sha([[p.name, p.read_text(encoding="utf-8")] for p in files])


# ---------------------------------------------------------------- approvals (ours)
@dataclass
class Approval:
    """A person's decision, bound to exactly what they saw.

    kind "rule": publishes a release to a list of brands.
    kind "external": lets one action reach a client or an ad account. On Managed Agents the
    native form of this is a tool with permission policy always_ask: the session stops in
    requires_action until someone answers. It is never left to "auto".
    """
    kind: str
    by: str
    decision: str            # "approved" | "refused"
    fingerprint: str         # release fingerprint + scope

    @staticmethod
    def scope_fingerprint(release: Release, brands: Iterable[str]) -> str:
        return sha({"release": release.fingerprint(), "brands": sorted(set(brands))})


def check_approval(approval: Approval | None, kind: str, release: Release, brands: Iterable[str]) -> None:
    if approval is None:
        raise PermissionError(f"no {kind} approval")
    if approval.kind != kind:
        raise PermissionError(f"a {approval.kind} approval cannot stand for an approval of kind {kind}")
    if approval.decision != "approved":
        raise PermissionError(f"{kind} approval was {approval.decision} by {approval.by}")
    if approval.fingerprint != Approval.scope_fingerprint(release, brands):
        raise PermissionError("approval no longer matches: the release or the list of brands changed after it was given")


def approval_status(rule: Approval | None, external: Approval | None) -> str:
    r = "Rule approved." if rule and rule.decision == "approved" else "Rule not approved."
    e = "Client message approved." if external and external.decision == "approved" else "Client message awaiting approval."
    return f"{r} {e}"


# ---------------------------------------------------------------- test runs and checks (ours)
def brand_check(briefing: dict | None, validation_errors: list[str], brand_rules: list[dict],
                agency_rule_ids: set[str]) -> dict:
    """Checks one test briefing against the brand's own rules. Returns {"passed", "failures"}."""
    failures = list(validation_errors)
    if briefing is None:
        failures.append("no briefing")
        return {"passed": False, "failures": failures}
    rec = briefing.get("recommendation") or {}
    text = " ".join(str(rec.get(k, "")) for k in ("text", "why")).lower()
    known = {r["id"] for r in brand_rules} | agency_rule_ids
    for r in brand_rules:
        if rec.get("kind") in r.get("forbid_kinds", []):
            failures.append(f"recommends a {rec.get('kind')}; brand rule {r['id']} forbids it")
        for w in r.get("forbid_words", []):
            if w in text:
                failures.append(f"uses \"{w}\"; brand rule {r['id']} forbids it")
    for rid in briefing.get("rules_applied") or []:
        if rid not in known:
            failures.append(f"cites rule {rid}, which this run was not given")
    return {"passed": not failures, "failures": failures}


@dataclass
class TestResult:
    __test__ = False   # not a pytest class
    brand: str
    session_started: bool
    briefing_received: bool
    check_passed: bool


def tile_state(t: TestResult | None) -> str:
    """The state a brand tile shows. A started session is never shown as a success."""
    if t is None:
        return "not run"
    if not t.session_started:
        return "not started"
    if not t.briefing_received:
        return "session started"
    return "check passed" if t.check_passed else "check failed"


# ---------------------------------------------------------------- waves and rollback (ours)
@dataclass
class WaveState:
    """Written after every single deployment so a crash leaves a readable, resumable state."""
    path: Path
    done: dict[str, int] = field(default_factory=dict)      # deployment id -> version read back
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "WaveState":
        if path.is_file():
            d = json.loads(path.read_text())
            return cls(path, d.get("done", {}), d.get("errors", {}))
        return cls(path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"done": self.done, "errors": self.errors}, indent=2) + "\n")


def gate_wave(tests: list[TestResult], rule_approval: Approval | None, release: Release,
              approved_brands: Iterable[str], wave_brands: Iterable[str]) -> None:
    """A wave starts only if every test run passed and the rule approval covers this wave."""
    red = [t.brand for t in tests if not (t.session_started and t.briefing_received and t.check_passed)]
    if not tests:
        raise PermissionError("no test run: nothing is rolled out before a test")
    if red:
        raise PermissionError(f"test runs not green for {', '.join(red)}: no wave starts")
    check_approval(rule_approval, "rule", release, approved_brands)
    outside = set(wave_brands) - set(approved_brands)
    if outside:
        raise PermissionError(f"wave reaches brands outside the approved list: {', '.join(sorted(outside))}")


def repin(backend: Backend, deployment_ids: list[str], version: int, state: WaveState) -> dict[str, int]:
    """Re-pins each deployment to `version`, one update each, then reads it back.

    Idempotent: a deployment already at `version` (read from the API, not from memory) is not
    updated again. If an update fails, the state written so far stays on disk and the error is
    raised; running the same call again finishes the rest without switching anything twice.
    """
    for dep in deployment_ids:
        current = backend.pinned_version(dep)
        if current == version:
            state.done[dep] = current
            state.errors.pop(dep, None)
            state.save()
            continue
        try:
            read_back = backend.pin(dep, version)
        except Exception as e:  # noqa: BLE001
            state.errors[dep] = f"{type(e).__name__}: {e}"
            state.save()
            raise
        if read_back != version:
            state.errors[dep] = f"read back version {read_back}, wanted {version}"
            state.save()
            raise RuntimeError(state.errors[dep])
        state.done[dep] = read_back
        state.errors.pop(dep, None)
        state.save()
    return {d: state.done[d] for d in deployment_ids}


def fleet_versions(backend: Backend) -> dict[str, int]:
    """Every deployment and the version it is pinned to, across all pages of the list."""
    return {d["id"]: d["version"] for d in backend.list_deployments()}


# ---------------------------------------------------------------- cost (measured, never projected)
OPUS_5_5 = {"input": 4.00, "output": 20.00, "cache_write_5m": 5.00, "cache_write_1h": 8.00, "cache_read": 0.20}
RUNTIME_PER_HOUR = 0.08


def session_cost(usage: dict | None, prices: dict = OPUS_5_5) -> float | None:
    """List-price cost of ONE real session from its usage block: tokens plus active runtime.

    Returns None when there is no measured usage (a profile that never ran): the page then
    says "not measured". Nothing is ever multiplied out to brands that did not run.
    """
    if not usage:
        return None
    cc = usage.get("cache_creation") or {}
    per_m = (usage.get("input_tokens", 0) * prices["input"]
             + usage.get("output_tokens", 0) * prices["output"]
             + cc.get("ephemeral_5m_input_tokens", 0) * prices["cache_write_5m"]
             + cc.get("ephemeral_1h_input_tokens", 0) * prices["cache_write_1h"]
             + usage.get("cache_read_input_tokens", 0) * prices["cache_read"]) / 1_000_000
    return round(per_m + usage.get("active_seconds", 0) / 3600 * RUNTIME_PER_HOUR, 6)


# ---------------------------------------------------------------- schedule
def next_weekday_runs(hour: int, minute: int, tz: str, after: datetime, n: int = 3) -> list[datetime]:
    """Next n firings of 'M H * * 1-5' in tz, as UTC datetimes (follows daylight saving)."""
    z = ZoneInfo(tz)
    local = after.astimezone(z)
    d: date = local.date()
    out: list[datetime] = []
    while len(out) < n:
        cand = datetime.combine(d, dtime(hour, minute), z)
        if cand.weekday() < 5 and cand > local:
            out.append(cand.astimezone(timezone.utc))
        d += timedelta(days=1)
    return out
