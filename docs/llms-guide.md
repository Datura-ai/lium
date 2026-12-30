# Lium: full reference for agents

CLI and Python SDK {version}. A guide first, then every command, exit code and SDK method, read from the code of this version.

Lium rents GPUs by the hour, billed per second. A pod is a Docker container with root SSH and direct GPU access.

- Docs: https://docs.lium.io (add `.md` to a page URL for plain text). Dashboard: https://lium.io. REST API: https://lium.io/api/openapi.json
- Your version can differ: `lium <command> --help` has its options.

## Install

```bash
curl -fsSL https://lium.io/install.sh | bash      # one binary, no Python needed; updates itself
export PATH="$HOME/.lium/bin:$PATH"               # needed in the current shell
pip install -U lium.io                            # CLI and Python SDK instead (or: uv tool install lium.io)
```

## Rules for agents

1. **Key from the environment.** `LIUM_API_KEY` wins over `~/.lium/config.ini`. Prove it with `lium whoami --json` (key fingerprint, account, balance). `lium ls` and `lium templates` are public, so they prove nothing.
2. **Ask for JSON.** `--format json` or `--json`: the result is on stdout. A failure is one JSON object on the **last line of stderr**: `{"ok": false, "error": {"code", "message", "hint", "exit_code"}, "data"}`. `error.hint` says what to do next. `LIUM_OUTPUT=json` turns this on for every command. A wrong flag is plain text with exit 2.
3. **Never wait for a person.** Pass `-y` to `up`, `rm`, `reset-gpu`, `bk`, `fund`, `clusters up`. `lium up` opens an SSH session at the end unless you pass `--json` or `--no-ssh`.
4. **Give every pod a name and a `--ttl`.** A pod bills until it is removed, also when its job is dead.
5. **After an error during a rent, look before you retry.** The pod may exist and bill. Run `lium ps` first.
6. **Address pods by name, HUID or id**, not by row number. A row number works for 10 minutes in the same shell only.

**One command, one result?** Let Lium do the whole cycle: rent, copy in, run, copy out, remove.

```bash
lium job run "cd /root && python train.py" --gpu H100 --budget 5 --deadline 1h \
  --input train.py:/root/train.py --output /root/model.pt:model.pt --format json
```

It exits with 0, the command's own code, 124 (budget or deadline reached) or 1. The budget is approximate. An output over 10 GiB is not copied back although the exit code stays 0: check `missing_outputs`. One Python function: see [`@lium.machine`](#run-one-python-function-on-a-gpu).

## Account and key

Create an account only when the user asks for one. Never invent an email address.

```bash
lium signup --no-email --billing-key --json            # no mailbox needed, one request
lium signup --email ada@example.com --json             # the user's real address; prints the generated password
lium init --api-key "$KEY" --json                      # existing account: check and save a key, set up SSH
lium init --no-browser                                 # existing account, no key: prints a URL for the user to approve
lium init --session SESSION_ID                         # after the approval: saves the key
lium whoami --json
```

- `--no-email` returns a **fingerprint**: a 32-character password, not biometrics. It is the only login at https://lium.io/login and is shown once. Nobody can recover it. Give it to the user for their password manager. Never put it in a pod, log, commit or ticket.
- Without the CLI: `curl -fsS -X POST https://lium.io/api/auth/signup -H 'Content-Type: application/json' -d '{}'` returns `fingerprint` and `api_key`. When `api_key` is `null`, sign in with the fingerprint and make a key at https://lium.io/api-keys.
- `signup` refuses to run while a key is already saved. Email confirmation is not needed to rent.
- Ordinary approval, which `lium init` asks for, gives the key the scopes `read`, `rent` and `manage`, never `billing`: it cannot charge a saved card, send credit to another account or change Auto Top Up. An Auto Top Up the user has on still charges their card when the balance runs low.
- A read-only approval grants only `read`, so it cannot rent: `up` fails with `missing_scope`, exit 6. A key sees either every pod of the account (`account`) or only the pods it created (`own`), so an empty `lium ps` does not prove that no pod is running.
- A new account starts at zero. Add funds before the first rent.
- The CLI makes and registers an SSH key by itself. It uses `LIUM_SSH_KEY_PATH`, else `ssh.key_path` in the config, else the first of `~/.ssh/id_ed25519`, `id_rsa`, `id_ecdsa`.
- The curl examples below need the key in `LIUM_API_KEY`. To load the saved key without printing it:

