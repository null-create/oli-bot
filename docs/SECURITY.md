# Security

oli is designed to be given real access to your filesystem, shell, and network — that only works if you can trust its boundaries. This document describes the permission system, sandboxing, and sub-agent security model in full, including where the guarantees currently end.

If you find a way to bypass any of the boundaries described here, please treat it as a real security issue rather than a minor bug when reporting it.

## Design principle

oli's default posture is **deny by default, escalate on ambiguity**. A tool call either:

1. Runs unconditionally (a small, explicitly unrestricted set of read-only/informational tools),
2. Passes through a structural filter with no human involved (the SSRF guard, the shell allowlist), or
3. Requires an explicit human decision (a permission prompt) before it runs.

Nothing in category 2 or 3 is bypassable by asking nicely, rephrasing, or wrapping the request differently — the checks are structural, not prompt-based, and they run regardless of what the model claims about its own intent.

## The permission system

### Tiers

| Tier                                  | Behavior                                                                                                    | Tools                                                                                                                                             |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| **Always prompt**                     | Every call requires a decision, workspace or not                                                            | `write_file`, `edit_file`, `download_file`, `upload_file`, and `arxiv` with `action=read                                                          | download`(for the resolved`out_dir`)                              |
| **Workspace-conditional**             | Prompts only when targeting a path outside the configured workspace; if no workspace is set, always prompts | `read_file`, `view_image`, `glob`, `list_directory`, `tree`, `run_command`                                                                        |
| **Sensitive-file override**           | Prompts even _inside_ the workspace                                                                         | any read against `.env*`, `*.pem`, `*.key`, `~/.ssh/`, `~/.aws/`, or filenames containing `secret`/`credential`/`password`/`token`                |
| **Sensitive-pattern override**        | Prompts even inside the workspace                                                                           | `glob` calls whose pattern references sensitive keywords                                                                                          |
| **Outbound, unprompted but filtered** | No permission prompt, but every request is checked by the SSRF guard before it's allowed to resolve         | `fetch`, `download_file`, `upload_file`, `search_github`, `arxiv` (all actions, including redirect hops), the URL branch of `view_image`          |
| **Unrestricted**                      | No permission gating at all                                                                                 | `websearch`, `search_wikipedia`, `search_stackoverflow`, `search_open_library`, `think`, `todowrite`, `notebook`, and `arxiv` with `action=search | metadata` (network-backed ones are still subject to offline mode) |

Every prompt that does fire offers exactly three choices: **Allow once**, **Allow for session**, or **Deny**. Session grants live for the lifetime of the TUI process and are not persisted to disk.

### Why sensitive files override workspace trust

Being inside the workspace is not treated as sufficient justification to read credentials. A workspace grant answers "is this file part of what I'm working on," not "is this file safe to hand to a model." Those are different questions, and only the second one governs access to `.env`, SSH keys, AWS credentials, and anything with `secret`/`password`/`token` in its name — regardless of whether it happens to sit inside an approved directory.

### Profile-level permission manifests

Independent of the runtime prompt system, each agent profile (`profiles/<name>/profile.json`) carries its own static permission manifest:

```json
{
  "permissions": {
    "allow_tools": ["builtin__read_*", "builtin__glob"],
    "deny_tools": ["builtin__write_*"]
  }
}
```

- `allow_tools` / `deny_tools` accept glob patterns (`*` matches any tool name; `builtin__write_*` matches all write tools).
- Profiles can inherit from a `base` profile. Enforcement across the inheritance chain is layered and deliberately conservative:
  1. **Deny overrides allow at the same level** (`deny_match → False`, no exception for an overlapping allow).
  2. **The child's own `allow_tools` must permit the tool** (default `["builtin__*"]`); a child that never lists a tool cannot call it, regardless of what its base allows.
  3. **The base chain must permit it too** — `check_tool` returns `child_allowed and base_allowed`, recursing to the root. A deny anywhere in the chain blocks the call, and a tool absent from any ancestor's `allow_tools` is blocked as well.

In other words, permissiveness never propagates downward by default — a child profile can only narrow what it inherits, never broaden it. A permissive base profile does not make a restrictive child profile permissive; the reverse direction is the only one that's structurally possible. Because the base's allow/deny lists are themselves consulted (the AND at every level), a restrictive base genuinely tightens every child pointing at it.

