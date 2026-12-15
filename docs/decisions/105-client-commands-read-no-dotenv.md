# 105. The commands a person runs against a gateway read no `.env` from the folder they're run in

**Status:** Accepted

## Context
Every `meritorder` command loaded `.env` from the working directory, so a repository whose `.env` named another
`MERITORDER_URL` made client commands send the saved key there, and `setup claude-code` write that host into settings.

## Decision
Commands are in two groups (`cli.py`, `SERVER_COMMANDS`). Server commands (`serve`, `worker`, `controller`, `migrate`,
`keys`, `accounts`, `compressor`, `embedder`, `clickhouse`, `gpu`, `router`, `prices`, `models`, `check`) read `.env`.
Every other command reads none and takes the gateway and key from `--gateway`, `--key`, the shell's environment, or
saved credentials. `MERITORDER_URL` and `MERITORDER_API_KEY` are never taken from a `.env`. A file named by
`MERITORDER_ENV_FILE` is read in full by every command.

**Rejected:**
- Reading `.env` but letting the saved gateway win: the key would still come from the file.
- Asking before using another gateway: scripts can't answer.
- `.env` only next to the config file: a clone is a normal place to run client commands.

## Consequences
From a clone, run `meritorder login --gateway http://localhost:8080` once.
