# 11 First install: the Fates in your bento

This walks you from nothing to a review posted on one of your pull requests. The Fates (Temperance,
Constance and Prudence) run in your own bento's k3s, on your own Claude subscription, and review the
repos you choose.

It needs an ergon release that includes PRs 185 and 190 (both merged 2026-12-22).

## What you need

- What bento needs (its README): Linux on x86_64, Docker that allows `--privileged`, about 3 GiB
  of memory and 11 GB of disk, plus room for the seven pods this adds (cabal, three seats and three egress proxies, one per allowlist: [09 Egress](09-egress.md#the-allowlists)), plus short-lived Jobs
  and runner pods.
- Python 3.12 or later.
- A Claude subscription (Pro or Max). Each of the three seats signs in to it once.
- Two decisions, below.

## Two decisions before you start

**1. Which GitHub account posts the reviews?** Prudence posts her review on the PR as a GitHub
account, and cabal uses the same account's token to watch your repos for the review label. Choose
one:

- **The shared reviewer account, `prudence-tenishai`,** with a token of your own. Ask for a
  token on that account made for you alone (classic, with `repo` scope), so yours can be revoked
  without touching anyone else's.
- **Your own bot account.** Make a GitHub account for it, add it to your repos, and make its token.

Either way, make a **classic token with `repo` scope**. A fine-grained token works only when the
repos belong to an organization the reviewer account is a member of (then give it **pull
requests** and **issues** read and write, and **contents** read): GitHub gives no fine-grained
token to an account that is only a collaborator. Give it an expiry. A review can't approve a PR
that the same account opened, so don't use the account you open PRs with.

**2. Which repos do the Fates watch?** List them as `owner/name`. They review a PR in one of these
repos when someone adds the review label. They never merge.

## 1. Start bento

```sh
git clone https://github.com/tenishai/bento && cd bento
docker compose up -d
```

Wait until `docker ps` shows `bento` as `healthy` (about 4 minutes the first time). The Fates'
runner pods need the gVisor sandbox, which bento has from commit `4cd1e40` (bento PR 29) on. Check yours
has it:

```sh
docker exec bento kubectl get runtimeclass gvisor
```

If that says `NotFound`, your bento image is older; pull a newer one before going on.

## 2. Install ergon

```sh
python3 -m venv ~/.ergon-venv
~/.ergon-venv/bin/pip install "tenish-ergon @ git+https://github.com/tenishai/ergon@<version>"
export PATH="$HOME/.ergon-venv/bin:$PATH"
```

`<version>` is the release tag, such as `v0.2.0`. Use the same version for the image in step 4.

## 3. Store the reviewer token

```sh
mkdir -p ~/.ergon/fates/secrets && chmod 700 ~/.ergon/fates ~/.ergon/fates/secrets
read -rs TOKEN && printf '%s\n' "$TOKEN" > ~/.ergon/fates/secrets/gh-token && unset TOKEN
chmod 600 ~/.ergon/fates/secrets/gh-token
```

Paste the token at the silent prompt. `ergon apply` copies it into a Kubernetes Secret and never
prints it.

## 4. Write the set file

```sh
ergon init --bento ghcr.io/tenishai/ergon:<version> \
  --watch <owner>/<repo> --reviewer <reviewer account login>
```

Give the release from step 2, one `--watch` per repo from decision 2, and the login of the account
from decision 1. It writes `~/.config/ergon/fates/ergon.toml` (`--name` and `--dir` change that) and
prints the next steps. Each watched repo gets `merge = false`, so a person merges. With `--no-post`,
Prudence replies in cabal instead of posting, and needs no `--reviewer`.
[`examples/fates-in-bento.toml`](examples/fates-in-bento.toml) is the same file with comments, if
you'd rather write it by hand.

Then check it:

```sh
ergon check ~/.config/ergon/fates/ergon.toml
```

For a set with a `[deploy]` table, `ergon check` reads the set file and its model key files, and
leaves out the local port test, since the ports belong to pods in the cluster. On ergon 0.2.0 it
still tests the ports on this machine and can fail on one that's taken; skip it there, since
`ergon render` checks the set file in the next step.

## 5. Render and apply

```sh
cd ~/.config/ergon/fates
export ERGON_KUBECTL="docker exec -i bento kubectl"
ergon render ergon.toml --profile fates -o rendered
ergon apply ergon.toml rendered --profile fates
```

`render` writes the Kubernetes manifests into `rendered/`; they name the Secrets they need but hold
no values. It also reads the k3s API's address from bento through `ERGON_KUBECTL`, for the Fates'
runner pods; if you recreate the bento container, render and apply again. `apply` puts them into bento's k3s, creates the Secrets, runs the Job that unpacks the
Fates, registers the seats with cabal, and then checks each seat's Claude login. The first time,
it prints three lines like:

```
ergon: temperance isn't signed in to Claude. Sign it in once, in a terminal: kubectl -n fates exec -it deploy/temperance -- claude auth login
```

## 6. Sign each seat in

For each of `constance`, `temperance` and `prudence`:

```sh
docker exec -it bento kubectl -n fates exec -it deploy/temperance -- claude auth login
```

It prints a URL. Open it, sign in to your Claude account, approve, and paste the code it shows back
into the terminal. You should see `Login successful.` Each seat keeps its own login in its own part
of bento's volume, so restarts and later applies keep it. A seat can't read another seat's login.

Check all three:

```sh
for s in constance temperance prudence; do
  docker exec bento kubectl -n fates exec deploy/$s -- claude auth status | grep loggedIn
done
```

## 7. Ask for a review

Open a small PR in one of your watched repos and add the `ready-for-review` label. Within a
minute cabal picks it up and runs the round: Constance checks the diff's claims are consistent, Temperance checks what it
adds is true, and Prudence reviews it (running its tests in a sandboxed pod) and posts
her review on the PR as your reviewer account. A round takes from a few minutes to half an hour.

Follow it from cabal:

```sh
alias fcbl='docker exec -i bento kubectl -n fates exec deploy/cabal -- env CABAL_HOME=/data/fates/cabal CABAL_URL=http://127.0.0.1:7400 cbl'
fcbl review list
fcbl review show <run id>
fcbl task <task id>          # one seat's full reply
```

## Changing things later

Edit the set file, then render and apply again with `--drain`, which lets a running review finish
first:

```sh
export ERGON_KUBECTL="docker exec -i bento kubectl"
ergon render ergon.toml --profile fates -o rendered
ergon apply ergon.toml rendered --profile fates --drain
```

cabal and the seats restart by themselves when their config changes. To add a repo, add its table;
to allow another internet host, see [09 Egress](09-egress.md).

## When something goes wrong

- **A seat says it isn't signed in after it worked before:** its token expired or was revoked.
  Sign it in again (step 6).
- **A Fate's review fails, or says its commands didn't run, with a runner error:** check that bento is new enough for gVisor
  (step 1), and if you recreated the bento container since the last apply, render and apply again
  (step 5).
- **No review starts:** the label must match `label` exactly, the repo must have a
  `[cabal.review.repos]` table, and the token must read that repo. `fcbl review list` shows what
  cabal has seen.
- **A seat can't reach something:** its egress proxy's log says what it refused
  ([09 Egress](09-egress.md#seeing-what-it-allowed-and-refused)).

More in [12 Troubleshooting](12-troubleshooting.md).
