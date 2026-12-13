# AGENTS.md

MicroPython firmware base for ESP32 sensor nodes that publish telemetry over MQTT; code runs on the device. Code, docs
and commit messages are in English.

## Commit messages

Format:

```
<summary>

- <change 1>
- <change 2>
```

Rules:

- Subject: just the summary, no type or scope prefix (no `feat:`, `fix:`, `docs:`, no `feat(<area>):`), no trailing
  period, at most 72 characters.
- Summary in English, imperative mood, capitalized: `Add`, `Update`, `Remove`, `Fix`, `Bump`.
- One blank line, then a bullet list (`- `), one bullet per logical change, each starting with a capitalized imperative
  verb and ending with a period.
- Put file names, modules, functions, config keys and MQTT topics in backticks: `boot.py`, `quiesce_old_install`,
  `package.json`.
- Describe what the diff changes. Do not invent motivation, test results or deployment state.
- No emojis, no em dashes, no `Co-Authored-By` or other trailers, no closing remarks.
- Never copy secret values (tokens, passwords, private keys) or personal data (names, addresses, IPs, hostnames) from
  the diff into the message; name the variable or file instead.
- Output only the commit message, without a code fence.

Example:

```
Add maintenance boot mode and robust WebREPL handling

- Add a maintenance mode to `boot.py` that skips the application start.
- Re-arm the watchdog in `quiesce_old_install`.
```

## Code

- Code comments: one line, only for constraints (what breaks, which version, which upstream bug), no em dashes.
- Device code must run on MicroPython; mypy against the ESP32 stubs as in CI.
- Markdown tables are column-aligned.
- Never put real credentials in this repo; device configs with Wi-Fi and MQTT credentials live in untracked
  `esp32config.*.local.json` files, which are never committed or printed.
