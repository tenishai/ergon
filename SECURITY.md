# Security policy

## Reporting a vulnerability

Please don't open a public issue for a security problem.

Report it privately to **security@tenish.ai**.

If this repository's **Security** tab shows a **Report a vulnerability**
button, you can use that instead. GitHub offers it only on public
repositories where it has been turned on.

Include what you can of:

- what the problem is and what an attacker could do with it;
- the version, commit, or tag you tested;
- steps to reproduce, or a proof of concept;
- any configuration it depends on.

You don't need a complete write-up to report. A clear description of the
problem is enough to start.

## What happens next

- We acknowledge your report within **14 days**.
- We tell you whether we've confirmed the problem as soon as we know.
- We fix confirmed problems in a change to this repository, and tell you
  before the fix is public.
- We credit you in the fix's commit or pull request unless you'd rather we didn't.

We ask that you give us a reasonable chance to fix a problem before disclosing
it publicly, and that you don't access or change data that isn't yours while
testing.

## Supported versions

Fixes land on `main` and ship in the next release. Only the latest release
(on PyPI as `tenish-ergon`, and its images on ghcr.io) gets them.

## Scope

In scope: anything in this repository, the `ergon` command and its images. That
includes a default or a documented setup that would lead someone to deploy the
suite insecurely, such as one that exposes credentials or services.

Report a vulnerability in one of the suite's components (techne, liminal,
cabal, daedalus and the rest) to that component's repository, following its
own SECURITY.md.
