# The primus seat: a design spike

Issue and pull request numbers here are from the project's earlier, private tracker.

Status: accepted 2026-12-06 (the legatus, coord 1560). The decisions are in the section "Decisions" at the end, and the text below follows them. No code. Every claim cites code at origin/main of
the repo named: cabal 8069b5a, daedalus b46ad0c, agents 859e3a1, ergon 3c1e32e, liminal at its
origin/main on 2026-12-06. Line numbers are of those files at those commits.

The seat, from the design (section 4.1 of the ergon-for-anyone design): a long-lived Claude Code agent
whose only tools are the work ledger (create a task, read an outcome, answer or raise a question,
finish the run). It prepares each brief from the three curators. It cannot write code or merge.

## Summary

| Question | Short answer |
| --- | --- |
| 1. Surface | None of the five candidates exists as the seat needs it. Decided: the ergon MCP server (`ledger_mcp`), a thin client over cabal, wired through daedalus's `provider: mcp`, the way Prudence's review tool is. The ledger stays in cabal. |
| 2. Bundle | `primus/` in tenishai/agents, shipped as a plain path bundle (`bundle =`). No new set-file key, no `seat =` or `fate =`. Issue 58 later moves it to a `git+` source. |
| 3. Denial | Enforced by the engine's tool list and the bundle's allowlist, not by the prompt. The prompt only says why. Two caveats are open, listed once in question 3, each with a test to write. |
| 4. Curators | Through the same MCP server, which calls liminal's memory handler and cabal's personas. A stranger's set has none of our techne, so the first build ships empty stores and a degraded brief. A curator that is down also degrades the brief to "no knowledge", and the report says so. |
| 5. Waking | `cbl dispatch --notify` (PR 527, merged) is already what a ledger write calls. A wake is a new task and a fresh Claude Code query, so the ledger is the only memory between wakes (the agent's home holds only a seven-day journal of finished tasks, which the seat does not recall; see the end of this section). |

## 1. Surface: how does a daedalus claude-code agent get ledger tools?

How tools reach a claude-code agent today. The engine serves the bundle's tools to Claude Code as one
in-process SDK MCP server named `daedalus` (daedalus `engines/claude_code.py:149-157`). The tools are
the ones the bundle's `tools.allow` ceiling admits (`bundle.py:494`, `agent.py:1529`, refusal at
`agent.py:1566`). Where they come from is the bundle's single `tools.provider`
(`bundle.py:471`: `none`, `mcp`, `liminal` or `colleagues`), picked in one if/elif chain
(`agent.py:649-690`). So an agent has one primary provider, and the others stack only as the built-in
groups, the GitHub sidecar and similar.

| Candidate | Exists today? | What it lacks |
| --- | --- | --- |
| An MCP server cabal serves | No. Nothing in cabal `src` serves MCP (a search for FastMCP and `mcp.server` finds only an auth scope string, `core/routes/auth.py:267`). | Everything: tools, auth and a home for the code. |
| `cbl` through a Bash allowlist | `cbl dispatch --detach --notify`, `cbl task <id>` and `cbl task <id> --answer` exist (cabal 0.6.1 `cli/main.py`: `dispatch` at `:295`, the `--notify` option at `:344`, `task` at `:469`, the `--answer` option at `:494`). `ergon cbl` runs it against a set with the operator login (ergon `cli.py:386`). | Bash is a Claude Code built-in. Allowing it hands the seat a shell (see question 3), and the operator token behind `ergon cbl` is the whole cabal's. There is also no ledger behind `cbl`: it dispatches, it does not record a task, a wake or a done-check. |
| A2A client tools in daedalus | Partly: `colleagues.list_colleagues`, `colleagues.ask_colleague`, `colleagues.remember` (`tools/colleagues.py:418-460`). | `ask_colleague` is a blocking call with a per-answer cap on asks (`colleagues.py:212`, `430-433`, `706`), no detach, no notify, no answer or cancel. It is also a second provider, and a bundle has one (`agent.py:649-690`). |
| cabal's `PrimusPersona` loop | Yes (`agents/primus.py:135`). | It is a cabal-hosted LLM persona that plans, fans out to legs and aggregates inside one task (`primus.py:1-19`), calling cabal's own LiteLLM client. It is not a Claude Code agent and has no ledger. The design keeps it as a mechanism inside one task, not as the seat. |
| liminal's `cabal` handler | Yes, and the closest fit: `agents`, `send`, `task`, `tasks`, `inbox`, `answer`, `cancel` (liminal `handlers/cabal.py:58-64`, `152-245`), always `returnImmediately` (`:335`). | It was written for a person's outside agent. It holds one cabal token per target in the caller's secret set (`token_key`, `:80`; docstring at the top of the file) and ergon does not populate those. `send` takes no notify and no claim, and nothing in it is a ledger: no task row, no done-check, no finish-the-run. It needs `provider: liminal`, which excludes the other provider. The scope it requires is `cabal:dispatch` (`:55`) while ergon mints agent tokens with scope `dispatch` (ergon `suite.py:374-377`); whether liminal treats these as the same is unverified and should be tested before anyone relies on it. |

