"""Point coding harnesses (pi, Claude Code, Codex CLI) at Merit Order.

The API key lives in one file (written by `meritorder login`, mode 600). Harness
configs read it from there at request time, so logging in again is all it takes
to rotate the key.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import sys
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "meritorder"
KEY_FILE = CONFIG_DIR / "api_key"
CREDENTIALS = CONFIG_DIR / "credentials.json"


def save_key(gateway: str, key: str, extra: dict | None = None) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        CONFIG_DIR.chmod(0o700)  # one made before this, or by another tool, was 0755
    except OSError:
        pass
    for path, text in ((KEY_FILE, key + "\n"), (CREDENTIALS, json.dumps({"gateway": gateway, "api_key": key, **(extra or {})}, indent=2))):
        write_private(path, text)


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Write a file that holds a secret: it has ``mode`` from the moment it exists (never the umask's 0644 first), and
    one that was there with a wider mode is narrowed before the text goes in."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        if hasattr(os, "fchmod"):  # not on Windows before Python 3.13, where the folder's own permissions decide
            os.fchmod(fd, mode)
        os.write(fd, text.encode())
    finally:
        os.close(fd)


def backup(path: Path, suffix: str) -> None:
    """Keep the file as it was next to it (``.bak``), readable by whoever could read the original and nobody else: a
    settings file holding a token is often 0600, and its copy must not be 0644."""
    mode = stat.S_IMODE(path.stat().st_mode)
    write_private(path.with_suffix(suffix), path.read_text(), mode & 0o777)


def saved() -> dict:
    try:
        return json.loads(CREDENTIALS.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


class ConfigFileError(Exception):
    """A harness's own config file can't be read as what it should be, or can't be edited safely; setup leaves it alone."""


def _json_object(path: Path) -> dict:
    """A harness's JSON config file ({} when there's none yet)."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise ConfigFileError(f"{path} isn't valid JSON ({e}). Fix it or move it away, then run setup again; nothing was changed.") from None
    if not isinstance(data, dict):
        raise ConfigFileError(f"{path} isn't a JSON object. Fix it or move it away, then run setup again; nothing was changed.")
    return data


def helper_argv(gateway: str) -> list[str]:
    """The command that prints the credential a tool should send: the saved key, or after a browser sign-in
    (`meritorder login`, decision 123) the helper that keeps a short-lived token fresh."""
    if saved().get("sign_in") == "browser":
        beside = Path(sys.executable).with_name("meritorder-signin")
        return [str(beside) if beside.exists() else shutil.which("meritorder-signin") or "meritorder-signin",
                "token", "--gateway", gateway.rstrip("/")]
    return ["cat", str(KEY_FILE)]


def save_browser_sign_in(gateway: str) -> None:
    """Which gateway, and that its credential comes from the helper: no key is kept."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(CREDENTIALS, json.dumps({"gateway": gateway, "sign_in": "browser"}, indent=2))


def pi_provider(gateway: str, models: list[dict]) -> dict:
    """A pi `models.json` provider entry for Merit Order (OpenAI-compatible API)."""
    entries = []
    for m in models:
        if m.get("type", "chat") != "chat":
            continue  # embedding models aren't chat models
        # pi sends images only to a model that says it takes them: one known to read only text says so (decision 87);
        # auto, and a model not known either way, take them (auto routes a request with an image to a model that reads it).
        reads_images = not m.get("inputs") or "image" in m["inputs"]
        entry: dict = {"id": m["id"], "name": f"{m['id']} (Merit Order)", "reasoning": True,
                       "input": ["text", "image"] if reads_images else ["text"]}
        if m.get("context_window"):
            entry["contextWindow"] = int(m["context_window"])
        entries.append(entry)
    return {
        "name": "Merit Order",
        "baseUrl": f"{gateway.rstrip('/')}/v1",
        "api": "openai-completions",
        "apiKey": "!" + shlex.join(helper_argv(gateway)),
        "authHeader": True,
        "compat": {
            # Send pi's session id as x-session-id: Merit Order keeps each session on the
            # backend that holds its prompt cache.
            "sendSessionAffinityHeaders": True,
            "sessionAffinityFormat": "openrouter",
            # Put Anthropic-style cache breakpoints in requests; they survive translation.
            "cacheControlFormat": "anthropic",
            "maxTokensField": "max_tokens",
            "supportsReasoningEffort": True,
            "thinkingFormat": "openai",
        },
        "models": entries,
    }


