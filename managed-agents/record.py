"""The real Managed Agents recording behind the page, one step at a time.

Each step saves recorded API responses and fleet snapshots under recordings/ (key, workspace and
organisation fields removed). Creating agents, versions, memory stores and deployments calls no
model and costs nothing; only the two test sessions in step `test` use tokens (Claude Opus 5.5,
each session with a configured 15-cent budget; an in-flight model request can finish above it).

recordings/ holds the published run and stays the reference. For a run of your own, give an
empty folder with --recordings-dir (before or after the step); every step reads and writes there.

    ant auth login   # or export ANTHROPIC_API_KEY; the key is never written anywhere by this script
    python managed-agents/record.py setup      # environment, 2 brand rule stores, agent v1, 40 deployments (each paused at once)
    python managed-agents/record.py propose    # agent update -> v2 (the agency rule), then a stale update to show the 409
    python managed-agents/record.py test       # pin the 2 test brands to v2, run each once, check the briefings
    python managed-agents/record.py approve    # the rule approval, bound to release + brand list (ours, local)
    python managed-agents/record.py wave 1     # 10 more brands to v2, read back
    python managed-agents/record.py wave 2     # 28 more brands to v2, read back
    python managed-agents/record.py rollback 2 # wave 2 back to v1, read back; run it twice, the second changes nothing
    python managed-agents/record.py teardown   # archive everything, read it back, list what is still active
    python managed-agents/record.py costs      # cost of the two sessions from their usage (method in the README)

    python managed-agents/record.py --recordings-dir runs/mine setup   # a new run, in an empty folder
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rollout.core import (Approval, Release, TestResult, WaveState, brand_check, fleet_versions,  # noqa: E402
                          gate_wave, repin, rules_sha, rules_sha_of, session_cost)
from rollout.validator import extract_json, validate  # noqa: E402

OUT = ROOT / "recordings"
IDS = OUT / "ids.json"


def use_recordings_dir(path) -> None:
    """Every step reads and writes under `path` instead of the published recordings/."""
    global OUT, IDS
    OUT = Path(path).resolve()
    IDS = OUT / "ids.json"
MODEL = {"id": "claude-opus-5-5", "effort": "low"}
BUDGET = {"type": "limit", "max_list_cost": {"amount": "15", "currency": "USD"}}   # 15 cents, per session
SCHEDULE = {"type": "cron", "expression": "30 7 * * 1-5", "timezone": "Europe/Brussels"}
TAG = "landing-agent-rollout"
AGENCY_RULES = {"agency/stock-cover"}
DROP = re.compile(r"api_key|workspace|organization|organisation", re.I)
BRANDS = json.loads((ROOT / "data" / "brands.json").read_text(encoding="utf-8"))["brands"]
TEST = [b["id"] for b in BRANDS if b["group"] == "test"]
WAVES = {"1": [b["id"] for b in BRANDS if b["group"] == "wave-1"], "2": [b["id"] for b in BRANDS if b["group"] == "wave-2"]}
RULES = json.loads((ROOT / "data" / "brand_rules.json").read_text(encoding="utf-8"))


def clean(o):
    if hasattr(o, "model_dump"):
        o = o.model_dump(mode="json", exclude_none=False)
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items() if not DROP.search(k)}
    if isinstance(o, list):
        return [clean(v) for v in o]
    if isinstance(o, str) and o.startswith("sk-ant"):
        return "[removed]"
    return o


def save(rel: str, obj) -> None:
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(clean(obj), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("saved", p)


def ids() -> dict:
    return json.loads(IDS.read_text()) if IDS.is_file() else {}


def put_ids(**kw) -> None:
    d = ids()
    d.update(kw)
    IDS.parent.mkdir(parents=True, exist_ok=True)
    IDS.write_text(json.dumps(d, indent=2) + "\n")


def client():
    import anthropic
    return anthropic.Anthropic()   # ANTHROPIC_API_KEY, or the profile from `ant auth login`


class ManagedBackend:
    """rollout.core.Backend over the Managed Agents API, limited to this demo's deployments."""

    def __init__(self, c, agent_id: str):
        self.c, self.agent_id = c, agent_id

    def list_deployments(self):
        out = []
        for d in self.c.beta.deployments.list(agent_id=self.agent_id, limit=20):   # the SDK follows every page
            if d.archived_at is None and (d.metadata or {}).get("demo") == TAG:
                out.append({"id": d.id, "version": d.agent.version})
        return out

    def pinned_version(self, dep: str) -> int:
        return self.c.beta.deployments.retrieve(dep).agent.version

    def pin(self, dep: str, version: int) -> int:
        self.c.beta.deployments.update(dep, agent={"type": "agent", "id": self.agent_id, "version": version})
        return self.pinned_version(dep)


