# ergon — a development team in a box

Issue and pull request numbers here with no repo named, or named "ergon", are from the project's earlier,
private tracker, so they don't match this repository's.

**Name decided 2026-09-20**: `tenishai/ergon`. ἔργον — the work, a thing's characteristic function. It pairs with techne (τέχνη, the craft): techne is the accumulated skill, ergon is the work produced by it. Follows the live naming rule from cabal PR #113 — *the craft is the etymology* — and matches the convention that the suite's repos are single plain lowercase nouns (for example `argus bab cabal daedalus gojira kobo ladon liminal techne`).

Rejected: `ergonic` (an adjective; nothing else in the scheme is one) and reviving `rookery` (the corvid motif was deliberately retired in PR #113 for encoding nothing about roles). `tenishai/ergon` and `tenishai/ergonic` were both free; the Swiss firm Ergon Informatik holds the `ergon` GitHub *org* and PyPI/npm names, which does not collide with a repo under our org — it would matter only if this ever ships as a public package under that name.

---

## Packaging the tenish suite for trial — design, for review

> **A design record, not the current docs.** This file kept ergon's design decisions as they were made, from September 2026 on, and much of it has since been built or changed. For what ergon does today, read the [README](../README.md) and the [command reference](reference.md).

**Status** (2026-09-19): proposal, nothing built. Written at Richard's request.
**Ask, verbatim**: *"this was made to be installed as a platform, but I would like people to easily try out our concepts, even in a limited fashion, or we have a management images and an agents playground image or something."*

### Names used in this document

This is an internal design record, kept for its reasoning. It names our repos, agents and teams freely; these are the names a reader is most likely to trip on.

| Name | What it is |
|---|---|
| techne, liminal, cabal, daedalus, kobo, gojira, ladon, argus, bab | The suite's repos under `tenishai/`, all going public. techne is agent memory, liminal the MCP tool gateway, cabal the multi-agent broker, daedalus the agent runtime; the rest are described in their own READMEs. |
| agents | The `tenishai/agents` repo, which holds the review seats below. |
| kaminos | A private repo that stays private. §2 calls it deprecated in favour of kobo; its own README describes the two as complementary. |
| Constance, Temperance, Prudence | Review agents in `tenishai/agents`, together called **the Fates**, in the order the Fates image runs them. Constance checks that a diff's claims agree with the rest of the tree, Temperance checks that the claims are true, and Prudence reviews the code and posts a tiered verdict. |
| Scrivener | A recorder agent: specced in `tenishai/agents`, not built. |
| Archivist | A name used across the suite for team-memory pieces: a techne memory domain and store, a cabal persona and handler, and the agent this document proposes (§3). Here it means the proposed agent, which would make the team-memory lane live. That lane is dormant today. |
| architect | Here, an agent archetype whose asset is a store of architectural patterns. |
| wright, mason, primus | Agent archetypes from cabal: a *primus* leads a group of agents; the **wright** is the software primus and the **mason** the SRE and infrastructure primus. |
| tenish | The company behind the suite; `tenishai` is its GitHub org. |
| Kyle's team, the kobo team | One of the three teams building the suite (with Richard's and Shaz's). This document was written by Richard's team. |

---

## 1. The finding that shapes everything: daedalus is already the composition point

`daedalus/docs/design.md:25-27` assigns three responsibilities outward, and the seams are Protocols with our systems as **optional extras**, not hard dependencies:

| Responsibility | Owner | Seam |
|---|---|---|
| Memory (episodic + knowledge) | techne | `MemoryStore` Protocol; techne is the default impl via extra |
| Tool gateway, credential scoping | liminal | `ToolProvider` Protocol; liminal via extra, direct MCP otherwise |
| Multi-agent orchestration, A2A broker | cabal | daedalus agents are cabal-compatible handlers |

daedalus's base dependencies are only `pydantic`, `pyyaml`, `click`, `litellm`. `personal: techne` is `daedalus[techne]`; `provider: liminal` is an extra; the cabal A2A config carries `token_env: CABAL_AGENT_TOKEN` annotated **"unset/empty = degraded, never a boot failure."**

**Consequence for this design**: the trial artifact is not a special build. It is the ordinary daedalus runtime with extras installed and seeds provided. Turning a capability off degrades the demo rather than breaking it — which is exactly the "even in a limited fashion" the ask calls for, already implemented.

## 2. Measured state, 2026-09-19

```
techne    153,264 LOC  173 test files      kobo       88,423   80
cabal      60,742      100                 agents     45,387    1
liminal    23,110       32                 daedalus   17,767   26
gojira     12,329       29                 ladon       7,367   26
argus       4,411       19                 bab           828    5  (in development)
kaminos     1,666        5  (DEPRECATED — superseded by kobo)
```

Three prior notes were stale and understated the suite (argus recorded as "zero implementation code", ladon as ~555 LOC, gojira as ~1,800). Re-measure rather than quoting them.

**Integration that already exists**: `cabal/docker-compose.yml` wires cabal-core + liminal + litellm + litestream with `depends_on`. On 2026-09-19, `techne>=0.9.0` was declared 7 times across the suite's pyproject files and `liminal>=0.1` 4 times. (Re-measured 2026-10-03: `techne>=0.17.0` 3 times, in cabal's two extras and daedalus's `techne` extra; `techne>=0.18.0` once, in liminal's `memory` extra; `liminal>=0.1` twice, both in cabal. cabal's and liminal's Dockerfiles pin techne harder than the floors, installing `v0.18.0` by `TECHNE_VERSION` and wheel sha256 from an index (liminal since tenishai/liminal#133). For a sibling-checkout build, the Dockerfile checks only the version string; cabal's `make build` and `make up` also compare `../techne`'s commit with the tag (`scripts/check-techne-sibling.sh`).) On 2026-10-03, nine of these repos ship a Dockerfile: techne, cabal, liminal, kobo, gojira, bab, argus and ladon at the root, and daedalus at `docker/Dockerfile`.

**What has never been run**: the full set together. That is the one unknown that decides feasibility, and §6 is the cheapest way to close it.

## 3. The artifact: one repo, one image, daemons not services

**Revised (Richard, 2026-10-24): the wheels are the artifact; images wrap them.** The
2026-09-20 decision below put the suite in one image with one Python environment and the
agents as daemon processes. The one-environment half stands. What changes is that the
image is no longer the thing a laptop user installs, and it is no longer the only shape.
The reasons, from the 2026-10-24 discussion:

- **No OS ships Compose, and only some ship a runtime.** macOS 26 has Apple's `container`
  (Apple silicon only), Windows has WSL Containers (preview or newly GA; sources disagree),
  and most Linux distros ship nothing. Requiring a container runtime means most trial users
  install one first, which is the friction the trial ask exists to remove.
- **uv is one user-level binary that brings its own Python.** No admin rights, no VM, no
  daemon. That is the smallest install on offer.
- **Separate images per component are what a shared host and Kubernetes run anyway.** cabal,
  liminal, kobo and daedalus each ship a Dockerfile, and `cabal/docker-compose.yml` already
  composes them. An omnibus image would be a second artifact that only the trial path tests.

**The shape, by tier** (tiers as defined in §3a):

| Tier | How it runs | Built from |
|---|---|---|
| Laptop (macOS, Linux, WSL) | `uv tool install tenish-ergon` (from PyPI from v0.2.0 on; earlier versions are only on pypi.tenish.ai, behind a tester login), then `ergon up` starts cabal and the agents as child processes | the `tenish-*` wheels in the version set `tenish-ergon` pins |
| Laptop (Windows native), or reviewing untrusted PRs anywhere | one thin container image: a Linux base, uv, `uv tool install tenish-ergon`, entrypoint `ergon up`, run with `wslc`, Apple `container`, Docker or Podman  (the Fates image builds ergon from the checkout it is built from; §3b) | the same wheels |
| Shared host | one image per component under Compose | each component's release image, copied by digest (§3b) |
| Deployed (Kubernetes) | the same per-component images as pods | the same release images |

```mermaid
flowchart LR
    W["tenish-* wheels<br/>ergon's version set"]
    W --> U["uv tool install tenish-ergon<br/>laptop: macOS / Linux / WSL"]
    W --> T["thin ergon image<br/>base + uv + wheels"]
    G["component release tag"] --> C["per-component release images<br/>cabal, liminal, kobo, daedalus"]
    L["library wheels it installs<br/>techne, liminal: version + sha256"] --> C
    T --> TW["Windows (wslc)<br/>or isolated review anywhere"]
    C --> M["shared host: Compose"]
    C --> K["deployed: Kubernetes"]
```

The index is shared; the version sets are not. The laptop and thin-image paths install the
set `tenish-ergon` pins, and the co-install smoke test (§6a) is that set's test: it is
exactly the one-environment install `tenish-ergon` performs. The shared host and Kubernetes
run per-component images, each built when its component cuts a release (agora issue 58),
and the stack pins its own set, usually older, in `stable.txt` in the stack repo (agora
discussion 60). Two tiers can therefore run different versions, but only on purpose: every
set is exact and written down, so moving one is a reviewed change.

**Why the thin image is still needed.** Three things a native install can't give:

- **Windows without WSL.** The Fates' launchers (`prudence/launch.sh`,
  `prudence/review-daedalus.sh`, `scripts/fates-pr.sh`) and techne's hook launcher are bash
  or POSIX shell. Inside a Linux container they run unchanged; natively on Windows they
  would need rewriting.
- **Isolation for the Fates' commands.** Prudence runs the pull request's tests, and Temperance and
  Constance can start its Python files.
  On a native install that is the PR author's code running as the user. For the user's own
  repos that is acceptable; for a stranger's PR, the container is the safe mode. The native
  laptop tier should say so and default to review without test execution on repos the user
  doesn't own.
- **Native wheels for Linux only.** Any dependency without macOS and Windows wheels still
  works in the image.

It is a few lines of Dockerfile on top of the published wheels, not a second build of the
suite.

**What this does not change.** One Python environment per laptop install; the agents as
processes, not services, on the laptop; colocated agents sharing one OS identity, with
cabal's token exchange and liminal's grants as the only boundary between them (§3,
"Credentials and the identity boundary"). gojira, argus and ladon stay out of the laptop
tier.

**New work this implies:**

1. A `tenish-ergon` distribution: a thin package that depends on the `tenish-*` packages at
   one tested version set and ships the `ergon` CLI (`ergon up`, `ergon down`, `ergon
   status`). `ergon up` must supervise its children itself (start order, readiness, logs,
   clean shutdown), since a laptop has no systemd or launchd unit for them. v1 doesn't
   restart a child that exits: the set stops and names it, because in a lab a quiet restart
   hides the failure (issue 11).
2. The thin image, built and published with each `tenish-ergon` release. (The first one, the Fates image in `image/`, builds ergon from this checkout; §3b.)
3. A wheel audit: which dependencies (techne's `vectors` extra first) lack wheels for
   macOS on both architectures and for Windows.
4. Publish releases to the public index. **Built 2026-10-24: `https://pypi.tenish.ai/simple`**,
   a static PEP 503 index (S3 bucket `tenish-ai-pypi` behind its own CloudFront
   distribution, real 404s, one page per package at `simple/<name>/`, wheels at
   `files/<name>/`), verified end to end with a probe package and then with tenish-techne
   0.18.2. One index serves every project. The publish and access tools are in
   tenishai/tenish-pypi; the release flow that uses them is §3b. Still to do: moving image
   builds from the private Artifact Registry index to this one, keeping the sha256 pins
   (waits on a second gojira build secret, §3b);
   registering the remaining `tenish-*` names on PyPI so a squatter can't shadow them for pip users (`tenish-ergon` was registered 2026-12-23). Install docs use uv (`--index`),
   whose first-index default keeps PyPI from overriding our packages; pip with
   `--extra-index-url` merges indexes and must not be documented.

**Open, unverified as of 2026-10-24:**

- Whether `wslc` publishes container ports to Windows' localhost, which a native Windows
  coding agent needs to reach liminal's MCP endpoint.
- The current uv base image tag to build the thin image from.
- How much of the Fates is shell-only (a count of the bash the laptop tier would need under
  native Windows, if that ever becomes a goal).


**Decided (Richard, 2026-09-20)**: a new repo that depends on the others, shipping a Python container image (OCI) carrying the tenish administrative tools, running agents **colocated with their bundles** as **Python daemon processes — not deployable Kubernetes services.**

This defuses the objection in an earlier draft of this document. I argued against a single image because the pieces are "long-running services with different lifecycles." That is true of *services*; it is not true here. Everything is Python, so this is the omnibus pattern (Home Assistant, Airflow) — one image, several native daemons under one runtime — rather than microservices wedged under a fake init.

### The process model, from measured entrypoints

Every repo ships exactly one console script: `techne`, `cbl`/`cabal`, `liminal`, `daedalus`, `bab`. The long-running servers are FastAPI apps in `cabal/src/cabal/core/app.py`, `liminal/src/liminal/server/app.py`, `daedalus/src/daedalus/transports/a2a.py`, and kobo's `api/`.

**techne is not a daemon, and it is not shared.** It is a library the others import (`techne>=0.17.0` or `>=0.18.0` as of 2026-10-03, see §2), a stdio MCP server spawned per client, and hook subprocesses. Crucially it is **one store per agent, not one store per machine** — isolation is first-class via `TECHNE_HOME`, and this is already in production rather than proposed. Prudence runs `export TECHNE_HOME="${AGENT_TECHNE_HOME:-$AGENT_DIR/techne}"` (`prudence/launch.sh`) against a store holding 1,567 sessions and 2,373 knowledge rows, entirely separate from the operator's 615 / 3,136.

An earlier draft of this section assumed one shared `techne.db` and named SQLite write fan-in as the design's main risk. **That risk was an artefact of my wrong assumption and does not exist.** Each agent owns its stores; nothing contends.

### The team lane needs an Archivist agent, and the image is where it finally runs

**Decided (Richard, 2026-09-20): run an Archivist as an agent that performs the team-memory function.**

**Revised (Richard, 2026-10-28):** until a set defines an Archivist agent, the Archivist is cabal's archivist handler, served by liminal from its own database. That is what `ergon up` and `ergon run` run (issue 11). An agent becomes necessary only when the pool has to act on its own, for example to settle a contradiction between two writers.

**Revised (Richard, 2026-12-23):** ergon starts no liminal (ergon issue #80), so a set has no archivist of its own. No archetype used the one liminal served, and its store stayed empty. Team memory now means each agent's techne publishing to an archivist outside the set; ergon issue #1 tracks what that changes for the section 6b test.

Be careful with the existing artefact here, because its name misleads. Prudence's `config.yaml` declares a `team-memory` connection labelled *"Prudence shared team memory (read-only)"*, but the store behind it holds **2,348 rows, every one `source = team:Prudence`**. It is her own memory synced across machines so she keeps it — not a pool. Knowledge#1079 records this being misread once already; do not design against the label.

The real design has always been that techne **pushes** to an Archivist rather than being one (knowledge#355), and that the Archivist is a singleton custodian (knowledge#354). The plumbing exists and is switched off: `techne doctor` reports `outbox:sink:archivist_knowledge` as *"dormant — no producer under archivist binding=local — set archivist_db_path (or archivist: store) to revive it"*, with 2,220 delivered rows kept readable from when it last ran.

So an Archivist agent in this image is not a new subsystem. It is the consumer that makes an existing, dormant outbox lane live:

- each agent's techne writes its own store and enqueues to its outbox
- the Archivist agent drains those outboxes and is custodian of the pooled store
- each agent reads the pool through its read-only connection

**This is the strongest argument in the document for building the thing.** The archivist tier is dormant on the operator's own machine — binding `local`, resolving to the instance's own knowledge, no second store. A colocated set of agents with one Archivist among them would be the **first real exercise of the team-memory lane anywhere in the suite**, not merely a demo of it.

| Tier | What | Instance count | Supervision |
|---|---|---|---|
| Per-agent memory | techne, own `TECHNE_HOME` | one per agent | none — imported in-process |
| Archivist agent | drains outboxes, custodian of the pool | one | a daedalus runtime like any other |
| Team pool | the Archivist's store; agents read it read-only | one | written only by the Archivist |
| Daemons | liminal gateway (ergon no longer starts one; see the 2026-12-23 revision above), cabal core, kobo api, optionally bab | one each | uvicorn |
| Per-agent runtime | daedalus, started from the bundle dir | one per agent | N processes |

Open: whether the Archivist is an ordinary bundle with a privileged config, or a distinct component the image starts. Knowledge#354 says the knowledge singletons "don't follow the cohort+primus shape and are managed as individual containers", which argues for the latter — but this image has no containers to manage, only processes, so the distinction may collapse here.

### What this prunes, by construction

If agents are Python daemons rather than Kubernetes services, then **gojira (GKE deploy), argus (k8s observability) and ladon's OpenBao control plane are out of scope for this image.** They are the heaviest components and they solve problems this artifact does not have. That is a real simplification, not a deferral — the same suite keeps them for the deployed path.

Where the image sits among the suite's three operating tiers, and what the middle one needs that neither end has, is §3a.

**kobo is phased (Richard, 2026-09-21; revises "kobo is in" from 2026-09-20)**: people have to be able to build new agents, but the first package does not need kobo to prove anything. It ships techne, liminal, cabal and pre-written bundles; kobo joins in the next package as the "build your own agent" step, once its two directory pieces (below) exist. The deciding reason is that every repo the package includes also has to be made public, and a smaller first set is a smaller go-public job.

**Measured by the kobo team, 2026-09-21: kobo doesn't need slimming.** The 88K LOC figure is mostly tests; the running API is about 29K lines, with about twenty ordinary web-stack dependencies and a 1.6 s cold import. Its deployed image is 1.3 GB on disk, but 804 MB of that is the gcloud CLI, plus kubectl, gh and git, all needed only for the deploy pipeline. So ergon installs kobo's API package with `pip install` and does not start from kobo's image. The pin to watch in the co-install test is `mcp>=1.15,<2`.

**Two pieces of kobo work are needed, and both are kobo's.** (1) Create is a nine-step pipeline, and five of the steps exist only for the deployed path (create a repo, onboard it to gojira, grant access, build an image, deploy). ergon needs a directory delivery backend: compose the bundle, write it to a directory, tell the running set to load it. That is the seam kobo#13 asks about. (2) The persona and skill catalogs read only from object storage. ergon needs a directory-backed `StorageClient`, or create rejects every persona and §6 cannot run. If the delivery backend loads agents in-process, kobo starts importing daedalus, so that design and the licence question are decided together.

### Credentials and the identity boundary in the packaged path

**Credentials.** With ladon's OpenBao out of scope, vendor credentials in the image live in **cabal's encrypted store**, which liminal already reads through its resolver contract (`GET /admin/secrets/{persona}/{handler}`). Nothing puts a raw vendor token in an environment variable. kobo's planned Connections area makes its secret backend an interface, so the same code runs against OpenBao when deployed and against cabal's store here.

**Identity.** When deployed, each agent has its own workload identity and the pod is the boundary. Here, colocated agents share one OS identity, so **cabal's token exchange and liminal's per-agent grants (and bab's door, where present) are the only boundary between agent A and agent B.** A tool that reaches outside the gateway, a direct SDK call or a directly spawned MCP server, has no per-agent scoping in this artifact. That is acceptable for a team in a box on one operator's machine, and it is stated here so nobody mistakes the image for the deployed path's isolation. kobo#13 settles the identity model, so it should be answered before bundle seeds are fixed.

### 3a. Three operating tiers, and the one in the middle

The suite has to run in three places, and the same components have to work in all three
without forking. (Images here are OCI container images; "docker" appears only in literal
commands and paths.)

| Tier | Example | What runs where | Who drives the work |
|---|---|---|---|
| **Laptop** | a developer's machine | `uv tool install tenish-ergon` (from PyPI from v0.2.0 on): agents as processes, one techne store per agent; or the thin image | the human, or their coding agent |
| **Shared host** | one team server today | long-running services in compose stacks; agents as on-demand containers | a timer, a queue, or a session on another machine |
| **Deployed** | a full tenish environment | every component a Kubernetes workload, deployed by gojira | controllers |

**The laptop tier** is the uv install from the §3 revision, with the thin image for Windows
without WSL and for reviewing untrusted pull requests. The file-distributed team from §4
("the degraded tier of the same product") remains the lightest option.

**The deployed tier** is where gojira, argus and ladon come back in (§3, "What this
prunes"). It is not designed here.

**The shared-host tier is the one we actually run, and nothing describes it.** On
2026-10-24 our team server ran the Archivist as a long-lived container serving every Claude session
in the house, the CI runners, and the Fates as on-demand containers
(compose project `tenish`, every service behind
`profiles: [fates]`; run with `docker compose run --rm prudence <owner/repo> <pr>`; images
build from `daedalus-runtime:tenish`). It is not the image in §3: services are separate
containers with their own lifecycles, several operators' sessions share one Archivist, and
there is no orchestrator. It is not the deployed tier either.

What the shared host needs that neither end has:

- **Shared services with many clients.** One Archivist, many writers. The laptop tier has
  one writer; the deployed tier has a platform to arbitrate.
- **Work that starts without a human at the keyboard.** A PR opens and the Fates should
  run. On a laptop the human starts it; in Kubernetes a controller does. On a shared host
  today, a Claude session on another machine does it by hand.
- **No orchestrator to lean on.** Restart policy, scheduling and secrets are compose's and
  the host's, not Kubernetes'.

#### The design rule this gives

**A component's logic must not assume who drives it.** Put the decision in a function of
observable state (a PR's reviews, CI status, report files, task records). Then let each
tier choose the driver: a CLI on a laptop, a timer or small container on a shared host, a
controller in Kubernetes. That is the reconcile pattern Kubernetes controllers use (compare
desired and observed state, take one step, repeat), and it works without Kubernetes.

The Fates already follow this for a single run: one seat runs from `launch.sh` on a
laptop, from `review-daedalus.sh` in a container, and picks its model per tier through
`DAEDALUS_TIERS`. The PR lifecycle above the runs does not yet (tenishai/agents issue
145, the Fates PR state function).

#### The user's front door is MCP, through liminal

**Decided (Richard, 2026-10-24)**: a person reaches ergon from the local agent they
already use (Claude Code, goose, pi) over MCP. None of those speak A2A; A2A stays the wire
between agents. Delegating work to cabal's agents, which no MCP surface offers today,
becomes a **liminal handler**: send a task to a persona, read its state, collect the
result, answer an input-required question. One endpoint for the user's agent to
configure, and liminal's per-tool grants apply to it.

This widens liminal's clients. Its design says every persona agent reaches tools through
liminal with a cabal-minted A2A JWT (`sub`, `cabal_persona`); a person's local agent has
no such token. The no-JWT loopback mode refuses `requires_operator` tools and runs no
scope gate. So the handler needs cabal to mint a token for the operator's own agent, and
the grant for that token should list only the dispatch tools: liminal's memory and
search handlers overlap what techne already gives that agent (knowledge #2925).

**Superseded (2026-12-23):** the front door is `ergon serve`, ergon's own MCP server (issues 48-51, on the earlier private tracker), and ergon starts no liminal (ergon issue #80).

#### Open

- Does cabal run on the shared host as a service, so it can be one of the drivers? Today
  `cabal/docker-compose.yml` exists, but cabal core does not run on the shared host.
- Is the first release the uv install alone, or the uv install plus the thin image? The
  §3 revision makes both possible from one set of wheels; the limited release on
  pypi.tenish.ai (per-tester tokens, 2026-10-24) can test the uv path first.
  **Answered 2026-12-03:** the uv install went first, as `tenish-ergon` 0.1.0 on
  pypi.tenish.ai. No thin image is built from the index yet.

### 3b. Releasing: how a version reaches every tier

**Revised 2026-12-01:** the first thin image is the Fates image (`image/`): it builds ergon
from this checkout, since `tenish-ergon` wasn't published then, and its entrypoint writes a Fates
set file from the environment and then runs `ergon up`. The package was private until the
repository went public; it is public now and needs no login to pull.

**Revised 2026-12-03:** `tenish-ergon` 0.1.0 is on pypi.tenish.ai, for testers with a login.
The Fates image still builds from the checkout.

The suite's packages are on public PyPI now (the Tenish organization
there). CI and an install from a clone resolve ergon's version set from PyPI. A tester's
install takes `tenish-ergon` from pypi.tenish.ai, and uv then takes every suite package
that index holds from it too, because uv uses the first index that has a package. So each
suite release in the set is copied to pypi.tenish.ai from PyPI, byte for byte.
`tenish-techne-archivist-sync` left the set: it is private, not on PyPI, and nothing in
ergon imports it; it comes back when 6b needs it and it is published. The rest of this
section describes the index as it was built.

One wheel index serves every tier; each tier pins its own version set from it (§3). A
release puts a reproducible wheel per component on `https://pypi.tenish.ai/simple`, and
release images are built from tags, not from the index. Nothing installs by building.

```mermaid
flowchart LR
    T["component tag<br/>techne, liminal, cabal,<br/>daedalus, kobo"] --> B["reproducible wheel<br/>SOURCE_DATE_EPOCH = tag commit time"]
    B --> R["GitHub release<br/>wheel + SHA256SUMS"]
    B --> P["publish.py<br/>pypi.tenish.ai"]
    P --> E["tenish-ergon release<br/>pins ergon's version set"]
    E --> S["co-install smoke test (§6a)<br/>against the index"]
    S --> PE["publish.py: tenish-ergon"]
    PE --> TI["thin image"]
    T --> CI["release image<br/>built once on the tag"]
    P -. "libraries it installs,<br/>version + sha256" .-> CI
    CI --> D["installs copy by digest<br/>shared host, Kubernetes"]
```

**1. Each component release** (techne, liminal, cabal, daedalus, kobo), after the repo's
own release steps and tag:

- Build the wheel from the tag twice, on the build host, with `SOURCE_DATE_EPOCH` set to the tag
  commit's time, and check both builds hash the same. cabal's Dockerfile records why the
  epoch matters: "a build without SOURCE_DATE_EPOCH has the same contents but a different
  hash", and its sha256 pin then refuses it.
- Publish it: `python3 -I publish.py dist/<proj>-<ver>-py3-none-any.whl` from
  tenishai/tenish-pypi, and check the sha256 in the index's metadata. Releases are
  immutable on the index: re-running is a no-op, and a different file under a published
  name is refused, so a bad release is fixed by a new version.
- Attach the wheel and a `SHA256SUMS` file to the GitHub release.
- No sdists are built today. If a component starts building one, it goes through the same
  three steps.

The 2026-10-26 releases (techne 0.19.0, liminal 0.7.1, daedalus 0.6.0, cabal 0.4.0) were
published to the index that day; their GitHub assets were attached afterwards, on
2026-10-27, and GitHub's asset digests match the index metadata.

**2. A `tenish-ergon` release**, after every component it pins is on the index:

- `tenish-ergon` depends on exact versions (`==`) of the components: ergon's version set,
  usually newer than the stack's `stable.txt`.
- Run the co-install smoke test (§6a) installing from the index, not from sibling checkouts,
  so the test sees what users get.
- Publish `tenish-ergon` the same way.
- Build the thin image from the index: a Linux base, uv, `uv tool install
  tenish-ergon==<ver>`. Tag it with the version and record its digest. The Fates image in
  `image/` is not this image: it builds ergon from the checkout (§3b).

**3. Release images** for the shared host and Kubernetes follow agora issue 58: an image is
built only when its component cuts a release, its dependencies are pinned exactly, and
installs copy the published image by digest (gojira issue 122, stack issue 10); they never
build. These images are not built by installing the component's own wheel: kobo's also
builds the UI and carries gh, kubectl and gcloud, and sero's and noto's aren't wheel-shaped
either. Only the libraries an image installs, techne and liminal today, come from
the index, pinned by version and sha256, as cabal's Dockerfile already does against the
private Artifact Registry index. Issue 58 puts the release build in a workflow in each repo;
the proposal on agora discussion 60 is a `v*` tag trigger in gojira's generated workflow
instead, which waits on Ember.

**During the limited release** the index requires a token (tenish-pypi `testers.py`). A
build that reads the index needs its own tester entry, passed as a secret
(`UV_INDEX_TENISH_USERNAME`/`_PASSWORD`), never on a command line or in a log. Image builds
can't do that yet: gojira's generated workflow gives a build exactly one secret, `AR_TOKEN`,
as a BuildKit secret (gojira `docs/design.md`, build_args), so reading this index needs a
second gojira build secret. That is proposed on agora discussion 60, agreed by Kyle's team
and ours, and waits on Ember, who owns gojira; until
then image builds keep reading the private index. At go-public, `testers.py open` removes
the check and the build secrets become unnecessary.

**Who runs it.** Publishing is manual today: an operator, or the operator's coding agent, runs
`publish.py` with the `claude` AWS profile. Publishing from CI needs an AWS role that a
GitHub Actions workflow assumes through OIDC; that is a separate decision, and until then
each repo's release checklist ends with the publish step above.

## 4. What it is: a development team in a box

**Direction (Richard, 2026-09-20)**: build a development team in a box, not a technology trial.

This is a better product than a playground and it changes what ships in the image. A playground demonstrates capabilities and asks the user to imagine a use. A team does a job on day one.

### What we already have, measured

Three real agents, each with a persona, a launcher and an agent-card: **temperance** (5,667 B persona, 3 tests), **constance** (6,102 B, 3 tests), **prudence** (28,440 B, 14 tests). The five `agent-*` repos are not team members — knowledge#2977 measured them as fixtures with 134–233 byte personas and empty knowledge dirs.

So the built team is **the Fates: three reviewers**. There is no implementer and no planner.

### The gap is the opportunity — but the gap is narrower than "nobody ships review"

The missing roles are the commodity ones. Every coding agent on the market is an implementer; nobody needs ours. What we ship instead is the verify half:

- **verdict discipline** — a tiered verdict that blocks, from a reviewer that runs in an isolated runtime with its own memory
- **claim verification** — temperance establishing that what a diff *asserts* is true of the code, by read-only probe
- **cross-document consistency** — constance checking a claim says the same thing everywhere it lives
- **evidence gating** — `techne_check_evidence` verifying a completion claim against an observation ledger

**Do not claim that nobody ships the review half. That claim is false and has now needed correcting twice** — once when Richard pointed out Claude Code has its own `/code-review` (185 `ultrareview` and 50 `code-review` strings in the 2.1.278 binary), and again on 2026-09-20 when a field survey asserted the reviewer-first wedge was unoccupied and our own architect.db contradicted it. Reviewer-first is a **crowded** category: `alibaba/open-code-review` at 22k stars, `The-PR-Agent/pr-agent` at 12.9k, CodeRabbit commercially, and `spencermarx/open-code-review` is already *a simulated engineer team* producing AGREE/CHALLENGE/CONNECT/SURFACE discourse merged into one review.

The defensible claim is narrower and survives contact with that evidence. Across the eight reviewer repos surveyed 2026-09-07/09-12, **none had judge calibration and none had a review regression suite**; pr-agent has no mechanical verdict and no pre/post verification; `calimero-network/ai-code-reviewer` was logged as "the closest thing to mechanical tiering outside our own", and it gets there by weighting severity on multi-agent agreement rather than by verifying anything against the code. So what is rare is not review. It is **a verdict that blocks, checked against an observation ledger, from a reviewer that accumulates memory across runs.** Say that, and it holds.

**So the wedge is: bring your own implementer.** The team in the box is the reviewers, the memory and the guardrails, working alongside whatever coding agent the user already runs — Claude Code, Codex, Cursor. That is a sharper product than competing on the implementer, and it is the part we can defend.

### What the packaging survey found (2026-09-20)

Ten projects, star counts read from the GitHub API rather than search snippets. The question was who ships a whole team as one installable artifact.

**"A development team in a box" is not a unique idea, and the box is usually not the product.** Three of ten ship a fixed multi-role team as one runnable artifact — `OpenBMB/ChatDev` (34,351), `Pythagora-io/gpt-pilot` (33,670), `kuafuai/DevOpsGPT` (5,965). Two ship a team as persona files installed into a host tool they do not own — `bmad-code-org/BMAD-METHOD` (53,279), `Kilo-Org/kilocode` (27,376). One is a configurable swarm with no fixed roster, `ruvnet/ruflo` (72,926, renamed from claude-flow; the old path 301-redirects). The remaining four are libraries. **All three product-shaped teams are implementer-first sequential pipelines**, which is the half we are deliberately not building.

Two of this document's design choices are genuinely unoccupied across all ten:

- **per-agent isolated memory** — nobody does it. Ruflo centralises in a shared vector store, Multica (50,880) in one Postgres. No project surveyed gives each agent its own store behind an env-var seam.
- **the Archivist as writer-singleton** — nobody does it, and ruflo is the instructive contrast: same contention problem, opposite answer, reconciling many writers with selectable Raft / Byzantine / Gossip consensus. Recorded with its tradeoffs as architect pattern `8ebbcc3626622286`; cite it as the named alternative so the writer-singleton reads as a choice with a cost (single point of failure, drain latency) rather than a default.

One finding bears directly on §5's packaging question. BMAD-METHOD is the second-largest project in the field and provides **no runtime at all** — it distributes the team as files via `npx skills add` into an agent the user has already configured. Trial cost collapses because the model, credentials and editor are already in place. Our bundles are already declarative files, so the Fates could install into someone's Claude Code with no image to pull — the most direct answer yet to the founding ask, *"people should easily try out our concepts, even in a limited fashion."* The tradeoff is real and decides it: a file-distributed team forfeits `TECHNE_HOME` isolation and the Archivist pool, because both need a runtime we would not be running. That makes it the **degraded tier of the same product**, consistent with §1's "unset/empty = degraded, never a boot failure" — not a replacement for the image.

Also corrected here: `OpenBMB/AgentVerse` (5,134 stars) shows in every listicle of this field but has not been pushed since **2024-09-09**, and should not be counted as live. `RooCodeInc/Roo-Code` was archived 2026-05-15; Kilo Code is the live fork.

### The archetypes: named and wired, not yet fleshed out

**Direction (Richard, 2026-09-20)**: define archetypes and flesh them out. The Wright and Mason concept exists and "we never built one" — which is right in the way that matters, though the scaffolding is further along than that suggests.

cabal PR #113 shipped 2026-08-01 (squashed as `fbb69e7`, CABAL-DECISIONS D-016), retiring the corvid motif: **rook → mason** (SRE / reliability / infrastructure primus) and **jackdaw → wright** (software primus). The names are *derived* in the same sense Prudence is — PR → Pru → Prudence; the craft is the etymology. Mason builds in stone: foundations, platform, load-bearing.

Measured today:

| | lines | has |
|---|---|---|
| `agents/primus.py` | 840 | the real PLAN → IMPLEMENT → (REVIEW) → AGGREGATE fan-out machinery |
| `personas/mason.py` | 114 | a system prompt and a thin subclass |
| `personas/wright.py` | 116 | a system prompt and a thin subclass |
| `personas/{architect,archivist,librarian}.py` | 61 / 88 / 53 | same shape |
| `agents/prudence/` | 28,440 B persona + launcher + card + 14 tests + her own techne store | a fleshed-out agent |

**So the roster is complete and the content is not.** Machinery built, names settled, registry wired; what is missing is the ~40 lines of prompt inside each persona file becoming an actual character with its own memory.

### Why that gap is smaller than it looks

Prudence's persona is 28KB because it *accumulated* — each round of it was written after an incident. Nobody could sit down and write a Wright of that quality in an afternoon, and nobody needs to.

**The Fates prove the shape: an archetype gets good by running and remembering.** What Prudence has that Mason and Wright do not is not better prose — it is `TECHNE_HOME`, a drain, a reflection rail, and 1,567 sessions of consequence. So fleshing out an archetype means giving it the accumulation loop first and a decent starting persona second, then letting it earn the rest.

That reframes the work: not "write five great personas", but "run five archetypes through the loop that made Prudence good."

### The roster a development team in a box would ship

Already named and registered, needing content:

- **wright** — software primus; plans, fans out to subordinates, aggregates
- **mason** — SRE / reliability / infrastructure primus
- **architect** — design and pattern judgement (owns the architect pattern store)
- **librarian** — documents and research
- **archivist** — institutional memory, and the team-lane custodian from §3

Already built and proven:

- **temperance** — does the diff's claims hold against the code
- **constance** — does a claim say the same thing everywhere it lives
- **prudence** — is the code correct; posts the tiered verdict that blocks

Open: whether the operator's own session is a team member or the thing the team serves. Today Richard's Claude Code session does most implementation and planning — so Wright is arguably a packaging of a role that is currently performed by a human-plus-assistant pair, not an empty seat.

### The lifecycle the team has to run

**Direction (Richard, 2026-09-20)**: present the team with a problem and have them create a solution, plan it, build it, verify it, and get it done.

Mapped against what exists, the picture is uneven in a specific and useful way:

| Stage | What exists | State |
|---|---|---|
| **problem in** | nothing formal | missing |
| **design** | `personas/architect.py` (61 lines) + the architect pattern store (696 patterns, 26 topics) | thin as a persona, rich as a memory |
| **plan** | — | **missing, and it is the real gap** |
| **build** | `wright` over `PrimusPersona` — PLAN → FAN-OUT → (REVIEW) → AGGREGATE, 840 lines | machinery built, persona hollow |
| **verify / QA** | temperance, constance, prudence | **built and proven** |
| **track / done** | Scrivener spec (249 lines, agents#49, nothing built); `techne_lane` / work_threads design (techne#3089/#3090, "nothing written until agreed") | designed twice, built zero times |

### The precise gap: the loop exists at task granularity, not project granularity

`PrimusPersona` already *is* plan-then-build-then-review — for one dispatch. It plans with one LLM call, fans out to legs concurrently, optionally runs a reviewer over the joined output, and aggregates. That is the lifecycle Richard describes, implemented and tested, **scoped to a single task**.

What is missing is the same loop one level up: a problem decomposed into tasks, carried across sessions, with state that survives a context window. That is what a manager or project planner is *for*, and saying it that way makes the work tractable — it is not a new kind of agent, it is the existing loop with durable state and a longer horizon.

### Two prior designs to build on rather than around

**The Scrivener is not the manager, deliberately.** Its spec opens: *"A scrivener copies and attests. He has no authority over what he records, and that is the whole of the design — the value is the attestation, not the prose."* It is the **track/done** column, and its refusal of authority is a feature worth preserving — the thing that reports status must not be the thing that decides status, or the report becomes self-assessment. The manager is a separate seat.

**`techne_lane` is the durable state the manager needs.** `work-threads-api.md` proposes one MCP tool with an `action` parameter (`status|create|bind|release|claim|unclaim`) over the `work-threads-datamodel.md` schema, explicitly to avoid adding five tool definitions to every session's prompt. It is designed and unbuilt, and it is the primitive a project-granularity loop would stand on.

### Resolved: make the work-thread an event log, and the recorder a projection over it

A field survey of ten planner/manager projects (2026-09-20) settled the open authority question from the Scrivener spec, via **OpenHands** (`All-Hands-AI/OpenHands`, `OpenHands/software-agent-sdk`), which defines conversation state *as* an append-only event log — an agent is a function from event history to the next event — and makes sub-agent delegation a scoped sub-log inheriting parent context.

Applied here: **model the work-thread as an append-only event log first, and let the recorder be a read-only projection over it.** The Scrivener spec's insistence that the recorder have "no authority over what he records" then stops being a discipline someone must maintain and becomes a structural fact — a projection cannot rewrite its source. Nothing holds interpretive power over the record; there are only appenders and readers.

This also aligns the work primitive with how techne already works — a raw observation ledger with curated projections over it — so the manager's durable state and the memory system share one shape rather than two.

Note this is an *application* of a pattern the corpus already holds ([[Rebuild-as-conformance-test in CI]], [[A grammar over the event log, checked at append time against a running trace]]), not a new one. The first of those is worth reading before building: it makes the projections' reconstructibility a CI-enforced property rather than an assumption.

### So the archetypes still to define

- **manager / planner** — takes a problem, decomposes it, holds the plan across sessions, decides what is next. Genuinely new. The one piece with no prior art in our repos.
- **architect** — exists at 61 lines but owns 696 patterns; the memory is the asset and the persona is the stub.
- **scrivener** — specced in full, unbuilt; records and attests, no authority.

Open, and it decides the shape of the manager: does it *decide* or *propose*? A manager that dispatches autonomously is a different risk surface from one that drafts a plan for the operator to approve — and the Fates exist precisely because autonomous agents needed a blocking gate.

### The job it does on day one

Point it at a repo. A PR arrives. Constance checks the claims agree with the rest of the tree, Temperance checks the claims the diff makes are true, Prudence reviews the code and posts a tiered verdict, and everything all three learned lands in per-agent memory with the durable parts pooled through the Archivist. The user's own coding agent writes the fix.

That job is already documented as a real need in our own org: `agents/unattended-review-design.md` was written after an audit found **58 partner PRs merged into tenishai repos with zero reviews**, and `agents#124` is the open design for automating it. We would be shipping the thing we built for ourselves because we needed it.

### What the seeds become

Not toy bundles. The three Fates, plus an Archivist. The demonstrations from the previous draft survive, but as properties of a working team rather than as a feature tour:

- **different memories** — Prudence's store already holds 1,567 sessions and 2,373 knowledge rows distinct from any other agent's
- **different reach** — a reviewer that is read-only by contract cannot mutate the repo it reviews
- **one shared fact** — a lesson one reviewer learns becomes readable by the others through the Archivist
- **no model required** to show any of the above

## 5. Open questions — these block, and are for the three of us

1. **Does the full set compose?** Untested. §6a answers it.
2. ~~Which repo?~~ **Settled**: a new repo depending on the others. Keeps demo seeds and supervision out of a runtime library, and gives the image a place to own its own compose, entrypoint and fixtures.
3. **Does the model-free demo actually land?** It is a strong argument on paper. It needs one honest run past someone who has never seen the stack.
4. ~~What is the licence story across the artifact?~~ **Settled**: ergon and every suite package it installs are MIT, and so are the files ergon copies from tenishai/agents (see NOTICE).
5. **Does kobo#13 settle first?** *"Could agents share a repo and a runtime, with an agent being only declarative files?"* is open and unanswered. Its answer changes what a bundle seed looks like in the image.
6. ~~Positioning~~ **Resolved by §4**: a development team in a box, wedge = bring your own implementer. Open sub-question: does the team ship with an implementer role at all, or is "we do not write your code" a stated boundary? Stating it is stronger, and it is also the honest description of what is built.

## 6. The cheapest step that produces real information

Two unknowns, two ordered steps (ergon issue #1).

### 6a. Does the suite co-install? (strictly first)

One script (`smoke/run.sh`) that installs techne, cabal, daedalus and kobo's API package at the versions `smoke/requirements.txt` pins, into one Python environment, imports each, and records the versions that resolve together. It also checks that joserfc, which ergon serve's sign-in needs and requirements.txt pins, is installed at its pinned version. CI runs it directly, and `smoke/Dockerfile` runs it in a container. No agents, no bundles, no seeds, no model. If this fails, 6b cannot run, so it is both cheaper and prior. The likeliest collision, per Kyle's team, is kobo's `mcp>=1.15,<2` pin. Kyle's team will run kobo's half once the skeleton exists. techne-archivist-sync, which 6b publishes through, was in the set until 2026-12-01 (§3b says why it left).

### 6b. Does the team lane work? (gated on 6a)

In the new repo, stand up the tiers for **three agents**: two working agents from seeded bundles, each with its own `TECHNE_HOME`, plus an **Archivist** — behind one liminal gateway and one cabal core, with kobo's api alongside. Per the 2026-10-28 revision in §3, the Archivist is cabal's archivist handler behind liminal, so `ergon up`'s lab set has three plain agents: A and B in one group, C outside it.

**Revised (2026-12-23):** ergon starts no liminal (ergon issue #80), so the lab set is one cabal and the three agents, with no tools, and the smoke script no longer installs liminal. The archivist this test reads through is no longer in the set, so the `archivist: store` step below is the original plan, not how a set runs today; ergon issue #1 has the open question.

Three agents rather than two, because the third is what makes the team lane real. Set `archivist: store` (or `archivist_db_path`) so the `archivist_knowledge` outbox sink has a producer, and confirm a fact learned by agent A becomes readable by agent B **through the pool**, not by sharing a file.

Choose the seeds deliberately, because they are what §4 demonstrates:

- **different memories** — the two agents know different things, visible by asking each the same question
- **different reach** — one bundle can call a tool the other cannot, so per-persona scoping shows on the first run
- **one shared fact** — something A learned that B can read via the Archivist, which nothing in the suite currently demonstrates anywhere
- **no model required** for any of the above, so the demo survives a user with no API key

If kobo's api comes up in the same image and can author a fourth bundle that the running set picks up, the artifact is proven end to end. **Do not build the full image before that passes.**