```bash
export LIUM_API_KEY="${LIUM_API_KEY:-$(awk -F' *= *' '/^\[/{s=$0} s=="[api]" && $1=="api_key"{print $2}' ~/.lium/config.ini)}"
```

## Balance and top-up

To rent, the balance must cover 15 minutes of the node's price plus 15 minutes of each open pod. Some older accounts need more. Otherwise `up` fails with `insufficient_balance`, exit 6.

```bash
lium balance --json                                                # {"balance": ..., "balance_usd": ...}
lium topup currencies --json                                       # stablecoins and networks
lium topup create -a 10 -c USDC -n base --json                     # any API key: send exactly crypto_amount to deposit_address
lium topup link -a 10 --wait 900 --json                            # card page: a default personal API key works; team keys do not (ask the billing owner)
lium topup card -a 10 --yes --wait 60 --json                        # charges a card saved on the account; needs the billing scope
lium topup wait --above 0 --timeout 900 --json                     # wait for a payment that is on its way
lium fund -w default -a 1.5 -y                                     # from a TAO wallet; -a is TAO (USD with --alpha or --gamma)
```

- Give the payment details to the user. Charge their saved card only when they asked for it.
- A card payment costs 3% more than the credit it adds. A person saves a card with **Add card** on https://lium.io/billing; paying through a `topup link` page does not save it. The bank may still ask for a confirmation: the answer then holds a `next_action_url` for the cardholder.
- `topup card` and `transfer` need the `billing` scope. An ordinary key gets `missing_scope`. Outside a workspace, `LIUM_BILLING_API_KEY` wins. Otherwise, exporting `LIUM_API_API_KEY` or `LIUM_API_KEY` skips the saved billing key from `lium signup --billing-key`. `fund --gamma` needs `billing` on the login key itself.
- `--wait` prints the invoice or link on stderr first. When time runs out it exits 3 with `credit_not_seen`: resume with `topup wait`, do not pay again.
- To cap an agent, set a budget on its key at https://lium.io/api-keys (a key from `lium init` too). A new approval makes a new key: set the budget again. At the budget its pods are deleted and rents fail with `API_KEY_BUDGET_EXCEEDED`.

## Find a node

```bash
lium ls --gpu H100 --format json                                              # cheapest $/GPU first
lium ls --gpu RTX4090 --country US,CA --max-price 0.60 --tier secure --format json
lium ls --min-vram 80 --min-cuda 12.8 --reliable --format json
lium ls --gpu H200 --nvlink --min-download 1000 --format json
lium ls --min-vram 24 --format json | jq -r 'map(select(.disk_gb >= 500))[0:5][] | "\(.id) \(.config) $\(.price_per_hour)/h \(.country) \(.disk_gb) GB"'
lium quote NODE_ID --hours 24 --format json                                   # cost of a job on that node, no key needed
```

- `--max-price` is per GPU-hour. `--min-vram` is per GPU in GB. There is no disk filter: use `disk_gb` (free) with `jq`.
- Main fields: `id`, `huid`, `gpu_type`, `gpu_count`, `available_gpu_count`, `min_gpu_count_ssh_only`, `price_per_gpu_hour`, `price_per_hour`, `country_code`, `vram_gb`, `disk_gb`, `download_mbps`, `max_cuda_version`, `tier`, `link`, `p2p`.
- `gpu_count` in `ls` is what the node has and `available_gpu_count` what is free. In `lium ps`, `gpu_count` is what your pod has.
- `--count N` lists nodes with **exactly** N GPUs free. When there are none, stdout is `[]` and stderr shows `lium up <id> -c N` lines for larger nodes.
- `tier`: **secure** should stay on the same GPUs. **flex** may move to other GPUs of the same model, with a short break. **spot** can be taken back at any time. An `id` that ends in `:spot` is a Secure node offered as Spot: `lium up` with that `id` rents it at the Spot price, and a Secure renter can take it too.
- No match prints `[]` with exit 0. An unknown GPU name is `unknown_gpu_type`, exit 2.
- Prices without an account: https://lium.io/pricing.json (one row per model) and https://lium.io/api/public/v1/nodes (every free node). Providers set the prices and they move.

