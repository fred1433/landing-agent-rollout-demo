# One rule, forty client agents: tested, approved, rolled out in waves, rolled back

A morning briefing agent on **Claude Managed Agents**, deployed once per brand for **forty made-up
brands**. A colleague's rule for every brand becomes agent version 2. It runs on two brands first,
passes each brand's own checks, gets a brand lead's approval, moves to the other deployments in two
waves, and the second wave is rolled back to version 1.

Page: https://theaipipe.com/demos/landing-agent-rollout/

**What is real here, and what is not**

| | |
|---|---|
| Ran on Managed Agents (8 Dec 2026) | One environment, one agent (`claude-opus-5-5`, low effort) in two versions, two brand rule stores, forty deployments with a weekday 07:30 Europe/Brussels schedule, each paused the moment it was created. Two manual runs (one per test brand). Each session had a configured 15-cent budget. An in-flight model request can finish above that threshold. Every re-pin read back from the API. Then everything archived and read back. Recorded API responses and fleet snapshots in `recordings/`. |
| Ran on this machine | The brand checks on the two briefings, the approval and the gate (`rollout/core.py`), the cost arithmetic. |
| Made up | The forty brands, their numbers and rules, the brand lead and her two notes. |
| Not connected | Slack, client email, ad platforms. The page and the tests say so where it matters. |
| Spend | $0.073 at list prices for the two sessions (`recordings/costs.json`); the API reports 4 and 3 cents, rounded. |

## Where a rule lives

- **A rule for every brand** goes into the agent's instructions (or a skill pinned to an explicit
  version). That makes a new agent version. Deployments keep their version until someone re-pins
  them, so the rule can be tested on two brands, rolled out in waves and rolled back.
- **A rule for one brand** stays in that brand's own memory store, mounted read-only on that brand's
  deployment only. Maison Rivage's full-price rule is invisible to Atelier Mosa's agent.
- Writing a shared rule into a memory store every deployment reads would skip all of that: it reaches
  every brand on its next run. Memory has its own version history, but a deployment's agent pin does
  not freeze it.

## The guided path for your team

| To... | Edit or run | What happens |
|---|---|---|
| Change a rule for every brand | `managed-agents/system_v2.md` (copy the current version, add the sentence) | `record.py propose` updates the agent with the version you read; if someone changed it since, the API answers 409 and nothing is overwritten. |
| Change a rule for one brand | `data/rules/<brand>/<rule>.md` and `data/brand_rules.json` | Only that brand's store and fingerprint change (test: `test_an_exception_for_brand_a_changes_nothing_for_brand_b`). |
| Test it | `record.py test` | Pins the two test brands to the new version, runs each once, checks each briefing against that brand's rules. Each result is bound to the agent version and the brand rules its session actually read. |
| Approve it | `record.py approve` | Records the approval bound to the release (agent version, pinned skills, brand rule files) and the brand list. A new version or one more brand voids it. |
| Roll it out | `record.py wave 1`, then `wave 2` | Refused unless both test brands passed on this exact release (same agent version, same fingerprint), with one result each and none from another brand, and the wave is inside the approved list. One update per deployment, read back, progress written after each. |
| Go back | `record.py rollback 2` | Re-pins the wave to version 1 and reads it back. Run it again: it sends nothing. Restores the pinned agent version for future runs. Brand memory is unchanged in this demo. It does not unsend a message or undo an ad change. |

Two approvals stay separate. The **rule** approval is ours (`rollout/core.py`). A message to a client or
a change to ad spend belongs behind a tool whose permission policy is `always_ask`, native to
Managed Agents: the session stops until a person answers. Not connected in this demo, and nothing
here uses `auto`.