def brand_message(b: dict) -> str:
    wk = ROOT / "data" / "weeks" / f"{b['id']}.json"
    lines = [f"Brand id: {b['id']}", f"Brand: {b['name']} ({b['category']})"]
    if wk.is_file():
        data = json.loads(wk.read_text(encoding="utf-8"))
        lines += [f"Period: {data['period']}", "", "Context:"] + [f"- {c}" for c in data["context"]]
        lines += ["", "Metrics (id | label | this week | previous week | target):"]
        for m in data["metrics"]:
            lines.append(f"- {m['id']} | {m['label']} | {m['value']} {m['unit']} | {m['previous']} {m['unit']} | "
                         f"{str(m['target']) + ' ' + m['unit'] if 'target' in m else '-'}")
    lines += ["", f"Read the rules for brand id {b['id']} as your instructions say, then write today's briefing "
                  "as the JSON object described in your instructions."]
    return "\n".join(lines)


def tools():
    return [{"type": "agent_toolset_20260401",
             "default_config": {"enabled": False, "permission_policy": {"type": "always_allow"}},
             "configs": [{"name": "read", "enabled": True}, {"name": "glob", "enabled": True}]}]


# ---------------------------------------------------------------- steps
def setup(c):
    d = ids()
    if d.get("deployments"):
        raise SystemExit(f"setup already ran ({IDS})")
    env = c.beta.environments.create(name="landing-rollout-demo", config={"type": "cloud", "networking": {"type": "limited"}})
    put_ids(environment=env.id)
    save("01-setup/environment.json", env)
    stores = {}
    for bid in TEST:
        name = next(b["name"] for b in BRANDS if b["id"] == bid)
        st = c.beta.memory_stores.create(name=f"Rules: {name}",
                                         description=f"{name}'s own rules for its agents. Mounted read-only on {name}'s deployment only.")
        for f in sorted((ROOT / "data" / "rules" / bid).glob("*.md")):
            c.beta.memory_stores.memories.create(st.id, path=f"/{bid}/morning-briefing/{f.name}", content=f.read_text(encoding="utf-8"))
        stores[bid] = st.id
        save(f"01-setup/store_{bid}.json", st)
    put_ids(stores=stores)
    agent = c.beta.agents.create(name="Morning briefing (demo)", model=MODEL,
                                 system=(ROOT / "managed-agents" / "system_v1.md").read_text(encoding="utf-8"),
                                 tools=tools(), metadata={"demo": TAG})
    put_ids(agent=agent.id)
    save("01-setup/agent_v1.json", agent)
    deps = {}
    for b in BRANDS:
        res = []
        if b["id"] in stores:
            res = [{"type": "memory_store", "memory_store_id": stores[b["id"]], "access": "read_only",
                    "instructions": "This brand's own rules. One file per rule under <brand id>/morning-briefing/. Read-only."}]
        dep = c.beta.deployments.create(
            name=f"{b['name']} morning briefing (demo)", agent={"type": "agent", "id": agent.id, "version": agent.version},
            environment_id=env.id, schedule=SCHEDULE, budget=BUDGET, resources=res,
            metadata={"demo": TAG, "brand": b["id"], "group": b["group"]},
            initial_events=[{"type": "user.message", "content": [{"type": "text", "text": brand_message(b)}]}])
        paused = c.beta.deployments.pause(dep.id)          # paused the moment it exists
        deps[b["id"]] = dep.id
        put_ids(deployments=deps)
        if b["id"] in TEST or b["id"] == BRANDS[2]["id"]:
            save(f"01-setup/deployment_{b['id']}_created.json", dep)
            save(f"01-setup/deployment_{b['id']}_paused.json", paused)
    snap = {k: clean(c.beta.deployments.retrieve(v)) for k, v in deps.items()}
    save("01-setup/fleet_read_back.json", {k: {"id": v["id"], "status": v["status"], "paused_reason": v["paused_reason"],
                                               "agent": v["agent"], "last_run_at": (v.get("schedule") or {}).get("last_run_at"),
                                               "upcoming_runs_at": (v.get("schedule") or {}).get("upcoming_runs_at")}
                                           for k, v in snap.items()})
    print("40 deployments created and paused:", sum(1 for v in snap.values() if v["status"] == "paused"))