## Rent

```bash
# By GPU name: 1 GPU on the cheapest matching node
POD=$(lium up --gpu H100 --name train-1 --ttl 4h -y --json 2>up.err | jq -r .pod.huid)

# A node you chose, all its free GPUs
lium up NODE_ID --name train-8 --ttl 4h -y --json

# 1 GPU of an 8-GPU node
NODE=$(lium ls --gpu H200 --format json | jq -r 'map(select(.gpu_count == 8 and .available_gpu_count >= 1 and .min_gpu_count_ssh_only == 1))[0].id')
lium up "$NODE" -c 1 --name one-gpu --ttl 4h -y --json

# 8 GPUs, removed again if the container sees fewer than it bills
lium up --gpu H200 -c 8 --name train-8 --ttl 6h --verify-gpus --strict-gpus -y --json
```

- **`lium up NODE_ID` without `-c` rents and bills every free GPU of the node.** With `--gpu` the default is 1 GPU.
- `up --gpu` also takes `--country`, `--min-cpus` and `--ports`. It has no tier or price filter and can pick a spot node. When that matters, choose from `ls` and rent by `id`.
- `--json` prints `{"pod": {...}}` when SSH answers: the fields of one `lium ps` row, `termination_time`, and `gpu_verification` with `--verify-gpus`.
- `--ttl 4h` and `--until "tomorrow 01:00"` (local time) are set as soon as the pod exists. `--budget 12.50` is set only once the pod is ready, so add `--ttl`.
- `--timeout` (default 900 seconds) limits finding a node, renting it and waiting for the pod.
- Billing on the default image starts when the pod is RUNNING. On any other image it starts at the deploy request and includes the image pull. A pod that ends in `CREATION_FAILED` is not charged.

### When `up` fails

```bash
tail -n 1 up.err | jq -r '.error.code, .error.hint, .data.pod_id // empty'
lium describe POD_ID --json          # events and cause, also after the pod is gone
lium logs POD                        # container output, while the pod is listed
lium rm POD_ID -y
```

A `data.pod_id` in the error means the pod exists and can bill: remove it, do not run `up` again. `pod_not_ready` means it is still starting. `rent_outcome_unknown` means the answer was lost: check `lium ps`. For a node that fails twice, choose another one, or filter with `lium ls --reliable`.

### Own image, private image, template

```bash
lium up --gpu A4000 --image pytorch/pytorch:2.4.0-cuda12.4-cudnn9-runtime --cmd "sleep infinity" --internal-ports 22,8000 --ttl 2h -y --json
lium up --gpu H100 --image vllm/vllm-openai:latest -e HF_TOKEN="$HF_TOKEN" --internal-ports 22 --ttl 2h -y --json
lium up --gpu A4000 --dockerfile ./Dockerfile --ttl 2h -y --json       # built remotely
lium templates pytorch --format json | jq -r '.[] | "\(.id) \(.docker_image):\(.docker_image_tag)"'
lium up --gpu H100 -t TEMPLATE_ID --ttl 2h -y --json
```

- Do not expose vLLM's port 8000: its `--api-key` does not protect every path. Reach it with `lium port-forward POD 8000`, or put a proxy in front that checks a key on every path.
- Without `-t` or `--image` you get the PyTorch template that fits the node's driver. It starts fastest.
- Base images (`pytorch/pytorch`, `nvidia/cuda`, `ubuntu`) exit at once without `--cmd "sleep infinity"`. Keep port 22 in `--internal-ports`. Debian or Ubuntu based images are the safe choice.
- The image's CUDA version must not be above the node's `max_cuda_version`. GB10 nodes are ARM: the image needs a `linux/arm64` build.

The CLI has no command to create a template or to log in to a registry. Use the API:

