# 13 Known limits

What to know before you rely on ergon. Fixes are listed in the
[changelog](../../CHANGELOG.md).

| Limit | What it means for you |
|---|---|
| Under `ergon up`, every agent runs as you | It can read what you can read, your credentials included. Use `ergon render` and `ergon apply` to give each agent its own pod |
| Nothing stops an agent or a cabal that is alive but not answering ([issue 33](https://github.com/tenishai/ergon/issues/33)) | `ergon run` can wait on it forever. Look at `ergon status` and the logs |
| `ergon restart --drain` once stopped a set without waiting ([issue 14](https://github.com/tenishai/ergon/issues/14)) | Check `ergon cbl tasks` before you restart a busy set |
| A live `ergon run` can't be paused and resumed cleanly ([issue 27](https://github.com/tenishai/ergon/issues/27)) | Let it finish, or start again from the brief |
| A run's budget counts what each task was allowed, not what it spent ([issue 29](https://github.com/tenishai/ergon/issues/29)) | A long run can stop for its budget before its tokens are used. Give it room |
| `ergon init` only writes agents that run on Claude Code | For a model of your own, use a bento, or write the set file by hand ([04](04-set-file.md)) |
| In a bento, ergon's agents aren't kobo agents | They have their own cabal and the Work page, and don't show in kobo's list |
