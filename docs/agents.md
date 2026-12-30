# Lium for agents and scripts

One page for an LLM agent (or any unattended script) that has to rent a GPU pod, run work on it, collect the results and give the pod back, without a human at the keyboard. Everything here is a shell command plus `jq`, or the Python SDK; nothing needs a terminal. Check `lium <command> --help` for anything not covered here.

The rules of the road:

1. **Authenticate from the environment.** `LIUM_API_KEY` wins over `~/.lium/config.ini`. Never run `lium init` from an agent.
2. **Ask for JSON.** `--format json` on `ls`/`ps`, `--json` on `exec`/`describe`/`balance`: the result is on stdout and the exit code says whether it worked. On any of them a runtime error is one JSON object, the last line of stderr (`up` and `--wait` write progress above it, and `move` writes its preview there: `2>err; tail -n 1 err | jq .error.code`) (`LIUM_OUTPUT=json` switches that on for every renter command); `lium provider` prints its error envelope on stdout under `--json` or `LIUM_OUTPUT=json` (§7). A usage error is click's plain text with exit 2 (§2).
3. **Never let a command wait for a human.** Pass `--yes` to anything that would confirm (`up`, `rm`, `move`, `reset-gpu`). `move --yes` takes only the full pod ID, because a name, HUID or row number can match another pod once yours is gone. `reboot` and `gpu-clocks` never ask.
4. **Always give a pod a lifetime** (`--ttl`) and always remove it when finished, including on failure. One exception, also in a `finally` or `trap`: when `lium move` fails, remove no pod and do not repeat the move (§2). After a refusal (such as `move_unavailable`) or `rent_outcome_unknown` the old pod may hold the only copy of the files. After `move_interrupted` deletion of the old pod is already requested: keep the pod in `data.id`, because the old pod's backup, if it had one, is still to be restored there.

## 0. Start from nothing

A new agent with no account gets one, funds it and rents in one script; only the payment itself can need a person (a card form, a 3-D Secure check, or a wallet send).

```bash
lium signup --no-email --billing-key --json > signup.json            # account, rent key, billing-only key, SSH key: ~1 s
# or with an e-mail (password generated): lium signup --email "$EMAIL" --billing-key --json
lium topup link -a 10 --wait 900 --json 2>handoff.json > paid.json    # handoff.json holds the Stripe page for a person; exits when credited
# or, from a wallet: lium topup create -a 10 -c USDC -n base --wait 900 --json 2>invoice.json
lium up --gpu RTX4090 --ttl 30m --yes --json | jq -r .pod.huid        # cheapest matching node, returns when SSH answers
```

`--no-email` makes the account in one request with no e-mail, password or verification; its only login is the `fingerprint` in the output (kept as `[account] fingerprint`, shown once, no recovery), and a network gets a few of these a day. `signup --json` returns `api_key` (read, rent, manage: never moves money) and, with `--billing-key`, `billing_api_key`, a key that holds only the `billing` scope: it opens payment pages and invoices, charges a saved card, transfers credit and reads the balance, and reaches no pods. Both are saved in `~/.lium/config.ini`; `LIUM_BILLING_API_KEY` overrides the saved one. The verification e-mail does not gate renting.

`topup link` makes a Stripe Checkout page and charges nothing; `--wait SECONDS` prints the page on stderr at once (one JSON line, `"event": "handoff"`) and exits 0 when the balance rises, with `seconds_to_credit`, or 3 with `credit_not_seen` when the time runs out (`lium topup wait --above <balance_before>` resumes). The card is not saved. `topup create --wait` does the same for a crypto invoice, and `topup card --wait` for a card a person saved with **Add card** on the Billing page (charged the amount plus a 3% fee). A saved wallet (Link, Apple Pay, Google Pay) is refused with 402 `WALLET_NOT_SUPPORTED` before anything is charged; pass `--card <pm_id>` of a plain saved card.

`lium transfer <email|user-id> <USD> --yes --json` (SDK `Lium.transfer_credits(to, amount, description=None, idempotency_key=None)`) sends part of the balance to another account with the same billing key and prints `{"sender_balance", "transfer_id", "idempotency_key", "to", "amount"}`; it fails with `self_transfer`, `insufficient_balance`, `recipient_unavailable` (no account with that e-mail or id, or a deleted or blocked one) (exit 3) or `missing_scope` (exit 6). The amount is rounded to the cent (half up, as the API does) before it is confirmed, sent and printed. A lost or unrecorded answer (timeout, 5xx, Ctrl-C while waiting, or the server's `idempotency_outcome_unknown` / `idempotency_in_progress` / `idempotency_key_reused` on a repeat) is `transfer_outcome_unknown`, exit 6, with `data.idempotency_key`: the transfer may have happened. `lium balance` and `lium billing history` cannot tell (they may read another account's key, and list no transfers): check transfer history on the Billing page of the account that owns the billing key, and if it is not there, contact support with `data.idempotency_key`. Do not run it again, with that key or a new one: a late commit can still land.