```bash
API=https://lium.io/api
# Private registry only: store the login once
CRED=$(curl -fsS -X POST $API/docker-credentials/ -H "X-API-Key: $LIUM_API_KEY" -H 'Content-Type: application/json' -d @- <<EOF | jq -r .id
{"docker_username": "USER", "docker_password": "$REGISTRY_TOKEN", "registry": "ghcr.io"}
EOF
)

TEMPLATE=$(curl -fsS -X POST $API/templates -H "X-API-Key: $LIUM_API_KEY" -H 'Content-Type: application/json' -d '{
  "name": "my-app", "docker_image": "ghcr.io/USER/app", "docker_image_tag": "v1",
  "volumes": ["/root"], "internal_ports": [22, 8000], "environment": {"MODE": "prod"},
  "startup_commands": "sleep infinity", "docker_credential_id": "'"$CRED"'"}' | jq -r .id)

lium up --gpu H100 -t "$TEMPLATE" --ttl 2h -y --json
```

Leave out `docker_credential_id` for a public image. Set `volumes` yourself: the default is `/workspace`. Templates are private unless you send `"is_private": false`; never put secrets in a public one. In Python: `Lium().create_template(...)` (public images only).

**Change a running pod.** Both calls restart it and keep only the pod's volume (see Storage) and an attached Volume (`/mnt`). Back up the rest first.

```bash
POD_ID=$(lium ps "$POD" --format json | jq -r '.[0].id')
curl -fsS -X PUT $API/pods/$POD_ID/switch-template -H "X-API-Key: $LIUM_API_KEY" -H 'Content-Type: application/json' -d "{\"template_id\": \"$TEMPLATE\"}"
python3 -c "from lium.sdk import Lium; Lium().edit('$POD_ID', internal_ports=[22, 8000])"     # open a port, keep the rest of the template
```

## Run work

```bash
lium exec "$POD" --json "nvidia-smi -L"             # exit code = the remote command's exit code
lium exec "$POD" --script setup.sh                  # a multi-line script; local stdin is never forwarded
lium exec "$POD" -e WANDB_MODE=offline "python eval.py"
```

With `--json`, read `.results[0].stdout`, `.stderr` and `.exit_code`. When the remote command fails, that object is still on stdout. When the CLI itself fails (pod gone, API error), stdout is empty and the error is on stderr. Without `--json` the first line is `Executing on <pod>`.

**Long jobs run detached.** Otherwise `exec` waits until every process that holds its output has ended.

```bash
lium exec "$POD" -d --log /root/train.log "cd /root/project && python train.py; echo \$? > /root/train.exit"
lium exec "$POD" "cat /root/train.exit 2>/dev/null || echo running; tail -n 5 /root/train.log"
```

- `-d --json` returns `.results[0].pid` and `.log`. Do not `tail -f` through `exec`: it never returns.
- Stop a job by PID: `lium exec "$POD" "kill PID"`. Never `pkill -f name` in a one-liner: it matches its own shell and kills your session.
- `lium logs "$POD"` shows the container's main process only, not what you started with `exec`. Right after `up` it can answer 404 for a few seconds.
- GPU load: `lium exec "$POD" "nvidia-smi --query-gpu=index,utilization.gpu,memory.used --format=csv,noheader"`. Zero for several minutes means the job loads data, is stuck or is dead: read its log.
- First start takes time: about 1 minute to SSH, minutes for `pip install vllm`, up to 25 minutes for a sharded 70B+ model. Check that the model name exists on Hugging Face before you rent.

## Copy files

```bash
lium scp "$POD" ./train.py /root/train.py                          # one file up
lium scp "$POD" /root/out/model.safetensors ./out -d               # one file down
lium rsync "$POD" ./project /root/project --exclude .git           # directory up; run it again to resume
lium exec "$POD" "tar czf /root/out.tgz -C /root out" && lium scp "$POD" /root/out.tgz . -d      # directory down
lium cp pod-a:/root/ckpt/ pod-b:/root/ckpt/                        # pod to pod; both need rsync
```

For a large directory down, use plain `rsync` over the pod's SSH command. It resumes. The pod needs `rsync` too (`lium rsync` installs it by itself):

