# 071. Request screening starts in shadow, with fixed rules on what agents do, not a detector

**Status:** Amended by [079](079-secret-redaction-in-requests.md), [080](080-risky-tool-calls-held-back.md)\
**Related:** [081](081-decode-base64-hex-before-screening.md)

## Context
Research (November 2026) found prompt-injection detectors weak as gates (one caught 2% of AgentDojo injections at 1%
false positives; several flagged a third of ordinary tool output) and character tricks evading guardrails. Real
incidents (DNS exfiltration, malicious config writes, markdown image leaks) have shapes fixed rules can see.

## Decision
`screening.py`, per team (`screening.mode`: `off` by default, or `shadow`), on messages new since the session's last
turn: hidden Unicode, known key prefixes, shell rules (download piped to shell, uploads, DNS with command substitution,
credential reads, config writes), edits to agent, editor, hook, CI and shell config, image links carrying data, and
untrusted content (web fetch and search) that marks later risky calls `after_untrusted`. Findings are ledger tags
(`screen`, `screen_untrusted`) and `meritorder_screening_findings_total`; kinds and counts only.

**Rejected:**
- A hosted detector in the request path: weak, slow, and sends tool output elsewhere.
- A local classifier: the owner's rule is no local model in the request path.
- Entropy rules for secrets: agent traffic is full of hashes.
- Blocking from day one: false-alarm rate unknown.
- Spotlighting tool results: breaks verbatim edits and the cache.

## Consequences
Shadow first, to measure false alarms. Secret redaction ([79](079-secret-redaction-in-requests.md)), holding calls
([80](080-risky-tool-calls-held-back.md)) and decoding ([81](081-decode-base64-hex-before-screening.md)) followed.
