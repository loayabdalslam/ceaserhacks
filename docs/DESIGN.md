# CaesarHacks design notes

## Purpose

CaesarHacks is an isolation proxy for agent-driven, authorized red-team work. The
model gets a small, typed MCP surface. Real endpoints, scope policy, raw target
output, evidence and audit remain in operator space.

The model is **not** deceived about the nature of the engagement. It is told it
is operating in an authorized engagement. What it does not receive is the
technical truth of the target: real addresses, hostnames, raw protocol bytes,
runner details, or unscrubbed target text.

## Trust model

| Party | Trust | Notes |
|---|---|---|
| Operator | trusted | writes scope, holds the vault, reads evidence |
| Agent | constrained | may be prompt-injected; has no real addresses or shell |
| Target output | hostile | every byte is treated as untrusted data |
| Runner | operator-controlled | local, SSH attack box, or container |
| MCP client | transport | JSON-RPC over stdio or token-authenticated HTTP; logs only on stderr |

## Data flow

```
tool input (handle / virtual IP)
  -> policy gate (kill switch, time window, rate, total budget)
  -> reference resolution (handle -> real endpoint)
  -> scope + port authorization
  -> execution (proxy HTTP / raw socket / runner command)
  -> evidence capture (raw, operator-only, <=1 MiB)
  -> address virtualization (real -> virtual)
  -> injection scrubbing + role-token neutralization
  -> size truncation
  -> <untrusted> envelope
  -> agent
```

Ledger events are appended for every action, including denials and failed
execution paths. Each event chains the previous event's hash.

## What the agent can see

- Engagement name, virtual network, time window, remaining budget.
- Handles, virtual IPs, ports/services, sanitized banners.
- HTTP status/headers/body, raw socket replies, command output.
- Its own journal notes.

## What the agent cannot see

- Real IPv4 addresses of targets (replaced by virtual IPs).
- Real hostnames (replaced by `vhost-<handle>`).
- The engagement scope configuration and allow/deny lists.
- The runner's address or transport errors details.
- Raw evidence files and the vault.
- Unfiltered target text that looks like instructions.

## Controls

1. **Virtual overlay.** Stable mapping per engagement. Reverse lookups reject
   real IPs: tools only accept handles or virtual IPs.
2. **Scope guard.** CIDR + port + time window check on every target-touching
   call. `0.0.0.0/0` is rejected; link-local, multicast and reserved ranges are
   hard-denied.
3. **Output virtualization.** Known real IPs/hostnames are rewritten before the
   model sees them. Unknown out-of-scope IPs become `[redacted-ip]`. Unknown
   in-scope IPs may become reference-discovered targets (capped).
4. **Injection scrubbing.** Unicode control/bidi stripping, role-token
   neutralization, instruction-pattern redaction, envelope-tag escaping.
5. **Provenance envelopes.** All target-derived output is wrapped in
   `<untrusted kind=... suspicious=...>` and the server instructions tell the
   model to treat it as data only.
6. **Execution constraints.** `http_request` (no Host override, no redirects),
   `net_send` (bounded bytes/time), `exec` (program allowlist, `@handle`
   substitution, literal-IP scope checks, URL-hostname refusal, bounded
   argv/timeout/stdin).
7. **Budget and kill switch.** Per-minute rate, total action cap, and a KILL
   file checked before every action.
8. **Audit.** Hash-chained JSONL ledger plus operator-only evidence blobs.
9. **Egress binding (optional).** `egress.source_ip` binds proxy-originated
   HTTP/TCP/scan traffic (and SSH `-b`) to a source address that is verified as
   locally assigned at config load. No spoofing, no forwarding-header forgery.
   The agent never sees the egress address.
10. **HTTP transport (optional).** A token-authenticated JSON-RPC endpoint on
    `127.0.0.1:8787/mcp` by default. Loopback binding is enforced unless
    `--allow-public` is passed; Host and Origin headers are checked; request
    bodies are capped at 1 MiB; calls are serialized. stdio remains the default.

## Deliberate limitations

- **Process boundary, not host boundary.** Isolation covers the MCP surface. An
  agent process on the same machine with file or shell tools can read
  `engagement.json`, `state/vault.json` and `state/ledger.jsonl` directly. To
  make the claim real, deny the agent file/shell tools, run it in a container
  without those mounts, use OS-level ACLs, or host CaesarHacks remotely.
- Prompt-injection filtering is heuristic. The structural boundary (no real
  addresses, no raw shell, scoped tools) is the real defense.
- `exec` is the sharpest tool. The allowlist must not include shells or
  interpreters. Hostname detection in argv is heuristic; network egress from
  the attack box should be restricted independently.
- IPv4 and TCP only in v1.
- HTTP client connects by IP; arbitrary virtual-host routing relies on the
  per-target `Host` behavior (the proxy sets it automatically).
- The ledger is tamper-evident, not signed. Copy it off-host if stronger proof
  is required.
- `exec` stdin is treated as payload, not as a target reference.

## Extension points

- **New protocol adapter:** add a tool that resolves a handle, checks scope, and
  captures raw evidence. Never return raw target bytes without
  `virtualize -> sanitize -> wrap_untrusted`.
- **New runner:** implement `BaseRunner.run` and register it in
  `build_runner`. Keep argument passing as an argv list (no shell).
- **New scope rule:** extend `Engagement.authorize` and add tests. Keep denial
  messages free of real endpoints.