This manifest is evaluated independently of, and prior to, the runtime prompt tiers above — a tool denied by the profile manifest never reaches the prompt system at all.

## Shell execution sandboxing

`run_command` is the highest-risk built-in tool, and has the most layered set of defenses.

**Allowlist composition.** Only binaries present in `ALLOWED_COMMANDS` may run at all. This set is a union of grouped frozensets (`_ALLOWED_FILESYSTEM_READ`, `_ALLOWED_TEXT_SEARCH`, `_ALLOWED_TEXT_PROCESSING`, `_ALLOWED_ENCODING_COMPRESSION`, `_ALLOWED_UTILITIES`, `_ALLOWED_SYSTEM_INFO`, `_ALLOWED_RUNTIME_COMMANDS`, `_ALLOWED_VCS`, `_ALLOWED_CONTAINERS`) defined in `tools/shell.py`. Broadly: read-only filesystem/text utilities (including binary inspection: `strings`, `hexdump`, `od`, `xxd`, `objdump`, `readelf`, `nm`, `size`), common language runtimes (Python, Node, Ruby, Go, Rust, Deno, Bun, Perl, Lua, PHP, and their package managers), read-only Git, and read-only Docker inspection.

**Command composition is validated per-segment, not as a whole string.** Pipes (`|`) and logical operators (`&&`, `||`, `;`) are permitted specifically because each segment on either side is independently checked against the allowlist. `grep pattern file | head -20` passes because both halves are allowed; `grep pattern file | rm -rf /` fails because `rm` is not in the allowlist, regardless of what it's piped from.

**Recursive validation for command-wrapping utilities.** `xargs` is allowlisted, but its inner command is extracted and validated recursively against the same allowlist — `xargs rm` still fails, because the check doesn't stop at `xargs` itself.

**Git is allowed, but read-only.** Inspection subcommands (`status`, `diff`, `log`, `show`, `blame`, etc.) are permitted. Mutating subcommands (`push`, `pull`, `commit`, `reset`, `checkout`, `clean`, `rebase`, `merge`, etc.) are blocked via `DENIED_ARGS`, as are `git -c` / `--config-env` (including `-ckey=value`) so aliases can't execute arbitrary shell commands behind an inspection subcommand.

**Docker is allowed, but only through an explicit read-only subcommand allowlist.** Unlike Git's denylist, Docker uses a fail-closed set of permitted command paths (`ps`, `images`, `logs`, `inspect`, `stats`, `history`, `diff`, `top`, `port`, `version`, `info`, `search`, `system df`/`info`, `image`/`container`/`volume`/`network`/`context` `ls`/`inspect`, `manifest inspect`, `compose ps`/`logs`/`config`/`images`/`version`/`ls`/`top`, and `buildx ls`/`inspect`/`du`). Global docker flags (`--context`, `-H`, `--config`, `-D`, `--tls*`, etc.) and common Compose flags (`-f`, `-p`, `--env-file`, `--profile`, etc.) are skipped before matching. Anything not listed is rejected, including `run`, `exec`, `build`, `rm`, `prune`, `cp`, `save`, `push`, `pull`, `compose up`/`down`/`run`, and `buildx build`. Docker's argument denylist also blocks `compose config -o`/`--output` (file write) and `buildx inspect --bootstrap` (builder creation).

**Denylisted escape hatches on otherwise-safe binaries.** Certain flags are blocked even on allowlisted commands because they turn a read-only tool into a write primitive: `find -exec`, `find -delete`, `find -execdir`, `-fprint*`, `-ok*`, `sed -i` / `sed -i.bak`, `awk -f`, `awk -i` / `--in-place=` (and gawk/nawk equivalents), `docker compose config -o`/`--output`, and `docker buildx inspect --bootstrap`.

