# 10 bento

bento is the tenish suite in one container. Inside is a single-node k3s, with every service's image
baked in, so installing needs no network. You open kobo in a browser, tell it where your model is,
and make agents. This page says what bento is and how ergon fits in it. To run one, read bento's own
[README](https://github.com/tenishai/bento#readme) and
[user guide](https://github.com/tenishai/bento/blob/main/docs/guide.md).

## What's in the box

| Service | Role in bento |
|---|---|
| kobo | The web page: compose, deploy, teach and chat with agents; admin panel |
| Open WebUI | Chat: make and run agents, and set up ergon, by talking |
| cabal | Passes work between agents, issues their tokens |
| agentgateway | Each kobo agent's gateway to models and MCP tools, with a per-agent key and monthly spend limit |
| sero + OpenBao | Secrets: agents' model keys and colleague passes, and ergon's tokens |
| bab + OpenFGA + Postgres | Allow / approve / deny per tool call |
| gojira-k8s | Deploys each agent kobo composes into its own namespace |
| ergon's setup helper | Installs ergon when you ask for it, and nothing before that |
| dex | Sign-in, when `ROOM_URL` is set |
| Traefik | The way in, on port 80, or 443 with sign-in |

The versions are in bento's [`env.sh`](https://github.com/tenishai/bento/blob/main/env.sh).

## ergon in a bento

Ask for it in Chat: "can we set up ergon?" or "I need a couple of developers". The model writes a
plan, and you approve it on a page of the box, where you also enter the GitHub token.
[The setup helper](../setup-helper.md) explains what it may do and how it's kept to that.

An installed ergon has two namespaces of its own, `ergon` and `ergon-runners`, with its own cabal (the
setup helper has a third, `ergon-setup`, which bento makes). It shares bento's k3s, sign-in, secrets
and, if you like, its model. kobo's sidebar has a **Work** link to ergon's Work page, and Chat gets
ergon's tools: see what's in progress, ask for a review, give a developer work.

The developers have the repo's deploy key and no GitHub token, so they clone and push, and that's
all. Paste an issue's text into your request, because they can't read a private repo's issues. When
the developer has pushed its branch, open the pull request yourself and label it `ready-for-review`. A
new repo doesn't have that label; create it once, under Issues, Labels.

To put the reviewers in by hand instead, on your Claude login, follow
[11 First install](11-first-install.md).

## Known limits

From bento's `SECURITY.md`: the container is `--privileged`, so root inside is root on the host.
Without `ROOM_URL` anyone who reaches the port is kobo's admin. With it, bento won't start until you
set `ADMIN_PASSWORD` to a password of your own. OpenBao's unseal key sits in the same volume as the data. bento is for a machine and network
you trust.
