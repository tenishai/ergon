# The setup helper: `ergon setup serve`

The setup helper lets someone set up ergon in a bento by asking for it in chat. The model can read
what's installed and propose a plan; it can't change the cluster. A person approves the plan on a web page and
types any token there, never in chat. Then the helper writes the set file and runs `ergon render`
and `ergon apply`, using rights in ergon's two namespaces only (plus read on the API server's
EndpointSlices when `ERGON_SETUP_API_SERVER` isn't set; bento sets it).

bento runs the helper for you: in namespace `ergon-setup`, Service `ergon-setup`, port 8090
inside the cluster. From the box's own machine it's reached through bento's front door, at
`http://127.0.0.1:8080/work/setup`. This
page is for whoever changes bento's side of it, or runs the helper somewhere else.

```mermaid
sequenceDiagram
    participant P as Person
    participant C as Chat or Claude Code
    participant H as ergon-setup
    participant S as sero (optional)
    participant K as k3s (ergon, ergon-runners)
    P->>C: "set up ergon on acme/shop with two developers"
    C->>H: setup_status, then propose_plan (MCP)
    H-->>C: plan link + one-sentence summary
    C-->>P: the link
    P->>H: approve on the page (token, choices, sign-in or one-time code)
    H->>S: token, push key and sign-in client secret (when sero is configured)
    S->>K: External Secrets makes the Secrets
    H->>K: ergon render, ergon apply --namespaced-only
    H->>K: wait for cabal, the registration and ergon serve
    P->>C: "done?"
    C->>H: plan_status
```

## What it offers

**MCP at `POST /work/setup/mcp`**, three tools:

| Tool | What it does |
|---|---|
| `setup_status` | What's installed (version, repos, developers, engine), whether this box brings another version, the open plan, the limits, which engines this box offers, and whether the box's model answers. Read only. |
| `propose_plan` | `action` is one of `install_ergon`, `remove_ergon`, `add_developers`, `remove_developers`, `change_repos` and `update_ergon`; `repos`, `developers` and `engine` (`box` or `claude`) are optional. Only an install sets the engine: any other plan refuses one that ergon doesn't already run on. It changes nothing in the cluster. It writes the plan to the helper's record, and when developers are asked for and the set has no push key yet, it makes one (see below). It returns the plan's link, a one-sentence summary and when it expires (an hour). A new plan replaces the open one. |
| `plan_status` | One plan's state and the steps it has run. |

There is no approve tool, so a model can't approve a plan.

**The page at `/work/setup`** shows what's installed, and at `/work/setup/plans/<id>` one plan: what
it will do, the questions it left open (repos, how many developers, the engine), the GitHub token
field, the push key to add to the repos as a deploy key, and after an install on Claude Code the
command that signs each seat in. bento routes `/work` to `ergon serve` and, at a lower priority,
to the helper (its `overlays/ergon/routes.py`), whose `/work` redirects to `/work/setup`.
`/work/setup/healthz` answers 200.

## Updating ergon

After the box is upgraded, the helper brings a newer ergon than the one that runs. `setup_status`
reads the running version from the `ergon-serve` Deployment, and gives it with the box's version and
`update_available`. If the Deployment isn't there, the status says so, and so does the page, unless
a plan is waiting for approval: then it points at that plan. An `update_ergon` plan applies the set
again on the box's version and changes nothing else, so repos, developers, data and sign-ins stay.
Any other plan that installs or changes ergon moves it to the box's version too. The plan takes no
token. If tasks are running, it stops before it changes anything and says to ask again when they
finish. If the box is upgraded between the plan and its approval, the approval is refused and a new
plan is needed. On the version it already has, it applies the same one again, which is how to retry
a plan that failed part way.

## A new GitHub token

A plan that adds developers or changes the repos may take a new GitHub token. The helper compares
it in memory with the one in `<set>-github` and stores nothing when it's the same. A different
token replaces it, but cabal and ergon serve read the token only when they start, so:

1. the helper raises the token's generation in `<set>-secret-generations` before it stores the
   value, so a plan that stops later still leaves the restart owed. With sero it also records
   the Secret's resourceVersion, so apply restarts nothing until External Secrets has changed it;
2. with sero, it waits up to 120 seconds for External Secrets to put the new value in the Secret.
   sero's sync sends the same ExternalSecret again, which External Secrets would reread only at
   its hourly refresh, so for a Secret that already exists the helper syncs it with
   `refresh_interval` `1m`, waits for the value, then syncs it back at `1h`. It does the same for
   a new push key. A plan that stops in between leaves the minute recorded, and the next plan
   puts it back;
3. it runs `ergon apply --drain --timeout 600`, which lets running reviews finish, never cuts
   one off, and rolls cabal and ergon serve once. The plan then says they were restarted.

If reviews are still running after 10 minutes, or the new value hasn't reached the Secret, the
plan says cabal and ergon serve still use the old token. The helper remembers the restart is
owed: the next plan that installs or changes ergon waits up to 2 minutes for the value, drains
the same way, and restarts them once the value has arrived. Removing ergon doesn't apply, so it
never restarts anything; with its data, the generations ConfigMap goes too.