def propose(c):
    d = ids()
    if d.get("agent_v2"):
        raise SystemExit("already proposed")
    v2 = c.beta.agents.update(d["agent"], version=1, system=(ROOT / "managed-agents" / "system_v2.md").read_text(encoding="utf-8"))
    put_ids(agent_v2=v2.version)
    save("02-propose/agent_v2.json", v2)
    import anthropic
    try:   # a second editor still holding version 1 tries to change the agent
        c.beta.agents.update(d["agent"], version=1, description="edit from a stale copy")
        save("02-propose/stale_update.json", {"unexpected": "accepted"})
    except anthropic.APIStatusError as e:
        save("02-propose/stale_update.json", {"status_code": e.status_code, "error": clean(e.body)})
    save("02-propose/versions.json", list(c.beta.agents.versions.list(d["agent"])))


def wait_idle(c, sid: str, limit_s: int = 600):
    t0 = time.time()
    while time.time() - t0 < limit_s:
        s = c.beta.sessions.retrieve(sid)
        if s.status in ("idle", "terminated"):
            return s
        time.sleep(4)
    raise SystemExit(f"session {sid} still {s.status} after {limit_s}s")


def final_json(events: list):
    msgs = [e for e in events if e.get("type") == "agent.message"]
    if not msgs:
        return None, "no agent.message"
    text = "".join(b.get("text", "") for b in msgs[-1].get("content") or [] if b.get("type") == "text")
    try:
        return extract_json(text), None
    except Exception as e:  # noqa: BLE001
        return None, f"final message is not JSON: {e}"


def test(c):
    d = ids()
    if d.get("sessions"):
        raise SystemExit("test runs already recorded")
    be = ManagedBackend(c, d["agent"])
    st = WaveState.load(OUT / "state" / "test.json")
    repin(be, [d["deployments"][b] for b in TEST], d["agent_v2"], st)
    sessions, runs = {}, {}
    for bid in TEST:
        drun = c.beta.deployments.run(d["deployments"][bid])
        save(f"03-test/{bid}/deployment_run.json", drun)
        sessions[bid], runs[bid] = drun.session_id, drun.id
        put_ids(sessions=sessions, runs=runs)
    for bid in TEST:
        s = wait_idle(c, sessions[bid])
        ev = [clean(e) for e in c.beta.sessions.events.list(sessions[bid])]
        save(f"03-test/{bid}/session.json", s)
        save(f"03-test/{bid}/events.json", ev)
        out, err = final_json(ev)
        data = json.loads((ROOT / "data" / "weeks" / f"{bid}.json").read_text(encoding="utf-8"))
        rule_ids = {r["id"] for r in RULES[bid]} | AGENCY_RULES
        names = {b["name"] for b in BRANDS} | {"Mosa", "Rivage", "Atelier", "Maison"}
        errors = [err] if err else validate(out, {m["id"] for m in data["metrics"]}, rule_ids, names)
        chk = brand_check(out, errors, RULES[bid], AGENCY_RULES)
        save(f"03-test/{bid}/briefing.json", {"agent_version": d["agent_v2"], "briefing": out, "validation_errors": errors, "check": chk})
        print(bid, s.status, (out or {}).get("recommendation", {}).get("kind"), chk)


def release(d) -> Release:
    return Release(d["agent"], d["agent_v2"], (), tuple((b, rules_sha(ROOT / "data" / "rules" / b)) for b in TEST))


def rules_read(events: list) -> list[tuple[str, str]]:
    """The rule files a session actually read, rebuilt from its own `read` tool results."""
    calls = {e["id"]: e["input"]["file_path"] for e in events
             if e.get("type") == "agent.tool_use" and e.get("name") == "read"}
    out = []
    for e in events:
        path = calls.get(e.get("tool_use_id")) if e.get("type") == "agent.tool_result" else None
        if path and not e.get("is_error"):
            text = "".join(b.get("text", "") for b in e.get("content") or [] if b.get("type") == "text")
            out.append((path.rsplit("/", 1)[-1], "".join(re.sub(r"^\d+\t", "", ln) for ln in text.splitlines(keepends=True))))
    return out