## Try it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q                  # no key, no network
.venv/bin/python managed-agents/record.py      # prints the steps
.venv/bin/python scripts/export_page_data.py   # rebuilds site/data.js from recordings/
```

Against your own organisation, write into an empty folder: `recordings/` holds the published run and
stays the reference example (its ids are archived, so steps pointed at it refuse or fail). Setup,
propose, test and approve refuse to run twice in the same folder; waves and rollback can be rerun and
send nothing the second time.

```bash
ant auth login   # or set ANTHROPIC_API_KEY
R="--recordings-dir runs/mine"
.venv/bin/python managed-agents/record.py $R setup      # environment, rule stores, agent v1, 40 paused deployments
.venv/bin/python managed-agents/record.py $R propose    # agent v2, and a stale edit that gets the 409
.venv/bin/python managed-agents/record.py $R test       # the only step that uses tokens: two sessions
.venv/bin/python managed-agents/record.py $R approve
.venv/bin/python managed-agents/record.py $R wave 1
.venv/bin/python managed-agents/record.py $R wave 2
.venv/bin/python managed-agents/record.py $R rollback 2
.venv/bin/python managed-agents/record.py $R costs
.venv/bin/python managed-agents/record.py $R teardown   # archives everything and reads it back
```

What the tests cover (`tests/test_rollout.py`): a red test on one brand stops every wave; green tests
of version 2 never clear version 3, nor a release with other brand rules; one test brand alone, or a
result from a brand outside the test group, is refused; the recorded runs are bound to the version and
rules their sessions read; brand words are matched whole ("sales" and "wholesale" are not "sale"), and
a promotion is blocked on a full-price brand even without the word; a deployment read back on the
wrong version stops the wave; `--recordings-dir` writes only into its own folder; an update
failing at the 23rd deployment leaves a readable state and the rerun finishes without switching any
deployment twice; a rollback run twice sends nothing the second time; a stale agent update is
refused (and the real 409 is in `recordings/02-propose/`); the deployment list is read across every
page (the API was listed 20 at a time); the 07:30 Brussels schedule follows daylight saving and
matches the API's `upcoming_runs_at`; an approval breaks when the scope or the version changes, with a different answer for each; a
started session is never shown as passed; cost exists only for sessions that ran.

## Cost, and how it is computed

From each session's own `usage`: tokens at Claude Opus 5.5 list prices ($4 per million input tokens,
$20 output, $5 for five-minute cache writes, $0.20 for cache reads) plus $0.08 per hour of active
runtime. The API's `usage.list_cost` is rounded to the cent, so both are kept. Nothing is multiplied
out to the thirty-eight brands that never ran.

| Brand | Tokens in / cache write / cache read / out | Active | Computed | API |
|---|---|---|---|---|
| Atelier Mosa | 6 / 6,751 / 6,401 / 409 | 5.5 s | $0.0434 | 4 cents |
| Maison Rivage | 6 / 3,794 / 9,291 / 434 | 5.8 s | $0.0297 | 3 cents |

## Files

| Path | What it is |
|---|---|
| `rollout/core.py` | Release, approvals, brand checks, gate, wave and rollback loop with its state file, cost, schedule. |
| `rollout/validator.py` | Rejects digits, currency and names in the model's free text: the page prints numbers and names from the data. |
| `managed-agents/record.py` | The recorder: every step above, saving the API's JSON (keys, workspace and organisation fields removed). |
| `managed-agents/system_v1.md`, `system_v2.md` | The agent's instructions; version 2 adds one sentence. |
| `data/` | The forty brands, the two test brands' numbers and rule files. |
| `recordings/` | Recorded API responses and fleet snapshots: the two sessions' events, the read-backs after each wave, the archive read-back. |
| `site/` | The page. `data.js` is built by `scripts/export_page_data.py`. |

One gap in the recordings: `recordings/04-approve/rule_approval.json` was regenerated at 14:51 UTC, after the run (same release and brand list). The approval file the wave gate read before wave 1 (14:43 UTC) was overwritten and is not kept; `record.py wave` refuses to start without one.

Built by Frederic de Lavenne de Choulot, The AI Pipe. Write to frederic@theaipipe.com, or pick a
time at https://cal.theaipipe.com.