Decision: a small stdio MCP server in ergon, `ledger_mcp` (`python -m ergon.ledger_mcp`), a thin client over cabal and not a store, declared
in the primus bundle with `provider: mcp` and `servers: [...]`, exactly the shape of Prudence's review
tool (agents `prudence/agent.yaml:25-28`, allowlist at `:54`, per-task fields bound in `bind` at
`:43-44`). Reasons:

- The ledger stays in cabal (Rich, 2026-11-29). Tasks, subscriptions and waits live in cabal's database.
  ergon keeps only worktree receipts and the run record. `ledger_mcp` holds no state of its own: it
  calls cabal, so "a primus that dies loses no state" holds with no extra moving part.
- Fifteen tools, named for the seat and no more (seven in the first design; `ledger.brief` was added for issue 96,
  because a wake after the first carries only its own text; `ledger.wait_for` for issue 116; `ledger.review` for issue 28,
  `ledger.propose_plan` and the four for working a plan for issue 121): `ledger.create_task`, `ledger.outcome`,
  `ledger.inbox`, `ledger.answer`, `ledger.ask` (ask a question; since issue 116 part 2 it records the question in `runs/<id>.asks` and `ergon run` delivers it and wakes the primus on the answer, the reference's "Questions are code too", docs/reference.md), `ledger.brief` (the run's brief and
  done-check, read from `runs/<id>.brief`, a file `ergon run` writes), `ledger.wait_for` (say what to wait for, then end
  the turn), `ledger.review` (the newest cabal review of a pull request, with its findings), `ledger.finish`,
  `ledger.propose_plan` (store a plan for a person to approve), `ledger.plan`,
  `ledger.record_pr`, `ledger.run_check` and `ledger.block_issue` (for a run that works through a plan), and `ledger.consult` for the curators (question 4). `tools.allow` lists exactly these (`bundle.py:494`: an empty
  list denies everything), and the engine allowlists only those (`claude_code.py:157`).
- `create_task` does the dispatch itself: it asks cabal to record the task, sends the A2A task with
  `taskPushNotificationConfig` naming the primus (cabal `core/routes/a2a_v1.py:26-34`), and refuses a brief that
  widens its parent's (design 4.1). Today's `cbl dispatch --notify` is the same call from a shell
  (cabal 0.6.1 `cli/main.py`: option `:344`, `--detach` check and url parse `:357-360`).
- Auth stays in the server's own environment, not Claude Code's. The server process is a child of the
  daedalus agent and gets only the env the bundle names for it; the agent environment itself is an
  allowlist (ergon `childenv.py:12-27`).