def tests_recorded(d, out_dir: Path | None = None) -> list[TestResult]:
    """Test results as recorded, each bound to what its session ran: the agent version and skills
    the API reports in session.json, and the brand rules the session read (events.json)."""
    base = out_dir or OUT
    out = []
    for bid in TEST:
        p = base / "03-test" / bid / "briefing.json"
        if not p.is_file():
            out.append(TestResult(bid, bool(d.get("sessions", {}).get(bid)), False, False))
            continue
        b = json.loads(p.read_text())
        s = json.loads((base / "03-test" / bid / "session.json").read_text())
        ev = json.loads((base / "03-test" / bid / "events.json").read_text())
        ag = s["agent"]
        version = b["agent_version"] if b["agent_version"] == ag["version"] else None   # both must agree
        skills = tuple((k.get("skill_id", ""), str(k.get("version", ""))) for k in ag.get("skills") or [])
        ran = Release(ag["id"], ag["version"], skills, ((bid, rules_sha_of(rules_read(ev))),))
        out.append(TestResult(bid, True, b["briefing"] is not None, b["check"]["passed"], version, ran.fingerprint()))
    return out


def approved_scope() -> list[str]:
    return TEST + WAVES["1"] + WAVES["2"]


def approve(c):
    d = ids()
    if (OUT / "04-approve" / "rule_approval.json").is_file():
        raise SystemExit("approval already recorded; a new release or brand list needs a new approval file")
    rel = release(d)
    a = Approval("rule", "brand lead (fictional)", "approved", Approval.scope_fingerprint(rel, approved_scope()),
                 rel.agent_version, tuple(approved_scope()))
    save("04-approve/rule_approval.json", {"kind": a.kind, "by": a.by, "decision": a.decision, "fingerprint": a.fingerprint,
                                           "release": {"agent_version": rel.agent_version, "skills": list(rel.skills),
                                                       "brand_rules_sha": dict(rel.brand_rules_sha)},
                                           "brands": approved_scope(), "at": datetime.now(timezone.utc).isoformat()})


def load_approval() -> Approval | None:
    p = OUT / "04-approve" / "rule_approval.json"
    if not p.is_file():
        return None
    j = json.loads(p.read_text())
    return Approval(j["kind"], j["by"], j["decision"], j["fingerprint"], j["release"]["agent_version"], tuple(j["brands"]))


def wave(c, n: str):
    d = ids()
    gate_wave(tests_recorded(d), load_approval(), release(d), approved_scope(), WAVES[n], TEST)
    be = ManagedBackend(c, d["agent"])
    st = WaveState.load(OUT / "state" / f"wave-{n}.json")
    got = repin(be, [d["deployments"][b] for b in WAVES[n]], d["agent_v2"], st)
    snapshot(c, d, f"05-wave-{n}")
    print("wave", n, "read back:", sorted(set(got.values())))


def rollback(c, n: str):
    d = ids()
    be = ManagedBackend(c, d["agent"])
    st = WaveState.load(OUT / "state" / f"rollback-{n}.json")
    before = dict(st.done)
    calls = []
    orig_pin = be.pin
    be.pin = lambda dep, v: (calls.append(dep), orig_pin(dep, v))[1]
    repin(be, [d["deployments"][b] for b in WAVES[n]], 1, st)
    k = len([p for p in (OUT / "06-rollback").glob("pass-*.json")]) + 1 if (OUT / "06-rollback").is_dir() else 1
    save(f"06-rollback/pass-{k}.json", {"wave": n, "updates_sent": len(calls), "already_at_target": len(WAVES[n]) - len(calls),
                                        "resumed_from_state": len(before), "at": datetime.now(timezone.utc).isoformat()})
    snapshot(c, d, f"06-rollback/after-pass-{k}")


def snapshot(c, d, rel: str):
    be = ManagedBackend(c, d["agent"])
    by_id = fleet_versions(be)
    inv = {v: k for k, v in d["deployments"].items()}
    save(f"{rel}/fleet_read_back.json", {"read_at": datetime.now(timezone.utc).isoformat(), "listed": len(by_id),
                                         "versions": {inv[k]: v for k, v in by_id.items() if k in inv}})