The balance a `--wait` watches is read with the same key that pays, so both are one account. Under a workspace (`-w`, `LIUM_WORKSPACE`, `lium workspaces use`) the workspace's key pays and the personal billing key is not used; the saved billing key is used only next to the rent key it was minted with (not with an exported `LIUM_API_KEY`, nor after `lium init` or `config set api.api_key` replaced the rent key) — otherwise export `LIUM_BILLING_API_KEY`, the one override. A `--wait` that cannot read the balance first creates nothing (`balance_unreadable`, exit 3); a timeout is `credit_not_seen`, exit 3 after a page or invoice (`data.charged: null`, not known: keep waiting) and exit 6 after a card charge (`data.charged: true`: the card was charged; repeat `topup card` only with `data.idempotency_key`, which returns the same charge — `wait_for_credit_or_fail` in `lium/cli/topup/command.py`).

Renting needs a balance of more than 15 minutes of the node's price plus 15 minutes of each open pod (`insufficient_balance`, exit 6, otherwise); some older accounts need more. Who rents decides the exemption from this pod-cost reserve: admins, and a validator renting a node on its own validator, are exempt. Who pays must have a balance above zero, except the Lium validator paying from its own account.

## 1. Authentication

```bash
export LIUM_API_KEY="..."          # from the Lium dashboard; takes precedence over the config file
lium balance --json                # cheapest possible "am I authenticated" check
```

SSH: the CLI and SDK use `LIUM_SSH_KEY_PATH` if set, else `[ssh] key_path` in `~/.lium/config.ini`, else the first of `~/.ssh/id_ed25519`, `~/.ssh/id_rsa`, `~/.ssh/id_ecdsa` that exists (`lium whoami` prints the one in use); `lium up` registers its public key on the account on first use. Generate one first on a fresh machine:

```bash
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/id_ed25519
```

## 2. Reading results and errors

Success: the JSON result is on **stdout**, exit code 0.

Failure on a renter command that takes `--json` (`up`, `exec`, `describe`, `balance`, `request`, `whoami`, `audit`, `cp`, `init`; `fund`, `gpu-clocks`, `move`, `reset-gpu`, `signup`, `topup currencies`, `topup create`, `topup link`, `topup wait`, `topup card`, `transfer`, `keys create`, `keys list`, `keys show`, `keys scopes`, `keys budget`, `workspaces list` and `workspaces members` too): stdout is empty, the error is one JSON object on **stderr**, the exit code is non-zero. `up` first writes its progress lines to stderr. Under `--wait` (`topup link`, `topup create`, `topup card`) stderr may first carry the progress line (`"event": "handoff"`, `"invoice_created"` or `"charged"`, once the page, invoice or charge exists). `move` first writes the machine, prices and backup to stderr. The error object is always the **last line**: parse the last line of stderr, not the whole stream. If Ctrl-C lands while `move` prints its result (`move_interrupted`), stdout may already hold some or all of it: go by the exit code and that last line. After a card charge that timed out (`credit_not_seen`, exit 6, `data.charged: true`) the card was charged: do not run the charge again, keep waiting with `lium topup wait --above <data.balance_before>`. A repeat of `topup card` must carry that last line's `data.idempotency_key` and the same amount (`data.amount_usd`) within 24 h; the same key with a different amount is a new charge:

```json
{"ok": false, "error": {"code": "pod_not_found", "message": "No pods match targets: train-1", "hint": "Run 'lium ps' to list pods; a name, huid, id or 1-based index is accepted", "exit_code": 5}}
```

All four keys are always there: `error.hint` is the next command or option to try, `error.exit_code` repeats the process exit code. The codes and hints are listed in [docs/exit-codes.md](exit-codes.md).

`topup card` that answers `CARD_AUTHENTICATION_REQUIRED` with `data.next_action_url` (exit 6) is a 3-D Secure step-up, not a refusal: the payment is open. Hand `data.next_action_url` to the cardholder; the balance is credited once they confirm, with no further call. To check on it, run `error.hint`'s command, which repeats with the same `data.idempotency_key` and amount; never repeat with a new key or without one, which opens a second payment. In the SDK the same fields are on `LiumCardTopUpError` (`next_action_url`, `transaction_id`, `idempotency_key`, `is_step_up`).

A usage error on any command — an unknown option, a missing argument — is click's plain-text `Usage: … Error: No such option '--bogus'` on stderr with exit 2, not the envelope: read exit 2 with non-JSON stderr as "fix the invocation".