```bash
lium exec "$POD" "apt-get update -qq && apt-get install -y -qq rsync"
SSH_COMMAND=$(lium ps "$POD" --format json | jq -r '.[0].ssh_command')
rsync -a --partial --inplace -e "${SSH_COMMAND% root@*} -i $HOME/.ssh/id_ed25519" "${SSH_COMMAND##* }:/root/out/" ./out/
```

Upload speed differs a lot between nodes. Send big results from the pod straight to Hugging Face or S3.

## Ports, Jupyter, a second SSH key

```bash
lium ps "$POD" --format json | jq '.[0] | {ip, ports, ssh_command, jupyter_url}'     # ports: internal -> external
lium update "$POD" --jupyter                                       # on the first exposed port besides SSH; the URL is jupyter_url
lium port-forward "$POD" 8000 -l 3000                              # localhost:3000 -> port 8000 in the pod, exposed or not
curl -fsS -X POST $API/pods/$POD_ID/multiple-ssh-keys -H "X-API-Key: $LIUM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"user_public_keys": ["ssh-ed25519 AAAA... colleague"]}'     # works at once, no restart
```

- Only ports in the `ports` map are reachable: `http://<ip>:<external port>`. Bind the server to `0.0.0.0` on the internal port. The port is public, so give the service a password or key that covers every path.
- Ask for ports when you rent: `--ports 3`, or `--internal-ports 22,8000` with `--image`. `up --jupyter` installs Jupyter at the start. To open a port later, see "Change a running pod".
- `lium port-forward` runs until you stop it. It also reaches ports that are not exposed and servers on `127.0.0.1` in the pod; those go over SSH.
- `lium ssh-keys sync` registers keys for new pods only.

## Lifetime and restart

```bash
lium rm "$POD" --in 30m -y                     # stop 30 minutes from now; run again to extend or shorten
lium rm "$POD" --at "tomorrow 01:00" -y        # local time
lium schedules list                            # then cancel by its row number:
lium schedules rm 1
lium reboot "$POD"                             # no prompt. Stops processes, keeps files
lium reset-gpu "$POD" -y                       # hung GPU: stops all processes, keeps files
```

A reboot replaces the container. Files in its writable layer, including those in `/tmp`, and the images and volumes of Docker inside the pod (`/var/lib/docker`) survive only if the node still has the old container. Otherwise only the pod's volume and `/mnt` come back, and the pod's events say so. A template switch or an edit always starts from the image and keeps only those two. If the pod's last edit or template switch failed or timed out, the next reboot applies it and also keeps only those two, even if the old container is running again.

## Storage

| Path | What it is |
|---|---|
| The pod's volume: `/root` on most templates, `/workspace` with `--image`, else what the template's `volumes` says | Backups and encryption cover only this. Gone when the pod is removed. |
| Every other path, such as `/tmp` | Plain container disk. Fast scratch. Not backed up. Gone with the pod, a template switch or an edit. |
| `/mnt` | A Volume you attach. Survives pods. Storage and every read are billed. |

The pod's volume is encrypted by default. Large writes are about 4 times slower there and many small files much slower. Hugging Face and Ollama caches are kept on a fast plain path by themselves on new pods. For heavy small-file work use `/tmp`, or rent with `--no-volume-encryption`. Keep code, checkpoints and results in the pod's volume: the examples here use `/root`, so write `/workspace` on a pod rented with `--image`. In Python `pod.volume_path` names it.

**A Volume on two machines.** It needs one completed top-up. There is no locking, so do not write the same file from both. A Volume cannot be detached from a pod.

```bash
lium volumes new data                                              # then read the HUID:
lium volumes list
lium up --gpu RTX4090 --name a -v id:brave-fox-3a --ttl 4h -y --json
lium up --gpu RTX4090 --name b -v id:brave-fox-3a --ttl 4h -y --json
lium reboot "$POD" --volume-id brave-fox-3a                        # attach to a running pod that has none
```

**Backups.** Every new pod gets a free backup of its volume each hour, kept for 2 days, without caches and credentials. It pauses above 500 GB; `--no-backup` turns it off. Your own schedule needs a paid top-up and is billed for what it stores, also after the pod is gone.

