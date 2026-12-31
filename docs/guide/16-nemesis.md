# 16 Security: Nemesis

The Fates judge a pull request before it merges. **Nemesis** looks at what is already there: keys
left in a repository's history, packages that became vulnerable after they merged, and risky code.

The work is in two parts:

1. **`ergon nemesis scan`** clones or refreshes your repositories and runs four scanners. No model is
   involved, so a quiet night costs no tokens.
2. **The `nemesis` agent** reads only findings with no verdict yet, and records one with a reason. It
   can also be asked to read a repository for one kind of flaw.

She is started with a target and options, like every agent that takes dispatches
([reference](../reference.md#starting-an-agent-ergon-dispatch)). That runs both parts: the scan first,
and the agent only if there is something for her to judge.

```mermaid
flowchart LR
  G[schedule or ergon dispatch] --> S
  R[your repositories] --> S[scan]
  S --> D[(findings.db)]
  S -->|something to judge| N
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
target = "set:<set>"
```

To start her yourself, while the set is up:

```sh
ergon dispatch nemesis --set <set> --target set:<set>
ergon dispatch nemesis --set <set> --target repo:acme/app --option look_for=missing-checks
```

`set:<set>` is every repository in `nemesis.toml`, and `repo:` is one of them. `full=true` reads unchanged
history again. `look_for` also has her read the code for one kind of flaw that scanners miss:

| `look_for` | What she looks for |
|---|---|
| `leaked-secrets` | a key, token or password that can reach a log, an error, a stored result or a process's arguments |
| `missing-checks` | a route, tool or command that doesn't check who is asking |
| `outside-input` | outside input that reaches a shell, a query, a file path, a template or another host unchecked |
| `cross-site-requests` | a web page that can make a visitor's browser change something |

When a repository or a scanner failed, or she left findings without a verdict, the outcome is `incomplete` and the
task ends `failed`, with what is missing under "Not checked". If her own part fails or runs out of time, it is
`judge_failed`. The verdicts she did give still count. Files a scanner couldn't
read in full are counted there too, for each repository, but don't make a run incomplete. If a repository can
never be scanned, `exclude` it.

The task's result lists the groups she settled, by id, severity and verdict, and what couldn't be scanned. What
she wrote stays on this machine: the reasons in `list`, and her last reply in `~/.ergon/<set>/nemesis/last-reply.md`.
Scanning gets 90 minutes and judging an hour.

An archived repository is still checked for leaked keys, but not for risky code or packages, since
nobody runs or fixes it.

## Commands

| Command | What it does |
|---|---|
| `scan` | Refresh and scan, without starting the agent. One scan of a set runs at a time. `--no-fetch` uses the copies already there; `--full` reads unchanged history again. Exit 3 if any part couldn't be scanned; findings alone are exit 0 |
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

## On Kubernetes

`ergon render` and `ergon apply` run her beside the Fates ([08](08-ergon-on-kubernetes.md#agents-that-take-dispatches)).
Four things differ from `ergon up`:

- Give her table the image that has the scanners, and leave `runner` in `nemesis.toml` at `native`, since a pod has no Docker:

  ```toml
  [[agent]]
  name = "nemesis"
  archetype = "nemesis"
  port = 9210
  engine = "claude-code"
  image = "ghcr.io/tenishai/ergon:<version>-scan"
  ```

- `nemesis.toml` stays at `~/.ergon/<set>/nemesis/nemesis.toml` on the machine you render from. The rendered files hold
  a copy, so put no secret in it. After a change, render and apply again.
- She clones with the set's GitHub token (`[cabal] github_token_secret`; without it, a set whose Prudence posts reviews gives her Prudence's token), so that token must be able to read the repositories.
  The clones are on the set's volume: raise `[deploy] storage` if you have many.
- Render with `--profile all`. Nothing books her `[[schedule]]` in a rendered set yet, so start her yourself:

  ```sh
  ergon dispatch nemesis --rendered <set file> --target set:<set>
  kubectl -n <namespace> exec deploy/nemesis -c runner -- ergon nemesis --set <set> list
  ```

  `decide` and `summary` work the same way as `list`.

## What it protects, and what it doesn't

- A secret a scanner finds is stored only as a keyed hash, a 12-bit checksum of its first characters, and a few features such as length. Text
  shown to the agent has the values the scanners found masked, and anything shaped like a credential. What
  looks like ordinary text still gets through when no scanner found it, when it is under 6 characters, or when it
  is run together with other letters or digits.
- No key is tried against the service it belongs to.
- The agent's tools look and record. It can't run a command, reach the network itself, post or change
  code. A repository can still try to talk it into a wrong verdict, so check what it dismisses. That she opened
  a file doesn't prove she understood it. A problem she reports herself is kept only if the code she
  quotes is within three lines of where she says.
- `route` in `list --json` is `private` for any leaked key, and for any flaw in a repository that isn't
  known to be private or internal. Otherwise it is `issue`. Nothing sends findings anywhere yet.
- semgrep doesn't trace a value through a whole program, so ask the agent about flaws like that.