Cost: ergon must be importable by the interpreter that runs the server, as the Prudence server needs
`PRUDENCE_PYTHON` (agents `prudence/agent.yaml:28`, `${PRUDENCE_PYTHON:-python3}`). The primus is a plain
path bundle with no render step, so the bundle cannot have the interpreter written into it. It takes it
from the environment instead, the way daedalus bundles already take ergon's values: ergon builds each
agent's environment in `suite.py` (the `ERGON_*` block at `:418-429`, passed through `child_env`, which
is otherwise an allowlist, `childenv.py:12-27`), and the bundle reads `${ERGON_*}` variables
(`suite.py:11`). So the server's `command` is `["${PRIMUS_PYTHON:-python3}", "-m", "ergon.ledger_mcp"]`, with `PRIMUS_PYTHON` named
as Prudence's is (agents `prudence/agent.yaml:28`); `ledger_mcp` does not read it, only the bundle does.
`ledger_mcp` reads ten variables (PR 80's `Config.from_env`): four always required, `ERGON_CABAL_URL`,
`ERGON_LEDGER_TOKEN`, `ERGON_RUN_ID` and `ERGON_PRIMUS`; one of `ERGON_ROOT_TASK` and `ERGON_ROOT_TASK_FILE`
(the file is for a fresh run, read lazily at `finish` and `inbox`; the id wins when both are set); and four
optional, `ERGON_FINISH_FILE` (where `finish` writes the run's end), `ERGON_RUN_BUDGET` (removed in issue 109: the run's
budget is now the root's `cabal_root_budget`, held by cabal's meter), `ERGON_PRIMUS_SUB` (the subject cabal records as the caller of the server's
dispatches; unset, it is read from the token) and `ERGON_CONSULT_TIMEOUT_S`. At the time of the survey ergon
set one of the ten (`ergon run` now sets more: see the `ergon run` section of [the reference](reference.md#running-a-set-as-a-job)),
`ERGON_CABAL_URL` (`suite.py:427`). Ergon then also set `ERGON_LIMINAL_URL` and `ERGON_LIMINAL_TOKEN`
(`suite.py:425-426`), which `ledger_mcp` never read; ergon dropped liminal in PR 81, and sets neither now. The other nine are new: three always required (`ERGON_LEDGER_TOKEN`, `ERGON_RUN_ID`,
`ERGON_PRIMUS`), the root pair (one required) and four optional. Build step 5 sets the three required ones, the root
file (the id itself on a resume), the run budget (until issue 109) and
`PRIMUS_PYTHON`, which is ergon's own `sys.executable` (`suite.py:56` already finds sibling tools that way). The fallback `python3` works only
if ergon is importable there, which is the case to test.

## 2. Bundle: where it lives, and how a set file names it

Where. In tenishai/agents, as `primus/agent.yaml`, `persona.md` and `agent-card.json`, next to
`constance/`, `prudence/` and `temperance/`. Reasons: the Fates already ship this way (agents
`constance/agent.yaml`) and a persona is prose the operator can read. Unlike a Fate it is not pinned
and rendered through `[fates]`: it ships as a path bundle (below). The tool server code is ergon's and
does not go there. The bundle only names it.

How the set file names it. Decided: `primus/` ships as a plain path bundle, named with the existing
`bundle =` key on its `[[agent]]` table. There is no new set-file key and no `seat =` or `fate =`, so
`SEATS` and `[fates]` are not touched for it. Issue 58 later moves the source to a `git+` URL.

```toml
[[agent]]
name   = "primus"
bundle = "primus"          # a plain path bundle
engine = "claude-code"     # a seat that is Claude Code needs it (config.py:33, 391)
port   = 9200
tiers  = "tiers.toml"      # today: a per-agent key (config.py:395). Once issue #58 makes the
                           # tiers file the set's, this line goes and the set-level file serves

[[agent]]
name = "wright-secundus"
...
```

"First": the order of `[[agent]]` tables is kept (`config.py:351-399`), and `groups()` already depends
on that order (`suite.py:308-315`). Starting is also in file order (`suite.py:197-199`). Which agent is
the primus is the run's business, to be settled with `ergon run <set> --brief <file>` in the build (step 5), not by a new
agent key.

`engine = "claude-code"` also makes the set require a logged-in Claude Code config dir
(`suite.py:204`, `75`), which a stranger has by installing Claude Code. Everything else about
the seat follows the existing claude-code agents in a set.

The operator chooses the model, not the bundle. The primus bundle names no model: its `model.id` is
the tier word `best` and `engine.claude_code.model` is empty. A claude-code `[[agent]]` cannot take
`model` in the set file (ergon `config.py:392-394`: it takes its model from its bundle or its tiers
file), so the choice is made in a tiers file, which ergon hands to the agent as
`DAEDALUS_TIERS` (`suite.py:461-462`). Today that file is the agent's own `tiers =` key (`config.py:395`);
issue #58 makes it the set's. Our sets run Opus.
`ergon init` (issue #77) writes no tiers file, so a set it makes runs each bundle's own default: the primus `claude-opus-5-5`, the wright `claude-sonnet-5-5`.

Checked at daedalus 0.11.1, which ergon pinned then; this paragraph's `agent.py` line numbers are from that release. The fallback is by
tier word, not by an empty model: `_resolve_model` (`agent.py:416-462`) looks a tier word in
`model.id` up in `DAEDALUS_TIERS`, and when the entry's engine is claude-code and
`engine.claude_code.model` is empty it sets that model from the entry (`agent.py:461-462`). A bundle
with a concrete `model.id` skips the lookup and runs on the Claude Code default
(`agent.py:430-434`). With a tier word and no tiers file, the agent refuses to load
(`agent.py:438-441`). So the bundle must keep a tier word in `model.id` and leave
`engine.claude_code.model` empty; an operator who wants a fixed model sets that in the tiers file.

Condition on the bundle: it names nothing specific to one team's machines (no host names, private repos or home paths),
because it ships to strangers. Its prompt is reviewed by the Fates like code.

## 3. Denial: how is it kept from editing, pushing and merging?

Enforced by the engine, three layers deep, plus an environment layer. The prompt only explains it.

1. No Claude Code built-ins are offered. The seat's `engine.claude_code.builtin_tools` is `[]`, which is
   the default (`bundle.py:679`), and the engine passes that list as `tools=` (`claude_code.py:152`).
   The engine's own docstring says: "To be sure a built-in can't run, leave it out of builtin_tools"
   (`claude_code.py:25-27`). Constance's bundle is the precedent: `builtin_tools: []`, "her tools are
   the ones above; Claude Code's own stay off" (agents `constance/agent.yaml`, `engine.claude_code`).
   So no Edit, Write, Bash or git exists in the seat's tool list.
2. Only the ledger tools are allowed. `allowed_tools` is exactly the bundle's tools, as
   `mcp__daedalus__<name>` (`claude_code.py:157`), and `can_use_tool` sends anything else to the
   bundle's gates (`claude_code.py:108-125`). A one-line gate list matching `claude.*` with a refusal
   closes even a built-in added by mistake later. `tools.allow` is a second list, in daedalus, that
   refuses an unknown name on the call (`agent.py:1529`, `1566`).
3. The permission mode is set in the bundle, not inherited (`bundle.py:682`, `claude_code.py:156`):
   `dontAsk`, so no prompt could ever be answered by anyone. `approvals.ceiling.write: false` and
   `exec: false` (`bundle.py:637-643`; Constance sets `write: false`) say the same to daedalus's own
   file and exec groups, which the seat does not load.
4. No credential to push or merge with. ergon builds each agent's environment from an allowlist and
   never inherits the operator's (`childenv.py:1-27`: base variables, the proxy variables, and
   whatever prefixes the child asked for). The model keys are refused outright (`NEVER`, `:15`). The
   seat's bundle names no GitHub prefix. Merging belongs to ergon's status check and the operator
   (design 4.4), not to any agent.

What is only a statement. The persona's "you cannot write code or merge" is prose, and nothing relies
on it. The seat's own Claude Code config dir (`CLAUDE.md`, `settings.json`) comes from the set's
`[claude_code] config` (`config.py:130`, ergon issue 26); that is ours to set, and
`setting_sources=["user"]` (`claude_code.py:152-155`) means the workspace's `.claude/` is never read.

Caveats the build must test, not assume (this is the one list; the summary and the unverified items at
the end refer to it):

- That `tools=[]` means "no built-ins" in the pinned `claude-agent-sdk`, not "default set". The engine
  docstring (`claude_code.py:20-27`) says read-only built-ins can be approved by Claude Code itself
  without reaching the gates, which is why it advises leaving them out of the list. A test with a fake
  `query` (daedalus's tests already pass one, `claude_code.py:94`) catches the first; a smoke run with
  the real SDK catches the second.
- That the seat's cwd is its own home, not a checkout: ergon starts agents with `cwd=state.home(name)`
  (`suite.py:470`). A seat with no built-ins cannot read it anyway, but the cwd decides what a
  later added built-in would see.

## 4. Curators: how does it reach the archivist, librarian and architect?

What exists, by curator:

| Curator | In a set today | Seat's route |
| --- | --- | --- |
| Archivist | At the survey, a liminal handler when the set listed `knowledge = ["archivist"]` (lab-6b `ergon.toml`; ergon `suite.py:41`, `402`; both gone with liminal in PR 81); `recall` and `commit` tools (liminal `handlers/memory.py:82`, `87`). The cabal persona also exists (`agents/personas/__init__.py:14-26`). | At the survey, the ledger server would have called liminal's memory handler as a client, with the seat's own liminal token (`ERGON_LIMINAL_TOKEN`, then set at `suite.py:425-426`). ergon dropped liminal in PR 81 and no longer passes that token, so this route would need a new way to reach the Archivist. Read: `recall`. Write: the seat does not write knowledge directly (see "Writes" below). |
| Librarian | Knowledge name `documents` (`suite.py:41`, `CABAL_LIBRARIAN_DB`); a cabal persona (`personas/librarian.py`) that answers from training data in phase 1, with the web through liminal in phase 2. | `ledger.consult(curator="librarian", question)` sends a task to the persona, and the server returns the answer. |
| Architect | A cabal persona only (`personas/architect.py`). `knowledge` has no architect store. | The same call. Its patterns come from the architect's own store; a stranger's is empty. |

Decision for the primus, not for this spike: one `ledger.consult` tool, not three, so the seat's tool
list does not grow with the curators, and the call is recorded in the ledger (which curator, which
question, which answer). The curator names are decision 6 of the external design (handler or agent; its numbering, not the list at the end of this note). Both
shapes give the seat the same call.

What a stranger has. "None of our techne": a set's own knowledge stores start empty, and the seat's own
`TECHNE_HOME` is the agent home ergon makes (`suite.py:413-417`). So in a first run the curators
return nothing, and the seat's briefs are made from the user's brief and the repository alone. This has
to read as a normal state: the tool says "no matching knowledge" and the persona prepares the brief
without a pattern, and the run report says which curators answered. Shipping seed knowledge is decision 7 of the external design
and not this spike's.

Writes. daedalus agents cannot commit knowledge on their own: "daedalus commits only through the
operator's teach lane" (ergon `fates.py:13-14`). The seat's lessons at the end of a run therefore go
through `ledger.finish`, which writes a note into the ledger that ergon (or the legatus) turns into a
commit. Decision 3 below settles it: the primus writes knowledge only through the ledger. Making it a writer to the
archivist pool would be a scope change, and is not part of this design.

## 5. Waking: `--notify`, and what happens between wakes

Changed by issue 116: the ledger's tasks now notify cabal's command target `ergon-run`, not the
primus, and `ergon run`'s loop wakes the primus when a wait it declared with `wait_for` fires (docs/reference.md,
"Waiting is code, not model"; `src/ergon/waits.py`). The notice mechanics below still describe cabal.
`ask`/`answer` (part 2) follow the same rule: the primus's `ask` writes `runs/<id>.asks` and carries on, `ergon run`'s
`Asks` (waits.py) delivers it through `[run] ask_command`, and `ergon answer` or the deadline wakes the primus.
The deadline reaches the ledger as `runs/<id>.askconf`, beside `ERGON_FINISH_FILE`, so the primus bundle's
`${ERGON_*}` list is unchanged.

How a wake works. cabal PR 527 (merged: cabal commit 039e011, "cbl dispatch --notify") is the CLI end of
cabal issue 482. The server end is the A2A v1.0 `taskPushNotificationConfig` on `SendMessage`
(cabal `core/routes/a2a_v1.py:26-34`), stored as a `task_subscriptions` row (`core/models.py:176-`). Facts the
design must respect, all from `core/subscriptions.py`:

- A task is settled when it ends or stops in input-required and every child task it dispatched has
  ended (module docstring, "Settled means"). A parent with an open child is told once the child ends.
- The notice for an agent subscriber is a new task in the subscriber's context, dispatched through the
  router, and only while the subscriber has nothing running ("Queued, never injected", `:17`; the
  task is built in `notice_task`, `:442`, and carries the task id, the state and the first 2000
  characters of the reply, `notice_body`, `:414-440`). A busy primus gets its notice when it is free.
- Once per settle: the notice id is derived from the subscription and the settle (`notice_id`, `:264`).
  The notice carries the task id and state so a primus that records a receipt first can drop a
  duplicate.
- A restart re-settles and re-delivers (`Notifier.sweep`, `:593`).
- `--notify` needs `--detach` and names one subscriber per dispatch (cabal 0.6.1 `cli/main.py`: option `:344`, `--detach` check `:357-359`, url parse `:360`). The
  target must be an active cabal agent (`check_target`, `core/subscriptions.py:144`), and the dispatcher must be allowed to dispatch
  to it (cabal 0.6.1 `is_allowed`, `core/dispatch_pairs.py:27`). The pair is checked at delivery, not when the subscription is made,
  and an operator-scoped token passes (build step 1). A service token with a non-empty table needs the
  pair `primus -> primus`; with an empty table (cabal 0.6.1 `core/dispatch_pairs.py:34`, in `is_allowed`) every pair is allowed. ergon mints the service token
with sub `service:...` (`suite.py:374-377`); the empty-table behaviour is the same table that the
colleague-token docstring (`suite.py:381-386`) describes for `agent:<name>` subs.

Between wakes the seat has no running state. The Claude Code engine starts one `query()` per task
(`claude_code.py:198`); the SDK session is not resumed (no `resume` or `session_id` anywhere in
the engine), and prior turns come only from `task.history` rendered by `_split` (`claude_code.py:58`).
daedalus keeps a journal of finished tasks in the agent's home for seven days (ergon `fates.py:14-16`);
that is a log, not memory the agent recalls. The seat's bundle does not set `memory.personal` (the Fates'
bundle does, `fates.py:11-12`), so the home holds nothing else. So "long-lived with its own memory"
has to mean: the ledger is the only memory. Each wake, the seat starts cold, the notice names the task that
settled, and `ledger.inbox` and `ledger.outcome` return the run's state. The persona says so. The
primus does not write notes to itself outside the ledger.

Consequences, in the design's own terms: a primus that dies loses nothing (the ledger is cabal's); a
primus that is busy delays a notice but loses none; a primus that is never woken is a ledger problem
(`ergon run` sweeps queued tasks with no live claim, design 4.2), not a Claude Code one. The run's
end ("done, failed or stopped") is written by ergon from the ledger, so a seat that stops answering
cannot hang the run: ergon's own ceiling does.

## Build plan, in order

1. **cabal: nothing.** The pair check for a self-subscription happens at delivery, not at subscribe time
   (`subscriptions.check_target` needs only a registered agent): `Notifier._deliver_agent` mints a token
   through `_mint_for`, which calls `is_allowed(caller, target)` for a non-operator token
   (`core/routes/_dispatch_auth.py:322`; PR 80's finding, cabal 0.6.1). An empty table allows every pair
   (`core/dispatch_pairs.py:34`), and an operator-scoped token skips the check, so the ledger server's
   operator-scoped token passes. Caveat: a service token is not operator-scoped; with a non-empty table
   it needs the pair `primus -> primus`. Not run against a live cabal.
2. **ergon: the MCP server `ledger_mcp`, a thin client over cabal.** The ledger is not built here: tasks,
   subscriptions and waits stay in cabal's database, and ergon keeps only worktree receipts and the run
   record. The tools in this first design: `create_task` with `taskPushNotificationConfig`, `outcome`, `inbox`, `answer`,
   `ask`, `finish`, `consult`. This is the bulk, and it is ergon issue 48 (and PR 80 is its first part). A test with a
   fake cabal.
3. **daedalus: nothing expected.** `provider: mcp` and `builtin_tools: []` exist. One test (here or in
   agents) that a bundle with those settings and a fake SDK offers no built-in, and one smoke run with the
   real SDK for the caveats in question 3.
4. **agents: `primus/`** (`agent.yaml`, `persona.md`, `agent-card.json`), with no house specifics, its
   prompt reviewed by the Fates like code, a test that ergon loads it as a path bundle, and a release tag.
5. **ergon: the seat in the set file and `ergon run`.** The primus is a `bundle =` agent (no new key),
   the model comes from a tiers file (question 2: today the primus's own `tiers =` key, because the tiers file
   is per-agent until issue #58 makes it the set's; so issue #58 is a prerequisite of the set-level form, and
   without it step 5 works with the per-agent key in the primus's `[[agent]]`), and `ergon run <set> --brief <file>` creates the first ledger task and starts
   the set. It also sets the `ledger_mcp` variables that ergon does not set today (`ERGON_LEDGER_TOKEN`,
`ERGON_RUN_ID`, `ERGON_PRIMUS`, `ERGON_ROOT_TASK_FILE` (`ERGON_ROOT_TASK` on a resume) and, until issue 109, `ERGON_RUN_BUDGET`) and
`PRIMUS_PYTHON`, which only the bundle reads (question 1, Cost). `ERGON_PRIMUS_SUB` and `ERGON_CONSULT_TIMEOUT_S` stay
unset unless the operator wants them.
6. **Last: curators and seed knowledge**, decisions 6 and 7 of the external design (not this note's list). The seat works without them
   (question 4).

## Decisions

Seven decisions, accepted by the legatus on 2026-12-06 (coord 1560), numbered 1 to 7 here. They are not
the note's five questions one for one: the questions are sections 1 to 5 above, and the decisions
below are the legatus's separate list. Decision 3 is cited in section 4 ("Writes").

1. The surface is the ergon MCP server, not liminal's `cabal` handler.
2. No new key. The primus is a path bundle (`bundle =`); there is no `seat =` or `fate =`.
3. The primus writes knowledge only through the ledger.
4. The operator chooses the model, in a tiers file, not the bundle. Today that file is the per-agent `tiers =` key on the primus's `[[agent]]`; it becomes the set's tiers file when issue #58 lands (question 2). Our sets run Opus. `ergon init` (issue #77) writes no tiers file, so the primus runs its bundle's default, `claude-opus-5-5`.
5. A curator that is down degrades the brief to "no knowledge", and the report says so.
6. The ledger stays in cabal (Rich, 2026-11-29). `ledger_mcp` is a thin client over it.
7. The bundle names no house specifics, and the Fates review its prompt like code.

## What I could not verify

- The two caveats in question 3 (whether `tools=[]` yields zero built-ins in the pinned
  `claude-agent-sdk`, and the seat's cwd); nothing here ran the SDK.
- Whether liminal's `cabal:dispatch` scope accepts ergon's `dispatch` token scope (question 1's table).
- Self-dispatch with `--notify` against a live cabal (build step 1): the reading above is from cabal
  0.6.1's code and PR 80's tests, not a live run.