When a plan adds a repo and no token is entered, the helper checks that the stored token can work on
the added repo, and refuses the approval with the reason if it can't.

Use a classic token with `repo` scope (`public_repo` is enough if every repo is public), or a
fine-grained token if the repos belong
to an organization the reviewer account is a member of. GitHub gives no fine-grained token to an
account that is only a collaborator on the repos.

## Who may do what

- **MCP callers** need one of three things: the bearer token in `ERGON_SETUP_TOKEN`; a Dex access
  token whose `aud` is in `ERGON_SETUP_OIDC_AUDIENCES`; or, when neither is configured, a call from a
  loopback address, with a loopback `Host` and no `Origin` header.
- **Approving** needs the request to come from the page's own origin: an `Origin` header equal to
  it, or no `Origin` and `Sec-Fetch-Site: same-origin`. A request with neither header is refused,
  because a browser sends one of them with every form. With sign-in it also needs a form token bound to the person's
  session and the plan. With no sign-in it needs the one-time code the helper writes to its log
  (the page shows the command that reads it, for a bento and for a helper in a cluster of your own); the code changes after each use.
- **Pages** escape everything they show and carry a Content-Security-Policy with no script at all.

The helper and `ergon serve` use separate sign-in cookies and session audiences, so one's sign-in
is never accepted by the other.

## What approving does

1. **Install with a token:** the token is checked against GitHub's `GET /user`, which gives the
   login Prudence posts as, and against each repo of the plan. A token that can't see a repo, or a
   classic one with no `repo` scope (`public_repo` is enough for a public repo), is refused with the
   reason: nothing is stored, and the plan stays open. A good one goes into Secret `<set>-github`
   (key `token`) and is never written to disk.
2. **Developers asked for:** the push key was made when the plan was proposed, one ed25519 key per
   set, kept for later plans. The page shows its public half.
3. **The set file** is written to `<state>/<set>.toml`. It holds the three Fates and the
   developers (`developer-1`, `developer-2` and so on, archetype wright, on pi with the box's
   model or on Claude Code), `[fates] runner = "pod"`, and a `[serve]` table that reads bento's
   Secret `<set>-serve`. With developers, it also has `[cabal] meter = true` and `[serve]
   work_targets = ["group:developers"]`, so a person can give them work from Chat (`start_work`),
   each task held to its token budget (on Claude Code, for the calls it sends through cabal's
   meter; at most 200,000, and 2 open at once: ergon's defaults for
   `max_work_budget` and `max_open_work`). Metering covers the Fates too. With the
   `ERGON_SETUP_OIDC_*` sign-in, the `[serve]` table gets the same sign-in (`oidc_issuer`,
   `oidc_internal_url`, `oidc_client_id`, `oidc_audiences`, and `public_url` as the setup page's
   address without `/setup`), and each plan stores the client secret from
   `ERGON_SETUP_OIDC_SECRET_FILE` as `<set>-serve-oidc` (through sero when the box has it). Chat
   then reaches ergon serve with the person's own token, and the Work page signs them in.
4. **The helper runs** `ergon render --profile all` and `ergon apply --namespaced-only --no-wait`.
   Apply still waits for the render Job, so the Fates never start on settings from an earlier install.
5. **The helper waits** until cabal is ready, the workers are registered in it and `ergon serve` is
   ready, up to 10 minutes for each. Only then is the plan `done`; its last step names any worker
   still starting. If one of the three isn't ready in time, or the registration fails, the plan is
   `failed`, and says which one and which pods aren't ready, with Kubernetes' reason. What was
   applied stays, and may still start by itself. An `update_ergon` plan tries again.

The helper records, by name, every object a render made and every Secret that apply or the helper
made, before apply runs. After a successful apply it deletes what an earlier render made and this
one doesn't, so `remove_developers` takes the dropped developers' Deployments, Services, policies
and push-key Secrets with it (never the volume).