```bash
lium bk now "$POD" -n before-change                                # one backup now
lium bk set "$POD" --path /root/checkpoints --every 6h --keep 7d -y
lium bk logs "$POD"                                                # backup ids and status
lium bk restore "$POD" --id BACKUP_ID --to /root/restored -y       # a new or empty folder, never /root itself
lium bk restore-logs "$POD"
lium up --gpu H100 --restore-backup BACKUP_ID --restore-to /root/restored --ttl 4h -y --json
```

A backup that says COMPLETED can still be missing files outside its path. Check its size and list the restored folder before you delete the source.

## Sold out, and more than one machine

```bash
lium request B200 -n 8                                             # ask providers for it
lium request B200 -n 8 --auto-rent --max-price 4.5 --hours 24      # and rent the first match
lium clusters --format json                                        # nodes on one InfiniBand/RoCE fabric
lium clusters up 1 --nodes 2 -n job --ttl 12h -y --format json     # 1 = row of the list above
lium clusters show job --torchrun 0                                # torchrun flags for rank 0; --hostfile for mpirun
lium clusters rm job -y
```

A cluster bills all GPUs of every node. Rank N is at `10.42.0.<N+1>`. Use that network for setup only; NCCL uses the RDMA devices. With `NCCL_DEBUG=INFO` the log must show `NET/IB` or `NET/OFI`, not `NET/Socket`.

## Cost, removal, proof

```bash
lium spend --format json | jq '{burn_per_hour, runway_hours}'      # now, estimated
lium billing history --format json | jq '.total, (.pods[] | {pod_id, total, billed_seconds})'    # charged, removed pods included
lium record POD_ID --format json                                   # one pod: hardware, times, why it ended, cost
lium rm "$POD" -y --format json                                    # add --rating 1-5 --feedback "..." when the node was good or bad
lium ps --format json | jq length                                  # 0 = no pod runs
lium clusters ps --format json                                     # no cluster runs
lium volumes list                                                  # Volumes keep billing: lium volumes rm HUID -y
```

Copy your results first: removal cannot be undone. `lium rm -a -y` removes every pod of the account, also other people's on a shared one. Do downloads, preprocessing and uploads on a cheap node, not on an 8-GPU one.

## A complete unattended run

```bash
#!/usr/bin/env bash
set -euo pipefail
NAME=job-$(date +%s)-$$-$RANDOM                                         # unique: the trap removes the pod by this name
trap 'lium rm "$NAME" --name-only -y >/dev/null 2>&1 || true' EXIT      # also after an error; results are copied before the end

lium up --gpu H100 -c 1 --name "$NAME" --ttl 4h --verify-gpus --strict-gpus -y --json > pod.json
lium rsync "$NAME" ./project /root/project
lium exec "$NAME" "cd /root/project && python3 -m venv --system-site-packages /root/venv && /root/venv/bin/pip install -q -r requirements.txt"
lium exec "$NAME" -d --log /root/train.log "cd /root/project && /root/venv/bin/python train.py; echo \$? > /root/train.exit"

while :; do
  RC=0; OUT=$(lium exec "$NAME" --json "cat /root/train.exit 2>/dev/null || echo running") || RC=$?
  [ "$RC" -eq 5 ] && { echo "the pod is gone"; exit 1; }                # any other CLI error: try again
  [ "$RC" -eq 0 ] && STATE=$(jq -r '.results[0].stdout' <<<"$OUT" | tr -d '[:space:]') && [ "$STATE" != running ] && break
  sleep 30
done

lium scp "$NAME" /root/train.log . -d
[ "$STATE" = 0 ] || { echo "train.py failed with $STATE, see train.log"; exit 1; }
lium exec "$NAME" "tar czf /root/out.tgz -C /root/project out"
lium scp "$NAME" /root/out.tgz . -d
```

The trap removes the pod in every case. To keep a failed pod for a look, drop the trap and rely on `--ttl`.

## Errors

