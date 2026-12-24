# 10 bento

bento is the tenish suite in one container. Inside is a single-node k3s, with every service's image
baked in, so installing needs no network. You open kobo in a browser, tell it where your model is,
and make agents. bento's own [README](https://github.com/tenishai/bento#readme) and
[user guide](https://github.com/tenishai/bento/blob/main/docs/guide.md) are written for people
running it; this page is the map for people working on it.

## What's in the box

| Service | Role in bento |
|---|---|
| kobo | The web page: compose, deploy, teach and chat with agents; admin panel |
| cabal | Passes work between agents, issues their tokens. Its own personas (archivist, librarian) use the box's model if one is set |
| liminal | The tool gateway for cabal's own helpers |
| agentgateway | Each kobo agent's gateway to models and MCP tools, with a per-agent key and monthly spend limit |
| sero + OpenBao | Secrets: agents' model keys and colleague passes |
| bab + OpenFGA + Postgres | Allow / approve / deny per tool call |
| gojira-k8s | A prototype of gojira's Kubernetes target: deploys each agent kobo composes into its own namespace |
| dex | Sign-in, when `ROOM_URL` is set |
| Traefik | Port 80 (or 443 with sign-in) to kobo |

Versions are pinned in `env.sh` (at `e7f8d5f`: cabal v0.7.1, liminal v0.12.0, techne v0.21.0, sero
v0.1.5, bab v0.4.45, kobo v0.3.120, daedalus v0.18.0, gojira v1.10.3; k3s v1.36.3 is in
`box/Dockerfile`), and must match
bento's `suite/Dockerfile` and `docs/building.md`; `tests/check-versions.sh` fails when they differ.

## How it boots

```mermaid
flowchart TD
  E[entrypoint.sh: render manifests from env, link baked images, start k3s] --> J[bootstrap-&lt;boot time&gt; Job]
  J --> A[lane 1: 30 cabal, 40 liminal, 45 agentgateway, 65 sign-in, 70 kobo, which runs 75 gojira-k8s]
  J --> B[lane 2: 50 sero, 55 sero-oidc]
  J --> C[lane 3: 60 bab]
  A & B & C --> F[90: restarts after an upgrade]
  F --> H[healthy: this boot's Job completed]
```

- **Every boot runs every phase.** Each phase checks before it creates, so a finished install only
  unseals OpenBao and moves on. Phases must never undo what a user changed or deleted.
- **First start** takes about 4 minutes on a fast machine (1 to download the 1.6 GB image, 3 to
  install). Later starts take 1 to 2.
- **The install log** is the newest file in `config/logs/`. Each phase is marked `=== phase N`, and
  its lines start with `[N]`. A failure says `FAILED` and names the phase; the box retries 3 times.
- **State that must survive reboots** (cabal's login token, its Fernet key, OpenBao's init file)
  lives on the `bootstrap-state` volume claim.

## Running it

```sh
git clone https://github.com/tenishai/bento && cd bento
docker compose up -d
docker compose ps                     # wait for "healthy"
open http://localhost:8080            # kobo asks where your model is
```

Needs Linux x86_64 (arm64 being tested), Docker that allows `--privileged`, about 3 GiB of memory
and 11 GB of disk. Settings go in `.env` (`MODEL_ID`, `MODEL_BASE`, `MODEL_API_KEY`, `ROOM_URL`,
`ADMIN_PASSWORD`, `SLACK_URL`, `PUID`/`PGID`, `BENTO_LISTEN`, `BENTO_TAG`); the user guide has the
table. A model server on the host is `host.docker.internal` from inside the box, never `localhost`.

Two commands do most of the checking:

```sh
docker exec bento bento-check                          # every service, plus an agent answering
docker exec bento bento-cbl dispatch onigiri 'Who are you?'   # cabal's CLI with kobo's operator token
```

## Where data lives

| What | Where |
|---|---|
| kobo's database, catalogs, each agent's files | `./config/kobo/` (agents in `kobo/agents/<name>`) |
| Install logs (last ten), the box's CA certificate | `./config/logs/`, `./config/ca.crt` |
| Agent memory, cabal and liminal data, OpenBao, bab's Postgres, agentgateway's call records, k3s | the `bento-data` volume |

Upgrade with `docker compose pull && docker compose up -d`; data stays. A backup is a tar of the
volume and folder with the box stopped, and it holds the model key and OpenBao's unseal key, so
treat it as a secret.

## Building it

`box/build.sh` builds our images (phase 10), boots a seed copy that installs the suite once, exports
every image from the seed's containerd with digests intact, and commits `bento:dev` with them baked
in. About 13 minutes; it can't cross-build, so build arm64 on an arm64 machine. Without a model it
uses `box/stub-model.py`. Publishing pushes `<sha>-amd64` and `<sha>-arm64` and joins them under
`<sha>` and `latest`. Full steps: `docs/building.md`.

Rules for changing it (from `AGENTS.md`): phases run on every boot and must be idempotent; data
outlives the image, so test an upgrade as well as a fresh install; nothing is downloaded at run time;
versions live in three places and settings in four; the repo is public, so no real hosts or keys.

## Known limits

From `SECURITY.md`: the container is `--privileged`, so root inside is root on the host. Without
`ROOM_URL` anyone who reaches the port is kobo's admin; with it, the default password is `k0b0`.
OpenBao's unseal key sits in the same volume as the data. bento is for a machine and network you trust.

## bento and ergon

The plan (2026-12-20): in bento, the Fates and wrights join bento's cabal, so every agent can
reach every other, and kobo is the one place agent definitions come from. The seats become kobo
agents running on the daedalus runtime image. ergon's Work view (what every set is doing) would sit
in bento as a page kobo links to. The page, its data and the sign-in checks are built (`ergon serve`,
outside bento); the Dex client and the route are not built yet; see [13](13-status.md).

Separately, a **scratch bento** on our team server is used as the k3s target for `ergon render`'s Fates
(container `bento-fates`). That is ergon's standalone shape borrowing bento's k3s, not bento's suite.
