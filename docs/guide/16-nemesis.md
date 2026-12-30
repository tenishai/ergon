# 16 Security: Nemesis

The Fates judge a pull request before it merges. **Nemesis** looks at what is already there: keys
left in a repository's history, packages that became vulnerable after they merged, and risky code.

The work is in two parts:

1. **`ergon nemesis scan`** clones or refreshes your repositories and runs four scanners. No model is
   involved, so a quiet night costs no tokens.
2. **The `nemesis` agent** reads only findings with no verdict yet, and records one with a reason. It
   can also be asked to read a repository for one kind of flaw.

```mermaid
flowchart LR
  R[your repositories] --> S[ergon nemesis scan]
  S --> D[(findings.db)]
  D <--> N[nemesis agent]
  P[a person] -->|ergon nemesis decide| D
  D --> L[ergon nemesis list]
```

## Set it up

You need `git`, a signed-in `gh`, and either Docker or the four scanners installed (gitleaks,
trufflehog, semgrep, osv-scanner). Write `~/.ergon/<set>/nemesis/nemesis.toml`:

```toml
owner = "acme"                  # every repository of this GitHub owner; or repos = ["acme/app"]
exclude = ["acme/old-*"]        # optional
runner = "docker"               # or "native", the default

[[known]]                       # optional: findings you can already explain
repo = "acme/app"
path = "tests/fixtures/*"       # `*` also matches `/`
reason = "keys made by scripts/make-fixtures.py"
```

A `[[known]]` path hides a real key pasted there too, so keep it narrow. `[images]` replaces a
scanner's pinned image.

Add the agent to the set file, and a schedule if you want one:

```toml
[[agent]]
name = "nemesis"
archetype = "nemesis"
port = 9210
engine = "claude-code"

[[schedule]]
name = "nemesis"
at = "05:00"
agents = ["nemesis"]
message = "Go through the new findings."
```

Run `ergon nemesis --set <set> scan` before the agent's first task, and from cron before each
scheduled one: the schedule wakes the agent, it doesn't scan.

An archived repository is still checked for leaked keys, but not for risky code or packages, since
nobody runs or fixes it.

## Commands

| Command | What it does |
|---|---|
| `scan` | Refresh and scan. `--no-fetch` uses the copies already there; `--full` reads unchanged history again. Exit 3 if any part couldn't be scanned; findings alone are exit 0 |
| `list` | Real and unsure findings, problems the agent reported that are due another look, and `fixed` ones a scanner found again. `--verdict`, `--repo` and `--json` narrow or change it |
| `decide <group> <verdict> "<why>"` | Settle one yourself. The agent can't change it afterwards |
| `summary` | Counts by verdict, and for each scanner the oldest of its repositories' last runs |

Verdicts are `real`, `fixture`, `false_alarm`, `unsure`, `fixed`, and `accepted`, which only a person
can give. `fixed` is for a problem the agent found by reading, or a scanner's finding marked `not rechecked`
that you know is gone. While a scanner still reports a finding, it can't be called fixed.

## When a finding comes back or goes away

- The agent can't dismiss a finding until she has opened its file, or named another file she opened.
- She judges a dismissed code or package finding again when a file she relied on changes. The same goes
  for a problem she found herself. A verdict on a leaked key stands, because history doesn't change.
- A finding leaves the list when a scan no longer reports it and something explains why: its file
  changed or went, or the commit holding the key is gone. Otherwise it stays, marked `not rechecked`.
  That happens when a scanner skips a file, or changes its rules. If you know it is gone, decide `fixed`.
- A `fixed` finding that a scanner reports again is undecided again, whoever settled it.

## What it protects, and what it doesn't

- A secret's value is never stored or shown. The store keeps a keyed hash and a few features such as
  length. Text shown to the agent is masked by pattern, which can miss an unusual one.
- No key is tried against the service it belongs to.
- The agent's tools look and record. It can't run a command, reach the network itself, post or change
  code. A repository can still try to talk it into a wrong verdict, so check what it dismisses. That she opened
  a file doesn't prove she understood it.
- `route` in `list --json` is `private` for any leaked key, and for any flaw in a repository that isn't
  known to be private or internal. Otherwise it is `issue`. Nothing sends findings anywhere yet.
- semgrep doesn't trace a value through a whole program, so ask the agent about flaws like that.
- `ergon render` doesn't run Nemesis yet: it refuses a set with her in it, except that `--profile fates`
  leaves her out.
