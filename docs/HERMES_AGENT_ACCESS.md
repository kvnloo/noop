# Hermes agent access (Experimental, fork-only)

Status: experimental, default OFF, lives only in the `kvnloo/noop` fork. It is **not** an upstream
candidate: [SCOPE.md](SCOPE.md) allows only a one-way self-hosted export, and NOOP "does not fetch rows,
commands, settings…". This feature answers requests and runs two in-app actions, so it is two-way by design.

## What it does

The owner's own Hermes, on the owner's own Tailscale network, can:

- read bounded summaries of NOOP data through the same tool names as the desktop `NoopLocalAccess`
  CLI/MCP (`health_snapshot`, `metric_series`, `data_freshness`, `sleep_summary`, `workout_summary`);
- if the owner allows it for that session, run two safe, reversible actions: `open_screen`
  (navigation only) and `show_coach_note` (a local notification).

No adb, no NOOP server, no account, no third-party relay.

## Transport and identity

```
Hermes (groot) ──stdio MCP──▶ Tools/hermes-agent/noop-agent-mcp ──HTTP JSON-RPC over WireGuard──▶ NOOP on the phone
                                  │  Presidio PII scan + receipts                               (100.x:8765/mcp, grant only)
                                  └─ token from z0live pairing (0600)       NOOP ──HTTPS──▶ z0live broker /v1/devices/self
```

- **MCP** is the tool protocol (Hermes is already an MCP client). ACP was evaluated and rejected for this
  direction: ACP is how a client drives an agent session (editor → Hermes); here Hermes is the caller and
  the phone exposes tools. A later "ask my Hermes from NOOP Coach" button would be the ACP direction.
- **Identity reuses z0live pairing.** `noop_agent_pair.py pair <phone>` mints an ordinary z0live device
  credential on the owner's broker, keeps it on the Hermes host (0600), and delivers it once to the phone
  through a single-use tailnet page (`noop-agent://pair?…`). NOOP stores only the token's SHA-256 and the
  broker's device id, and re-checks the presented token against `GET /v1/devices/self` every 5 minutes.
  `noop_agent_pair.py revoke` (or `z0live` device revoke) therefore cuts access within 5 minutes.
- **Tailscale is the network boundary.** NOOP binds only its Tailscale IPv4 address, drops peers outside
  100.64.0.0/10 and fd7a:115c:a1e0::/48 before reading, and refuses any request with an `Origin` header
  (blocks DNS-rebinding pages). Traffic is WireGuard-encrypted end to end.

## Consent, bounds, audit

- Nothing listens until the owner taps **Allow Hermes access** (15 min, 1 h or 4 h). The grant is
  memory-only, so a process restart is OFF. A foreground notification shows the expiry and a Stop button.
- Scopes per grant: summaries always; **daily values** and **safe actions** are separate opt-in ticks.
- Days are clamped to 31; responses capped at 256 KiB; request body 64 KiB; 5 s socket timeouts.
- Never returned: device ids/serials/MACs, journal or workout notes, coach messages, GPS routes, raw
  sample streams, sleep-stage JSON. Sources are labelled by kind (`oura`, `whoop (NOOP-computed)` …).
- Every request, refusal, grant, stop, expiry and pairing change is written to an on-phone audit log
  (last 300 entries, shown in the screen). The log records tool, outcome, peer, scope and size — never
  values or note text. **Forget pairing** and **Clear audit log** are one tap.
- No BLE command path is reachable from this API.

## Hermes side

`Tools/hermes-agent/` (runs on the Hermes host, not in the app):

| File | Role |
| --- | --- |
| `noop-agent-mcp` | stdio MCP server for Hermes: the phone read tools the grant covers, plus `coach_dashboard` on a raw grant |
| `noop_agent_mcp.py` | transport, grant gate, Presidio redaction, receipts, ephemeral dashboard renderer |
| `grants.py` | category grants, append-only grant ledger, digit-free (T1) scrub, transport check (#213-#215) |
| `noop_agent_pair.py` | pair / revoke / status using the z0live broker store |
| `e2e_phone.py` | no-adb end-to-end check; writes structure/latency only |
| `tests/` | `python -m unittest discover -s tests` |

Register in the Hermes profile `config.yaml`:

```yaml
mcp_servers:
  noop:
    command: /path/to/noop/Tools/hermes-agent/noop-agent-mcp
    env:
      NOOP_AGENT_GRANT: g_…   # from `noop-agent-mcp grant request`
    timeout: 60
    connect_timeout: 30
```

### Grants (#212-#215)

The bridge serves nothing without a grant. A grant names categories (`sleep, activity, heart, body, vitals,
nutrition, cycle, mindfulness`), a window (15, 60 or 240 minutes), whether raw values pass, the sha256 of the
requesting plugin's manifest and unverified labels (`plugin_id`, `code_sha`):

```sh
noop-agent-mcp grant request --categories sleep --window 60 --manifest-hash <sha256 of health.json> \
  --plugin-id sleep-regularity            # asks on the terminal; no terminal, no grant
noop-agent-mcp grant rows g_…             # request / grant / read / deny / revoke rows, no values
noop-agent-mcp grant revoke g_…
```

- `tools/list` holds only tools whose categories the grant covers. `metric_series` is checked per metric key.
  The phone actions are not served under a grant.
- Out-of-scope calls return `insufficient_scope` (403). Unknown, expired, revoked or manifest-changed grants
  return `unauthorized` (401). Neither contacts the phone, and both leave a `deny` row.
- Results are digit-free by default (T1, `^[^0-9]*$`): numbers become words before Hermes sees them.
  Only a `--raw` grant passes values, and only a raw grant may render `coach_dashboard`.
- The ledger (`~/.local/state/noop-agent/grants.sqlite`, 0600) is append-only: SQLite triggers abort every
  UPDATE and DELETE. Rows hold tool names and reasons, never health values.
- Plain http is refused off loopback. Set `NOOP_AGENT_URL` to the phone's https URL, or tunnel the phone to
  a loopback port. The tailnet-IP default, `http://100.x:8765`, is refused until the phone serves TLS.
- Consent text, shown verbatim: "This grant covers everything running in this Hermes profile, not only the
  plugin that asked. Revoking stops future reads. Copies already made are not recalled." Hermes has no
  per-plugin MCP identity yet, so a grant cannot be narrower than the profile.

Every phone response passes through Microsoft Presidio (`presidio-analyzer` + spaCy `en_core_web_sm`)
before Hermes sees it; a regex fallback runs if Presidio is missing and each result reports which
engine ran. Receipts (`~/.local/state/noop-agent/receipts.jsonl`) hold tool, status, size and redaction
count only.

`coach_dashboard` renders a static, script-free HTML page from live summaries plus the model's advice,
with facts and inference in separate sections, freshness/staleness, sources and a not-medical-advice
footer. It is written 0600 under `$TMPDIR/noop-coach/` and deleted after 24 h.

## Owner steps

1. NOOP → Settings → Advanced → **Hermes agent access**.
2. On the Hermes host: `Tools/hermes-agent/noop_agent_pair.py pair <phone-tailscale-hostname>`; open the
   printed link on the phone, tap **Open NOOP & pair**, then **Confirm pairing from link**.
3. Pick a duration, tick what you allow, tap **Allow Hermes access**.
4. Ask Hermes, e.g. "How did I sleep this week and what should I do today? Make me a dashboard."
5. Stop any time from the notification; **Forget pairing** or `noop_agent_pair.py revoke` to end it for good.