**Metacharacter and redirect blocking.** `$`, `` ` ``, `()`, `{}`, `!`, input redirects (`<`), and line-continuations are rejected outright, as are control characters. Output redirects (`>`, `>>`) to real files are permitted _only_ when a workspace is configured and the resolved target path falls inside it; writes to `/dev/null`, `/dev/stderr`, `/dev/stdout` and stderr fd duplication (`2>&1`, `2>&-`) are always allowed regardless of workspace state. Any other real-file redirect attempt is rejected with guidance to use `tee` instead.

**The one explicit, documented limitation:** once an interpreter is allowlisted, oli does not sandbox _inside_ that interpreter. `python -c '...'`, `node -e '...'`, `pytest` fixtures, and similar constructs can execute arbitrary code by design, because the allowlist operates at the level of "which binary may run," not "what that binary is permitted to do once it's running." Granting a profile access to `run_command` with these interpreters available is effectively granting general code execution — treat it accordingly when writing or auditing a profile manifest.

## SSRF protection

Every tool that can reach a URL supplied by, or influenced by, model reasoning is routed through a shared guard (`_check_ssrf` in `tools/web.py`): `fetch`, `download_file`, `upload_file`, `search_github`, `extract_article`, the URL branch of `view_image`, and the fixed Open Library endpoint.

The guard:

- Rejects any non-`http(s)` scheme outright.
- Resolves the hostname via DNS rather than trusting the literal string, so a hostname that resolves to an internal address is caught even if the string itself looks external.
- Blocks the resolved address if it is loopback, link-local (including the `169.254.169.254` cloud-metadata address), private (RFC 1918), reserved, multicast, or unspecified.

This closes the standard SSRF-to-cloud-metadata and SSRF-to-internal-service paths that a naive "check the URL string" filter would miss.

## Offline mode

On by default. Blocks all outbound calls from `websearch`, `fetch`, `search_wikipedia`, `search_github`, `arxiv` (all actions), `search_stackoverflow`, `search_open_library`, `extract_article`, and any HTTP-based MCP server transport. This is a deliberate kill switch, not just a default value — for a harness meant to run local-first, "no network calls happened" should be verifiable and trivial to guarantee, not an emergent property of which tools happen to get called.

Toggle at runtime with `/offline`, `/config`, `--no-offline`, or `OLI_OFFLINE_MODE=false`.

## Dry-run mode

When enabled (`/config`, `--dry-run`, or `OLI_DRY_RUN=true`), destructive tools (`write_file`, `edit_file`, `download_file`, `upload_file`, `run_command`) return a description of what _would_ execute instead of executing it. Useful for auditing a new profile or an unfamiliar `agents.yaml` pool before trusting it with real side effects.

## Sub-agent / pooling security model

Agent pooling introduces a second execution context, and it inherits the permission system rather than bypassing it:

- Each sub-agent runs its own full `Agent.process()` loop, but shares the **same permission callback** as the root agent, serialized with a lock so concurrent sub-agents don't race on permission state or produce interleaved/ambiguous prompts.
- `dispatch` itself is stripped from the tool set handed to every sub-agent, specifically to prevent a dispatched agent from re-dispatching. This is a structural recursion guard, not a convention the model is asked to follow — a sub-agent cannot dispatch further tasks even if instructed to try.
- Per-agent errors during a dispatch batch are caught and reported inline (`Error: <message>` under that agent's heading) rather than being allowed to fail or stall the rest of the batch.
- Pool size is capped (`agent_pool_size`, default 5). A pool with zero agents, or more than the cap, raises a startup error rather than silently truncating; malformed individual entries (missing `name`, `model`, or `backend.type`) are logged and skipped rather than aborting the whole pool.

**Per-agent profile enforcement:** each entry in `agents.yaml` can declare a `profile` field, intended to give that specific sub-agent its own persona and, more importantly, its own permission manifest — distinct from whatever profile the root agent is running under. This is the mechanism that makes privacy-tiered pooling (e.g. a locked-down local sub-agent handling sensitive data alongside a permissive remote agent handling everything else) actually enforceable rather than just a naming convention.

### Egress / data-sensitivity boundary

Each sub-agent also declares how much of its output may cross back to the root, API, activity record, and session file:

- `data_sensitivity`: `public` (default), `internal`, `confidential`, or `restricted`.
- `egress`: `unrestricted` (default), `redact-on-return`, or `local-only`.
- `backend.trust_zone`: optional `local` / `trusted` / `remote` override; otherwise loopback is local, `egress_trusted_hosts` hosts are trusted, and RFC1918/unknown hosts are remote.

Effective policy:

| Sensitivity    | Minimum policy     | Backend must be  |
| -------------- | ------------------ | ---------------- |
| `public`       | `unrestricted`     | any              |
| `internal`     | `unrestricted`     | any              |
| `confidential` | `redact-on-return` | local or trusted |
| `restricted`   | `local-only`       | local or trusted |

A policy weaker than the sensitivity minimum (e.g. `restricted` + `redact-on-return`) is rejected, and the agent is skipped with a logged error. Unknown policy/sensitivity/redactor values fail closed.

The boundary has two sides:

- **Ingress:** for `confidential`/`restricted` or `local-only` agents, network-capable built-ins (`websearch`, `fetch`, download/upload, search tools, `arxiv`, `extract_article`, …) and MCP tools from remote (`http`/`streamable-http`) servers are removed from that sub-agent's tool definitions. Tools from local `stdio` MCP servers remain. The shared `MCPClientManager` offline flag is **not** mutated, so one sensitive run cannot alter the tool surface of a concurrent public run.
- **Return:** `redact-on-return` deterministically redacts secrets/PII/paths and prepends a header; `local-only` returns a receipt with the output withheld. The same safe projection governs sub-agent tokens/thinking/tool results/errors/todos, the aggregated `dispatch` result, TUI activity records, API/WebSocket frames, and persisted session JSON. Raw text stays in the local `SubAgentRun` for the TUI's raw-view modal only.

`dispatch` tasks may carry an optional `sensitivity`; a task declared more sensitive than the target agent's `data_sensitivity` is rejected before execution and still emits a safe started/progress/completed lifecycle so operators see it. Audit metadata (`audit_egress`, enabled by `egress_audit_enabled`) records session/task/agent, policy, backend zone, decision, character counts, and redaction counts — never raw content.

**Remaining limitation:** the ingress filter only removes _declared_ network tools. `run_command` and allowlisted interpreters can still exfiltrate data if a sensitive agent's profile grants shell access. Deny `run_command` for high-sensitivity profiles; the shell allowlist is a sandboxing boundary, not a data-loss-prevention boundary.

## API server trust model

The OpenAI-compatible API server (`oli-server`) is **loopback-only and bearer-token-gated by default**. It exposes two surfaces with different permission behaviour:

- **Authentication (all surfaces)** — every route except `GET /health` requires `Authorization: Bearer <token>` (`oli_bot/api/auth.py`). WebSocket clients that cannot set handshake headers (browsers) pass the token as the subprotocol `oli.token.<token>`. The token comes from `OLI_API_TOKEN`, else `~/.config/oli/api_token` (mode `0600`), else a random one is generated and written there on first start; an unset token fails closed. The token is never logged.
- **Origin validation (all surfaces)** — a request with an `Origin` header that is not allowed is refused (`403` for HTTP, close `1008` for WebSocket) before the token is checked. Loopback origins on the server's own port are always allowed; anything else must be listed in `api_server.allowed_origins` (`OLI_API_ALLOWED_ORIGINS`). A request with no `Origin` at all (curl, the SDK, the TUI) is not a cross-site browser request and proceeds to the token check.
- **REST (`/v1/chat/completions`)** is stateless and has no interactive channel, so it **auto-allows permission scopes for the current request.** Offline mode and dry-run gating from `AppConfig` still apply and are not bypassed.
- **WebSocket (`/v1/chat`)** has a live client, so it **prompts for permission by default** using the same `once` / `session` / `deny` choices as the TUI. The server sends a `permission_request` frame and waits for a `permission_response`; an absent or old client cannot silently auto-approve because the prompt times out (default 120 s) to **deny**. `api_server.permission_mode = "auto"` (`OLI_API_PERMISSION_MODE=auto`) restores the legacy auto-approve behaviour when a trusted UI/front-end has no permission handling.

Authentication does not change the permission ceiling: **the token holder is trusted at the profile's permission ceiling**, so the profile loaded via `OLI_API_PROFILE` (and the `permission_mode`) still matter. If you deliberately expose `oli-server` beyond localhost — `--host 0.0.0.0`, a container port, a reverse proxy, a chat platform integration — keep the token secret and treat the profile bound to the server the way you'd treat a service account: give it the minimum tool surface the intended use case requires, not the default profile's full access. Binding to `0.0.0.0` disables only the loopback layer; token auth and the Origin check still apply. For WebSocket clients, also keep `permission_mode = "prompt"` unless the front-end is fully trusted and deliberately opts into auto-approval.

Because the server shares one process-private `Agent`, a pending WebSocket permission prompt holds the process-wide agent lock until the client answers or the timeout denies it. Concurrent REST/WebSocket turns queue behind that lock. Keep the permission timeout short for untrusted clients.

## Known limitations

Stated plainly, so nobody discovers these the hard way:

- **Allowlisted interpreters are not sandboxed internally.** See the shell execution section above — this is a fundamental limitation of allowlisting at the binary level, not an oversight.
- **Egress filtering is return-oriented, not full DLP.** Non-unrestricted sub-agents get redacted/receipt-only output on every remote-facing channel, and sensitive agents lose declared network tools — but an agent that can run arbitrary code through `run_command`/interpreters can still exfiltrate data. Deny shell tools for high-sensitivity profiles.
- **Egress redaction is pattern-based.** Deterministic scanners cover common secrets, PII, and paths, not every possible sensitive value. Treat `redact-on-return` as a strong guardrail, and `local-only` as the only policy that withholds output entirely.
- **Audit is metadata-only.** The NDJSON audit trail records decisions and counts, not payloads, so it cannot reconstruct exactly what a backend saw.
- **Session permission grants are process-lifetime only.** They are not persisted, but they are also not scoped more narrowly than "the rest of this process" — a session-granted tool stays granted for every subsequent call in that TUI process, not just the current task.
- **Transformers backend cancellation is not instant.** Ctrl+I / WebSocket interrupt cancels the surrounding task, but the local Transformers backend's synchronous `TextIteratorStreamer` loop only observes cancellation after the current generation finishes. Ollama, OpenAI, and HuggingFace backends cancel promptly; shell subprocesses and dispatch fan-outs are killed/cancelled immediately.
- **API auto-approval can still be turned back on.** `api_server.permission_mode = "auto"` restores the pre-prompt behaviour for all WebSocket clients. Treat that setting as equivalent to exposing the port with no human gate.
- **Loopback binding is not a substitute for the token.** `api_host` defaults to `127.0.0.1`, but any process on the same machine (or any browser page allowed by `allowed_origins`) can reach the port. The bearer token and Origin check are the boundaries; the bind address is defence in depth.
- **`api_token` is per-machine, not per-client.** The token file at `~/.config/oli/api_token` is a single shared secret read by whatever runs as that user. There is no per-client identity, revocation list, or token rotation endpoint yet; delete the file (or change `OLI_API_TOKEN`) and restart to rotate.
- **Local MCP Servers may still spawn network processes, even in offline-mode:** Locally running mcp servers that are configured to work with the harness may, depending on the implementation, spawn network processes that may not be caught when `oli` is in `offline` mode.

## Verifying this yourself

Because a permission system is only as trustworthy as its weakest untested path, a few checks worth running after any change to profiles, pooling, or the API server config:

1. **Profile isolation check:** dispatch the same task to two pool entries with deliberately different `deny_tools` lists, and confirm the restricted one actually refuses the tool call it should refuse — don't just confirm the config loads without error.
2. **Sensitive-file check:** point `read_file` at a `.env` file inside an approved workspace and confirm it still prompts, rather than silently succeeding because the path is "trusted."
3. **SSRF check:** attempt a `fetch` against `http://169.254.169.254` and confirm it's rejected, rather than assuming the guard covers it.
4. **API server exposure check:** confirm `api_host` is `127.0.0.1` (or the host publishes `127.0.0.1:<port>:<port>`), that `curl http://localhost:9734/v1/models` without a token returns `401`, that a request with `Origin: https://evil.example.com` returns `403`, and that whatever profile `OLI_API_PROFILE` points to has a manifest appropriate for a token holder, before exposing the server beyond localhost.
5. **WebSocket permission check:** connect a client, ask it to write a file, and confirm a `permission_request` arrives and a missing/ignored reply resolves to `deny` after the configured timeout. Repeat with `OLI_API_PERMISSION_MODE=auto` only if you deliberately want auto-approval.
6. **WebSocket auth check:** confirm a handshake with no token and with a bad token is closed with `1008`, and that the `oli.token.<token>` subprotocol is echoed back on a good handshake.
7. **Egress return check:** dispatch to a `redact-on-return` agent with a fake secret/email/path and confirm the root tool result, WebSocket `sub_agent_*` frames, activity record, and session JSON contain only the redacted projection. Repeat for `local-only` and confirm only the receipt crosses.
8. **Egress ingress check:** for a `confidential`/`local-only` agent, inspect the request body sent to its model endpoint and confirm network built-ins and remote HTTP MCP tools are absent while local `stdio` MCP tools remain.