Failure on `ls --format json` / `ps --format json`: the same envelope on **stderr**, stdout empty — `lium ps no-such-pod --format json` exits 5 with `{"ok": false, "error": {"code": "pod_not_found", …}}` on stderr. `LIUM_OUTPUT=json` in the environment turns the envelope on for every renter command's failures, flag or no flag; success output stays JSON only where `--format json`/`--json` asks for it. `lium provider` is the exception: there `LIUM_OUTPUT=json` acts like `--json`, success output is JSON too and the error envelope is on stdout (§7). For `lium move`, `LIUM_OUTPUT=json` also selects JSON on success; failures go to stderr.

Exit codes:

| Code | Meaning | Typical reaction |
|---|---|---|
| 0 | success | continue |
| 1 | unclassified failure | inspect `error.message`, usually retry once, but never `lium move` |
| 2 | bad arguments or configuration | fix the invocation; do not retry as-is |
| 3 | the API refused or failed | back off and retry a few times, but never `lium move` (see below) |
| 4 | SSH could not connect | pod still booting: wait and retry |
| 5 | pod not found | re-list with `lium ps` |
| 6 | permission denied | stop; `lium balance --json` |

**Never let a script repeat `lium move`**, whatever the exit code or hint. With `--yes` each run accepts the machine, price and backup of that moment: after `backup_gone`, `price_changed`, `conflict` or `rate_limited`, a second run can accept an older backup or a higher price and delete the old pod.

- After `rent_outcome_unknown`, do not move again. Send the old pod's ID and any returned `data.id` and `data.request_id` to support@lium.io.
- After `already_moved`, do not move again. Keep the pod in `data.id` and check its machine (`data.executor_id`) and restore status.
- After `move_interrupted`, do not move again. Wait for the pod in `data.id` to run. If the move used a backup, check `lium bk restore-logs <data.id>` for completion before using those files. If no logs appear for a workspace pod, ask the billing owner to check the new pod's Backups tab in the original workspace.
- Before writing to an attached volume, run `lium describe <old pod ID> --json` until `last_event.to_status` is `DELETED` and `last_event.reason` is `user_initiated`. If history is unavailable (including `pod_not_found`), check with an account-wide read key in the original workspace or ask support before writing. Always ask support first for `undeploy_failed` or bare metal (a whole server without a container). If the new pod writes at startup, confirm the old workload has stopped before moving.
- For cluster members, open the cluster on lium.io instead of using `lium move`. If the pod stopped for low balance, top up and reboot it during the disk grace period if the node still has enough free GPUs. Files on its local volume are kept, its other local files are gone. If a reboot failed but the node and its container runtime are up, choose **Reboot** for the pod. Otherwise, use **Replace node** if available on the cluster bar.
- After a `conflict` on a standalone pod, check `lium ps` or lium.io for the old pod's status and any replacement. If the preview or move returns `move_unavailable`, use the pod's page on lium.io. For bare metal, write to support@lium.io.
- After another refusal, look again before you decide. While the pod can be moved, `LIUM_NONINTERACTIVE=1 lium move <pod> --json` without `--yes` shows the current machine, price and backup on stderr, moves nothing and exits 2 (`confirmation_required`). Move again only after a new approval. Price and backup can change once more before the next run. To pin what was approved, use `Lium.move(pod, executor_id=…, expected_price_per_gpu_hour=…, expected_backup_id=…, expected_tier=…)` with the values of `Lium.move_targets(pod)`, including the backup ID even when it is `None`. The SDK refuses a change at its next check and the API refuses a price more than $0.01 per GPU-hour above the approved one.

Pattern in a script:

```bash
set -o pipefail
if ! out=$(lium exec "$POD" --json "nvidia-smi -L" 2>err.json); then
  if [ -n "$out" ]; then
    # the remote command failed: the envelope is on stdout, err.json is empty
    jq -r '.results[] | "\(.pod): exit \(.exit_code): \(.stderr)"' <<<"$out"
  else
    # the CLI itself failed (no such pod, the API refused): stdout is empty, the error is in err.json
    code=$(tail -n 1 err.json | jq -r .error.code)
  fi
  ...
fi
```

`lium exec --json` exits non-zero in two ways. When the remote command fails, the exit code is the remote one and the
`{"ok": false, "results": […]}` envelope is on **stdout** (`results[]` carries the remote `exit_code`, `stdout` and
`stderr`); stderr is empty. When the CLI could not run it at all — pod not found, the API refused — stdout is empty and the
`{"ok": false, "error": …}` envelope is on **stderr**. Check `$out` first.

## 3. The lifecycle, end to end

### Pick a node

```bash
lium ls --gpu H100 --count 1 --format json | jq -r '.[0].id'
```

