# Contributing to ergon

ergon is early. The `ergon` package (`src/ergon/`) starts the suite as supervised processes; the rest is design, in [`docs/design.md`](docs/design.md).

Design feedback is still the most useful contribution. Open an issue to challenge an assumption, point out prior art we missed, or answer one of the open questions in the design. Issues and pull requests are both welcome.

## Pull requests

- Fork the repo and branch from `main`.
- For design changes, edit `docs/design.md` and say in the PR description what changed and why.
- If the change is one a user would notice, add a line under Unreleased in `CHANGELOG.md`.
- Keep PRs small and focused on one point.
- Sign off every commit with `git commit -s`; see [Developer Certificate of Origin](#developer-certificate-of-origin).

## Tests

The unit tests need only ergon, pytest, PyYAML and joserfc (ergon serve's sign-in): `uv pip install pytest pyyaml joserfc==1.8.0 && uv pip install --no-deps -e . && python -m pytest`. `tests/integration/up_smoke.sh` installs ergon and the pinned suite from PyPI with `uv tool install`, runs `ergon up` on the lab set, checks every child, and confirms `ergon down` leaves nothing running; it needs no credentials. CI runs both (`.github/workflows/ergon.yml`).

`pyproject.toml`'s dependencies are ergon's version set and must match `smoke/requirements.txt` exactly (`tests/test_pins.py` checks).

## The smoke test

`smoke/` holds the one runnable piece: `run.sh` installs ergon's version set (`smoke/requirements.txt`) from PyPI into one Python environment, and `check.py` confirms every package imports at its pinned release (see `docs/design.md`, section 6a). CI runs it on pushes to main, on pull requests and weekly (`.github/workflows/smoke.yml`); `smoke/Dockerfile` runs the same script in a container. CI runs on GitHub-hosted runners, so pull requests from forks get it too. Running the test yourself needs only uv: `sh smoke/run.sh python3.12`.

## License

By contributing you agree that your contribution is licensed under the MIT License, the same as the project (see [LICENSE](LICENSE)).

## Using AI tools

AI help is welcome. Disclose it in the pull request description, saying which tool you used and for what. A `Co-Authored-By` trailer on the commits is optional. This is the team's current draft and may change.

## Developer Certificate of Origin

ergon uses the [Developer Certificate of Origin](https://developercertificate.org/)
(DCO) instead of a contributor license agreement. Every commit in a pull request
must carry a `Signed-off-by:` line with your name and email, and they must match
the commit's author. `git commit -s` adds it from your `user.name` and
`user.email`:

```
Signed-off-by: Jane Doe <jane@example.com>
```

By adding that line you certify the following, quoted from
<https://developercertificate.org/>:

```
Developer Certificate of Origin
Version 1.1

Copyright (C) 2004, 2006 The Linux Foundation and its contributors.

Everyone is permitted to copy and distribute verbatim copies of this
license document, but changing it is not allowed.


Developer's Certificate of Origin 1.1

By making a contribution to this project, I certify that:

(a) The contribution was created in whole or in part by me and I
    have the right to submit it under the open source license
    indicated in the file; or

(b) The contribution is based upon previous work that, to the best
    of my knowledge, is covered under an appropriate open source
    license and I have the right under that license to submit that
    work with modifications, whether created in whole or in part
    by me, under the same open source license (unless I am
    permitted to submit under a different license), as indicated
    in the file; or

(c) The contribution was provided directly to me by some other
    person who certified (a), (b) or (c) and I have not modified
    it.

(d) I understand and agree that this project and the contribution
    are public and that a record of the contribution (including all
    personal information I submit with it, including my sign-off) is
    maintained indefinitely and may be redistributed consistent with
    this project or the open source license(s) involved.
```

The `dco` CI check runs on every pull request to `main`. It checks each
non-merge commit the pull request adds, and fails naming each commit whose
sign-off is missing or doesn't match its author (name and email, compared
without regard to case). To fix it:

```bash
# the last commit only
git commit --amend --signoff --no-edit

# every commit on your branch (this signs every rebased commit as you, which
# satisfies the check only for commits whose author is you)
git rebase --signoff origin/main

# sign-off present but under a different name or email than the author:
# set user.name / user.email to the identity you want, then
git commit --amend --reset-author --signoff --no-edit

git push --force-with-lease
```

Commits already on `main` from before this rule are not re-checked. A pull request
opened by someone with write access to this repository (admin, maintain or
write; tenish's members all have it) skips the check, including one opened
from a fork; it is enforced on pull requests from everyone else. On a same-repo pull request, commits authored exactly as
Dependabot's noreply address are skipped too, because Dependabot cannot sign off
under that address.