def write_pi(gateway: str, models: list[dict], agent_dir: Path | None = None) -> Path:
    agent_dir = agent_dir or Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi" / "agent"))
    path = agent_dir / "models.json"
    data = _json_object(path)
    data.setdefault("$schema", "https://pi.dev/schemas/models.schema.json")
    data.setdefault("providers", {})["meritorder"] = pi_provider(gateway, models)
    agent_dir.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup(path, ".json.bak")
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def codex_home() -> Path:
    """Where Codex CLI keeps config.toml: CODEX_HOME when set, else ~/.codex."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


CODEX_PROVIDER = "meritorder"
_CODEX_TOP = ("model_provider", "model", "model_context_window")  # the top-level keys setup sets


def _toml_state(line: str, quote: str | None, depth: int) -> tuple[str | None, int]:
    """Where a TOML line leaves off: inside a multi-line string (its quotes, else None), and how deep in a multi-line
    array. ``quote`` and ``depth`` are where the line before left off."""
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if quote:  # in a multi-line string only its closing quotes matter
            if quote == '"""' and c == "\\":
                i += 2
            elif line.startswith(quote, i):
                i += 3
                while i < n and line[i] == c:  # up to two more quotes may end the string's own text
                    i += 1
                quote = None
            else:
                i += 1
        elif c == "#":
            break
        elif line.startswith(('"""', "'''"), i):
            quote = line[i : i + 3]
            i += 3
        elif c in "\"'":  # a string on one line
            i += 1
            while i < n and line[i] != c:
                i += 2 if c == '"' and line[i] == "\\" else 1
            i += 1
        else:
            depth += (c == "[") - (c == "]")
            i += 1
    return quote, max(depth, 0)


def codex_config(gateway: str, existing: str = "", model: str | None = "auto", context_tokens: int | None = None) -> str:
    """Codex CLI's config.toml with Merit Order as its model provider (Codex's config reference, read 15 November 2026).

    The provider speaks the Responses API over WebSocket (``supports_websockets``), so Codex chains each turn on its
    connection instead of resending the conversation, and reads the key from the key file at request time (``auth``).
    Codex summarizes its own history when it compacts (custom providers default to that). Everything else in the file is
    kept; only the provider's table and the top-level keys set here are replaced."""
    top: list[str] = []
    rest: list[str] = []
    in_table = skip = drop = False
    quote, depth = None, 0  # inside a multi-line string or array a line is the rest of a value: never a table or a key
    replaced = {"model_provider", *(("model", "model_context_window") if model else ())}
    for line in existing.split("\n"):  # TOML's own line ends (a form feed or U+2028 inside a string isn't one)
        line = line.removesuffix("\r")
        s = line.strip()
        inside = bool(quote or depth)
        if not inside and s.startswith("["):
            in_table = True
            name = s.split("#", 1)[0].strip().strip("[]").strip().strip('"')
            skip = name == f"model_providers.{CODEX_PROVIDER}" or name.startswith(f"model_providers.{CODEX_PROVIDER}.")
        else:
            quote, depth = _toml_state(line, quote, depth)
        if skip:
            continue
        if not in_table:
            if not inside:  # a key (or a comment or blank line); a value's later lines go where its first line went
                key = s.split("=", 1)[0].strip().strip("\"'") if "=" in s and not s.startswith("#") else None
                drop = key in replaced
            if not drop:
                top.append(line)
        else:
            rest.append(line)
    q = json.dumps  # a TOML basic string is a JSON string
    head = [f"model_provider = {q(CODEX_PROVIDER)}"]
    if model:
        head.append(f"model = {q(model)}")
        if context_tokens:
            head.append(f"model_context_window = {int(context_tokens)}")
    provider = [
        f"[model_providers.{CODEX_PROVIDER}]",
        f"name = {q('Merit Order')}",
        f"base_url = {q(gateway.rstrip('/') + '/v1')}",
        f"wire_api = {q('responses')}",
        "supports_websockets = true",
        "",
        f"[model_providers.{CODEX_PROVIDER}.auth]",
        f"command = {q(helper_argv(gateway)[0])}",
        f"args = [{', '.join(q(a) for a in helper_argv(gateway)[1:])}]",
    ]
    while top and not top[-1].strip():
        top.pop()
    while rest and not rest[-1].strip():
        rest.pop()
    parts = ["\n".join(head + top).strip("\n")]
    if rest:
        parts.append("\n".join(rest).strip("\n"))
    parts.append("\n".join(provider))
    return "\n\n".join(parts) + "\n"