`ls` output is sorted cheapest $/GPU·h first, unpriced nodes last (the same order as the table; `--sort` picks another key), so `.[0]` is the cheapest matching node and `is_pareto: true` marks the nodes the table stars; each entry carries `id`, `huid`, `gpu_type`, `gpu_count`, `price_per_hour`, `vram_gb`, `disk_gb`, `max_cuda_version`, `country`. Index numbers (`1`, `2`) refer to the *last* `lium ls` run in this shell's config directory; a fresh agent should use the `id` (two nodes can share a `huid`). `--count N` lists only nodes with exactly N GPUs free: when there are none, stdout is `[]` and stderr carries a ready `lium up <id> -c N` line for each larger node that rents N. `lium up --gpu H100 -c 1` picks from both kinds itself.

### Rent it

`lium up --json` prints the ready pod as one JSON document on stdout, `{"pod": {…}}` with the keys of one `lium ps --format json` row (plus `termination_time` when `--ttl`, `--until` or `--budget` set one, and `gpu_verification` with `--verify-gpus`), and returns instead of opening a shell; progress lines go to stderr:

```bash
RENT=$(lium up "$NODE" -c 1 --ttl 4h --yes --json)
POD_ID=$(jq -er '.pod.id' <<<"$RENT")
POD=$(jq -r '.pod.huid' <<<"$RENT")
```

Without `-c` the rent takes, and bills, every GPU free on the node. `--yes` skips the price confirmation (behind a pipe it cannot be asked, and `up` fails with `confirmation_required` before renting), `--json` implies `--no-ssh`, `--ttl` is the safety net. `up` waits until SSH is reachable before printing. When `up` fails after the rent landed (`pod_not_ready`, `api_timeout`, …), the envelope's `data.pod_id` / `data.pod_name` name the pod that bills: `lium ps <pod_name>` shows when it is RUNNING, `lium rm` removes it, do not run `up` again. Check the GPU count yourself before spending on the job:

```bash
lium exec "$POD" --json "nvidia-smi -L | wc -l"    # must equal gpu_count from `lium ps --format json`
```

In Python, remove the pod in a `finally:` so it goes even when your code raises:

```python
from lium.sdk import Lium
lium = Lium()
created = lium.up(executor_id=node_id, name=name)
try:
    pod = lium.wait_ready(created, timeout=600)          # PodInfo once RUNNING with SSH details
    print(lium.exec(pod, command="nvidia-smi -L")["stdout"])
finally:
    for p in lium.ps():                                   # remove it even if wait_ready timed out
        if p.id == created["id"]:
            lium.down(p)
```

`lium.exec` keeps at most `max_output_bytes` (default 64 MiB) bytes of output, stdout and stderr together; past that it closes the channel and raises `OutputLimitExceeded` (`lium exec --max-output-bytes N` sets it from the CLI). It bounds output bytes, not memory: peak memory is about twice the limit for ASCII output, raw bytes plus decoded text, and more when emoji or similar characters widen the text. Send large output to a file on the pod.

### Run work

Foreground, with the output back as JSON:

```bash
lium exec "$POD" --json "python -c 'import torch; print(torch.cuda.device_count())'"
```

Background, so a long training run survives the end of the SSH session — `exec` blocks until the remote command exits and prints its output then, so start the job detached and poll its log:

```bash
PID=$(lium exec "$POD" --json "mkdir -p /root/logs; nohup setsid bash -lc 'cd /root/project && python train.py' > /root/logs/train.log 2>&1 < /dev/null & echo \$!" | jq -r '.results[0].stdout' | tr -d '[:space:]')
```

The `setsid`, the `< /dev/null` and the redirection all matter: without them the process is tied to the SSH session and dies when `exec` returns. The `;` after `mkdir` matters too: with `&&` the `&` would background the whole `mkdir … && nohup …` list as a subshell, and `$!` would be that subshell's PID, not the job's. Capture through `--json`: without it `exec` prints `Executing on <pod>` on stdout before the remote output, so a plain capture holds two lines, not a PID; the JSON envelope's `.results[0].stdout` is the remote stdout alone.

Poll it (`tail -f` would never return — `exec` reads the output after the command exits):

```bash
lium exec "$POD" --json "kill -0 $PID && echo running || echo done; tail -n 20 /root/logs/train.log"
```

### Watch the GPUs

```bash
lium exec "$POD" --json "nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits"
```

A pod that shows 0 % utilisation for several minutes after the job started is usually loading data from the wrong place (see gotchas) or has crashed: read the log before deciding.

### Move data

```bash
lium rsync "$POD" ./data /root/data                              # mirrors rsync -avz
lium scp "$POD" /root/out/model.safetensors ./out -d             # one file per call; -d/--download pulls from the pod
lium exec "$POD" --json "tar czf /root/out.tgz -C /root out" >/dev/null && lium scp "$POD" /root/out.tgz . -d   # a directory: pack it first
```

