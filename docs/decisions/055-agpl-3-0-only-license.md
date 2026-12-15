# 055. AGPL-3.0-only license

**Status:** Amended by [068](068-contributions-under-a-cla.md)

## Context
The owner wants anyone free to run, change and use Merit Order in their organization at no cost, and changes offered to
others over a network to come back. A gateway is almost always used over a network, so the GPL or permissive licenses
would let a hosted, changed version stay closed.

## Decision
AGPL-3.0-only. Section 13 makes whoever offers a changed version over a network offer its source to those users; running
it unchanged needs only the notices. `LICENSE` and every place naming the license (pyproject.toml, the UI's
package.json, the Helm chart, image labels, `NOTICE`) say `AGPL-3.0-only`. "-only" means a future FSF version doesn't
apply automatically. The console's footer and `GET /about` link to the source (`console.source_url`), so an operator of
a changed version can point it at theirs. Bundled UI packages keep their own licenses, with notices written by the
build.

**Rejected:**
- MIT, BSD and similar: a company could keep a hosted gateway's changes closed.
- AGPL-3.0-or-later: hands future terms to someone else.
- SSPL or BSL: not open source by the OSI definition.

## Consequences
Copyright holders can also offer other licenses (a commercial one); outside contributions come in under the CLA since
[68](068-contributions-under-a-cla.md) (before, the DCO). Revisit if a later AGPL version fixes something that matters
here.
