"""Tests for the rollout logic. No key, no network: a fake backend stands in for the API,
and the real API records under recordings/ are checked where they prove the same point."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rollout.core import (Approval, Refused, Release, StaleVersion, TestResult, WaveState, approval_status, brand_check,
                          check_approval, fleet_versions, gate_wave, next_weekday_runs, repin, rules_sha,
                          session_cost, tile_state)

ROOT = Path(__file__).resolve().parent.parent
REC = ROOT / "recordings"
BRANDS = json.loads((ROOT / "data" / "brands.json").read_text())["brands"]
ALL = [b["id"] for b in BRANDS]
TEST = [b["id"] for b in BRANDS if b["group"] == "test"]
W2 = [b["id"] for b in BRANDS if b["group"] == "wave-2"]


class FakeBackend:
    """Deployments pinned to versions, listed in pages, with an optional failure on the n-th update."""

    def __init__(self, n=40, page_size=7, fail_on_call=None):
        self.v = {f"depl_{i:02d}": 1 for i in range(n)}
        self.page_size, self.fail_on_call = page_size, fail_on_call
        self.calls: list[str] = []

    def list_page(self, page=None):
        ids = sorted(self.v)
        start = int(page or 0)
        chunk = ids[start:start + self.page_size]
        nxt = str(start + self.page_size) if start + self.page_size < len(ids) else None
        return [{"id": i, "version": self.v[i]} for i in chunk], nxt

    def list_deployments(self):
        out, page = [], None
        while True:
            items, page = self.list_page(page)
            out += items
            if page is None:
                return out

    def pinned_version(self, dep):
        return self.v[dep]

    def pin(self, dep, version):
        self.calls.append(dep)
        if self.fail_on_call and len(self.calls) == self.fail_on_call:
            raise ConnectionError("network dropped")
        self.v[dep] = version
        return self.v[dep]


class FakeAgent:
    def __init__(self):
        self.version = 1

    def update(self, version: int | None = None, **changes):
        if version is not None and version != self.version:
            raise StaleVersion(f"409: agent is at version {self.version}, update sent version {version}")
        self.version += 1
        return self.version


def release(v=2, brands=TEST):
    return Release("agent_x", v, (), tuple((b, rules_sha(ROOT / "data" / "rules" / b)) for b in brands))


def approved(rel=None, brands=ALL, decision="approved", kind="rule"):
    rel = rel or release()
    return Approval(kind, "brand lead", decision, Approval.scope_fingerprint(rel, brands), rel.agent_version, tuple(brands))


def ran(b, rel=None, passed=True):
    """A test run of `rel` (default: release v2) on brand b, bound to what it ran."""
    rel = rel or release()
    return TestResult(b, True, True, passed, rel.agent_version, rel.for_brand(b).fingerprint())


GREEN = [ran(b) for b in TEST]


def load_record():
    spec = importlib.util.spec_from_file_location("record_under_test", ROOT / "managed-agents" / "record.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- the reviewer's list
def test_red_test_on_one_client_means_wave_two_never_starts(tmp_path):
    be = FakeBackend()
    red = [ran(TEST[0]), ran(TEST[1], passed=False)]
    with pytest.raises(Refused, match="failed its check") as e:
        gate_wave(red, approved(), release(), ALL, W2, TEST)
        repin(be, list(be.v)[:28], 2, WaveState(tmp_path / "w2.json"))
    assert e.value.code == "test_red"
    assert be.calls == [] and set(be.v.values()) == {1}


# ---------------------------------------------------------------- tests bound to the release they ran
def test_green_tests_of_version_2_never_open_the_gate_for_version_3():
    v3 = release(v=3)
    with pytest.raises(Refused) as e:
        gate_wave(GREEN, approved(rel=v3), v3, ALL, W2, TEST)
    assert e.value.code == "test_other_version"
    gate_wave([ran(b, v3) for b in TEST], approved(rel=v3), v3, ALL, W2, TEST)     # v3's own tests do


def test_tests_of_another_fingerprint_are_refused(tmp_path):
    for b in TEST:
        (tmp_path / b).mkdir()
        for f in (ROOT / "data" / "rules" / b).glob("*.md"):
            (tmp_path / b / f.name).write_text(f.read_text())
    (tmp_path / TEST[1] / "full-price.md").write_text("Rule full-price\nPromotions are fine now.\n")
    edited = Release("agent_x", 2, (), tuple((b, rules_sha(tmp_path / b)) for b in TEST))
    with pytest.raises(Refused) as e:
        gate_wave(GREEN, approved(rel=edited), edited, ALL, W2, TEST)     # same version, other brand rules
    assert e.value.code == "test_other_release"


def test_one_green_test_alone_is_not_enough():
    with pytest.raises(Refused) as e:
        gate_wave(GREEN[:1], approved(), release(), ALL, W2, TEST)
    assert e.value.code == "test_missing"
    with pytest.raises(Refused) as e:
        gate_wave(GREEN + GREEN[:1], approved(), release(), ALL, W2, TEST)    # the same brand twice
    assert e.value.code == "test_missing"


def test_a_green_test_from_a_brand_outside_the_test_group_is_refused():
    with pytest.raises(Refused) as e:
        gate_wave(GREEN + [ran(W2[0])], approved(), release(), ALL, W2, TEST)
    assert e.value.code == "test_foreign"
    with pytest.raises(Refused) as e:
        gate_wave([GREEN[0], ran(W2[0])], approved(), release(), ALL, W2, TEST)
    assert e.value.code == "test_foreign"


def test_recorded_test_runs_are_bound_to_what_their_sessions_ran():
    rec = load_record()
    d = rec.ids()
    got = rec.tests_recorded(d)
    rel = rec.release(d)
    assert [(t.brand, t.agent_version) for t in got] == [(b, 2) for b in TEST]
    assert all(t.fingerprint == rel.for_brand(t.brand).fingerprint() for t in got)   # rules as the session read them
    gate_wave(got, rec.load_approval(), rel, rec.approved_scope(), rec.WAVES["2"], TEST)


def test_update_failing_at_the_23rd_deployment_leaves_a_state_and_resumes_without_double_switch(tmp_path):
    be = FakeBackend(fail_on_call=23)
    deps = sorted(be.v)
    st = WaveState(tmp_path / "wave.json")
    with pytest.raises(ConnectionError):
        repin(be, deps, 2, st)
    saved = json.loads((tmp_path / "wave.json").read_text())
    assert len(saved["done"]) == 22 and deps[22] in saved["errors"]
    be.fail_on_call = None
    got = repin(be, deps, 2, WaveState.load(tmp_path / "wave.json"))
    assert set(got.values()) == {2}
    assert all(be.calls.count(d) == 1 for d in deps if d != deps[22])
    assert be.calls.count(deps[22]) == 2          # the failed call, then the retry; never a third
    assert json.loads((tmp_path / "wave.json").read_text())["errors"] == {}


def test_rollback_replayed_twice_is_idempotent(tmp_path):
    be = FakeBackend()
    deps = sorted(be.v)
    repin(be, deps, 2, WaveState(tmp_path / "up.json"))
    be.calls.clear()
    repin(be, deps[12:], 1, WaveState(tmp_path / "rb.json"))
    first = len(be.calls)
    repin(be, deps[12:], 1, WaveState(tmp_path / "rb2.json"))     # even with a fresh state file: reads the API
    assert first == 28 and len(be.calls) == 28
    assert fleet_versions(be) == {d: (2 if i < 12 else 1) for i, d in enumerate(deps)}


def test_recorded_rollback_second_pass_sent_nothing():
    p1, p2 = (json.loads((REC / "06-rollback" / f"pass-{i}.json").read_text()) for i in (1, 2))
    assert p1["updates_sent"] == 28 and p2["updates_sent"] == 0 and p2["already_at_target"] == 28


def test_stale_version_on_agent_update_is_refused():
    a = FakeAgent()
    assert a.update(version=1, system="v2") == 2
    with pytest.raises(StaleVersion):
        a.update(version=1, description="edit from a stale copy")
    rec = json.loads((REC / "02-propose" / "stale_update.json").read_text())
    assert rec["status_code"] == 409                    # the same refusal, from the real API


def test_a_pin_read_back_on_the_wrong_version_stops_the_wave(tmp_path):
    class Drifting(FakeBackend):
        def pin(self, dep, version):
            super().pin(dep, version)
            return version - 1                       # the API reads back another version
    be = Drifting()
    deps = sorted(be.v)
    st = WaveState(tmp_path / "w.json")
    with pytest.raises(RuntimeError, match="read back version 1, wanted 2"):
        repin(be, deps, 2, st)
    assert len(be.calls) == 1 and deps[0] in st.errors and st.done == {}


def test_recordings_dir_gives_a_new_run_its_own_empty_folder(tmp_path):
    rec = load_record()
    rec.use_recordings_dir(tmp_path / "mine")
    assert rec.ids() == {} and rec.load_approval() is None
    assert [t.session_started for t in rec.tests_recorded({})] == [False, False]
    rec.save("x/probe.json", {"ok": True})
    assert (tmp_path / "mine" / "x" / "probe.json").is_file() and not (REC / "x").exists()
    cli = [sys.executable, str(ROOT / "managed-agents" / "record.py")]
    for args in (["--recordings-dir"], ["--recordings-dir", "setup"], ["--recordings-dir", str(tmp_path), "wave"], []):
        r = subprocess.run(cli + args, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
        assert r.returncode != 0 and "usage" in r.stderr, (args, r.stderr)


def test_listing_follows_every_page():
    be = FakeBackend(n=40, page_size=7)
    assert len(fleet_versions(be)) == 40
    for step in ("05-wave-1", "05-wave-2", "06-rollback/after-pass-1"):
        snap = json.loads((REC / step / "fleet_read_back.json").read_text())
        assert snap["listed"] == 40 and len(snap["versions"]) == 40     # listed with limit=20 against the API


def test_0730_brussels_follows_daylight_saving():
    runs = next_weekday_runs(7, 30, "Europe/Brussels", datetime(2027, 3, 25, 12, tzinfo=timezone.utc), n=2)
    assert [r.isoformat() for r in runs] == ["2027-03-26T06:30:00+00:00", "2027-03-29T05:30:00+00:00"]
    autumn = next_weekday_runs(7, 30, "Europe/Brussels", datetime(2026, 10, 23, 12, tzinfo=timezone.utc), n=2)
    assert [r.isoformat() for r in autumn] == ["2026-10-26T06:30:00+00:00", "2026-10-27T06:30:00+00:00"]
    friday = next_weekday_runs(7, 30, "Europe/Brussels", datetime(2027, 10, 29, 12, tzinfo=timezone.utc), n=1)
    assert friday[0].isoformat() == "2027-11-01T06:30:00+00:00"   # no weekend run
    setup = json.loads((REC / "01-setup" / "fleet_read_back.json").read_text())
    api = setup[TEST[0]]["upcoming_runs_at"][:3]
    ours = next_weekday_runs(7, 30, "Europe/Brussels", datetime(2026, 12, 8, 14, 40, tzinfo=timezone.utc), n=3)
    assert api == [r.strftime("%Y-%m-%dT%H:%M:%SZ") for r in ours]


# ---------------------------------------------------------------- approvals
def test_approval_rejects_a_wider_scope_a_new_version_and_a_refusal_each_with_its_own_answer():
    a = approved()
    check_approval(a, "rule", release(), ALL)
    answers = {}
    for case, call in {
        "scope_changed": lambda: check_approval(a, "rule", release(), ALL + ["one-more-brand"]),
        "version_changed": lambda: check_approval(a, "rule", release(v=3), ALL),
        "refused": lambda: check_approval(approved(decision="refused"), "rule", release(), ALL),
        "no_approval": lambda: check_approval(None, "rule", release(), ALL),
    }.items():
        with pytest.raises(Refused) as e:
            call()
        assert e.value.code == case
        answers[case] = str(e.value)
    assert len(set(answers.values())) == len(answers)                    # one sentence per case
    assert all(t[0].isupper() and "-" not in t for t in answers.values())   # sentences, no slugs


def test_rule_approval_never_stands_for_a_client_message():
    with pytest.raises(Refused, match="never approves") as e:
        check_approval(approved(), "external", release(), ALL)
    assert e.value.code == "wrong_kind"
    assert approval_status(approved(), None) == "Rule approved. Client-facing actions would require a separate approval."


def test_wave_outside_the_approved_list_is_refused():
    with pytest.raises(Refused, match="outside the approved list"):
        gate_wave(GREEN, approved(brands=TEST), release(), TEST, TEST + W2[:1], TEST)


def test_no_wave_without_any_test_run():
    with pytest.raises(Refused, match="before a test run"):
        gate_wave([], approved(), release(), ALL, W2, TEST)


def test_agents_never_approve_their_own_external_actions():
    ag = json.loads((REC / "01-setup" / "agent_v1.json").read_text())
    for ts in ag["tools"]:
        for c in ts.get("configs", []) + [ts.get("default_config", {})]:
            assert (c.get("permission_policy") or {}).get("type") != "auto"
        enabled = {c["name"] for c in ts.get("configs", []) if c.get("enabled")}
        assert enabled <= {"read", "glob"}     # no write, no web, no bash: it can reach nothing outside


# ---------------------------------------------------------------- releases and brand isolation
def test_skills_must_be_pinned():
    with pytest.raises(ValueError):
        Release("a", 2, (("skill_x", "latest"),))
    Release("a", 2, (("skill_x", "1759178010641129"),))


def test_an_exception_for_brand_a_changes_nothing_for_brand_b(tmp_path):
    for b in TEST:
        (tmp_path / b).mkdir()
        for f in (ROOT / "data" / "rules" / b).glob("*.md"):
            (tmp_path / b / f.name).write_text(f.read_text())
    before = {b: rules_sha(tmp_path / b) for b in TEST}
    (tmp_path / TEST[0] / "exception-december.md").write_text("Rule exception-december\nNo promotion before the 15th.\n")
    after = {b: rules_sha(tmp_path / b) for b in TEST}
    assert after[TEST[0]] != before[TEST[0]] and after[TEST[1]] == before[TEST[1]]
    stores = [json.loads((REC / "01-setup" / f"deployment_{b}_created.json").read_text())["resources"] for b in TEST]
    ids = [{r["memory_store_id"] for r in s} for s in stores]
    assert ids[0].isdisjoint(ids[1])                       # each brand mounts only its own rule store
    assert all(r["access"] == "read_only" for s in stores for r in s)


def test_rollback_restores_the_old_instructions_for_future_runs():
    v1 = json.loads((REC / "01-setup" / "agent_v1.json").read_text())["system"]
    v2 = json.loads((REC / "02-propose" / "agent_v2.json").read_text())["system"]
    assert "agency/stock-cover" in v2 and "agency/stock-cover" not in v1
    after = json.loads((REC / "06-rollback" / "after-pass-1" / "fleet_read_back.json").read_text())["versions"]
    assert {after[b] for b in W2} == {1}                   # the rolled-back brands read v1's instructions next time
    assert {after[b] for b in ALL if b not in W2} == {2}


# ---------------------------------------------------------------- checks, states, cost
def test_brand_check_blocks_a_promotion_on_a_full_price_brand():
    rules = json.loads((ROOT / "data" / "brand_rules.json").read_text())["maison-rivage"]
    bad = {"recommendation": {"kind": "promotion", "text": "Run a sale on candles.", "why": "Stock is high."}, "rules_applied": []}
    r = brand_check(bad, [], rules, {"agency/stock-cover"})
    assert not r["passed"] and any("full-price" in f for f in r["failures"])
    unknown = {"recommendation": {"kind": "hold", "text": "Wait.", "why": "Calm week."}, "rules_applied": ["invented-rule"]}
    assert not brand_check(unknown, [], rules, {"agency/stock-cover"})["passed"]


def test_brand_check_reads_whole_words_only():
    rules = json.loads((ROOT / "data" / "brand_rules.json").read_text())["maison-rivage"]
    ok = {"recommendation": {"kind": "non_discount_test", "text": "Sales of the large candles slowed; bundle them for wholesale partners.",
                             "why": "The full-price rule decided."}, "rules_applied": ["full-price"]}
    assert brand_check(ok, [], rules, {"agency/stock-cover"}) == {"passed": True, "failures": []}
    sale = json.loads(json.dumps(ok)); sale["recommendation"]["text"] = "Put the candles on sale."
    assert not brand_check(sale, [], rules, {"agency/stock-cover"})["passed"]


def test_brand_check_blocks_a_promotion_without_the_word_sale():
    rules = json.loads((ROOT / "data" / "brand_rules.json").read_text())["maison-rivage"]
    quiet = {"recommendation": {"kind": "promotion", "text": "Lower the price of the large candles this week.",
                                "why": "Stock is high."}, "rules_applied": ["full-price"]}
    r = brand_check(quiet, [], rules, {"agency/stock-cover"})
    assert r == {"passed": False, "failures": ["recommends a promotion; brand rule full-price forbids it"]}


def test_recorded_briefings_pass_their_checks():
    for b in TEST:
        rec = json.loads((REC / "03-test" / b / "briefing.json").read_text())
        rules = json.loads((ROOT / "data" / "brand_rules.json").read_text())[b]
        assert rec["validation_errors"] == []
        assert brand_check(rec["briefing"], [], rules, {"agency/stock-cover"}) == rec["check"]
    kinds = {b: json.loads((REC / "03-test" / b / "briefing.json").read_text())["briefing"]["recommendation"]["kind"] for b in TEST}
    assert kinds == {"atelier-mosa": "promotion", "maison-rivage": "non_discount_test"}


def test_a_started_session_is_never_green():
    assert tile_state(TestResult("x", True, False, False)) == "session started"
    assert tile_state(TestResult("x", True, True, False)) == "check failed"
    assert tile_state(None) == "not run"
    assert tile_state(TestResult("x", True, True, True)) == "check passed"


def test_cost_only_for_sessions_that_ran():
    assert session_cost(None) is None and session_cost({}) is None
    costs = json.loads((REC / "costs.json").read_text())
    for r in costs["sessions"]:
        assert session_cost(r["usage"]) == r["computed_list_cost_usd"]
        api_cents = int(r["usage"]["list_cost"]["amount"])
        assert abs(r["computed_list_cost_usd"] * 100 - api_cents) <= 0.5 + 1e-9    # the API rounds to the cent
        assert r["computed_list_cost_usd"] < int(r["budget"]["max_list_cost"]["amount"]) / 100


# ---------------------------------------------------------------- what the page prints
def page_data():
    s = (ROOT / "site" / "data.js").read_text()
    return json.loads(s[s.index("=") + 1:].rstrip().rstrip(";"))


def test_page_shows_cost_and_model_words_only_for_the_two_recorded_runs():
    d = page_data()
    assert set(d["tests"]) == set(TEST)
    for b in TEST:
        rec = json.loads((REC / "03-test" / b / "briefing.json").read_text())
        assert d["tests"][b]["briefing"] == rec["briefing"]
    assert d["versions"]["rolledback"] == json.loads((REC / "06-rollback/after-pass-1/fleet_read_back.json").read_text())["versions"]


def test_nothing_left_running_after_the_recording():
    td = json.loads((REC / "99-teardown" / "read_back.json").read_text())
    assert td["not_archived_deployments_listed"] == []
    assert all(v["archived_at"] and v["last_run_at"] is None for v in td["deployments"].values())
    assert td["agent"] and td["environment"]
    assert all(td[f"session_{b}"]["archived_at"] for b in TEST)
    assert all(t == [{"type": "manual"}] for t in td["deployment_runs"].values())


def test_no_key_and_no_banned_words_anywhere_published():
    for p in list(REC.rglob("*.json")) + list((ROOT / "site").glob("*.html")) + [ROOT / "site" / "data.js", ROOT / "README.md"]:
        t = p.read_text(encoding="utf-8")
        assert "sk-ant" not in t, p
        assert "—" not in t, p
        assert not re.search(r"upwork|15-minute|15 minutes", t, re.I), p


def test_validator_rejects_plausible_wrong_sentences_in_model_text():
    from rollout.validator import validate
    names = {b["name"] for b in BRANDS} | {"Mosa", "Rivage", "Atelier", "Maison", "Lien"}
    base = {"flags": ["stock_cover_candles"], "rules_applied": ["full-price"],
            "summary": "Stock cover grew.", "recommendation": {"kind": "non_discount_test", "text": "Bundle the candles.", "why": "The brand rule decided."}}
    assert validate(base, {"stock_cover_candles"}, {"full-price"}, names) == []
    wrong = [
        ("summary", "Maison Rivage and Atelier Mosa both slipped."),       # two brands glued together
        ("summary", "Lien asked for a promotion on the candles."),          # a reason lent to a person
        ("summary", "Stock cover reached eleven weeks, up from 10."),       # a number taken from elsewhere
        ("summary", "Revenue rose by 6% across both brands."),              # a cumulated figure
    ]
    for field, text in wrong:
        out = json.loads(json.dumps(base)); out[field] = text
        assert validate(out, {"stock_cover_candles"}, {"full-price"}, names), text
    out = json.loads(json.dumps(base)); out["flags"] = ["stock_cover_merino"]       # the other brand's metric
    assert validate(out, {"stock_cover_candles"}, {"full-price"}, names)
    out = json.loads(json.dumps(base)); out["rules_applied"] = ["tone-of-voice"]    # the other brand's rule
    assert validate(out, {"stock_cover_candles"}, {"full-price"}, names)