`lium rsync` uploads only (`TARGETS LOCAL_PATH [REMOTE_PATH]`) and installs `rsync` on the pod when it is missing (`apt-get install -y rsync`, so the first run on a minimal image takes longer). A failed `rsync` is simply re-run. `lium scp -d` downloads one file per call — a results directory is packed on the pod first, as above.

### Remove the pod

```bash
lium rm --id "$POD_ID" --yes
```

Use the full ID with `--id` so cleanup never matches a pod by name. Install this trap after renting:

```bash
trap 'lium rm --id "$POD_ID" --yes >/dev/null 2>&1 || true' EXIT
```

**Before `lium move`, run `trap - EXIT`** to disable cleanup. On failure, leave it off and follow §2. On success, set `POD_ID` to `.id` and `POD` to `.huid` from the `lium move --json` response. Reinstall the trap only after confirming the replacement is running and any restore has completed (`lium bk restore-logs "$POD_ID"`).

Tell us how the node went in the same call, when it was bad or good — it is recorded and reaches Lium support, and never blocks the removal:

```bash
lium rm --id "$POD_ID" --yes --rating 2 --feedback "disk throughput ~50 MB/s, training stalled"
```

From Python: `Lium().down(pod, rating=2, feedback="...")`. Over the API: send the feedback object (`{"rating": 1-5, "feedback_text": "...", "reason": "..."}`) as the body of `DELETE /pods/{id}`. Use `POST /pods/{id}/feedback` to leave feedback without removing the pod.

`lium rm --all --yes` removes every pod on the account; do not use it from a shared account.

## 4. Pod gotchas