| Exit | Meaning | Do |
|---|---|---|
| 1 | general failure, or part of a batch failed | read `error.message`; the message names the failed pods |
| 2 | bad arguments, no key, `confirmation_required`, `stale_pod_index` | fix the command |
| 3 | API refused or failed: 401, 404, 429, 5xx | 401: `lium whoami`, fix the key. Others: wait, retry a few times. After a rent check `lium ps` first. Never repeat `lium move` on your own, whatever the exit code. After its `rent_outcome_unknown` remove no pod: the old one may hold the only copy of the files. Write to support@lium.io with the pod's ID |
| 4 | SSH does not answer | the pod may still boot: retry |
| 5 | pod not found | `lium ps`; `lium describe POD_ID` for a removed pod |
| 6 | not allowed: `insufficient_balance`, `missing_scope`, `API_KEY_BUDGET_EXCEEDED` | stop and tell the user. Never repeat a `transfer_outcome_unknown` |

`lium exec` and `lium job run` return the remote command's code instead. A pod that disappeared: `lium describe POD_ID --json` and `lium audit --pod POD_ID --json` name the reason and who did it.

## First hour on a pod

- **`pip install` fails with "externally managed environment".** Use a venv that sees the image's torch: `python3 -m venv --system-site-packages /root/venv`. Or `export PIP_BREAK_SYSTEM_PACKAGES=1`.
- **Missing tools.** The default image has no `ffmpeg`, `rsync`, `jq`, `tmux`, `git-lfs`, `nvcc` or `libnuma1`: `apt-get update && apt-get install -y ...` as root. SGLang needs `libnuma1`; without it you get misleading "kernel not found" errors. `nvcc` is in `-devel` image tags.
- **Blackwell (B200, B300, RTX PRO 6000, RTX 50x0)** needs PyTorch for CUDA 12.8 or newer: `lium templates --arch blackwell`, or `pip install torch --index-url https://download.pytorch.org/whl/cu130`. Older builds fail with `no kernel image is available`.
- **FlashAttention-3 is for H100 and H200 only.** On Blackwell use FlashAttention-4 or PyTorch SDPA.
- **Model downloads:** `export HF_HOME=/root/hf`. Gated models need `HF_TOKEN`.
- **Pods can restart or move.** Write checkpoints and make the job able to resume.
- **Before a big multi-GPU job** check the wiring and the download speed, in the first minutes of the rent:

```bash
lium exec "$POD" "nvidia-smi topo -m; nvidia-smi topo -p2p r"
lium exec "$POD" "curl -o /dev/null -sS -w '%{http_code} %{speed_download} B/s\n' 'https://speed.cloudflare.com/__down?bytes=50000000'"
```

`NV#` between all GPUs is NVLink. `PIX`, `PHB`, `NODE` or `SYS` is PCIe, which is much slower for tensor parallel or FSDP jobs. `NS` in the second table means no direct GPU-to-GPU reads; if NCCL fails there, start the job with `-e NCCL_P2P_DISABLE=1`. One process per GPU does not need any of this. At 45 MB/s a 750 GB checkpoint takes 4.6 hours, at 1 GB/s 12.5 minutes: change the node when it is too slow. `download_mbps` in `ls` does not predict Hugging Face speed.

## Run one Python function on a GPU

`@lium.machine` rents the cheapest matching node, ships the function, installs `requirements`, streams its output, returns the result and removes the pod.

```python
import lium

@lium.machine(machine="RTX4090", requirements=["transformers", "accelerate"], timeout=600, keep_warm=300)
def generate(prompt: str) -> str:
    from transformers import pipeline                    # import inside: only this function travels
    pipe = pipeline("text-generation", model="HuggingFaceTB/SmolLM2-135M-Instruct", device_map="cuda")
    return pipe(prompt, max_new_tokens=64)[0]["generated_text"]

try:
    print(generate("Who discovered penicillin?"))
    print(generate("Name one antibiotic."))              # reuses the warm pod
finally:
    generate.close()                                     # remove the warm pod now
```

- `machine` is `"RTX4090"` or `"2xH200"`. The count is 1 by default.
- Return plain Python values or numpy arrays, not tensors. Torch is already in the default image: do not list it in `requirements`.
- The pod's removal is scheduled at `timeout` + 15 minutes (plus `keep_warm`).
- `generate.map(items)` runs a batch on one pod. `generate.local(x)` runs it on your machine.

