# 06 Coding: the wrights

A **wright** is ergon's coding agent. It takes one task, changes code in a git checkout, runs the
tests for what it touched, and pushes a branch. The Fates review code; the wrights write it. ergon
ships one wright, the `wright/` archetype in `src/ergon/archetypes/`, and a set can run as many
copies as you like.

## What a wright does with a task

Its instructions (`persona.md`) tell it to:

1. Read the task's brief first, and follow the rules and pitfalls it carries.
2. Work in its own directory, cloning the repo there if it doesn't have it.
3. Fetch with prune in a clone it already has, and start from the default branch as it is on GitHub.
4. Make a branch named for the task and keep the change small.
5. Run the tests for the code it touched, not the whole suite unless the brief asks.
6. Push with a plain `git push -u origin <branch>`: never force-push, never push to main.
7. Say a branch is on GitHub only after `git ls-remote` lists it.
8. Open a pull request only if the brief asks and it has a way to.
9. State the branch, the commit sha, and the test command it ran with its result.
10. End its reply with a status line: `STATUS: done`, `STATUS: blocked` or `STATUS: question`.

These are instructions, not enforcement. What actually stops a bad push is the repo's own branch
protection, and on Kubernetes the deploy key you give the seat.

## When a wright has a question

A wright doesn't wait for an answer. It pushes the work the question doesn't block, starts its reply
with numbered questions and the answer it proposes to each, ends with `STATUS: question`, and stops.
The task then shows as completed, so it can't be answered with `cbl task <id> --answer` or the `answer`
tool. Send a new task instead, with the original brief, your answers and the branch to continue. Any
wright can take it, because the work is on the branch. In an `ergon run`, the primus does this.

## Adding wrights to a set

```toml
[[agent]]
name = "wright-a"
archetype = "wright"
port = 9202
engine = "claude-code"
group = "wright"

[[agent]]
name = "wright-b"
archetype = "wright"
port = 9203
engine = "claude-code"
group = "wright"
```

`ergon init` writes a set with one wright and a primus. The `group` is optional: with it, cabal
can send a task to `group:wright` and it starts on the first idle one.

## Engines

One bundle serves both engines; the set file's `engine =` picks.

| | `claude-code` | `pi` |
|---|---|---|
| Where | `ergon up`, `ergon run`, and rendered (Kubernetes) wrights | `ergon up`, `ergon run`, and rendered (Kubernetes) wrights |
| Model | `claude-sonnet-5-5` by default (`WRIGHT_CLAUDE_MODEL`), on the set's Claude login (`ergon login`); a rendered wright has its own, signed in once in its pod | `model = "<source>/<id>"` on a gateway key |
| Tools | Read, Grep, Glob, Edit, Write, Bash, in Claude Code's `acceptEdits` mode | read, bash, edit, write |

Both have a one-hour task timeout (`WRIGHT_TASK_TIMEOUT`, seconds) and a 300-step cap
(`WRIGHT_MAX_STEPS`). A wright has no memory: it starts every task from the brief.

## Giving a wright work

- **Directly:** `ergon cbl --set <set> dispatch --detach wright-a "<brief>"`, or `group:wright`
  for the first idle one.
- **As part of a job:** `ergon run` hands the brief to the primus, which splits it into tasks for
  the wrights and ends the run when the done-check passes ([page 07](07-ergon-run.md)).
- **On a schedule:** a `[[schedule]]` entry naming the wright ([page 03](03-using-ergon.md#scheduled-work)).

The brief is all a wright knows, so put the rules, the known pitfalls and the files that must keep
working into it.

When a wright's pull request is labelled `ready-for-review` on a repo cabal watches, the Fates
review it like any other ([page 05](05-fates.md)).

## Where it works, and what it can reach

**Under `ergon up` and `ergon run`**, a wright works in its home, `~/.ergon/<set>/homes/<name>/`.
It runs as your Unix user with your `HOME`, so your git and GitHub credentials, and your files, are
within its reach. If that matters, run the set as a user account of its own, or on
a machine of its own. If you make its worktrees with `ergon worktree new`, `ergon carry` and `ergon reap` check
and clean them up later ([page 03](03-using-ergon.md#worktrees)).

**On Kubernetes** a wright seat runs pi or Claude Code in its own pod, on `[deploy] wright_image` (the
`-dev` image, with node, python and go). It mounts only its own home. Its internet goes through its
egress proxy, and it pushes with the deploy key named by `ssh_key` ([page 08](08-ergon-on-kubernetes.md#wright-seats)),
so it can push only where that key can. On Claude Code it works on the operator's Claude login,
signed in once in its pod.

## Commit checks

A wright's commits run the target repo's own commit checks, the ones in its `scripts/` folder:
`check_staged_symlinks.sh` and `check_comment_blocks.sh` before each commit, and
`check_commit_msg_paths.sh` on its message. A repo without them isn't checked. ergon points git's
`core.hooksPath` at a loader it installs: under `ergon up` and `ergon run` through the agent's environment, at
`~/.ergon/<set>/git-hooks/`, and in a rendered seat through the seat's gitconfig.

Unlike a person's checkout, a repo needs no opt-in for its checks to run: the wright already
runs each repo's test suite, so its check scripts give it no new reach. daedalus passes an engine
only the variables its table lists, so a wright bundle of your own needs
`env: [GIT_CONFIG_COUNT, GIT_CONFIG_KEY_0, GIT_CONFIG_VALUE_0]` under `engine.pi` or
`engine.claude_code`. The built-in wright has it, and `ergon check` warns about a bundle without it.