def teardown(c):
    d = ids()
    res = {"deployments": {}}
    for bid, dep in d["deployments"].items():
        res["deployments"][bid] = clean(c.beta.deployments.archive(dep)).get("archived_at")
    for bid, sid in (d.get("sessions") or {}).items():
        res[f"session_{bid}"] = clean(c.beta.sessions.archive(sid)).get("archived_at")
    res["agent"] = clean(c.beta.agents.archive(d["agent"])).get("archived_at")
    res["environment"] = clean(c.beta.environments.archive(d["environment"])).get("archived_at")
    for bid, st in d["stores"].items():
        res[f"store_{bid}"] = clean(c.beta.memory_stores.archive(st)).get("archived_at")
    save("99-teardown/archive_responses.json", res)
    chk = {"checked_at": datetime.now(timezone.utc).isoformat(), "deployments": {}}
    for bid, dep in d["deployments"].items():
        x = clean(c.beta.deployments.retrieve(dep))
        chk["deployments"][bid] = {"archived_at": x["archived_at"], "status": x["status"],
                                   "last_run_at": (x.get("schedule") or {}).get("last_run_at"),
                                   "upcoming_runs_at": (x.get("schedule") or {}).get("upcoming_runs_at")}
    for k, fn, i in [("agent", c.beta.agents.retrieve, d["agent"]), ("environment", c.beta.environments.retrieve, d["environment"])]:
        chk[k] = clean(fn(i)).get("archived_at")
    for bid, st in d["stores"].items():
        chk[f"store_{bid}"] = clean(c.beta.memory_stores.retrieve(st)).get("archived_at")
    for bid, sid in (d.get("sessions") or {}).items():
        s = clean(c.beta.sessions.retrieve(sid))
        chk[f"session_{bid}"] = {"archived_at": s.get("archived_at"), "status": s.get("status")}
    ours = set(d["deployments"].values())
    still = [x.id for x in c.beta.deployments.list(limit=20) if x.id in ours and x.archived_at is None]
    chk["not_archived_deployments_listed"] = still
    chk["deployment_runs"] = {bid: [clean(r).get("trigger_context") for r in c.beta.deployment_runs.list(deployment_id=dep)]
                              for bid, dep in d["deployments"].items() if bid in TEST}
    save("99-teardown/read_back.json", chk)
    print("not archived:", still, "| agent", chk["agent"], "| env", chk["environment"])


def costs(c):
    d = ids()
    rows = []
    for bid, sid in d["sessions"].items():
        s = clean(c.beta.sessions.retrieve(sid))
        rows.append({"brand": bid, "session": sid, "usage": s.get("usage"), "budget": s.get("budget"),
                     "computed_list_cost_usd": session_cost(s.get("usage"))})
    total = round(sum(r["computed_list_cost_usd"] or 0 for r in rows), 6)
    save("costs.json", {"sessions": rows, "computed_total_usd": total,
                        "method": "tokens and active_seconds from each session's usage, at Claude Opus 5.5 list prices: "
                                  "$4/MTok input, $20/MTok output, $5/MTok 5-minute cache writes, $8/MTok 1-hour cache writes, "
                                  "$0.20/MTok cache reads, plus $0.08 per hour of active session runtime. usage.list_cost is "
                                  "also kept as the API reports it (rounded to the cent)."})
    print("computed total USD", total, [(r["brand"], r["computed_list_cost_usd"]) for r in rows])


STEPS = {"setup": setup, "propose": propose, "test": test, "approve": approve, "teardown": teardown, "costs": costs}

USAGE = ("usage: record.py [--recordings-dir DIR] setup | propose | test | approve | wave 1|2 | rollback 1|2 | teardown | costs\n"
         "       DIR defaults to recordings/ (the published run); give an empty folder for a run of your own.")

if __name__ == "__main__":
    a = sys.argv[1:]
    if "--recordings-dir" in a:
        i = a.index("--recordings-dir")
        if i + 1 >= len(a) or a[i + 1].startswith("-") or a[i + 1] in STEPS or a[i + 1] in ("wave", "rollback"):
            sys.exit("--recordings-dir needs a folder\n" + USAGE)
        use_recordings_dir(a[i + 1])
        a = a[:i] + a[i + 2:]
    ok = (len(a) == 1 and a[0] in STEPS) or (len(a) == 2 and a[0] in ("wave", "rollback") and a[1] in WAVES)
    if not ok:
        sys.exit(USAGE)
    cl = client()
    if a[0] == "wave":
        wave(cl, a[1])
    elif a[0] == "rollback":
        rollback(cl, a[1])
    else:
        STEPS[a[0]](cl)