`remove_ergon` deletes what that record names, in both namespaces. It never deletes the namespaces,
the helper's own Role and binding, or bento's `<set>-serve` Secret. It deletes the volume and the
recorded Secrets only when the person ticks "delete data" on the page; with sero it also deletes
the values it stored there (`DELETE /api/service/secrets` on each path, every version). It also
deletes the helper's own copies: the set's whole state dir under the helper (its secrets dir, the
push key's halves among them, and the rest), the set file and the rendered files, so the next
install makes a new push key. A plan that
failed part way can still be removed: removal is allowed whenever anything was written or applied,
and after a failed apply the record says what the set file now holds.

One plan runs at a time. While one is approved or running, a new plan can't be proposed or
approved, and a plan checks its limits again against the record when it starts, so two plans can't
add past the limit or remove more developers than there are. A plan left running by a helper that
stopped is marked failed when the helper starts again.

When a step fails, `plan_status` gives the model the helper's own sentence and the step that
failed. The command's raw output goes to the plan's page and the helper's log only, after anything
token- or key-shaped, and the token being stored, is replaced by `[hidden]`; on a box with no
sign-in that page is open to anyone on the machine. If cabal has tasks running, `ergon apply`
refuses (exit 75) before changing anything, and the plan says to ask again later, with the record
unchanged; a plan that stored a new GitHub token has already raised its generation and stored it
(see above). Any other failure of apply, exit 75 included (cabal couldn't be asked, say), says
"ergon apply failed" with apply's own output on the page. A Secret that already existed before apply is never recorded, so it's never deleted.

The one-time code stops working after five wrong tries, and the helper logs a new one.

**With sero** (`ERGON_SETUP_SERO_URL` set), the token, the push key and, with a sign-in, the
client secret go through sero's service lane rather than straight to a Secret: `POST /api/service/secrets` at `apps/<set>/<name>`, then
`POST /api/service/sync` for app `<set>`, and the helper waits for External Secrets to make the
Secret (and, for a replaced token, to put the new value in it). The push key is stored once, synced into each developer's Secret, and its private half is
deleted from the helper's disk. The helper reads the sero token file again for each call, because
sero refuses a token issued more than 15 minutes ago (`MAX_SERVICE_TOKEN_AGE_SECONDS` in sero's
`web/service_lane.py`). It never logs a request body. When sero refuses a call, the plan fails
with the HTTP status. A dropped developer's push-key Secret is removed with
`DELETE /api/service/sync`, which deletes its ExternalSecret; Kubernetes then deletes the Secret,
which the ExternalSecret owns.

## Settings

All of them come from the environment.

| Variable | Default | What it is |
|---|---|---|
| `ERGON_SETUP_STATE` | `/data/setup` | Where the record, the set file and the render go. Must be writable. |
| `ERGON_SETUP_PUBLIC_URL` | `http://127.0.0.1:8090/work/setup` | The page as a browser reaches it. Must end in `/work/setup`. A form must come from this origin. |
| `ERGON_SETUP_SET` | `ergon` | The set's name, which is also its namespace. |
| `ERGON_SETUP_IMAGE` | | ergon's image, with a tag. |
| `ERGON_SETUP_WRIGHT_IMAGE` | image + `-dev` | The developers' image. |
| `ERGON_SETUP_API_SERVER` | | The API server's `<ipv4>:<port>` as pods reach it. Every plan writes the current value into the set file, so a changed address is picked up by the next plan. Without it, each plan reads it from the `kubernetes` EndpointSlices in `default` when it's approved, which needs read rights there; if that fails, the plan stops before anything is stored. |
| `ERGON_SETUP_MAX_WORKERS` | `4` | The most developers the box runs in all. A plan may add only up to this, less those already installed. `setup_status` gives it as `most_developers`. |
| `ERGON_SETUP_MODEL_BASE`, `_MODEL_ID`, `_MODEL_KEY_FILE` | | The box's own model: an OpenAI-style base URL as pods reach it, the model id, and a file holding its key. All three must be set to offer the `box` engine. The base URL's host must resolve inside the cluster. |
| `ERGON_SETUP_STORAGE` | `5Gi` | The set's volume size. |
| `ERGON_SETUP_TOKEN` | | A bearer token for MCP callers. It's accepted with sign-in on as well; a box with no sign-in needs it for any caller off loopback. |
| `ERGON_SETUP_OIDC_ISSUER`, `_OIDC_INTERNAL_URL`, `_OIDC_CLIENT_ID`, `_OIDC_SECRET_FILE`, `_OIDC_AUDIENCES` | | Sign-in through Dex, for the page and for the set's `ergon serve`, which gets the same client. Leave them all out on a box with no sign-in. |
| `ERGON_SETUP_SESSION_KEY` | | The key for session cookies and form tokens, 32 bytes or more. |
| `ERGON_SETUP_SERO_URL`, `_SERO_TOKEN_FILE`, `_SERO_NAMESPACE`, `_SERO_PERSON` | | sero's service lane. The token file holds an OIDC ID token. Every sero call names a person as `acting_email`: the approver's email when they signed in, otherwise `_SERO_PERSON`. With neither, a plan stops before anything is sent. |

The image needs `kubectl` on `PATH`, PyYAML, joserfc and cryptography.

## The rights it needs

The helper runs as ServiceAccount `ergon-setup:ergon-setup`. It holds no cluster-wide rights:
bento applies the cluster-scoped part of the set (the two namespaces and the runner admission
policy), which `ergon render <set file> --profile all --cluster-scoped` prints. Render and apply that
part again with each new ergon: the policy names the runner pods it allows, and the API server refuses
any other. With
`ERGON_SETUP_API_SERVER` set, as bento sets it, the rights below are all it needs. Without it, add
get and list on `endpointslices` (API group `discovery.k8s.io`) in namespace `default`, which is
where each plan reads the API server's address.

In `<set>` it needs every verb on configmaps, services, serviceaccounts, secrets,
persistentvolumeclaims, pods, deployments, jobs, networkpolicies, roles and rolebindings, plus get
and create on `pods/exec` and `pods/log`. In `<set>-runners` it needs get, list, watch, create and
delete on pods; get and create on `pods/exec`; and every verb on networkpolicies, roles and
rolebindings. It needs neither `escalate` nor `bind`, because it holds every right the Roles it
creates grant.