- **Know which disk persists.** On the standard templates the pod's volume is mounted at `/root` — that is what `lium bk` backs up and what encryption covers (only an attached Volume, `--volume`, outlives `lium rm`); `/workspace` and `/tmp` are plain container filesystem and are gone with the pod. Keep the project, the venv, weights, datasets, checkpoints and the Hugging Face cache on the volume (the same rule as the README and "First hour" pages); use `/workspace` only for scratch you can re-download.
- **Point Hugging Face at the volume before the first download:** `mkdir -p /root/hf && export HF_HOME=/root/hf` (and `HF_HUB_ENABLE_HF_TRANSFER=1` after `pip install hf_transfer`).
- **PEP 668 on Ubuntu 24.04 images:** a bare `pip install` fails with "externally managed environment". Use `python -m venv /root/venv && . /root/venv/bin/activate`, or `export PIP_BREAK_SYSTEM_PACKAGES=1`.
- **Blackwell needs a recent PyTorch build.** B200, B300, RTX PRO 6000 and RTX 5090 are not supported by wheels built for CUDA ≤ 12.4; install a cu128 or cu130 wheel (`pip install torch --index-url https://download.pytorch.org/whl/cu130`). A template built on cu126 on a Blackwell executor produces "no kernel image is available" at the first CUDA call.
- **FlashAttention-3 is Hopper-only** (H100/H200). On Blackwell use FlashAttention-4 or PyTorch's SDPA (`torch.nn.attention.sdpa_kernel`).
- **Background processes must be detached:** `nohup setsid <cmd> > log 2>&1 < /dev/null &`. A plain `nohup cmd &` through `lium exec` can die with the session.
- **Minimal images lack tools** scripts assume: `apt-get update && apt-get install -y rsync ffmpeg git`.
- **Set `--ttl` on every `up`.** Billing runs until the pod is removed, whether or not the job is alive.
- **Executor vs. template CUDA:** `lium ls --format json` reports `max_cuda_version` per node; choose a template whose CUDA build does not exceed it.
- **Partly rented nodes:** `lium ls --format json` reports `gpu_count` (the node's GPUs) and `available_gpu_count` (free now, `null` when the server does not say). Rent at most `available_gpu_count` GPUs; a larger `-c` is refused with `gpu_count_invalid`. Rent at least `min_gpu_count_ssh_only` (or `min_gpu_count` with `--jupyter`); a smaller `-c` on a named node is refused before the prompt, and the count is never raised for you. `whole_host_only` / `whole_host_only_ssh_only` say whether the node rents only all its free GPUs (`null`: unknown).

## 5. Discovering the shapes

`lium ps --format json` / `lium ls --format json` return the table-equivalent objects shown above, and `lium describe <pod> --json` returns the full pod manifest. The other `--json` commands of §2:

- `lium cp <src-pod>:<path> <dst-pod>:<path> --json` returns one object: `ok`, `source` and `destination` (each `{"pod": <huid>, "path": …}`) and rsync's `exit_code`.
- `lium init --api-key <key> --json` returns one object: `ok`, `api_key_source` (the same value `whoami --json` prints), `saved_from`, `env_key`, `active_workspace`, `config_path`, `ssh_key_path`; `--json` needs `--api-key` or an exported `LIUM_API_KEY`, the browser flows print for a person (rule 1: export the key instead when you can).
- `lium init` without a terminal next to a saved key the API rejects (401, or a 403 saying the key's workspace is gone or its creator left it: expired or revoked) opens no browser and exits 6 with `error.code` `saved_key_rejected`; the key is left in place. Recover with `lium init --api-key <key>`, or `lium init --force --no-browser` then `lium init --session <ID>` once a person approves the URL; the old key stays until that session is approved. Any other 403 keeps the key with a warning and exits 0.
- `lium keys create <name> --json` returns the new key as the server sends it (the secret under `key`, printed this once) plus `workspace_name`; needs `lium workspaces login` first. Without `--scope` the key gets `read`, `rent` and `manage` — never `billing`, the money-moving scope, which is added only by `--scope billing` (a warning line goes to stderr once the key is minted, so a refused create leaves only the error envelope there). `--scope billing` may be given alone (a key that reaches only the money routes) or next to `read`, `rent` and `manage` (one key that rents and pays; needs a newer Lium server, an older one answers 422 and makes no key). `--daily-budget USD` / `--monthly-budget USD` / `--max-budget USD` cap what the key's pods may be billed per UTC day / per UTC month / over the key's lifetime (time already used can go over it), `--pod-visibility own|account` says whether the key sees only the pods it rented or every pod of the account (not passed: the field is not sent and the server's default decides). Budgets are at least $1 in whole cents and keep daily ≤ monthly ≤ max (exit 2 otherwise). `--scope billing` and its money-route rule (card payments, credit transfers and crypto payments through the API need a key holding `billing`), budgets and visibility need a server with per-key budgets (lium.io's `POST /keys` grants `billing` to a signed-in session; `lium signup --billing-key` uses that). On an older server a `create` that asks for a budget or visibility is `invalid_arguments` (exit 2) — a budget before minting when the server has no `GET /keys/scopes`, otherwise after it (visibility is judged on the echo alone), with the uncapped key revoked and `data.unrecorded` naming the fields — unless `--allow-unbudgeted` is passed, which keeps the key and puts a warning on stderr. On an account with two-factor authentication on, a server that requires it asks for a 2FA code before minting: pass `--totp-code-stdin` and send the code as one line on stdin (an authenticator or recovery code, not the one the session signed in with; stdin is read and the code sent only when the server asks). Without it and without a terminal, `create` is `second_factor_required` (exit 2) with the server's words, and nothing is minted; a refused code is the same error. `lium signup --billing-key` asks the same way, and the SDK raises `LiumSecondFactorRequired` from `api_keys.create`, which takes `totp_code=`. Every command that needs a 2FA code (`lium signup`, `lium workspaces login`, `lium keys create`, `lium provider portal login`, `lium provider config set-email`) reads it the same way: a hidden prompt on a terminal, or `--totp-code-stdin` with one stdin line per code in the order the server asks (after the password line when `--password-stdin` reads one); none takes the code as an argument value.
- `lium keys list --json` returns a list of the workspace's key rows (`id`, `name`, `scopes`, `created_at`, `last_used`, and — `null` from a server without per-key budgets — `daily_budget_usd`, `monthly_budget_usd`, `max_budget_usd`, `spent_today_usd`, `spent_month_usd`, `spent_total_usd`, `pod_visibility`, `pods_count`) without the key material; needs `lium workspaces login` first.
- `lium keys show <name|id> --json` returns one key's row (with `pods_count`, the active pods the key created) plus `can_do`: one `<scope>: <line>` per line of the server's `can` list for each scope the key holds (`GET /keys/scopes`; the scope name alone on an older server), `refusals`: the server's `GET /keys/{id}/refusals` rows newest first (each names the `window` hit, the `route`, the `amount_usd` asked; `null` from a server without the ledger) and `refusals_today`, how many fell on the current UTC day. `lium keys scopes --json` returns the server's body whole: `scopes` as `{"scope", "title", "description", "can", "route_families", "default"}`, `pod_visibility` as `{"value", "description", "default"}`, and `money_routes` (older servers answer `not_found`). `lium keys budget <name|id> --json` (`--daily-budget USD`, `--monthly-budget USD`, `--max-budget USD`, `--no-daily-budget`, `--no-monthly-budget`, `--no-max-budget`) returns the key's row after `PATCH /keys/{id}`; naming nothing, setting and clearing the same budget, or a wider window below a narrower one, is `invalid_arguments` (exit 2) before any request; a window not named keeps the key's current budget and counts in that order too (`--monthly-budget 5` on a key with a $20 daily budget is refused after the key is read, before the `PATCH`); a server without the route is `not_found` (exit 3), a window it did not record `invalid_arguments` (exit 2, `data.unrecorded`). `lium ps --key <name|id> --format json` and `lium billing history --key <name|id> --format json` keep the rows stamped with that `api_key_id`; on a server that stamps none the lists are the whole account's and one stderr line says the server cannot filter by key — the statement's body says it too, `"api_key_filter": {"api_key_id": "…", "applied": false}`.
- `lium ps --key <name|id> --format json` lists only the pods rented through that key (each row then carries `api_key_id` / `api_key_name`); `lium billing history [--key <name|id>] [--from YYYY-MM-DD] [--to YYYY-MM-DD] --format json` prints the ledger statement, `{"start_day", "end_day", "total", "pods": [...]}`, each pod with its `total`, `billed_seconds` and `days` (one entry per ledger row, oldest first; a UTC day can have more than one); with `--key` also `api_key_filter` (`{"api_key_id", "applied"}` — `applied: false` means the server could not filter and the figures are the whole account's). A key name needs `lium workspaces login`; an id does not. A request refused by the key's budget — a rent (`up`), a pod's schedule change (`rm --in/--at`), a top-up (`fund`, `topup create`, `topup card`) — fails alike with the server's code `API_KEY_BUDGET_EXCEEDED` (exit 6; the message names the window hit — daily, monthly or lifetime; `data.window` is `daily` / `monthly` / `max`, with `data.budget_usd`, `data.spent_usd`, `data.api_key_id`), a route the key's scopes do not cover with `missing_scope` (exit 6, `data.scope`).
- `lium workspaces list --json` returns a list of `{"id", "name", "role", "billing_owner_user_id", "pending_billing_owner_user_id", "is_personal", "created_at"}`: the key's own workspace, or every one you belong to with a session.
- `lium workspaces members [<workspace>] --json` returns a list of `{"user_id", "name", "email", "role", "is_billing_owner", "joined_at"}`.

## 6. A complete run

```bash
#!/usr/bin/env bash
set -euo pipefail

NODE=$(lium ls --gpu H100 --count 1 --format json | jq -r '.[0].id')
RENT=$(lium up "$NODE" -c 1 --ttl 4h --yes --json)
POD_ID=$(jq -er '.pod.id' <<<"$RENT")
trap 'lium rm --id "$POD_ID" --yes >/dev/null 2>&1 || true' EXIT
POD=$(jq -r '.pod.huid' <<<"$RENT")

lium rsync "$POD" ./project /root/project
lium exec "$POD" --json "cd /root/project && python -m venv .venv && . .venv/bin/activate && pip install -q -r requirements.txt" >/dev/null
lium exec "$POD" --json "cd /root/project && . .venv/bin/activate && python train.py --epochs 1"
lium exec "$POD" --json "tar czf /root/out.tgz -C /root/project out" >/dev/null
lium scp "$POD" /root/out.tgz ./out.tgz -d
```

The same run in one SDK call, bounded by an approximate budget and a deadline. `run_job` schedules the pod's removal
server-side for the earlier of the two right after the rent, deletes the pod and waits until it is gone before it
returns, and never raises for the job's outcome:

```python
from lium.sdk import Lium

r = Lium().run_job(
    command="cd /root && python train.py --epochs 1",
    gpu_type="H100", max_cost_usd=5, deadline_s=1800,
    inputs={"train.py": "/root/train.py"}, outputs={"/root/out.tgz": "out.tgz"},
)
print(r.to_dict())  # status, exit_code, outputs, missing_outputs, cleanup, cost_usd, estimated_cost_usd
```

`status` is `succeeded`, `failed`, `timed_out`, `budget_exhausted`, `rent_failed`, `boot_failed` or `error`;
`cleanup` is `removed` once the pod is confirmed gone from the pod list, `scheduled` when that was not confirmed and the
acknowledged server-side removal at `removal_scheduled_at` stands, or `unknown` when neither was confirmed, or when a rent
whose answer was lost may still have created a pod named `name`. `cost_usd` is read from the billing statement only after a confirmed removal.
Otherwise use `estimated_cost_usd` when available.

If a rent result is unknown, check `lium ps` before trying again. A pod may be billing. Two callers can use
the same name. A job leaves the original server-side timer in place and never deletes a pod by name.
For your own automation, call `client.rent(gpu_type="H100", confirmed_only=True)` to require a pod ID
from the rental response or its replay. New rentals from `@lium.machine` also use this check.

If you interrupt a job before it receives a pod ID, check `lium ps`. The job sends a termination timer
with the rent request: the deadline rounded up to whole hours, at most 720, or your `termination_hours` if
smaller. The server counts it from boot.
Once the server acknowledges a more precise schedule, that schedule survives caller exit.

Captured stdout and stderr keep their last `output_tail_bytes` (16 MiB) each, and an output
file past `max_download_bytes` (10 GiB) is refused into `missing_outputs`; every transfer is cut at the time left.

From the shell, `lium job run` makes the same call. Its exit code follows the job: 0 on success, the command's own
code when it failed, 124 when the budget or deadline stopped it, and 1 otherwise:

```bash
lium job run "cd /root && python train.py --epochs 1" --gpu H100 --budget 5 --deadline 30m \
  --input train.py:/root/train.py --output /root/out.tgz:out.tgz --format json
```

The budget estimates compute spend from the initial hourly price. Scheduled removal is processed periodically, so
actual charges can exceed it. A budgeted API key also requests removal on a billing pass; neither mechanism provides
an exact dollar ceiling. To bound spend server-side even when the client dies, run the job under its own API key with
a lifetime budget: past the budget the server deletes the key's pods (on its next billing pass, every 5 minutes) and
refuses further rents through the key:

```bash
lium keys create job-train --scope read --scope rent --max-budget 5   # prints the key once
LIUM_API_KEY=<that key> lium job run "python train.py" --gpu H100 --budget 5 --deadline 1h
```

## 7. Provider nodes (`lium provider`)

`lium provider … --json`, or `LIUM_OUTPUT=json` in the environment, prints one envelope per command on stdout: `{"ok": true, "data": …}`, or on failure `{"ok": false, "error": {"code", "legacy_code", "message", "hint", "exit_code", "context", "data"?}}`. `code` is namespaced snake_case (`auth.expired`, `input.arg_invalid`, `portal.not_found`, `ssh.unreachable`, …) and never holds a space; `legacy_code` is the UPPER_CASE code older scripts matched (`PORTAL_NOT_FOUND`), and `null` on a code that never had one (`node.blocked.*`, `input.interrupted`). `data` carries the error's details when there are any. `legacy_code` and `context` are on every provider error, `node.blocked.*` included: `context` holds the same details as `data`, is `{}` when there are none, and is kept for older readers, so read `data`. The provider commands keep their own exit statuses: 1 input, 2 auth, 3 portal, 5 ssh, 6 config, 7 token-cache contention, 10 for a blocked node, and 130 (`input.interrupted`) for Ctrl-C on `node status` under `--until-clear` or when no person is at the terminal (`LIUM_NONINTERACTIVE=1`, or stdin is not a terminal); Ctrl-C on plain `--watch` in a terminal exits 0. These numbers are today's: a shared exit table for every command is coming in [docs/exit-codes.md](exit-codes.md) and may move them, so until it lands match on `code` and on the `exit_code` the envelope reports.

What keeps a node off the listing or out of idle pay is in `lium provider --json node get <id>` under `data.blocking_reasons`, one entry per reason: `kind` (`idle_pay`, `availability`, `last_error`, `advisory`), `code`, `gating`, `message`, `measured`, `required`, `fix`, `fix_command`, `verify_command`, `requires` (`sudo`, `reboot`, `no_rentals`) and `docs_url`, as the portal sends them. `availability` and `last_error` reasons block renting whatever their `gating`. For `idle_pay`, `gating: true` blocks and `gating: false` only says the node earns no idle pay and needs no action. An `advisory` (e.g. `SYSBOX_OUTDATED`) never blocks: it is not counted as blocked, does not trip `--fail-on-blocked`, and its fix is optional (follow its `requires`). From a portal that sends no `gating`, the CLI decides from the code and marks the entry `"gating_source": "cli_legacy_fallback"`.

```bash
# exit 10 while anything blocks; the envelope's error.code is node.blocked.<first reason's code>
lium provider node get "$NODE" --json --fail-on-blocked
# after a fix: one JSON object per refresh, exit 0 once clear, 10 when 30 minutes pass first, 130 on Ctrl-C
lium provider node status "$NODE" --json --watch --until-clear --timeout 1800
# plain --watch with --fail-on-blocked: exit 10 at the first refresh that finds the node blocked
lium provider node status "$NODE" --json --watch --fail-on-blocked
```

`--fail-on-blocked` and `--until-clear` never exit 0 unless every source was read: when the node record or the idle-pay overview does not come back and nothing else blocks, they exit 10 with `node.blocked` and a message that says nothing shows the node clear.

A reason whose `requires` lists `reboot` (or a fix that needs `sudo` on a host you do not control) is a step for a person: stop and hand it over.

`no_rentals` means the fix stops every pod on the host: pause new rentals first (the portal's Pause New Rentals, or the provider CLI's pause command, coming with the next CLI release), wait until no rental runs, apply the fix, then resume rentals. An agent that cannot pause the node hands the step over.

`requires_unknown: true` means stop and hand over to a person; do not act. The CLI sets it on a reason whose needs nobody has listed: one it built itself (a node marked `"blocking_reasons_source": "cli_fallback"`), a reachability or last-error reason the portal sent with an empty `requires`, or any reason sent without `requires`. The text panel prints it as `Requires: unknown — hand this step to a person` above the fix.

## See also

- "First hour on a Lium pod" in `docs/getting-started.rst`
- `docs/reference.md` – full command list, settings and SDK guide
