# Lium CLI and SDK reference

Every command, option and setting. To get started, read the [README](../README.md).

## CLI Reference

The `lium` CLI exposes the full pod lifecycle. Run `lium --help` to see everything, or browse the reference below.

### Core Commands

- `lium signup` - Create an account from the terminal and store its API key (a two-factor sign-in's code comes from a hidden prompt, or one line of stdin per code with `--totp-code-stdin`, never a command-line value; without a code, or for a passkey-only account, it is confirmed in a browser page)
- `lium init` - Initialize configuration for an existing account (API key, SSH keys); `--api-key <key>` for machines without a browser; `--force` to log in again
- `lium completion [bash|zsh|fish] [--install]` - Print or install shell tab completion
- `lium balance` - Show the account balance (add `--format json` for machine-readable output)
- `lium whoami` - Show which API key is in use, where it came from, and the account it belongs to
- `lium ls [--gpu TYPE] [--count N] [--country CODE] [--min-vram GB] [--max-price USD] [--tier spot|flex|secure] [--format json]` - List available nodes
- `lium up [NODE_ID]` - Create a pod (NODE_ID is the HUID or UUID from `lium ls`, or its row number; or use filters like `--gpu`, `--count`, `--country`; cap it with `--ttl 6h` or `--budget 12.50`; `--json` prints the ready pod as JSON instead of opening SSH, its id in `.pod.id`)
- `lium request <GPU> [-n COUNT] [--auto-rent --max-price USD [--hours H] [-t TEMPLATE]] [--start-after/--start-before UTC]` - Ask providers for a sold-out GPU type (listed on https://lium.io/machine-requests). With `--auto-rent`, Lium rents the cheapest matching node itself once one lists at or below `--max-price` per GPU-hour inside the window, with your configured SSH keys and `-t TEMPLATE` (default: a template that fits the node). A node where your rental failed to start in the last 24 hours comes last. You get a mail when it starts. With `--hours` the balance must cover the whole run; without it one hour is enough, and the pod runs until you delete it or the balance runs out. It needs a paid top-up on the account and the personal workspace, and an API key needs the `rent` scope. Needs a newer Lium server
- `lium ps [--sort KEY] [--filter KEY=VALUE] [--key NAME|ID] [--watch N] [--wide] [--format json]` - List active pods; the `#` column is the row number `rm`/`ssh`/`exec`/`scp` accept in the same shell, for 10 minutes, and only while the pod shown on that row is still listed — the rows of the last listing, in the order shown (sorted or filtered). Use the huid in scripts. During an image pull, `ps` and `up` show layers completed and GB downloaded when reported. “Estimate elapsed” means the original estimate has passed. A PENDING pod gets a line under the table with the backend's start estimate and phase, worded as `lium up` words it (`eager-wolf-aa PENDING · est. ready in ~18 s (phase: pulling image)`); its `--format json` row carries the same text as `eta_hint` (`null` when the backend sent neither).
- `lium spend [--format json]` - Hourly burn, estimated spend per pod, balance and runway
- `lium record <pod> [--format json]` - What a run ran on (GPU, image, driver/CUDA, interconnect) and what it cost; works after removal with the pod UUID
- `lium quote <node> --hours N [--gpus N] [--volume-gb N] [--backup-gb N] [--format json]` - A job's compute, volume and backup cost on a node at billing's rates, before renting
- `lium describe <POD>` - Full manifest of one pod: ports, SSH command, GPU, template, billing, last lifecycle event (why it is REBOOT_FAILED/BROKEN) and the node's disk health (add `--json` for machine-readable output). A full UUID selects the pod by ID. For a deleted pod, you see the events your key can read.
- `lium ssh <POD>` - SSH into a pod
- `lium exec <POD> <COMMAND>` - Execute command on pod and show its output as it arrives (`--json` for stdout/stderr/exit_code; `-d/--detach` starts it in the background and returns immediately; `--max-output-bytes N` sets the output limit, default 64 MiB)
- `lium logs <POD>` - Stream a pod's container logs
- `lium port-forward <POD> <PORT>` - Forward a local port to a pod port (a published port over plain TCP; any other, also one bound to `127.0.0.1` in the pod, over SSH)
- `lium scp <POD> <LOCAL_FILE> [REMOTE_PATH]` - Copy files to pods (add `-d` to download from pods)
- `lium rsync <POD> <LOCAL_DIR> [REMOTE_PATH]` - Sync directories to pods (`--bwlimit`, `--exclude`, `--delete`, `--progress`; resumes on re-run)
- `lium cp <SRC_POD>:<PATH> <DST_POD>:<PATH>` - Copy files from one pod to another over SSH
- `lium rm <POD>` - Remove/stop a pod (`--name-only` to refuse `lium ps` row numbers in scripts; `--id` to accept only full pod IDs; `--format json` prints what was removed with its estimated spend; `--rating 1-5 --feedback "..."` rates the node in the same call)
- `lium reboot <POD>` - Reboot a pod
- `lium move <POD> [--to NODE] [--empty] [--yes] [--json]` - Move a standalone pod to matching GPUs after a host, container runtime or reboot failure. `move_unavailable`: use the pod's page on lium.io (bare metal: support@lium.io). `--to` limits the move to one node. `--yes` needs the full pod ID and, without a backup, `--empty`. Interactive confirmation alone allows an empty move. Moving ends any reserved term and may forfeit the deposit.
    - **Files:** Lium requests deletion of the old pod before restoring its latest backup to `<volume>/restored`; other local files and later changes are lost. Write to an attached volume only after `lium describe <old pod ID> --json` shows `last_event.to_status=DELETED` and `last_event.reason=user_initiated` (`undeploy_failed`, bare metal or missing history: ask support first). If startup writes to it, confirm the old workload stopped before moving.
    - **Built from a Dockerfile:** The pod has no template and cannot be moved, even if the preview shows a machine and a backup. Rent a new pod with `lium up --dockerfile` and restore the saved backup there with `lium bk restore`. Keep the old pod until the restore has completed.
    - **Low balance:** After topping up, you can move a stopped standalone pod during the disk grace period even if its host is online and its GPUs are rented again.
    - **Cluster members:** If the pod stopped for low balance, top up and reboot it during the disk grace period if the node still has enough free GPUs. Files on its local volume are kept, its other local files are gone. After a failed reboot on a healthy node, choose **Reboot**. Otherwise, use **Replace node** if available on the portal's cluster bar.
- `lium reset-gpu <POD> [--gpu N ...]` - Reset a pod's hung GPUs; stops the pod's processes, keeps its files; waits 1-2 min for the result
- `lium gpu-clocks <POD> --lock MIN,MAX | --reset [--gpu N ...]` - Lock a pod's GPU core clocks to a MHz range, or reset them to the default; the pod keeps running
- `lium audit [--pod POD] [--since 24h] [--key ID]` - Who did what to the account's pods, and when: every rent, reboot, edit and delete with the session or API key that requested it (add `--json` for machine-readable output)
- `lium audit --account [--action pod.] [--source cli] [--since 7d] [--cursor <next_cursor>]` - The account audit log: every request that changed something (pods, keys, logins, balance, settings, team members) with the client and IP it came from; your own IPs only, 90 days (`--json` prints the page with `next_cursor`)
- `lium update <POD> --jupyter [PORT]` - Install Jupyter Notebook on a pod, served on its first exposed port besides SSH or on the internal PORT you name (`--jupyter` is the only update; without it the command prints `No updates specified`)
- `lium templates [SEARCH] [--arch hopper|blackwell] [--format json]` - List Docker templates with the CUDA build and the GPU generations it runs on
- `lium fund` - Fund account with TAO from your wallet (`--alpha -k <hotkey> -a <USD>` pays with alpha stake instead; add `--netuid <N>` to pay from any subnet Lium accepts, the primary subnet otherwise; `--gamma -a <USD>` mints SN51 gamma from the wallet's TAO, credited 1 gamma = 1 USD)
- `lium topup create -a <USD> -c <COIN> -n <NETWORK>` - Top up with a stablecoin (`lium topup currencies` lists them)
- `lium topup card -a <USD> [--card <pm_id>] [--yes]` - Charge a card saved on the account (**Add card** on the Billing page), with no browser; the API key needs the `billing` scope. The card is charged the amount plus a 3% fee. Asks first; `--yes` skips the question and `--json` needs it. Sent once with an idempotency key; a lost answer or a 202 without a payment_intent_id exits 6 ("the charge may have gone through" / "still being confirmed") with the key and the same amount to re-run with, never a bare retry. A 202 with a payment_intent_id is success (exit 0). The same key with a different amount is a new charge. A 3-D Secure step-up (`CARD_AUTHENTICATION_REQUIRED` with a URL) exits 6 with the URL to confirm at, the transaction id and the exact re-run with the same `--idempotency-key`; a new key would open a second payment
- `lium transfer <EMAIL|USER_ID> <USD> [--note TEXT] [--yes] [--json]` - Send part of your balance to another account; the API key needs the `billing` scope. Asks first; `--yes` skips the question and `--json` needs it. Fails non-zero with the API's code: `self_transfer`, `insufficient_balance`, `recipient_unavailable` (no account with that e-mail or id, or a deleted or blocked one), or `missing_scope` (exit 6, with how to make a billing key). AMOUNT is rounded to the cent (half up, as the API does) before the question. A lost or unrecorded answer (also Ctrl-C while waiting, or the same key still in progress) exits 6 with `transfer_outcome_unknown` and the key: check transfer history on the Billing page of the account that owns the billing key, and if it is not there contact support with the key; do not run it again, with that key or a new one
- `lium ssh-keys list|sync` - SSH public keys registered on the account

`ls`, `ps`, `spend`, `templates`, `balance` and `describe` all accept `--format json` (and `--json`); `rm` accepts `--format json`; `up` accepts `--json`. All of them print a JSON error envelope on stderr when the command fails, so the same flag works across commands in scripts.

### Volume Commands

- `lium volumes list` - List all volumes
- `lium volumes new <NAME>` - Create a new volume
- `lium volumes rm <TARGETS>` - Remove volumes by HUID or id, or by their row numbers in the last `lium volumes` list (`1` or `1,3`); row numbers need a list from the same shell under 10 minutes old, or the command asks you to list again

### Cluster Commands

- `lium clusters` - Fabrics (InfiniBand/RoCE) with free nodes that can be rented as one multi-node cluster
- `lium clusters up <FABRIC> --nodes N -n <NAME>` - Rent N whole nodes of one fabric as a single all-or-nothing cluster
- `lium clusters ps` - Your clusters
- `lium clusters show <CLUSTER> [--hostfile | --torchrun RANK]` - Members with rank, overlay IP and SSH; launcher material
- `lium clusters rm <CLUSTER>` - Remove every member in one API call (exit 5 when the cluster is gone)

### Backup Commands

- `lium bk show <POD>` - Show backup configuration for a pod
- `lium bk set <POD> --path <PATH>` - Configure automatic backups
- `lium bk logs <POD>` - View backup logs
- `lium bk now <POD>` - Trigger immediate backup
- `lium bk cancel --id <BACKUP_ID>` - Cancel an active backup and retain its history
- `lium bk delete --id <BACKUP_ID>` - Delete stored data for a completed backup
- `lium bk restore <POD> --id <BACKUP_ID> [--to PATH]` - Restore to a new or empty directory on a running pod's local volume. Use the destination pod's UUID and an API key with access to both the backup and the pod. No SSH key is needed.
- `lium bk restore-logs <POD>` - Check restore progress. Use the new pod's UUID after a move. It matches only the pod ID.
- `lium bk restore-cancel --id <RESTORE_ID>` - Cancel an active restore
- `lium bk rm <POD>` - Remove backup configuration

### Schedule Commands

- `lium schedules list` - List scheduled terminations
- `lium schedules rm <INDEX>` - Cancel scheduled termination, by its number in `lium schedules list`

### Workspace Commands

Teams share a workspace whose billing owner pays. An API key is bound to one workspace, so `--workspace NAME` on any command means "use the key saved for NAME" and nothing else. On a server without workspaces these commands say so (exit 3) and every other command behaves as today.

- `lium workspaces [list]` - The workspace this key acts in (the role shown is the account's the key runs as — the billing owner's for a team key); every workspace you belong to, with your own role, after `lium workspaces login`
- `lium workspaces members [WORKSPACE]` - Members, roles and who pays
- `lium workspaces use <WORKSPACE>` - Default workspace for every command (`~/.lium/config.ini`); run it as `LIUM_API_KEY=<a key bound to it> lium workspaces use <WORKSPACE>` to save that key for `--workspace`
- `lium workspaces login [--password-stdin] [--totp-code-stdin] [--no-browser]` - Sign in once (e-mail + password, plus the two-factor code when the account has it on, from a hidden prompt or the stdin line after the password with `--totp-code-stdin`, or press Enter to confirm with a passkey or code in a browser page on this machine; `--no-browser` prints a link and a code to confirm on another device) for the session-only subcommands below; needs no API key, and with none saved `lium keys` runs on the session alone
- `lium workspaces create <NAME> [--use]` - Create a workspace; you are its owner and billing owner
- `lium workspaces invite <EMAIL> [WORKSPACE] [--role member|admin|owner]` - E-mail an invitation (no account needed yet)
- `lium workspaces remove <USER_ID_OR_EMAIL> [WORKSPACE] [--yes]` - Remove a member, asks first (owners and the billing owner cannot be; the server says so)
- `lium workspaces transfer-billing <USER_ID_OR_EMAIL> [WORKSPACE] [--yes]` - Hand the bill to another member (asks first)
- `lium workspaces delete [WORKSPACE] [--yes]` - Delete a workspace, asks first (owners; refused while pods run or volumes exist); drops its config section
- `lium keys list [--workspace W]` / `lium keys create <NAME> [--scope read|rent|manage|billing]… [--daily-budget USD] [--monthly-budget USD] [--max-budget USD] [--pod-visibility own|account] [--workspace W] [--save] [--totp-code-stdin]` - API keys per workspace; `--save` keeps the key for `--workspace`. Without `--scope` a key gets `read`, `rent`, `manage` — `billing` (card payments, credit transfers, crypto payments through the API) only when named, with a warning first. `billing` may be named alone or next to `read`, `rent` or `manage` (a combined key needs a newer Lium server; an older one answers 422 and makes no key). Budgets — per UTC day, per UTC month, over the key's lifetime — delete the key's pods (data outside a volume is lost) and refuse a rent, a pod schedule change or a top-up through the key once its pods were billed that much (`budget_exceeded`, exit 6, naming the window hit); `--pod-visibility own` shows the key only the pods it rented, `account` every pod — not passed, the server's default decides. `list` shows scopes, spent/budget per window and the active pods per key. `--scope billing` and its money-route rule (card payments, credit transfers and crypto payments through the API need a key holding `billing`), budgets, visibility and the pod count need a newer Lium server. Budgets, visibility or the pod count asked of a server that does not record them (each judged on its own): `create` refuses (exit 2; a key the server minted uncapped is revoked) unless `--allow-unbudgeted` is passed. On an account with two-factor authentication on, a server that requires it asks for a 2FA code before minting: a hidden terminal prompt asks, or `--totp-code-stdin` reads it from stdin (read and sent only when asked, so an older server never sees it; never a command-line value) — the code you signed in with is spent, use the next one; without either, `second_factor_required` (exit 2) and no key. A passkey-only account creates keys on lium.io
- `lium keys show <NAME|ID>` / `lium keys scopes` - One key with "What this key can do" in the server's words (`GET /keys/scopes`), spent/budget per window, its pods and the last requests its budget refused (`GET /keys/{id}/refusals`: how many today, the newest one's route, amount and window) / every scope and pod-visibility value with what it allows. Both need a newer Lium server: an older one answers `not_found` for `scopes` and shows the scope names alone in `show`
- `lium keys budget <NAME|ID> [--daily-budget USD] [--monthly-budget USD] [--max-budget USD] [--no-daily-budget] [--no-monthly-budget] [--no-max-budget]` - Set or clear a key's budgets after creation (`PATCH /keys/{id}`; at least $1, whole cents, daily ≤ monthly ≤ max; a budget not named is left alone). Scopes and pod visibility stay fixed at creation. Needs a server with per-key budgets (an older server has no such route, and a window it did not record is refused, exit 2)
- `lium ps --key <NAME|ID>` / `lium billing history [--key <NAME|ID>] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--format json]` - The pods one API key rented / what the ledger charged per pod, removed pods included, for the account or one key (`GET /billing/statement`). The per-key filter needs a server that stamps pods and charges with their key: an older server cannot filter, and both commands then say so and show the account's figures as the account's. A key name needs `lium workspaces login`; an id does not
- `lium --workspace NAME <command>` / `LIUM_WORKSPACE=NAME` - Run one command with the key saved for NAME (exit 2 when none is saved). `ps`, `ls`, `up`, `rm` and `move` print the workspace they act in. When NAME's or the stored default's saved key acts elsewhere, its workspace cannot be read or its section has no `id`, `up` / `rm` / `move` refuse (exit 2). For reads, `ps` and `ls` warn when the workspace lookup fails or reports a different workspace.
- `lium workspaces …` and `lium keys …` run with `LIUM_API_KEY`, else the key saved for `--workspace` NAME, else the stored default's, else `[api] api_key`, so they can mint or save the missing key

### Configuration Commands

- `lium config show` - Show all configuration
- `lium config get <KEY>` - Get configuration value
- `lium config set <KEY> <VALUE>` - Set configuration value
- `lium config unset <KEY>` - Remove configuration key
- `lium config edit` - Edit configuration file
- `lium config path` - Show configuration file path
- `lium config reset` - Reset all configuration

### Provider Commands

`lium provider …` is the provider-side CLI — full automation parity with the provider portal at https://provider.lium.io: portal authentication, node lifecycle, central-miner-server configuration, batch sync, billing, and machine-request queries. Hotkey registration is still handled separately via `btcli subnet register`.

Group-level flags inherited by every subcommand: `-w/--coldkey`, `-k/--hotkey`, `--portal-url`, `--json`, `--debug`, `-y/--yes`, `--dry-run`. Persist wallet identity once with `lium config set provider.coldkey <NAME>` and `lium config set provider.hotkey <NAME>`. Spend-affecting subcommands run a persona prompt unless `--yes` or `LIUM_PROVIDER_ACK=1` is set.

**Account without a key (Google or e-mail):** create an API token at https://provider.lium.io/settings (API tokens), then `export LIUM_PROVIDER_TOKEN=lpk_...` (or save it with `lium provider portal login --token`); `lium provider` commands then run without `--hotkey`. An e-mail account can also run `lium provider portal login --email <address>`. The latest `portal login` decides which account commands act on: after `--email` or `--token`, that account, even when `provider.hotkey` is set; a plain `portal login` switches back to the hotkey. An explicit `--hotkey` or `LIUM_PROVIDER_HOTKEY` always wins, and `lium provider portal whoami` shows the active one (`active_identity`). `config set-email` and `config set-password` sign with a hotkey, so while an e-mail account or token is active they need `--hotkey` (and change that hotkey's account).

- `lium provider portal {login,logout,whoami}` - Manage the cached portal JWT
- `lium provider status [--netuid 51]` - Aggregated provider snapshot (registration, portal session, nodes, validator weights)
- `lium provider node list|get|add|rm|update-price|intro-price|update-gpu|set-tier|address` - Node lifecycle on the portal; `node list [--all | --miner-hotkey HK]` shows the active hotkey's nodes by default, `--all` every provider's
- `lium provider node address <NODE_ID> <IP> <PORT>` - Change a node's IP and port in place (keeps its id and history), e.g. after an ISP changes the IP
- `lium provider node set-tier <NODE_ID> secure|flex|spot` - Set a node's tier (once every 24 hours); `node add --tier` picks it for a new node, which is Spot by default
- `lium provider node min-gpu set|unset <NODE_ID> [COUNT]` - Min GPU count for rental matchmaking
- `lium provider node pods <NODE_ID>` - Pods currently rented on a node
- `lium provider node machine-requests <NODE_ID>` - Pending tenant requests on a node
- `lium provider node notice-period set <NODE_ID> --start <ISO 8601> --minutes N | --permanent [--reason TEXT]` - Open a notice period: a maintenance window of up to 60 minutes, or a permanent removal
- `lium provider node notice-period unset <NODE_ID>` - Close the node's notice period
- `lium provider node notify-added <NODE_ID> --request-id <REQ>` - Mark a tenant machine request fulfilled
- `lium provider config show|opt-in|opt-out|set-email|set-subscriptions` - Portal-account configuration (incl. lium.io central miner server toggle)
- `lium provider sync from-miner-server|to-miner-server` - Batch node-state sync between portal and the central miner server
- `lium provider billing list [--from YYYY-MM-DD] [--to YYYY-MM-DD]` - Your daily earnings ledger (the signed-in provider's own rows; last 30 days by default, at most 90)
- `lium provider machine-request list|get` - Pending tenant machine requests (per-request detail only once one of your nodes is verified by a validator; before that `list` returns counts per GPU class and hourly budget band, and `get` exits 2 with `PORTAL_FORBIDDEN`)
- `lium provider machine list|estimate` - Machine catalogue + reward estimates

Full reference with every flag and runnable examples: <https://docs.lium.io/developers/cli/reference/provider>.

### Other Commands

- `lium mcp` - Serve Lium as an MCP server over stdio for agent hosts (`pip install "lium.io[mcp]"`; see [MCP server for agent hosts](#mcp-server-for-agent-hosts))
- `lium theme dark|light` - Set the CLI colour theme (the argument is required; there is no `auto`; the value is stored as `[ui] theme` — `lium config get ui.theme` reads it back)
- `lium mine` - Set up this host as a provider node (the host must be a full VM or bare metal, not a container: `lium mine` and `lium gpu-splitting` stop with that message inside one)
- `lium mine --register <TOKEN>` - Same, then add the node to your portal account from what the host reports and wait until it is listed (token from the portal's Add Node page; the account, and what the node reports under, come from the token — no `-k`)
- `sudo "$(command -v lium)" gpu-splitting setup [--device /dev/...] [--yes]` - Prepare Docker storage for LIUM GPU splitting
- `sudo "$(command -v lium)" gpu-splitting check [--device /dev/...]` - Inspect the host and print the GPU-splitting plan
- `lium gpu-splitting verify` - Verify Docker storage matches LIUM GPU-splitting requirements

### Command Examples

```bash
# One row per GPU type; `lium up <index>` rents that type's cheapest node
lium ls

# Filter nodes; any filter, --sort or --limit lists the nodes themselves
lium ls --gpu H100
lium ls --gpu H100 --count 8 --country US,NL --max-price 2.50
lium ls --min-vram 80 --min-cuda 12.8 --tier secure
lium ls --format json          # machine-readable

# Multi-GPU jobs: only nodes whose GPUs are all on NVLink (Link column NV#), and a floor on
# the Download (Mbps) column — tensor parallelism and 700 GB checkpoints behave very
# differently on a PCIe box or a slow link that the price does not reveal
lium ls --gpu H200 --nvlink --min-download 2000

# Skip nodes whose rents often fail to start
lium ls --gpu H100 --reliable

# Create pod with node index
lium up 1 --name my-pod --yes

# Create pod with filters (auto-selects best node)
lium up --gpu A100 --count 8 --name my-pod --yes
lium up --gpu H200 --country US

# Create pod with specific template
lium up 1 --template_id <TEMPLATE_ID> --yes

# Set up node bootstrap flow
lium mine --auto --hotkey <HOTKEY>

# One command from a bare host to a listed node: the portal's Add Node page prints this line with a
# one-hour token; GPU model/count, port and address are read from the host, the price is the portal base price for the model
curl -fsSL https://lium.io/mine.sh | bash -s -- --register <TOKEN>
lium mine --register <TOKEN> --wait 0          # add the node, do not wait for the validator
# mine.sh installs lium for the user who ran it, in ~/.local/bin; when a later shell says `lium: command not found`,
# run it by full path (~/.local/bin/lium mine ...) or add it to PATH: export PATH="$HOME/.local/bin:$PATH"

# Node behind CGNAT or a port-forwarding VPS: register the VPS address and forwarded port
lium mine --auto --hotkey <HOTKEY> --ip <VPS_IP> --external-port <FORWARDED_PORT> --internal-port 8080

# Router or firewall that forwards to other port numbers: [host port, outside port] pairs, at least 3
# (the service port keeps its number: forward outside 8080 to 8080, or set --external-port)
lium mine --register <TOKEN> --ssh-public-port 50000 \
  --renting-port-mappings '[[40001,50001],[40002,50002],[40003,50003]]'

# Second node behind the same public IP: forward its own service, SSH and renting ports to it
# (without these flags it registers at the first node's address; --register refuses that when the two
# machines' GPUs differ, but cannot tell apart two machines with the same GPU model and count)
lium mine --register <TOKEN> --external-port 8081 --ssh-port 2201 --renting-port-range 41000-41100
# ...and give the first node its own range afterwards: a re-run keeps its saved hotkey and changes only the range
lium mine --auto --renting-port-range 40000-40100
# Move the node to another account: `lium provider node rm` it under the old one, re-run with the new hotkey
# (restarts the executor so it reports that hotkey; while a rental runs or is being created it is not restarted
# and the run says to re-run later), then `lium provider node add` it
lium mine --auto --hotkey <NEW_HOTKEY>

# At a terminal, --register asks whether to set up Docker storage with a disk limit for pods, and goes on after 5 min
# without an answer. To choose up front (no question; --auto skips it too): Docker storage on xfs/pquota in an image file
# (or --storage /dev/<spare disk> to FORMAT that disk), NTP on and the driver/Docker/containerd packages held
curl -fsSL https://lium.io/mine.sh | bash -s -- --register <TOKEN> --storage file --host-tuning

# Provider-portal automation (same surface as the portal frontend)
lium config set provider.coldkey miner-prod        # one-time: persist wallet identity
lium config set provider.hotkey  miner-1
lium provider portal login                         # JWT exchange via hotkey signature
lium provider portal login --totp-code-stdin      # redirect one code per line. With --email, set LIUM_PROVIDER_PASSWORD first
lium provider portal login --no-browser           # confirm the browser step on another device (link + code)
                                                   # without a code: confirm in the browser page it prints (passkeys too)
lium provider config set-email <EMAIL> --totp-code-stdin  # two codes, one stdin line each: the sign-in's, then the address's
lium provider status                               # registration, portal session, nodes, weights
lium provider node list --limit 50
lium provider node add --gpu-type "NVIDIA H200 NVL" --gpu-count 8 \
    --ip 203.0.113.42 --port 8080 --price 1.85 --yes
lium provider node update-price <NODE_ID> --price 2.10 --yes
lium provider node intro-price <NODE_ID> --price 1.60 --hours 168 --yes   # Secure: a renter's first rental of the node pays 1.60 for a week
lium provider node address <NODE_ID> 203.0.113.77 8080 --yes
lium provider config opt-in --yes                  # use lium.io's central miner server
lium provider machine estimate --gpu-type "NVIDIA H200 NVL" --gpu-count 8
lium provider --json status                        # JSON envelope for scripts/agents

# Inspect or configure Docker storage for GPU splitting (Ubuntu/Debian + systemd). `check` and `setup` need root,
# with the full path: sudo does not search ~/.local/bin or ~/.lium/bin
sudo "$(command -v lium)" gpu-splitting check   # step [2/2] names the command it runs; one that hangs is stopped and named
sudo "$(command -v lium)" gpu-splitting setup --yes
lium gpu-splitting verify

# Create pod with volume
lium up 1 --volume id:<VOLUME_HUID>
lium up 1 --volume new:name=mydata,desc="My dataset"

# Create pod with auto-termination
lium up 1 --ttl 6h                    # Terminate after 6 hours
lium up 1 --budget 12.50              # Terminate once $12.50 has been spent
lium up 1 --until "today 23:00"       # Terminate at 11 PM today

# Create pod without the automatic volume backup
lium up 1 --no-backup

# Create pod with Jupyter
lium up 1 --jupyter --yes

# Fail (non-zero exit) if the pod exposes a different GPU count than requested or billed
lium up --gpu H200 --count 8 --verify-gpus --yes          # also counts GPUs with nvidia-smi over SSH
lium up --gpu H200 --count 8 --verify-gpus --strict-gpus  # ...and remove the pod on mismatch

# Execute commands
lium exec my-pod "nvidia-smi"
lium exec my-pod "python train.py"

# Start a long job in the background and return immediately (prints PID and log path)
lium exec my-pod -d "python train.py"                      # log: /workspace/logs/exec-<timestamp>-<id>.log
lium exec my-pod -d --log /workspace/train.log --script train.sh
lium exec my-pod "tail -n 200 /workspace/train.log"        # a bounded slice; `tail -f` runs until Ctrl-C

# Copy files to and from pods
lium scp my-pod ./script.py                    # Copy to /root/script.py
lium scp 1 ./data.csv /root/data/             # Copy to specific directory
lium scp all ./config.json                    # Copy to all pods
lium scp 1,2,3 ./model.py /root/models/       # Copy to multiple pods
lium scp my-pod /root/output.log ./downloads -d  # Download into ./downloads directory

# Reboot pods
lium reboot my-pod                           # Reboot a single pod
lium reboot 1,2                              # Reboot pods 1 and 2 (no confirmation prompt)
lium reboot all                              # Reboot all active pods
lium reboot my-pod --volume-id <VOLUME_HUID>  # Reboot with a volume attached (HUID from `lium volumes`, or its ID)

# The machine under a standalone pod died: move it to another one with the same GPUs
lium move my-pod                             # Shows machine, price and backup, then asks
lium move 11111111-1111-4111-8111-111111111111 --to cosmic-hawk-f2 --yes   # A machine you picked, no question: full pod ID only

# Sync directories to pods
lium rsync my-pod ./project                    # Sync to /root/project
lium rsync 1 ./data /root/datasets/           # Sync to specific directory
lium rsync all ./models                       # Sync to all pods
lium rsync 1,2,3 ./code /root/workspace/      # Sync to multiple pods
lium rsync my-pod ./ckpt /workspace/ckpt --bwlimit 20000 --exclude '*.tmp' --progress
                                              # Throttled, filtered, with progress; re-run to resume

# Copy between pods directly (data never passes through your machine)
lium cp dev-pod:/workspace/src train-pod:/workspace/
lium cp 1:/workspace/ckpt/ 2:/workspace/ckpt/ --exclude '*.tmp'

# Remove multiple pods
lium rm my-pod-1 my-pod-2
lium rm all  # Remove all pods

# Install Jupyter on existing pod
lium update my-pod --jupyter

# Manage volumes
lium volumes list
lium volumes new mydata --desc "My dataset"
lium volumes rm 1                              # row 1 of the list above (same shell, under 10 minutes old)
lium volumes rm noble-matrix-27                # or by HUID / id

# Multi-node clusters
lium clusters                                  # fabrics with free nodes
lium clusters up 1 --nodes 2 -n train --ttl 6h # 2 whole nodes of fabric #1, one order
lium clusters show train --hostfile            # 10.42.0.1 slots=8 / 10.42.0.2 slots=8
lium clusters show train --torchrun 1          # --nnodes 2 --node_rank 1 --master_addr 10.42.0.1 --master_port 29500
lium clusters rm train -y

# Manage backups
lium bk show my-pod
lium bk set my-pod --path /root/data --every 24h --keep 7d
lium bk logs my-pod
lium bk now my-pod --name manual-backup
lium bk cancel --id <BACKUP_ID>
lium bk delete --id <BACKUP_ID>
lium bk restore my-pod --id <BACKUP_ID> --to /root/restore
lium bk restore-cancel --id <RESTORE_ID>
lium bk rm my-pod

# Manage schedules
lium schedules list
lium schedules rm 1

# Configuration management
lium config show
lium config get api.api_key
lium config set ssh.key_path /path/to/key
lium config edit

# Theme management
lium theme dark     # Set to dark theme
lium theme light    # Set to light theme

# Fund account with TAO
lium fund                           # Interactive mode
lium fund -w default -a 1.5        # Fund with specific wallet and amount
lium fund -w mywal -a 0.5 -y       # Skip confirmation

# Fund account with alpha stake (-a is USD)
lium fund --alpha -k <hotkey> -a 25              # Lium's primary subnet
lium fund --alpha -k <hotkey> -a 25 --netuid 64  # Any subnet Lium accepts
lium fund --gamma -w default -a 25               # SN51 gamma: 25 USD, fails if the price moves >2%
                                                 # refused before signing if the deposit's daily spend cap cannot spend it
```

### `lium ls --format json` fields

One object per node, sorted as the table is; the names are stable:

| field | meaning |
|---|---|
| `index` | row number, what `lium up <index>` takes |
| `id`, `huid` | node UUID (what the API wants) and its human id (`lium up <huid>`). With `--tier spot`, both end in `:spot` on a Secure node its provider also offers as Spot: `lium up <id>` then rents it as Spot at the price shown (in the API: the plain UUID and `"rent_as_spot": true`) |
| `config`, `gpu_type`, `gpu_count`, `machine_name` | `8×H100`, `H100`, `8`, `NVIDIA H100 80GB HBM3` |
| `available_gpu_count` | GPUs free on the node now (`null` when the server does not say); rent at most this many with `-c` |
| `min_gpu_count`, `min_gpu_count_ssh_only` | the fewest GPUs one rent may take, with `--jupyter` and without (SSH-only, the default); `lium up <node> -c` below it is refused before the prompt. `null`: no minimum known |
| `whole_host_only`, `whole_host_only_ssh_only` | `true`: the node rents only all its free GPUs (with `--jupyter` / without); `false`: it splits; `null`: the server did not say |
| `price_per_gpu_hour`, `price_per_hour` | USD per GPU-hour and for the whole node |
| `country`, `country_code`, `city` | country name, ISO code, city |
| `vram_gb`, `ram_gb`, `cpu_count` | per-GPU VRAM rounded up to a whole GiB as in `--min-vram`, host RAM (GiB), CPU threads |
| `disk_gb`, `disk_total_gb` | free and total host disk (GiB) |
| `upload_mbps`, `download_mbps` | the backend's effective speeds: a VerifyX download or an average over the validator's cycles when it has one, else the node's latest speed-test sample |
| `upload_source`, `download_source` | `measured` (checked or averaged) or `reported` (a single speed-test sample — the table's `~`); `null` with no figure |
| `available_ports` | ports free for `--ports` |
| `docker_in_docker` | sysbox runtime, i.e. `docker run` works inside the pod |
| `is_pareto` | the ★ mark |
| `max_cuda_version` | highest CUDA the driver supports |
| `tier` | `secure`, `flex` (may move to other GPUs of the same model and count) or `spot` (reclaimable) |
| `link`, `nvlink`, `p2p` | the Link column (`NV18` = NVLink with 18 links per GPU, `PCIe/SYS` = the worst PCIe class), `true` when every GPU pair is on NVLink, `true` when every pair passed the P2P check; `null` until Lium has reported the node's topology |
| `interconnect` | the node's topology object: pair and link counts, `pcie_class`, `p2p`; on the listing it has no `matrix` (the GPU x GPU table is in `lium describe <pod>`) |
| `gpu_power_limited`, `gpu_power_limit_w`, `gpu_power_limit_default_w` | the table's ↓W mark as a field: `true` when a GPU's power limit is set under 95 % of the card's default (expect somewhat lower peak performance), `false` at stock power, `null` when the platform cannot judge the node; the most reduced GPU's current and default limit in watts |
| `intro_price_per_gpu`, `intro_hours` | the table's `%` mark as fields: on your first rental of this node you pay `intro_price_per_gpu` per GPU-hour for its first `intro_hours` hours, then `price_per_gpu`; `null` when the node has no intro price. The tip under the table lists each marked row's intro price and hours, and the sort stays by `price_per_gpu`. `lium up <node>` quotes it as `first N h at $X/h, then $Y/h` |

The listing asks for `GET /executors?view=summary`, about 1 KB per node instead of about 8.6 KB. The summary view carries the `nvlink` and `interconnect` keys that `link`, `nvlink`, `p2p` and `interconnect` read. `Lium.ls(view="full")` returns the whole public node scrape in `ExecutorInfo.specs`, without what the renters' pods are doing (docker containers, GPU processes, per-GPU load, memory in use, current clocks and PCIe link); read your own pod's load with `Lium.gpu_stats`.

## Configuration

Configuration is stored in `~/.lium/config.ini`:

```ini
[api]
api_key = your-api-key-here

[ssh]
key_path = /home/user/.ssh/id_ed25519
```

You can also use environment variables:
```bash
export LIUM_API_KEY=your-api-key-here
```

`LIUM_API_KEY` takes precedence over the config file. To see which key a shell is using, run `lium whoami` (or `lium balance` / `lium config get api.api_key`): they print the key's fingerprint and source (`env:LIUM_API_KEY` or `config:~/.lium/config.ini [api] api_key`), and authentication errors name the same key.

With workspaces, `lium workspaces use` (when the key it runs with acts there) and `lium keys create --save` add:

```ini
[workspaces]
active = research

[workspace.research]
id = 9d8c7b6a-…
api_key = the-key-bound-to-that-workspace

# from `lium workspaces login`; LIUM_SESSION_TOKEN overrides it
[session]
token = …
```

Key resolution: an explicit `--workspace` / `LIUM_WORKSPACE` uses the key saved for it and nothing else (exit 2 when none is saved). Otherwise, first match wins: `LIUM_API_API_KEY` / `LIUM_API_KEY` (the env key, in the CLI's order), the key saved for `[workspaces] active`, `[api] api_key`. The `[workspace.<name>]` section is written when a key is saved (`lium keys create --save`, or `lium workspaces use` run with a key that acts there); `lium workspaces delete` drops it. Sections are keyed by the lower-cased name, so a save into a section that already holds another workspace's id (two workspaces with one name) is refused (exit 2) rather than overwriting the first one's key — drop that section or rename one of the workspaces first.

For a machine with no browser — an agent's sandbox, CI, a container — `lium init --api-key <key>` checks the
key against `/users/me`, saves it to the file with mode 600 and sets up the SSH key, without opening anything or
asking anything; `--json` prints `{"ok", "api_key_source", "saved_from", "env_key", "active_workspace",
"config_path", "ssh_key_path"}` — `api_key_source` is the same value `lium whoami --json` prints: where the next
command reads the key by the *Key resolution* order above (`env:LIUM_API_KEY`, `config:<path> [api] api_key`, or a
`[workspace.<name>]` key when `lium workspaces use` selected one — then `active_workspace` names it and the text
output warns that it wins over the key just saved), `saved_from` how this run got it (`flag`, `env`, `config`,
`session`, `browser`). `--json` needs `--api-key` or an exported key; the browser flows print for a person. A
refused key exits 3 (`invalid_api_key`), an API that cannot be reached exits 3 (`api_unreachable`), an empty value
exits 2 (`empty_api_key`); none of them saves anything, and the hint says so. With `LIUM_WORKSPACE` / `-w` set,
`lium init` exits 2: commands then run with the key saved for that workspace, which `init` does not write — use
`lium keys create <name> --workspace <ws> --save`. With `LIUM_API_KEY` (or `LIUM_API_API_KEY`) already exported,
`lium init` skips the browser, sets up the SSH key and says the key is coming from the environment — the SSH path
is written to the file, the key is not; `--api-key` warns when a key is also exported (`env_key` in the JSON).

Login keys can expire or be revoked, so `lium init` next to a saved key checks it against
`/users/me` first. When the API rejects it (401, or a 403 saying the key's workspace is gone or its creator left it) the normal login runs
(`Your saved API key has expired or was revoked. Starting a new login…`); without a terminal no browser is opened
and `lium init` exits 6 (`saved_key_rejected`). Any other 403 (a blocked account, a firewall page), a 429, a 5xx or
no answer keeps the key with a warning. `lium init --force` logs in again even when the key still works, and
`lium init --session <ID>` exchanges the session even next to a saved key. The saved key is replaced only once the
new login has produced a key (the config file is written to a temporary file and renamed over the old one), so an
aborted browser login or an unapproved session leaves the old key in place.

SSH host keys of pods are pinned on first use under `~/.lium/known_hosts/<pod-id>`
(`lium ssh`, `lium up`, and the SDK's `exec`, `stream_exec`, `rsync`). `reboot`, `edit`,
`switch_template` and `rm` drop the pin themselves (the container, and its key, are replaced).
A pod that later presents a different key is rejected — the SDK raises `LiumHostKeyError`,
`lium ssh` stops with OpenSSH's own "host identification has changed" message — after a
reboot the platform did on its own, or an interception; delete that file if the pod was
legitimately re-provisioned. Fingerprints are `SHA256:…`, as `ssh-keygen -lf` prints them.
`LIUM_SSH_INSECURE=1` restores the old accept-anything behaviour (each accepted key is
reported on stderr). `lium ssh` runs OpenSSH with an argument list built from the
pod's user, address and port; the API's connection string is never handed to a shell.
Every `ssh` the CLI starts toward a pod (`lium ssh`, `lium up`, `lium rsync`, the `ssh_command`
that `lium ps --format json` and `lium describe` print) passes `-o ForwardAgent=no -o ForwardX11=no
-o ForwardX11Trusted=no`, so a `ForwardAgent yes` line in `~/.ssh/config` does not forward your SSH
agent into the pod. To forward it on purpose, run the printed `ssh_command` with `-A` added.

### Scripts and agents (non-interactive use)

The CLI never waits on a prompt it cannot show. When stdin is not a terminal, or
`LIUM_NONINTERACTIVE=1` is set, a command that would have asked a question either
takes its documented default or fails immediately (exit code 2) with a hint naming
the flag to pass:

```bash
export LIUM_API_KEY=...            # no browser login is attempted without a terminal
lium init --api-key $KEY           # or save the key once, without a browser
lium up --gpu H100 -y --json       # -y: rent without the confirmation prompt; the SSH command is in .pod.ssh_command
lium rm my-pod -y                  # -y on every destructive command; a piped rm without it exits 2 and removes nothing
lium fund -w default -a 1.5 -y     # values that would be prompted for must be passed as options
```

### MCP server for agent hosts

`lium mcp` serves Lium as a Model Context Protocol server over stdio, so Claude Desktop, Claude Code, Cursor or any
MCP host can rent and use GPUs itself. Tools: `list_gpus`, `rent_pod`, `list_pods`, `run_command`, `remove_pod`,
`get_balance`. It uses the API key `lium init` saved, or `LIUM_API_KEY`.

```bash
pip install "lium.io[mcp]"
```

```json
{"mcpServers": {"lium": {"command": "lium", "args": ["mcp"]}}}
```

Without installing anything, with [uv](https://docs.astral.sh/uv/):

```json
{"mcpServers": {"lium": {"command": "uvx", "args": ["--from", "lium.io[mcp]", "lium.io", "mcp"]}}}
```

`rent_pod` with `dry_run: true` quotes a node first (tier, reliability, cost per hour, your balance) and rents
nothing, and `enable_backups: false` rents without the automatic backup. A rented pod is billed per second until `remove_pod`. The hosted MCP server at https://docs.lium.io/mcp
(no key, read-only) is separate: it searches the docs and gives live GPU prices and availability; `rent_pod` takes
the node ids its `search_gpus` returns.

### Crash reporting (opt-in, off by default)

The CLI never sends telemetry unless you turn it on:

```bash
lium config set telemetry.enabled true    # or: export LIUM_TELEMETRY=1
lium config set telemetry.enabled false   # off again
```

When on, an *unexpected* error (a bug, shown as `Unexpected error: …`) is reported once with the
exception, its stack trace, the command name (`lium up`), the CLI version, the Python version,
the OS and the API host the CLI is configured for (`lium.io`, or your `LIUM_BASE_URL`). API errors,
usage errors, arguments, option values and local variables are never sent; the exception message is
sent with the values you passed on the command line (a pod name, a path), home-directory paths
(macOS, Linux and Windows), e-mails and API keys cut out of it. Reports go to Lium's Sentry project;
`LIUM_SENTRY_DSN` points them somewhere else (a self-hosted GlitchTip, for example) and
`LIUM_SENTRY_DSN=` (empty) keeps them off even when enabled. A value that is not a DSN prints one
warning on stderr and keeps reporting off; the command itself still runs.

## Requirements

- Python 3.10 – 3.14 (`requires-python = ">=3.10, <3.15"`)
- The chain commands (`lium provider …`, `lium fund`) need the `provider` extra — `pip install 'lium.io[provider]'` — whose chain libraries build only on Python < 3.14; on 3.14 the install stays quiet and the CLI explains the gap when a provider command runs

## Development

```bash
# Clone repository
git clone https://github.com/datura-ai/lium.git
cd lium

# Install in development mode
pip install -e .
```

The repository is a `uv` project (`uv.lock`); CI installs with `uv sync --frozen --extra dev --extra provider`
and runs the unit tests on Python 3.10 and 3.12:

```bash
uv sync --frozen --extra dev --extra provider
uv run pytest test/ -q
```

`.github/workflows/ci.yml` (`CI - Build Verification`) runs on every PR: the unit tests, the packaging-inputs
check, an sdist/wheel build and the binary-target matrix check (`test/test_release_binary_targets.py`). The binary
builds (Linux amd64/arm64 in Docker, macOS arm64) run only when a packaging input changes (`pyproject.toml`,
`uv.lock`, `lium.spec`, `lium_entry.py`, `Dockerfile.build`, `scripts/install.sh`, `scripts/linux_bundle_report.py`,
`ci.yml`, `release.yml`); macOS Intel never builds on a PR. A manual dispatch (`gh workflow run ci.yml --ref <branch>`)
builds all five targets and runs the live e2e (`./e2e/run.sh`, see `e2e/README.md`), which otherwise runs once a day
on a schedule and never on a PR. `release.yml` calls it on the release tag (pytest and the live e2e; the release
builds the artifacts itself) and publishes only when it is green. `ci-ok` (the aggregate of the test, packaging,
wheel and target-matrix jobs) and `e2e-live` are the two status checks the `main` ruleset requires.

## First hour on a pod

A few things that save time on a freshly rented pod (full version in [getting-started.rst](getting-started.rst)):

- Always pass `--ttl` (or `--until`) to `lium up`; a pod bills until it is removed.
- The pod's local volume (`/root` on the standard templates; `pod.volume_path` in the SDK) is the only path `lium bk` can back up and the one encryption covers; an attached Volume is under `/mnt`; everything else (`/workspace`, `/tmp`) is plain container filesystem, neither encrypted nor backup-able. Keep weights, datasets and the Hugging Face cache on the volume: `mkdir -p /root/hf /root/logs; export HF_HOME=/root/hf HF_HUB_ENABLE_HF_TRANSFER=1`.
- Ubuntu 24.04 images: use a venv (`python -m venv /root/venv`) or `export PIP_BREAK_SYSTEM_PACKAGES=1` before `pip install`.
- Blackwell GPUs (B200, B300, RTX PRO 6000, RTX 5090) need a cu128+ PyTorch build: `pip install torch --index-url https://download.pytorch.org/whl/cu130`. FlashAttention-3 is Hopper-only; use FlashAttention-4 or cuDNN attention on Blackwell.
- Missing tools: `apt-get update && apt-get install -y ffmpeg rsync`.
- Background jobs: `nohup setsid cmd > /root/logs/x.log 2>&1 < /dev/null &`.
- Check utilisation: `nvidia-smi --query-gpu=timestamp,index,utilization.gpu,memory.used --format=csv -l 5 > /root/logs/gpu.csv &`.

## SDK

The SDK mirrors the CLI's capabilities for programmatic use. Two entry points: the `@lium.machine` decorator for quickly offloading isolated functions, and the `Lium()` client for long-lived orchestration code.

High-level decorator — annotate a function and offload work to a GPU pod. `machine` is `"<count>x<gpu>"` or `"<gpu>"` (`"1xH200"`, `"A100"`, `"2xRTX4090"`; count defaults to 1; the GPU is named as `lium ls --gpu` takes it and matched whole, so `"A100"` never rents an RTX A1000) and the cheapest matching node is rented; `timeout=` (default 1 h) bounds the run and the pod's lifetime. Arguments travel as a pickle (your own bytes, loaded on your own pod); the result comes back as a JSON envelope plus an `.npz` sidecar for numpy arrays read with `allow_pickle=False`, so nothing the pod writes is unpickled on your machine. What round-trips: `None`/`bool`/`int`/`float`/`str`/`bytes`, `list`/`tuple`/`set`/`frozenset`/`dict` of those, `datetime`/`date`/`time`/`timedelta`, `Decimal`, `pathlib.Path`, `uuid.UUID`, `numpy.ndarray` (any dtype without Python objects) and numpy scalars — anything else is a `lium.ResultEncodingError` on the pod naming the type (return `.tolist()`, `dict(x)`, `x.value` instead). Only the function's own `def` is sent, so import inside it and pass everything else as arguments. A remote exception is re-raised with its type when that type is a builtin (`except ValueError` works; other types arrive as `lium.RemoteExecutionError` with the name), with `lium.RemoteExecutionError` (remote traceback, exit code, output) as its cause:

```python
import lium

@lium.machine(machine="A100", requirements=["torch", "transformers", "accelerate"])
def infer(prompt: str) -> str:
    from transformers import AutoTokenizer, AutoModelForCausalLM
    tokenizer = AutoTokenizer.from_pretrained("sshleifer/tiny-gpt2")
    model = AutoModelForCausalLM.from_pretrained("sshleifer/tiny-gpt2", device_map="cuda")
    tokens = tokenizer(prompt, return_tensors="pt").to("cuda")
    out = model.generate(**tokens, max_new_tokens=50)
    return tokenizer.decode(out[0], skip_special_tokens=True)

print(infer("Who discovered penicillin?"))
```

`keep_warm=300` keeps the pod five minutes for the next call or the next run of the script; `infer.map(prompts)` runs every item on one pod; `infer.local(...)` runs the function here (`local=True` / `LIUM_MACHINE_LOCAL=1` does so for every call); `infer.close()` removes a warm pod. Progress goes to stderr (`quiet=True` to silence):

```text
[lium] infer: renting 1xA100 $1.20/h (swift-fox-c8, US), removal in 1.2h
[lium] infer: pod ready in 48s
[lium] infer: preparing environment (3 package(s): torch, transformers, accelerate)
[lium] infer: environment ready in 21s
[lium] infer: running
[lium] infer: done in 96s (~$0.0320)
[lium] infer: pod removed
```

Direct SDK usage follows the same pattern:

```python
from lium.sdk import Lium

lium = Lium()
# the cheapest available 1×A100 with at least 32 CPUs, chosen and rented in one call
rented = lium.rent(gpu_type="A100", min_cpus=32, name="demo", confirmed_only=True)
print(f"{rented.executor.huid} at ${rented.price_per_hour:.2f}/h")
ready = lium.wait_ready(rented.pod, timeout=600)   # None only if still starting after 600 s
print(lium.exec(ready, command="nvidia-smi", timeout=60)["stdout"])
lium.down(ready)
```

`wait_ready()` raises `PodStartError` — with `.pod`, `.status`, `.history` and `.cause` (what the backend recorded, e.g. `Container creation failed due to ... (failure_step: ssh_connect)`) — when the pod reaches `FAILED`/`CREATION_FAILED`/`STOPPED`/`BROKEN` or disappears from the pod list, so a dead pod is not mistaken for a slow one. Pass `on_poll=lambda pod, status, elapsed: ...` to be told about every poll. `lium up` is bounded by `--timeout SECONDS` (default 900) for the whole rent, prints `waiting for <pod>… <STATUS> (<n> s)` while it waits, and exits 1 naming the pod when the budget runs out; `--ready-timeout` caps only the wait.

A long job goes on a pod the caller keeps: `detach=True` starts it in the background and returns at once, and the pod stays up until you remove it. `lium.ls()` lists the nodes when you want to name one; `up(wait=True)` rents it and returns the ready pod.

```python
node = lium.ls(gpu_type="A100")[0]
pod = lium.up(executor_id=node.id, name="train", wait=True)
job = lium.exec(pod, command="python train.py", detach=True)   # {"pid", "log_path", "command"}
for gpu in lium.gpu_stats(pod):                                  # parsed nvidia-smi
    print(gpu.index, gpu.utilization_pct, gpu.memory_pct)
print(pod.to_dict())                                             # JSON-ready
# later: lium.down(pod)
```

`rent(confirmed_only=True)` requires a pod ID from the rental response or its replay. Without this option, `rent()` can recover by name after a lost reply. Names can be shared. If a request has an unknown outcome, check `lium.ps()` before renting again. A pod may already be billing.

For work that ends with your code, `rental()` rents a named node for a `with` block, waits for a confirmed ID and removes the pod on exit, even when your code raises. A pod whose `move()` on the same client failed stays and may still bill: it can hold the only copy of its files. After a confirmed move, remove the new pod yourself. Pass `termination_hours` so a pod whose rent was not confirmed still ends on its own.

```python
with lium.rental(executor_id=node.id, name="eval", termination_hours=2) as pod:
    result = lium.exec(pod, command="python eval.py", timeout=1800)
    print(result["stdout"])
```

`lium.pod_by_name("job")` finds a pod by name, huid or id.

`PodInfo.node_offline` flags a machine Lium sees as unavailable. `node_runtime_down` flags a failed container runtime. Both appear in `lium ps --format json`. A reboot can trigger an alert.

In `lium ps --format json`, `billing_paused` is true when Lium pauses compute billing on a normally billable pod. `lium describe <pod> --json` reports the same flag as `billing.paused`. A pod on an offline machine can still read `RUNNING` during a pause. A fast-deploy pod in `PENDING` can show `false` before compute billing starts.

```python
from lium.sdk import Lium, LiumError

lium = Lium()
for pod in lium.ps():
    if pod.node_offline or pod.node_runtime_down:
        print(pod.id, pod.name)
        if pod.cluster_id:
            print("Open the cluster on lium.io and use Replace node if available on the cluster bar.")
            continue
        try:
            options = lium.move_targets(pod)
        except LiumError as error:
            print(error)
            continue
        print(options["backup_completed_at"], options["backup_id"])
        for node in options["targets"]:
            print(node["executor_id"], node.get("country_code"), node.get("tier"), node["price_per_gpu"])
```

Confirm the outage and review the backup. Lium requests deletion of the old pod before restoring the backup. Local files outside the backup and later changes are lost. Moving ends any reserved term and may forfeit the deposit. If startup writes to a shared volume, confirm the old workload has stopped first.

Save the preview's `backup_id` with the pod ID before moving. Pass the reviewed IDs, price and tier. This example rejects backup changes (`backup_gone`), another tier (`conflict`) and prices above $2.51 per GPU-hour (`price_changed`, or `conflict` if the price rises while the machine is being rented).

```python
old = next(pod for pod in lium.ps() if pod.id == "<pod id>")
backup_id = "<backup id from the preview>"
receipt = {}
try:
    new = lium.move(
        old, executor_id="<node id>", expected_price_per_gpu_hour=2.50,
        expected_backup_id=backup_id, expected_tier="<tier>", receipt=receipt,
    )
except KeyboardInterrupt:
    if receipt:
        print(receipt["pod_id"], receipt["request_id"])
    raise
```

Ctrl-C as `move()` returns can raise a plain `KeyboardInterrupt`. Use a fresh `receipt` per call. It holds the confirmed new pod ID and the request ID (or `None` if unavailable). An empty receipt does not rule out a move. Do not retry or remove either pod after an interruption.

Omitting `expected_backup_id` selects the latest backup. If the preview showed no backup, pass `expected_backup_id=None` to stop if one appears at the next check. Moving without a backup requires `allow_empty=True` and loses files outside attached volumes.

- Before writing to a shared volume, check `lium.pod_events(old.id)` for `to_status=DELETED` with `reason=user_initiated`. If history is unavailable, check with an account-wide read key in the original workspace or ask support first. Always ask support first for `undeploy_failed` or bare metal (a whole server without a container).
- Once `ready = lium.wait_ready(new)` returns a pod, check `lium.restore_logs(ready)` for completion before using `<volume>/restored`.
- If startup or restore fails and you selected a backup, restore it before it expires. Pass the saved ID to `lium.restore(running_pod, backup_id=backup_id, restore_path=fresh_path)`. Choose a new or empty directory under `running_pod.volume_path` for `fresh_path`. For a workspace pod, give the ID to the billing owner and ask them to make this call with their API key for the original workspace and a running pod there.
- For `move_unavailable`, use the pod's page on lium.io, or support@lium.io for bare metal. For `already_moved`, keep the pod in `error.data["id"]` and do not move again. After `LiumRentOutcomeUnknownError` or `LiumMoveInterruptedError`, remove nothing and never retry. For `move_interrupted`, keep the new pod in `error.pod_id` and verify any restore. Otherwise send both pod IDs if available and any `error.request_id` to support@lium.io.

A server or a training run should outlive the call that starts it. `run_background()` starts it detached with a PID file, an exit-code file and a log on the pod (plus the process's boot id and start time in a `.id` file, so `status()` and `kill()` never take a PID reused after a pod restart for the job; a job without that file reads `gone` and is not signalled), and the returned `Job` knows how to wait for it:

```python
job = lium.run_background(pod, "vllm serve Qwen/Qwen3-8B --port 8000", name="vllm")
job.wait_for_port(8000, timeout=900)   # raises at once, with the log tail, if vllm dies first
print(job.logs(tail=20))
# later, from another process or agent turn:
job = lium.job(pod, "vllm")            # re-attach by name; job.status(), job.kill()
```

`lium.wait_for_port(pod, 8000)` probes a port without a job (a template that serves on start), and `lium.wait_ready(pod, ready_port=8000)` waits for RUNNING and the port together.
Multi-node clusters — N whole nodes on one InfiniBand/RoCE fabric, rented as one order, each with a private overlay address:

```python
offer = lium.clusters()[0]                                   # fabrics with free nodes
cluster = lium.up_cluster([n.id for n in offer.cheapest(2)], name="train", wait=True)
print(cluster.master_addr)                                   # 10.42.0.1 — MASTER_ADDR for torchrun
for pod in cluster.pods:
    lium.exec(pod, command=f"torchrun {cluster.torchrun_args(pod)} --nproc_per_node 8 train.py")
open("hostfile", "w").write(cluster.hostfile())              # mpirun / DeepSpeed
lium.rm_cluster(cluster)                                     # one DELETE /clusters/{id}; one result per member
```

`up_cluster()` raises `ClusterNotListedError` when the nodes are, or may be, rented but the pod list did not show a whole cluster (`.confirmed` says whether the API confirmed the order, `.pod_ids` and `.listed` what it named and what was listed): do not rent again, list the pods to find the cluster. `wait_cluster_ready()` raises `PodStartError` at once when a member fails or is missing from the pod list. `rm_cluster()` sends one `DELETE /clusters/{cluster_id}`: the API removes every member and answers one row per member (`pod`, `huid`, `name`, `node_rank`, `success`, `message`, `error`); a member that failed is reported and the rest are still removed, so call again to retry it. A 404 (the cluster is gone, or the API has no such route) raises `LiumNotFoundError` and nothing is removed; there is no per-pod fallback.

Full API reference: https://docs.lium.io/developers/sdk/reference

`lium.ssh(pod)` returns the pod's ssh command with `-i <key>` and the pinned host-key options
described under Configuration; pass `refresh=True` to rebuild it from the pod's current host and port
after a restart (`lium.refresh_pod(pod)` re-reads one pod by id or huid; `LiumNotFoundError` when it
is gone). `lium ps --format json` and `lium describe` (table and `--json`) show the same command
without `-i` as `ssh_command` (the key path lives in the SDK config, not in the pod record); the
JSON keeps the API's raw value as `ssh_cmd`.

## Binary Releases

- Supported binary targets: `darwin-amd64`, `darwin-arm64`, `linux-amd64`, `linux-arm64`
- Maintainers can build locally with `bash scripts/build.sh [macos|linux|all]` (Linux builds go through `Dockerfile.build`)
- A release is a GitHub release published on a `vX.Y.Z` tag (`.github/workflows/release.yml`): the version is the tag (hatch-vcs; nothing in the tree is bumped), the workflow builds the four binaries with `.sha256` checksums, uploads them (plus `install.sh`, a combined `checksums.txt` and the sdist/wheel) to the release and then clears the pre-release flag; a separate job publishes the sdist/wheel to PyPI as soon as the Python build passes, independent of the binaries. Create the release with `--prerelease` so `latest` does not point at it before the assets are uploaded.
- Changes are recorded as fragments in `changelog.d/` (one file per PR, named after its ticket; see `changelog.d/README.md`) and folded into `CHANGELOG.md` by `scripts/changelog.py` at release time.
