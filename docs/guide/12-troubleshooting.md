# 12 Troubleshooting

Problems we have actually hit, and what fixed them.

## ergon

| Symptom | Cause | Fix |
|---|---|---|
| `ergon down` exits 75 | Tasks are running; it names them | Wait, `--drain`, or `--force` (they fail) |
| A restart leaves the set down | The down half failed, so the up half never ran | Start it again: `nohup ergon up <set file> >> ~/.ergon/<set>/logs/ergon-up.log 2>&1 < /dev/null & disown`, then `ergon status --set <set>` |
| `status` right after a restart still shows old pids | `down && nohup up & disown` backgrounds the whole `&&` list | Run `ergon down --set <set>` on its own, then start `up` |
| An agent shows busy but nothing happens | Its daedalus process is wedged | `pgrep -P <daedalus pid>`: no child process means wedged, not working. Cancel the task, then restart |
| `ergon run` exits 75 and says cabal or an agent "gave no usable answer" | It was running but didn't answer for 10 minutes, so ergon stopped the set. Tasks that were running are lost | Read that child's log (`ergon logs --set <set> <child>`), then run the same command again to resume. `ERGON_RUN_UNANSWERED_S` changes the limit ([reference](../reference.md#running-a-set-as-a-job)) |
| A set file is refused: a Fate has no `[fates] models` entry | A Fate on a model gateway needs its model id there too; the one in its `model` isn't used | Add it as the message says, e.g. `models = { prudence = "openai/<model id>" }` under `[fates]` ([04](04-set-file.md#fates)) |
| `up` refuses: config dir not logged in | A claude-code set needs its own login | `ergon login <set file>` |
| `up` refuses: Fates not rendered for agents vX | `[fates]` changed, or never rendered | `ergon fates <set file>` |
| `pip install "ergon @ git+..."` fails with no matching distribution | The distribution is `tenish-ergon` | `pip install tenish-ergon`, or `pip install "tenish-ergon @ git+https://github.com/tenishai/ergon@<sha>"` for one commit |
| Long tasks fail after 30 s | cabal's own dispatch timeout | Leave `[cabal] dispatch_timeout_s` unset (ergon sends 12 h) or set your own |
| Scheduled tasks stop booking after a few weeks | The operator login that signs bookings expired | Restart the set within ~3 weeks, or raise `operator_token_ttl_s` |
| Model calls fail with the meter on | cabal doesn't answer at `/meter`, or a litellm source has no `api_base` | Use cabal 0.7.1+, and give every metered source an `api_base` |
| A task ends `failed` with reason 702 | The meter refused it for budget | Raise the budget, or the gateway key's limit |
| An agent's answer to a question does nothing | The set was down; cabal starts the answered task at its next tick and fails it if the agent is down | Bring the set up, answer, wait for the task to end, then stop |

## Reviews

| Symptom | Cause | Fix |
|---|---|---|
| The label was removed but no review ran | The head moved, or a run for that head already ended other than `failed` | Push, then label again |
| A review ended but nothing is on the pull request | Constance or Temperance found a wrong claim, so the run is `stopped` and Prudence never posted | `ergon cbl --set <set> review list` gives the reason and the seats' task ids; read a report with `ergon cbl --set <set> task <id>`. Fix it, push, and label again |
| A run fails at a prepass seat | Its reply had no `## Verdict` with an "N wrong" count | Read the seat's task (`ergon cbl task <id>`); it's retried once automatically |
| Prudence "failed" though she wrote a review | Her seat kind is `github_review`, which passes only on a posted review, and she didn't post (her token can't post, or `review_logins` names another account) | Fix the token or `review_logins`. A set that shouldn't post needs `[fates] post = false` and `seat_kinds` prudence `"reply_review"`, as the image and `ergon init` write; `ergon check` refuses `post = false` with `github_review` |
| A review's checkout is left behind | No `cleanup_command`, and none could be derived | Give `[cabal.review] cleanup_command`, or use `fates-dispatch.sh --prepare-only` so ergon derives it |

## Kubernetes (`render` / `apply`)

| Symptom | Cause | Fix |
|---|---|---|
| `apply` refuses the directory | It doesn't match what `render` writes for the set now | Render again after any set-file change |
| `setup_status` says the set's login to its cabal has ended, or the Work page fails about 30 days after install | A set from ergon 0.3.0 or older never renewed it, or the machine was off or asleep past its end | Update ergon and apply again (in bento, ask Chat to update ergon). It restarts cabal for a new login, so tasks running then are cut off |
| `apply` says a Job "can't run" | Its pod can't be created (a PodSecurity refusal, say) or can't start: no such image, or a bad config | Fix the image or the render named in the message and apply again |
| A seat can't reach a host | Deny-all egress | Add the host to `[deploy] proxy_allow`, if it should be reachable at all. For the runner of an agent that takes dispatches, a host its scripts always need belongs in `hosts` in its `dispatch.yaml` instead. `proxy_allow` feeds `egress-proxy`, `egress-proxy-github-claude` (Prudence and the wrights on Claude Code, and cabal when it meters a Claude Code seat) and every `<agent>-egress-proxy`; `egress-proxy-claude`'s hosts are fixed ([09 Egress](09-egress.md#the-allowlists)) |
| gVisor pod refused with `hostUsers: false` | The kubelet refuses that combination | Use one or the other |

## bento

| Symptom | Cause | Fix |
|---|---|---|
| Never turns healthy | A phase failed | Find `FAILED` in the newest `config/logs/install-*.log`; lines starting `[N]` say why |
| Healthy, but chat fails | A wrong model setting (the install never calls the model) | `MODEL_BASE` must not be `localhost`; the server must listen on the network; check the key |
| `onigiri` shows failed in kobo | Its setup step failed | Open it to see which step; if the box is healthy, destroy it and make your own agent |
| Browser certificate warning | The box makes its own CA | Trust `config/ca.crt` once |
| Kubernetes certificates expired | They last a year and renew only on restart | Restart the box at least every three months |

Start any bento investigation with `docker exec bento bento-check`.
