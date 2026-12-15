# 068. Contributions under a CLA: a license grant to Espeto LLC, not an assignment; signed on the pull request through an in-repo workflow

**Status:** Accepted\
**Related:** [055](055-agpl-3-0-only-license.md)

## Context
[55](055-agpl-3-0-only-license.md) keeps the option of other licenses. Under the DCO, contributions were AGPL-only, so
each one narrowed that option.

## Decision
`CLA.md`, an Individual CLA (version 1) structured like the ASF's ICLA in its own words: contributors keep copyright and
grant Espeto LLC a perpetual, irrevocable, non-exclusive license, including to relicense under any terms, plus a patent
license. `.github/workflows/cla.yml` runs `.github/scripts/cla.cjs` on `actions/github-script` (pinned by commit), no
third-party action. Unsigned authors are named in one comment; the `CLA` commit status fails until they reply with the
sign phrase. Signatures go in `signatures/version1/cla.json` on the `cla-signatures` branch, by GitHub user id, written
with the workflow's `GITHUB_TOKEN` and the file's sha. It runs on `pull_request_target` and `issue_comment`, checks out
only `.github/scripts`, and has contents, pull requests and statuses permissions only.

**Rejected:**
- Copyright assignment: contributors lose rights; some employers forbid it.
- Keeping the DCO too: two sign-offs for one purpose (`git commit -s` still welcome).
- cla-assistant.io: signatures in a third party's database.
- CLA Assistant Lite: archived in March 2026, and a third-party action with a write token.
- A PAT for a separate signatures repo: one more secret.

## Consequences
A new agreement version gets a new signatures file and everyone signs again. The website repository uses the same
workflow. Revisit if a company wants to contribute (Corporate CLA).
