# 090. The MCP gateway writes every answer again, and pins a server's instructions like a tool

**Status:** Accepted

## Context
An audit (December 2026) found ways around the MCP gateway's checks, all from passing answers as bytes unless
recognized: odd content types, a byte order mark, `method` beside `result`, notification `tools/call`, keys past the
first megabyte or as object keys, and unchecked server `instructions`.

## Decision
The gateway forwards only what it parsed, serialized again, both ways. Event streams are split on the format's own line
endings and rebuilt. A 2xx that is neither JSON nor an event stream is refused (502); non-JSON-RPC events are dropped.
Every `tools/call` is checked; one without an `id`, or a batch reusing an `id`, is refused. Requests two JSON readers
could read differently are refused: duplicate keys at any depth, case variants of checked names (`jsonrpc`, `id`,
`method`, `params`, `result`, `error`, `name`, `arguments`), `NaN` and `Infinity`. Scans read whole messages within size
limits (4 MB, 32 MB). Server `instructions` are pinned like a tool, as `(server instructions)`. Prompt and resource
listings get description checks; `prompts/get` and `resources/read` the key scan.

**Rejected:**
- Refusing case-variant keys inside tool arguments: those are the tool's data.
- Dropping the lookalike key: guessing is how readers came to differ.
- Passing unknown content types: the client decides what a body is.
- Pinning prompts and resources: they change with data, and people choose them.