def write_codex(gateway: str, config_path: Path | None = None, model: str | None = "auto", context_tokens: int | None = None) -> Path:
    import tomllib

    path = config_path or codex_home() / "config.toml"
    existing = path.read_text() if path.exists() else ""
    try:
        before = tomllib.loads(existing)
    except tomllib.TOMLDecodeError as e:
        raise ConfigFileError(f"{path} isn't valid TOML ({e}). Fix it or move it away, then run setup again; nothing was changed.") from None
    text = codex_config(gateway, existing, model, context_tokens)
    # Never leave Codex a file it can't read, or one that lost a setting: what setup doesn't set must read as it did.
    ours = {"model_provider", *(_CODEX_TOP[1:] if model else ())}

    def others(data: dict) -> dict:
        kept = {k: v for k, v in data.items() if k not in ours and k != "model_providers"}
        providers = data.get("model_providers", {})
        kept["model_providers"] = {k: v for k, v in providers.items() if k != CODEX_PROVIDER} if isinstance(providers, dict) else providers
        return kept

    try:
        same = others(tomllib.loads(text)) == others(before)
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise ConfigFileError(f"{path} is laid out in a way setup can't edit safely; nothing was changed. Add the provider by hand: "
                              "`meritorder setup codex --config-dir <an empty folder>` writes the lines to copy.")
    if path.exists():
        backup(path, ".toml.bak")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def claude_config_dir() -> Path:
    """Where Claude Code keeps its settings: CLAUDE_CONFIG_DIR when set, else ~/.claude."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def write_claude_code(gateway: str, settings_path: Path | None = None, model: str | None = "auto",
                      context_tokens: int | None = None) -> Path:
    """Merge Merit Order into a Claude Code settings file: the gateway URL, the key helper, and the model.

    ``model`` is what new sessions start on (``auto`` lets Merit Order choose; None leaves Claude Code's choice).
    Claude Code doesn't know a name like ``auto``: it would assume a 200K context window, so ``context_tokens``
    (the window the gateway reports for that model) is passed on, and the name is added to the /model picker.
    """
    path = settings_path or claude_config_dir() / "settings.json"
    data = _json_object(path)
    if path.exists():
        backup(path, ".json.bak")
    claude_code_settings(data, gateway, shlex.join(helper_argv(gateway)), model, context_tokens)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def claude_code_settings(data: dict, gateway: str, helper: str, model: str | None, context_tokens: int | None) -> dict:
    """Merit Order's entries in Claude Code settings: a person's own, or the managed settings IT pushes."""
    env = data.setdefault("env", {})
    env["ANTHROPIC_BASE_URL"] = gateway.rstrip("/")
    # Behind a custom URL Claude Code leaves out its request-class header unless asked: Merit Order uses it to give
    # side requests and compaction summaries a lower level (routing.request_class_levels).
    env["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] = "1"
    data["apiKeyHelper"] = helper
    if model:
        data["model"] = model
        if model.lower().startswith("claude-"):
            # Claude Code's own model names: it knows their windows and features already.
            for k in ("ANTHROPIC_CUSTOM_MODEL_OPTION", "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME", "CLAUDE_CODE_MAX_CONTEXT_TOKENS"):
                env.pop(k, None)
        else:
            env["ANTHROPIC_CUSTOM_MODEL_OPTION"] = model
            env["ANTHROPIC_CUSTOM_MODEL_OPTION_NAME"] = f"{model} (Merit Order)"
            if context_tokens:
                env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(int(context_tokens))
            else:
                env.pop("CLAUDE_CODE_MAX_CONTEXT_TOKENS", None)
    return data