## Use Lium as MCP tools

`lium mcp` (from `pip install "lium.io[mcp]"`) is a local MCP server that lists, rents, runs commands on and removes pods. The hosted server https://docs.lium.io/mcp needs no key: live prices and docs search. https://docs.lium.io/mcp/account can also rent, after a login.

## Python SDK

`pip install -U lium.io` installs the SDK and the CLI. The old package `lium-sdk` is deprecated.

```python
from lium.sdk import Lium, Config

lium = Lium()                                     # LIUM_API_KEY, else [api] api_key in ~/.lium/config.ini
lium = Lium(Config(api_key="...", ssh_key_path="/root/.ssh/id_ed25519"))      # Lium() has no api_key argument
lium.balance()                                    # raises LiumAuthError on a bad key
```

`Lium()` raises `ValueError` without a key. The SSH key is `LIUM_SSH_KEY_PATH`, else `ssh.key_path` in the config, else the first of `~/.ssh/id_ed25519`, `id_rsa`, `id_ecdsa`. Its public half is registered on the first rent.

Arguments after `*` are keyword-only: `lium.exec(pod, command="nvidia-smi")`. A `pod` argument is a `PodInfo` from `ps()`, `pod_by_name()` or `wait_ready()`, not an id, unless its signature says so.

**Retries.** Requests time out after 30 seconds. Reads are tried up to 3 times on 429, 5xx and connection errors. Calls that change something are repeated only after a 429. After a failed rent, check `ps()` before you rent again, and give every pod a unique `name`.

**One command on a GPU.** Rents, uploads, runs, downloads and removes. It does not raise for the job's outcome.

```python
r = lium.run_job(command="cd /root && python train.py", gpu_type="H100", max_cost_usd=5, deadline_s=3600,
                 inputs={"train.py": "/root/train.py"}, outputs={"/root/model.pt": "model.pt"})
print(r.status, r.exit_code, r.cleanup, r.cost_usd, r.missing_outputs)
```

`status` is `succeeded`, `failed`, `timed_out`, `budget_exhausted`, `rent_failed`, `boot_failed` or `error`. When `cleanup` is `unknown`, a pod may still bill: check `ps()`. Further arguments go to `rent()`.

**A longer job that you follow yourself.** `rental()` removes the pod however the block ends.

```python
import time, uuid
from lium.sdk import Lium, LiumError

lium = Lium()
nodes = [n for n in lium.ls(gpu_type="H200", gpu_count=8, reliable=True) if n.tier != "spot" and n.price_per_gpu <= 4]
if not nodes:
    raise SystemExit("no matching node")
node = min(nodes, key=lambda n: n.price_per_gpu)

with lium.rental(executor_id=node.id, gpu_count=8, name=f"job-{uuid.uuid4().hex[:6]}",
                 timeout=900, termination_hours=6) as pod:          # 6 hours: the server's own stop
    seen = len(lium.gpu_stats(pod))
    if seen != pod.gpu_count:
        raise LiumError(f"billed {pod.gpu_count} GPUs, the container sees {seen}")

    lium.exec(pod, command="apt-get update -qq && apt-get install -y -qq rsync")       # Lium.rsync needs it on the pod
    lium.rsync(pod, local="./project/", remote="/root/project/", exclude=[".git"])
    job = lium.run_background(pod, "python train.py", name="train", workdir="/root/project")
    while job.is_running():
        print(job.logs(tail=3))
        time.sleep(60)
    lium.rsync(pod, local="./out/", remote="/root/project/out/", download=True)       # resumes when repeated
    print("exit code", job.poll())
```

**Own template, and swapping it on a running pod.**

```python
t = lium.create_template("my-app", "myuser/app", docker_image_tag="v1", ports=[22, 8000],
                         start_command="sleep infinity", volumes=["/root"], environment={"MODE": "prod"})
lium.wait_template_ready(t.id)
lium.switch_template(pod, template_id=t.id)       # restarts the pod; keeps only /root and an attached Volume
```

A private image needs `docker_credential_id`: create the template with the REST call under "Own image, private image, template", then use its id here.
