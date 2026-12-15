# 081. Input normalization: base64 and hex decoded and read with the same rules

**Status:** Accepted

## Context
The simplest way past a pattern is to encode what it looks for.

## Decision
Runs of 24+ base64 or hex characters, 8+ percent-encoded bytes, and `\x`, `\u` or octal escapes are decoded and kept
only if they decode to text (UTF-8, 95% printable), then read by the same rules (`encoded_<kind>`); redaction replaces
an encoded secret's whole run. New rules: `decode_to_shell` and `homoglyph` (Latin mixed with Cyrillic or Greek).
Codex's `apply_patch` paths count as `config_write`. Well under a millisecond per turn.

**Rejected:**
- ROT13, gzip, nested encodings: false alarms for little gain.
- Redacting percent-encoded or escaped secrets: rare; found and counted.
