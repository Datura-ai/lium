# Exit codes and error envelope

Every `lium` command exits non-zero on failure, and each failure has a stable
exit code, a stable error `code` string, a message, and a hint (what to run
next). The table in `lium/cli/utils.py` is the source of truth; this page
mirrors it and a unit test keeps the two in step.

## Exit codes

| Exit | Constant | Meaning |
|------|----------|---------|
| 0 | — | Success. `rm --all`, `reboot --all` and similar on an empty account are success (nothing to do is the requested state). |
| 1 | `EXIT_GENERAL_ERROR` | A failure with no better classification (a batch that finished with failed items, an unexpected exception, a remote command failing under `exec` is its own exit code instead). |
| 2 | `EXIT_CONFIGURATION_ERROR` | Bad arguments, a missing or unreadable configuration value, no API key, a confirmation or input that could not be asked for because no terminal is attached. |
| 3 | `EXIT_API_ERROR` | The API refused or failed the call (5xx, 404 on a resource, rate limit, any other non-2xx). |
| 4 | `EXIT_SSH_ERROR` | ssh could not connect, the pod has no SSH endpoint yet, or no ssh client is installed. |
| 5 | `EXIT_POD_NOT_FOUND` | The pod, cluster or fabric named on the command line does not exist (`lium clusters rm`: also a cluster the API answered 404 for). |
| 6 | `EXIT_PERMISSION_DENIED` | The account is not allowed to do this: unverified account, insufficient balance, an API key without the scope (403); an API key over its budget (402). Overloaded by `topup card` for "outcome unknown": the answer to the charge was lost (`charge_outcome_unknown`) or the platform answered 202 without a `payment_intent_id` (`charge_pending`) — a person must check the balance before the command runs again. A 202 with a `payment_intent_id` is success (exit 0). Also `lium init` without a terminal when the saved API key is rejected (401, or a 403 saying the key's workspace is gone or its creator left it: expired or revoked): saved credentials rejected, a new login is required (`saved_key_rejected`). A script branching on the exit code alone cannot tell these from a 403; `error.code` in the JSON envelope does. |

`lium exec` exits with the remote command's own exit status, so `lium exec pod
"cmd" && next` behaves like `cmd && next` would on the pod. Usage errors caught
by the argument parser (an unknown option, a missing argument) exit 2 with
click's plain-text usage message; they are raised before the command runs and
are not rendered as JSON. `lium provider …` keeps its own exit-code map,
documented in `lium/cli/provider/_render.py`. `lium mine --register` exits 0
when the node is listed, 1 on a failed step or a fix the portal names, and 2
when the node is registered but not listed — within `--wait` minutes, or not
yet in the node list right after the add — the same
code as a usage error; the timeout message (`Still … after N min`) is on
stdout, a usage error on stderr.

## The error envelope

When a command is run for a machine reader, every failure is one JSON object:

```json
{
  "ok": false,
  "error": {
    "code": "pod_not_found",
    "message": "No pods matching: my-pdo",
    "hint": "Run 'lium ps' to list pods; a name, huid, id or 1-based index is accepted",
    "exit_code": 5
  }
}
```

- `ok` is always `false`; a success payload never has `"ok": false`.
- `code` is a stable `snake_case` identifier to branch on; `message` is for people and may change wording. When the API refused with its own `error.code` (`insufficient_balance`, `pod_not_found`, …) that code is the one you get; the CLI's code for the failure class (table below) otherwise. `exit_code` is always the CLI's, by class.
- `hint` is always present: the next command or option to try. When the API sent a hint with its refusal, that is the one you get; the CLI's own hint for the code otherwise.
- `exit_code` repeats the process exit status for readers that only see the streams.
- `data` (optional) carries anything the caller must not lose along with the failure — `lium signup --json`, for one, returns the credentials it generated; an API refusal puts the server's `request_id` here (also printed as `request_id: …` in the text rendering) to quote to support; `lium up` puts the pod it rented in `data.pod_id` / `data.pod_name` on the failures it raises after the rent (`pod_not_ready`, `pod_start_failed`, `gpu_count_mismatch` with `data.pod_removed` true or false under `--strict-gpus`, `gpu_verification_failed`, `jupyter_install_failed`, `ssh_connection_failed` with `data.ssh_port_answered` / `data.ssh_wait`, `ssh_wait_interrupted`) and on an API error (`server_error`, `rate_limited`, …) or an API that stops answering (`api_timeout`: the transport error `Lium.ps()` and `schedule_termination` re-raise once their retries run out, `install_jupyter` on the first lost connection) during the wait, the `--ttl` retry or the Jupyter install, because that pod exists and bills (429s during pod-readiness polling back off within the remaining `--timeout` budget, capped by `--ready-timeout`; Jupyter status polling uses a separate wait); a lost connection on the `--strict-gpus` removal is `gpu_count_mismatch` with `data.pod_removed` false; when `--volume new:…` created a volume, `lium up` puts it in `data.volume_id` (the API id) and `data.volume_huid` (what `--volume id:<HUID>` takes) on `timeout_before_rent` and on the failures at the rent itself (`api_timeout`, `rent_rejected`, and an API error such as `server_error`), because the volume exists and is kept.

The envelope goes to **stderr**, stdout is left empty, and the process exits
with `exit_code`. On success stdout carries the result JSON. Read both streams;
do not `2>/dev/null`.

`lium move --json` writes its preview to stderr. On failure, parse the last
line of stderr. If Ctrl-C, a closed stdout or a full disk interrupts the result, stdout may
contain partial JSON. Use `data.id` from the `move_interrupted` error. Never retry a move
automatically. Each `--yes` accepts the current price and backup.

Under `--wait` (`topup link`, `topup create`, `topup card`), stderr may first
carry the progress line (`"event": "handoff"`, `"invoice_created"` or
`"charged"`, once the page, invoice or charge exists); the envelope is always
the **last line** of stderr. Parse the last line, not the whole stream. After
a card charge that timed out (`credit_not_seen`, exit 6, `data.charged: true`)
the card was charged: do not run the charge again, keep waiting with
`lium topup wait --above <data.balance_before>`. A repeat of `topup card` must
carry that line's `data.idempotency_key` and the same amount
(`data.amount_usd`) within 24 h; the same key with a different amount is a new
charge.

`lium up --json` acts before it answers, so its progress lines (the node
picked, the rent, the wait, the price prompt) go to stderr and stdout holds
exactly one document, the bare payload, as `ps`, `describe` and `rm --format
json` print theirs (no `ok` wrapper: exit 0 says it worked):

```json
{
  "pod": {"id": "…", "huid": "eager-wolf-aa", "name": "train", "status": "RUNNING", "ssh_cmd": "…", "ssh_command": "…", "ports": {…}, "gpu_type": "…", "gpu_count": 1, "price_per_hour": 0.24, "…": "…"},
  "termination_time": "2026-09-15T12:00:00+00:00"
}
```

`up --json` implies `--no-ssh`: the command ends once the pod is ready, and `pod`
has the keys of one row of `lium ps --format json`. `termination_time` is the
time the backend was given by `--ttl`, `--until` or the `--budget` cap, and is
absent when none was set. With `--verify-gpus`, `gpu_verification` holds the
counts the passed check saw (`{"expected": 8, "billed": 8, "visible": 8}`;
`visible` is the `nvidia-smi` count); a failed check is the error envelope. Pair `--json` with `--yes`: behind a pipe the price
prompt cannot be asked and the command fails with `confirmation_required`
before anything is rented. The teardown is `lium rm … --format json` (its
`{"removed": […], "failed": […]}` payload carries each pod's uptime and
estimated spend); `rm --json` is a hidden alias for it.

Machine mode is on when any of these holds:

- `--format json` (list commands: `ls`, `ps`, `templates`, `balance`, `describe`, `spend`, `record`, and every `clusters` command; and `rm`);
- `--json` (accepted everywhere `--format json` is, and on `up`, `move`, `exec`, `describe`, `whoami`, `cp`, `fund`, `signup`, `init`, `audit`, `topup`, `keys`, `workspaces`);
- the environment variable `LIUM_OUTPUT=json` — this switches *failures* to the envelope on every command; success output is JSON only on commands that take `--format json`/`--json`, so pass the flag as well when you need to parse the result. For `lium move`, `LIUM_OUTPUT=json` also selects JSON on success; failures go to stderr.

Without any of these, the same information is printed as text: the error on one
line, the hint dimmed underneath.

## Error codes

Codes raised by the shared error handler (any command can produce them) when the API sent no code of its own; the exit code holds either way.
"Retry" and "re-run" in this table are not for `lium move`: preview the target, price and backup without `--yes`, then get fresh approval.

| `code` | Exit | When | Hint |
|--------|------|------|------|
| `no_api_key` | 2 | No API key in `LIUM_API_KEY` or `~/.lium/config.ini`. | Set `LIUM_API_KEY`, or run `lium init` (headless: `lium init --api-key <key>` with a key from https://lium.io/api-keys, or `lium init --no-browser`, then `lium init --session <ID>`); no account yet? `lium signup --email you@example.com` creates one and stores its key. |
| `invalid_api_key` | 3 | The API answered 401. | `lium config get api.api_key` shows which key is in use; new keys at https://lium.io/api-keys. |
| `session_required` | 3 | A session-only command (`lium keys …`, the `lium workspaces` writes) ran without a session token, the token was refused (expired), or `lium workspaces login` was refused. | `lium workspaces login` (or set `LIUM_SESSION_TOKEN`); an API key cannot fix this. |
| `workspace_mismatch`, `workspace_unverified` | 2 | `lium up`, `lium rm` or `lium move` (also `Lium.move`) with a key saved for a workspace: the key acts in another workspace, its workspace could not be read, or no workspace `id` is saved with it. Nothing was rented, removed or moved. | Follow the message. For `lium move`, then preview the target, price and backup without `--yes` and get fresh approval. |
| `value_error` | 2 | A value the command received was invalid (SDK `ValueError`). | Check the options. |
| `invalid_arguments` | 2 | Options that contradict each other or a malformed value. | `lium <command> --help`. |
| `confirmation_required` | 2 | A yes/no question could not be asked: no terminal can answer, or the terminal went away mid-prompt (`ui.confirm`); `lium rm` without `--yes` when stdin is not a terminal, whatever the target; `lium topup card --json` without `--yes`, terminal or not; `lium move --yes` when the pod has no backup and `--empty` was not passed. | For `lium move`, preview the target, price and backup without `--yes`. Get fresh approval for the move, including any file loss, before proceeding. For other commands, re-run with `--yes`. |
| `input_required` | 2 | A value would have been prompted for and no terminal can answer (`ui.prompt`). | Pass it as an option. |
| `permission_denied` | 6 | The API answered 403. | `lium balance`; verification on https://lium.io. |
| `insufficient_balance` | 6 | 403 whose `error.code` is `insufficient_balance` (the platform's structured error body), or, from an older server, whose message says "Insufficient balance"; the SDK raises `LiumInsufficientBalanceError` with `required`/`available` parsed from the message when the server stated them. | `lium topup` or `lium fund`, or a cheaper node (`lium ls --sort price_total`). |
| `account_unfunded`, `insufficient_balance`, `BALANCE_REQUIRED` (`lium move`) | 6 | The account cannot pay for the move or has no balance to list pods. | Add funds with `lium topup`, `lium fund` or the Billing page. Preview the target, price and backup without `--yes` and get fresh approval before moving. |
| `budget_exceeded` | 6 | 402 from a route the key's budget guards — a rent, a pod's schedule change (`rm --in/--at`), a top-up (`fund`, `topup`, `topup card`): the API key's daily, monthly or lifetime budget (`lium keys create --daily-budget / --monthly-budget / --max-budget`, `lium keys budget`) is reached, so the request is refused — the message names the window hit — and the billing tick deletes the key's pods (data outside a volume is lost) (needs a server with per-key budgets; the server's own `error.code` is `API_KEY_BUDGET_EXCEEDED` and is the code you get when it sends one). The SDK raises `LiumBudgetExceededError` with `window` (`daily` / `monthly` / `max`), `budget_usd`, `spent_usd` and `api_key_id` when the server stated them; the envelope's `data` repeats them. | `lium keys show <name>` shows the figures; raise or clear the budget with `lium keys budget <name>` (a signed-in session) or use another key. |
| `missing_scope` | 6 | 403 whose message says the API key "does not have the '<scope>' scope": the key lacks `read`, `rent`, `manage` or `billing` for this route; the SDK raises `LiumScopeError` with `scope` set, and the envelope's `data.scope` names it. | `lium keys scopes` explains each scope; `lium keys create <name> --scope <scope>` mints a key that holds it. |
| `pod_not_found` | 5 | The pod named on the command line matched nothing. | `lium ps`. |
| `not_found` | 3 | The API returned 404 for a resource other than the target pod. | List it again and retry. |
| `rate_limited` | 3 | The API returned 429. | Wait and retry with back-off. Not `lium move`: look at the current price and backup first, then decide again. |
| `server_error` | 3 | The API returned 5xx. | Retry; `LIUM_DEBUG=1` prints the traceback on stderr. |
| `api_timeout` | 3 | The API did not answer: a lost connection or a timeout after the SDK's retries (for one, the pod listing every pod command starts with). Commands that change something name their own case (`lium up`, `lium reset-gpu`). | Check the network (or `LIUM_BASE_URL`) and retry; if the command changes something (a rent, a removal, a top-up), check `lium ps` or `lium balance` first. |
| `gpu_reset_timeout` | 3 | `lium reset-gpu` (`Lium.reset_gpu`) lost the connection to the server while it sent the reset, or the server did not answer a status poll for an hour. | Do not reset again yet: the reset may still be running. In a minute check the GPUs with `lium exec <pod> nvidia-smi`. |
| `gpu_reset_unavailable` | 3 | `lium reset-gpu` (`Lium.reset_gpu`): the server could not send the reset to the GPU host, or the host disconnected before it answered (status `timeout`). A server with a fixed reset time limit also answers `timeout` when that limit passes, while the reset may still be running. | The reset may still finish. Check the GPUs with `lium exec <pod> nvidia-smi` before you reset again. |
| `gpu_clocks_unavailable` | 3 | `lium gpu-clocks` (`Lium.lock_gpu_clocks` / `reset_gpu_clocks`): the server could not reach the GPU host or gave up waiting for it (503), a gateway answered 502/504, or the connection was lost or timed out while the change was sent. | The clocks may already have changed: check them with `lium exec <pod> nvidia-smi -q -d CLOCK` before you try again. |
| `invalid_clock_range` | 3 | `lium gpu-clocks --lock` / `Lium.lock_gpu_clocks`: the API refused the range (MIN must be positive and not above MAX). The CLI refuses a bad range first as a usage error (exit 2, click's plain text). | Pass `--lock MIN,MAX` in MHz, e.g. `1400,1800`. |
| `clock_lock_not_supported` | 3 | `lium gpu-clocks`: the pod's GPU or driver cannot lock its core clocks. | Some GPUs may already be locked or reset. Inspect the per-GPU results and check their clocks before retrying or choosing another GPU model. |
| `gpus_lost_on_host` | 3 | `lium reset-gpu` (`Lium.reset_gpu`): a GPU of the pod dropped off the host, so the API refused the reset. The reset did not start and the pod was not stopped. | Do not reset again: a reset cannot bring the GPU back. The provider was notified and has to reboot the host. Wait for that, or rent another node. |
| `mig_enabled` | 3 | `lium gpu-clocks` or `lium reset-gpu`: MIG is on for the GPU, so the API refused the change. | Nothing changed: the GPU is split into MIG instances, which this change does not support. |
| `operation_in_progress` | 3 | `lium gpu-clocks` or `lium reset-gpu`: another clocks change or reset is still running on the pod. | Wait for it to finish, then try again. |
| `no_move_target` | 3 | `lium move` (`Lium.move`): no free machine has the pod's GPUs, or `--to` names none or several of the 10 cheapest ones. The pod was not changed: keep it, it may hold the only copy of its files. | Do not repeat the move with `--yes`: it would accept the machine, price and backup of that moment. Run `lium move <pod>` without it, later or without `--to`, to see them, then decide again. If `--to` names several machines, give the full node ID. |
| `move_unavailable` | 3 | `lium move` (`Lium.move`, `Lium.move_targets`): the API does not support moves from the CLI or SDK. Keep the unchanged pod. It may hold the only copy of its files. | Move the pod on its page on lium.io. Bare metal has no Move there: write to support@lium.io. |
| `backup_gone` | 3 | `lium move` (`Lium.move`): the pod has no backup and `allow_empty` was not set, or the latest backup changed after the preview. The pod was not changed: keep it, it may hold the only copy of its files. | Do not repeat the move with `--yes`: it could accept a different backup. Run `lium move <pod>` without it to see the current backup, then decide again. Use `--empty` only if you accept losing files outside attached volumes when there is no backup. |
| `rent_outcome_unknown` | 3 | A rent (`lium up`, `Lium.rent`) got no answer, its resend was refused (401/403), and no pod shows up in the listing: the first request may still have rented a pod. | Do not re-run the rent yet: `lium ps` shows whether the pod exists; `lium rm <pod>` removes it. |
| `price_changed` (`lium move`) | 3 | The machine now costs over $0.01 per GPU-hour more than the price you agreed to when the move is checked. If it rises later, while the machine is being rented, the code can also be `conflict`. The pod was not changed: keep it, it may hold the only copy of its files. | Do not repeat the move with `--yes`: it would accept the new price and the backup of that moment. Run `lium move <pod>` without it to see both, then decide again. |
| `conflict` (`lium move`) | 3 | Something changed before the move was done: for example, the price rose while the machine was being rented, the machine is now Spot, or the pod is already being deleted. The message says what. | Do not repeat the move with `--yes`. Check `lium ps` for the pod's status and any replacement. If no move has started, run `lium move <pod>` without `--yes` to see the current price and backup, then decide again. |
| `rent_outcome_unknown` (`lium move`) | 3 | A move got no usable answer, was interrupted while waiting for it, an earlier move of the pod is not finished, or the new pod of a refused move could not be removed. It was sent once, and a new pod may be running. | Remove no pod and do not move it again. Send the old pod ID and any returned `data.id` and `data.request_id` to support@lium.io. |
| `already_moved` | 3 | `lium move` (`Lium.move`) found a previous move. Nothing was rented for this move. `data.id` is the new pod, `data.executor_id` its machine. | Keep the new pod and do not move again. `lium ps` shows its machine and price. |
| `move_interrupted` | 3 | Ctrl-C, a closed stdout or a full disk interrupted `lium move` or `Lium.move` after the API confirmed the move. The CLI names the new pod in the error message. With `--json`, read `data.id` and, when available, `data.request_id` (SDK: `pod_id` and `request_id`). | Do not repeat the move. Deletion of the old pod is already requested, so keep the new pod even during cleanup. It may still be starting. If the move used a backup, wait until `lium bk restore-logs <data.id>` shows the restore completed before using those files. If the restore fails, restore the backup again before it expires. |
| `cancelled` | 1 | `lium move --json`: the question was answered with no. Nothing was moved. | Stop. Before any later move, run `lium move <pod>` without `--yes` to see the current target, price and backup, and get fresh approval. |
| `lium_error` | 3 | Any other API failure. | Retry; `LIUM_DEBUG=1` prints the traceback on stderr. |
| `ssh_unavailable` | 4 | The pod has no SSH endpoint yet. | Wait for `lium ps` to show it RUNNING with an SSH command. |
| `ssh_connection_failed` | 4 | ssh could not connect to a RUNNING pod (`lium up`). Before the session `up` waits up to 60 s for the pod's SSH port to send an SSH banner: `data.ssh_port_answered` is `true` when it did, `false` when it never did (then ssh was tried once with `ConnectTimeout=15`), and absent when the wait was skipped because `ssh -G` shows a ProxyJump, ProxyCommand or other HostName (`data.ssh_wait.skipped` says which). When the wait ran, `data.ssh_wait` carries `host`, `port`, `attempts`, `wait_seconds` and, after a failed wait, `last_problem`; a skipped wait carries only `skipped`. The pod is left running. | Port answered: check `lium config get ssh.key_path` and `lium ssh-keys`. Port never answered: retry `lium ssh <huid>`, or `lium rm <huid>` and rent another node. |
| `ssh_failed` | 4 | `lium ssh`, or the SSH tunnel of `lium port-forward`: ssh itself failed (exit 255). After the banner wait, `data` carries `pod_id`, `pod_name` and `ssh_wait`, plus `ssh_port_answered` as for `ssh_connection_failed`. `lium ssh` skips the wait for the same ssh config routes and for a pod whose later of `created_at` / `updated_at` is more than 10 min old (`ssh_wait.skipped`). `lium up`: the ssh binary could not be run (no `data`). | Check the pod is RUNNING in `lium ps`, and `lium config get ssh.key_path` / `lium ssh-keys`. If `data.ssh_port_answered` is `false`, retry `lium ssh <huid>`, or `lium rm <huid>` and rent another node. |
| `ssh_wait_interrupted` | 1 | `lium up`: Ctrl-C while waiting for the pod's SSH banner. The pod is RUNNING, billing and named in `data.pod_id` / `data.pod_name`. | `lium ssh <huid>` to connect, or `lium rm <huid>`. |
| `copy_failed` | 1 | `lium cp`: the copy failed on a pod — rsync missing on either side, the one-off transfer key could not be authorised, or rsync exited non-zero; the message carries the pod's stderr. | Both pods need rsync (`apt-get install -y rsync`) and the source needs `flock` (util-linux); fix what the message names and re-run. |
| `ssh_host_key_unknown` | 4 | `lium cp`: the source pod's host key was never pinned under `~/.lium/known_hosts/`, so the destination pod cannot verify it; nothing was copied. | Connect to the source once with `lium ssh <huid>` (pins its key), or set `LIUM_SSH_INSECURE=1` to skip host key checks. |
| `ssh_host_key_changed` | 4 | The pod presented an ssh host key that differs from the one pinned under `~/.lium/known_hosts/` (`lium exec` on one pod; SDK callers of `Lium.exec`, `scp`, `download`). | Not a retry: if the pod was rebooted or re-templated and the new key is trusted, delete the file the message names and reconnect. |
| `unexpected_error` | 1 | Anything not classified above. | `LIUM_DEBUG=1` prints the traceback on stderr; report the issue. |

Commands add their own codes for the failures only they can have — for example
`ls` raises `unknown_gpu_type` (2: `--gpu` names nothing on the marketplace; `data.known_gpu_types` lists what is there;
a known type with no free node is still an empty list and exit 0);
`up` raises `node_selection_failed`, `template_failed`, `jupyter_install_failed`,
`unreadable_dockerfile`; `exec` raises `unreadable_script`; `rm` raises
`removal_failed`; `fund` raises `transfer_failed`, `netuid_not_accepted` (2: `--netuid` names a subnet whose alpha
Lium does not accept right now; `data` carries `netuid` and the `accepted` list) and `netuid_needs_alpha` (2: `--netuid`
without `--alpha`); `topup link`, `topup create`, `topup card` and `topup wait` with `--wait` raise `balance_unreadable` (3: the balance could not be read before the payment, so nothing was created or charged) and `credit_not_seen` (the balance did not rise in time; `data.charged` says whether money already left: 3 with `charged: null` (not known: a payment may be made and its credit on the way) after a payment page, an invoice or `topup wait` — keep waiting with `lium topup wait --above <data.balance_before>`; 6 with `charged: true` after `topup card` — the card was charged, do not run the charge again except with `data.idempotency_key` and the same amount within 24 h); `topup card` passes on the platform's own
`CARD_AUTHENTICATION_REQUIRED`, `CARD_AUTHENTICATION_NOT_COMPLETED`, `CARD_AUTHENTICATION_UNAVAILABLE`,
`CARD_AUTHENTICATION_EXPIRED`, `CARD_DECLINED`, `NO_SAVED_CARD`,
`NO_DEFAULT_CARD` and `WALLET_NOT_SUPPORTED` (a saved Link, Apple Pay or Google Pay wallet) (3: the
API refused the charge and the balance did not move; `data` carries `dashboard_url`, the bank's
`decline_code` and the `payment_intent_id`; a repeat needs a new key) — except a
`CARD_AUTHENTICATION_REQUIRED` that carries `data.next_action_url` (6: a 3-D Secure step-up, the
payment is still open; the cardholder confirms at `data.next_action_url` and the balance is credited
with no further call; `data` also carries `transaction_id`, `idempotency_key` and `amount_usd`, and
the hint is the exact `lium topup card … --idempotency-key <data.idempotency_key>` to repeat. Repeat
only with that key, never a new one: a new key opens a second payment on the card) — and raises `charge_outcome_unknown` (6: a timeout or
5xx after the charge was posted — it may have gone through; the message says to check `lium
balance` before trying again, `data.idempotency_key` is the key a repeat must carry with the
same amount within 24 h to get the
same charge back; after that, check `lium balance` before repeating) and `charge_pending` (6 too: a 202 `processing` with no `payment_intent_id` —
the outcome is not known, the charge may never have happened; a 202 with a `payment_intent_id`
is success, exit 0; `data` is the server's
answer, `status: processing`, the key and the amount included, and a repeat with the key and the
same amount within 24 h shows the charge's
status without making a second one); `init` raises `api_unreachable` (3, the
key passed with `--api-key` was not checked) and `empty_api_key` (2), and its `invalid_api_key` hint says
nothing was saved; `init` also raises `saved_key_rejected` (6: the saved key was rejected and no terminal
can finish a browser login; the key is left as it was, and the hint names `lium init --api-key <key>` and
`lium init --force --no-browser` then `lium init --session <ID>`). They follow the same envelope
and use the exit code of their family from the table above. Where re-running
the command would not be safe the hint says so: `jupyter_install_failed` from
`up` points at `lium update <pod> --jupyter` (the pod exists and bills), and
`transfer_failed` says to check the wallet and `lium balance` before funding
again (the transfer may have reached the chain), except after a definitive node refusal of `lium fund --gamma`,
whose hint says to fix the error and run the command again. `lium fund --gamma` raises `gamma_payment_landed` (1) when an earlier
payment whose answer was lost has since succeeded: nothing new is signed, and running it again pays again. It raises
`gamma_rest_not_spent` (1) when that earlier transaction was the separate spend of
the gamma a top-up left in the deposit and it failed or never landed: the top-up
paid and nothing new is signed; to credit any gamma still in the deposit, use Credit
the rest of my deposit in the gamma payment panel. Each of these two is reported
once; the next run pays a new amount. It raises `gamma_payment_unclear` (1) for a
record written by an older lium, which names no transaction and does not say whether
it was a top-up or that spend: the record is kept and every run stops, signing
nothing, until you have checked `lium balance` and deleted the record file the hint
names.

With `LIUM_DEBUG=1` every handled failure also prints its Python traceback to
stderr before the error (or the envelope), so "re-run with `LIUM_DEBUG=1`" gives
the detail the hints promise.

## Programmatic use

```bash
set -o pipefail
if ! out=$(LIUM_OUTPUT=json lium ps --format json 2>err.json); then
  err=$(tail -n 1 err.json)   # the envelope is the last line of stderr
  code=$(jq -r .error.code <<<"$err")
  hint=$(jq -r .error.hint <<<"$err")
  echo "lium failed: $code — $hint" >&2
  exit $(jq -r .error.exit_code <<<"$err")
fi
echo "$out" | jq '.[0].huid'
```

```python
import json, os, subprocess

proc = subprocess.run(
    ["lium", "ps", "--format", "json"],
    capture_output=True, text=True, env={**os.environ, "LIUM_OUTPUT": "json"},
)
if proc.returncode != 0:
    error = json.loads(proc.stderr.strip().splitlines()[-1])["error"]   # the envelope is the last line
    raise RuntimeError(f"{error['code']}: {error['message']} ({error['hint']})")
pods = json.loads(proc.stdout)
```
