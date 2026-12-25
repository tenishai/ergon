# Install and use ergon for someone (for an AI agent)

You're an AI agent, and a person has asked you to set up ergon: developers that write code on their
GitHub repos, and three reviewers (the Fates) that check pull requests. This page is the whole path.
You need nothing from the people who build ergon; everything below is public.

## 1. Pick the way in

| They have | Use |
|---|---|
| A bento | [In a bento](#2-in-a-bento-ask-the-setup-helper): you propose, they approve on a page. Offers the box's own model or their Claude login |
| Only their own machine, and Claude Code | [On their machine](#3-on-their-machine) |

Check for a bento with `docker exec bento kubectl -n ergon-setup get deploy ergon-setup`. If it answers, use the bento.

If they want only local models and have no bento, tell them so plainly: `ergon init` writes agents
that run on Claude Code, and the bento is the way to run ergon on a local model today.

## 2. In a bento: ask the setup helper

The bento runs a setup helper with an MCP server, and bento connects Chat (Open WebUI) to it. To
use Claude Code instead, on the bento's own machine, on a box with no sign-in:

```sh
claude mcp add --transport http ergon-setup http://127.0.0.1:8080/work/setup/mcp \
  --header "Authorization: Bearer $(docker exec bento kubectl -n ergon-setup get secret ergon-setup-keys -o jsonpath='{.data.token}' | base64 -d)"
```

The helper answers on that address only from the box's own machine. On a box with sign-in there's
no token for Claude Code yet, so the person asks in Chat.

1. Call `setup_status`. Don't guess what's installed.
2. Ask the person which repos, how many developers (a couple means 2), and which engine: **the box's
   model** (pi on the bento's own model, no account needed) or **Claude Code** (their own Claude
   login). If `setup_status` says the box's model is "no model yet", they have to give the room a
   model in kobo first, or pick Claude Code. "key refused" means the box's model turned away the
   helper's key; pick Claude Code and tell whoever runs the box.
3. Call `propose_plan` with `action` `install_ergon` and whatever they told you. Leave out anything
   they didn't say; the page asks for it.
4. Give them the exact link it returns, and say in one sentence what the plan does. Then wait.
5. On the page they enter a GitHub token: classic with `repo` scope, unless the repos are an
   organization's that the reviewer account belongs to (then fine-grained works too). With no
   sign-in on the box, they also need the one-time code; the page shows the command that prints
   it. **Never ask for the token in chat,
   and never handle it.** If they paste one into chat anyway, tell them to revoke it and make a new
   one.
6. When they say it's approved, call `plan_status` and report its steps.

The page also shows two things for the person to do:

- **The push key**, if they asked for developers. They add it to each repo as a deploy key with
  write access (repo Settings, Deploy keys).
- **On Claude Code**, one sign-in per seat:
  `docker exec -it bento kubectl -n ergon exec -it deploy/<seat> -- claude auth login`, where
  `ergon` is the set's namespace (bento's default). Add `--console` to bill an
  Anthropic API account instead of a Claude subscription. The sign-in is theirs to do; you can't
  do it for them.

To change things later, propose `add_developers`, `remove_developers`, `change_repos`,
`update_ergon` (after the box was upgraded) or `remove_ergon` the same way. Removing keeps the data unless they tick "delete data" on the page.

## 3. On their machine

You need Python 3.12 or later, [uv](https://docs.astral.sh/uv/), git, and Claude Code.

```sh
uv tool install tenish-ergon
ergon init ~/src/their-repo          # prints the next steps
```

`ergon init` writes a set file and a starter brief into `~/.config/ergon/<name>/`: a primus and a
wright on Claude Code, plus the three Fates reviewing pull requests labelled `ready-for-review` in
the repo's GitHub `origin`.

`ergon init` asks whether Prudence should post her reviews on GitHub, and the answer is no unless
the person says yes (or you pass `--post`). Without posting she still reviews, and the verdict is
in her reply to cabal.

Then follow what it prints:

1. **A GitHub token** goes in the file it names (mode 600). The person puts it there; don't print
   it or pass it on a command line.
2. **`ergon fates <set file>`** unpacks the built-in Fates.
3. **`ergon login <set file>`** signs in the set's own Claude Code folder, once. To bill an
   Anthropic API account, they run
   `CLAUDE_CONFIG_DIR=~/.ergon/<name>/claude claude auth login --console` instead.
4. **`ergon run <set file> --brief <brief>`** runs a job. Or run `ergon up <set file>` to keep the
   set running, so the Fates review each labelled pull request.

`ergon status` shows what's running and `ergon down` stops it. [03 Using ergon](03-using-ergon.md)
covers the rest.

## 4. Using it

- **A review:** label a pull request `ready-for-review`. A new repo doesn't have that label: have the
  person create it once (Issues, Labels, or `gh label create ready-for-review`). In a bento, Prudence posts the verdict on
  GitHub, as the account whose token was given. On a pull request that account opened itself, the
  verdict is a comment, because GitHub lets nobody approve their own; a second account's token gives
  real approvals. On their machine she posts it only if the set was made with posting on.
- **Seeing the work:** in a bento, Chat's ergon tools (`ergon serve`) show the work in flight and
  what needs the person. On their machine, `ergon status`.
- **Code written, in a bento:** ask a developer through Chat's ergon tools: `list_workers`, then
  `start_work` with the worker (`group:developers` picks a free one), a brief, a token budget and
  a `request_id` you make up. The developers have a deploy key and no GitHub token: put an issue's
  text in the brief, since they can't read a private repo's issues, and have the person open the pull
  request from the branch the developer pushes. Each task is held to its budget by cabal's token meter, which the
  helper turns on for a set with developers. At most 200,000 tokens per task, and 2 tasks from
  Chat open at once (`[serve] max_work_budget` and `max_open_work`). Follow it with `get_work`
  or on the Work page. On Claude Code the developers still run on the person's own Claude login:
  the meter counts and stops each task for the calls it sends through the meter, but the plan's
  usage limits and billing are the login's. A Claude Code seat keeps its own way to the Claude
  API, so a seat that dropped `ANTHROPIC_BASE_URL` would not be held to its budget.
- **Code written, on their machine:** edit the brief and run `ergon run`.
- **Something stuck:** see [12 Troubleshooting](12-troubleshooting.md) before changing anything.
