# 13 Known limits

What to know before you rely on ergon. Fixes are listed in the
[changelog](../../CHANGELOG.md).

| Limit | What it means for you |
|---|---|
| Under `ergon up`, every agent runs as you | It can read what you can read, your credentials included. Use `ergon render` and `ergon apply` to give each agent its own pod |
| Nothing stops an agent or a cabal that is alive but not answering ([issue 33](https://github.com/tenishai/ergon/issues/33)) | `ergon run` can wait on it forever. Look at `ergon status` and the logs |
| `ergon restart --drain` once went ahead without draining, and we don't know why ([issue 14](https://github.com/tenishai/ergon/issues/14)) | Check `ergon cbl --set <set> tasks` before you restart a busy set |
| A live `ergon run` can't be paused and resumed cleanly ([issue 27](https://github.com/tenishai/ergon/issues/27)) | Let it finish, or start again from the brief |
| If an agent can't be woken when a task ends, that task's result can go unreported ([issue 39](https://github.com/tenishai/ergon/issues/39)) | If a run seems to wait for a task that has ended, look at the task with `ergon cbl --set <set> task <id>` |
| A run has a budget only when the set's token meter is on | Set `[cabal] meter = true` before you rely on the budget in a brief. Without it, nothing stops a run at its budget |
| `ergon init` only writes agents that run on Claude Code | For a model of your own, use a bento, or write the set file by hand ([04](04-set-file.md)) |
| In a bento, ergon's agents aren't kobo agents | They have their own cabal and the Work page, and don't show in kobo's list |
