"""Builds site/data.js from recordings/ and data/. The page prints only what is here.

Every value shown on the page has an origin label:
  "recorded"  - read from the Managed Agents API on 8 Dec 2026 (recordings/)
  "local"     - computed by rollout/core.py when the page is built (brand checks, gates, cost arithmetic)
  "fictional" - the made-up brands, their numbers and the two handwritten notes
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rollout.core import Approval, Refused, Release, TestResult, brand_check, check_approval, gate_wave, rules_sha  # noqa: E402

R = ROOT / "recordings"
_spec = importlib.util.spec_from_file_location("record", ROOT / "managed-agents" / "record.py")
record = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(record)   # reads files only; no client is created


def j(p):
    return json.loads((R / p).read_text(encoding="utf-8"))


def main() -> dict:
    ids = j("ids.json")
    brands = json.loads((ROOT / "data" / "brands.json").read_text(encoding="utf-8"))["brands"]
    dep2brand = {v: k for k, v in ids["deployments"].items()}
    setup = j("01-setup/fleet_read_back.json")
    v_setup = {b: x["agent"]["version"] for b, x in setup.items()}
    test_state = j("state/test.json")["done"]
    v_test = dict(v_setup, **{dep2brand[d]: v for d, v in test_state.items()})
    w1 = j("05-wave-1/fleet_read_back.json")
    w2 = j("05-wave-2/fleet_read_back.json")
    rb1 = j("06-rollback/after-pass-1/fleet_read_back.json")
    p1, p2 = j("06-rollback/pass-1.json"), j("06-rollback/pass-2.json")
    tests = {}
    for b in (x["id"] for x in brands if x["group"] == "test"):
        br = j(f"03-test/{b}/briefing.json")
        week = json.loads((ROOT / "data" / "weeks" / f"{b}.json").read_text(encoding="utf-8"))
        rules = [{"id": f.stem, "text": f.read_text(encoding="utf-8").split("\n", 1)[1].strip()}
                 for f in sorted((ROOT / "data" / "rules" / b).glob("*.md"))]
        cost = next(r for r in j("costs.json")["sessions"] if r["brand"] == b)
        brand_rules = json.loads((ROOT / "data" / "brand_rules.json").read_text(encoding="utf-8"))[b]
        check = brand_check(br["briefing"], br["validation_errors"], brand_rules, record.AGENCY_RULES)   # checked again now
        if check != br["check"]:
            raise SystemExit(f"{b}: the brand check gives {check} today, the recording says {br['check']}")
        tests[b] = {"briefing": br["briefing"], "check": check, "metrics": week["metrics"], "period": week["period"],
                    "rules": rules, "agent_version": br["agent_version"],
                    "cost_usd": cost["computed_list_cost_usd"], "api_list_cost_cents": int(cost["usage"]["list_cost"]["amount"]),
                    "active_seconds": cost["usage"]["active_seconds"],
                    "tokens": {"input": cost["usage"]["input_tokens"], "output": cost["usage"]["output_tokens"],
                               "cache_write": cost["usage"]["cache_creation"]["ephemeral_5m_input_tokens"],
                               "cache_read": cost["usage"]["cache_read_input_tokens"]},
                    "session": cost["session"], "budget_cents": int(cost["budget"]["max_list_cost"]["amount"])}
    v1 = (ROOT / "managed-agents" / "system_v1.md").read_text(encoding="utf-8")
    v2 = (ROOT / "managed-agents" / "system_v2.md").read_text(encoding="utf-8")
    added = [l for l in v2.split("\n") if l and l not in v1.split("\n")]
    stale = j("02-propose/stale_update.json")

    # what the gates answer, produced by the same logic the recorder used
    test_ids = [x["id"] for x in brands if x["group"] == "test"]
    all_ids = [x["id"] for x in brands]
    rel = Release(ids["agent"], ids["agent_v2"], (), tuple((b, rules_sha(ROOT / "data" / "rules" / b)) for b in test_ids))
    appr = j("04-approve/rule_approval.json")
    a = Approval(appr["kind"], appr["by"], appr["decision"], appr["fingerprint"], appr["release"]["agent_version"], tuple(appr["brands"]))
    recorded = record.tests_recorded(ids, R)            # each bound to the version and rules its session ran
    v3 = Release(ids["agent"], ids["agent_v2"] + 1, (), rel.brand_rules_sha)
    a3 = Approval("rule", a.by, "approved", Approval.scope_fingerprint(v3, all_ids), v3.agent_version, tuple(all_ids))
    red = [recorded[0], TestResult(**dict(recorded[1].__dict__, check_passed=False))]
    gates = {}
    for key, fn in {
        "recorded": lambda: gate_wave(recorded, a, rel, all_ids, all_ids, test_ids),
        "scope_widened": lambda: check_approval(a, "rule", rel, all_ids + ["a-41st-brand"]),
        "version_changed": lambda: check_approval(a, "rule", v3, all_ids),
        "refused": lambda: check_approval(Approval("rule", a.by, "refused", a.fingerprint, a.agent_version, a.brands), "rule", rel, all_ids),
        "red_test": lambda: gate_wave(red, a, rel, all_ids, all_ids, test_ids),
        "tests_other_version": lambda: gate_wave(recorded, a3, v3, all_ids, all_ids, test_ids),
        "external_from_rule": lambda: check_approval(a, "external", rel, all_ids),
    }.items():
        try:
            fn()
            gates[key] = {"code": "accepted"}
        except Refused as e:
            gates[key] = {"code": e.code}
    if gates["recorded"]["code"] != "accepted":
        raise SystemExit("the recorded tests and approval no longer pass the gate: " + gates["recorded"]["code"])
    td = j("99-teardown/read_back.json")
    data = {
        "recorded_on": "8 December 2026",
        "brands": brands,
        "versions": {"proposed": v_setup, "tested": v_test, "approved": v_test, "wave1": w1["versions"],
                     "wave2": w2["versions"], "rolledback": rb1["versions"]},
        "listed": {"wave1": w1["listed"], "wave2": w2["listed"], "rolledback": rb1["listed"]},
        "rollback_passes": [{"updates_sent": p1["updates_sent"], "already": p1["already_at_target"]},
                            {"updates_sent": p2["updates_sent"], "already": p2["already_at_target"]}],
        "tests": tests,
        "rule_added": added,
        "stale_update": {"status": stale["status_code"], "message": stale["error"]["error"]["message"]},
        "approval": {"by": appr["by"], "brands": len(appr["brands"]), "agent_version": appr["release"]["agent_version"]},
        "wave1_read_at": w1["read_at"],
        "gates": gates,
        "model": "Claude Opus 5.5",
        "teardown": {"deployments_archived": sum(1 for v in td["deployments"].values() if v["archived_at"]),
                     "deployments": len(td["deployments"]),
                     "schedule_fired": sum(1 for v in td["deployments"].values() if v["last_run_at"]),
                     "still_listed": len(td["not_archived_deployments_listed"]),
                     "agent": bool(td["agent"]), "environment": bool(td["environment"]),
                     "sessions": sum(1 for k, v in td.items() if k.startswith("session_") and v["archived_at"])},
        "ids": {"agent": ids["agent"], "environment": ids["environment"],
                "sessions": ids["sessions"], "deployments_sample": {b: ids["deployments"][b] for b in test_ids}},
        "total_cost_usd": j("costs.json")["computed_total_usd"],
    }
    (ROOT / "site" / "data.js").write_text("window.ROLLOUT = " + json.dumps(data, ensure_ascii=False, indent=1) + ";\n", encoding="utf-8")
    return data


if __name__ == "__main__":
    d = main()
    print("site/data.js written;", {k: v["code"] for k, v in d["gates"].items()})
