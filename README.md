<p align="center">
  <img src="assets/web-app-logo.png" alt="Lium Logo" width="120" />
</p>

<h1 align="center">Lium</h1>

<div align="center">
  <a href="https://docs.lium.io/developers/cli/quickstart">Quickstart</a>
  <span>&nbsp;&nbsp;•&nbsp;&nbsp;</span>
  <a href="https://lium.io/?utm_source=github">Website</a>
  <span>&nbsp;&nbsp;•&nbsp;&nbsp;</span>
  <a href="https://docs.lium.io/developers/cli/overview">CLI Docs</a>
  <span>&nbsp;&nbsp;•&nbsp;&nbsp;</span>
  <a href="https://docs.lium.io/developers/sdk">SDK Docs</a>
  <span>&nbsp;&nbsp;•&nbsp;&nbsp;</span>
  <a href="https://discord.gg/lium">Discord</a>
</div>

Rent GPUs on [Lium](https://lium.io) from your terminal or from Python. The `lium.io` package holds both the `lium`
command and the SDK. You pay per second until you remove the pod.

![Lium](https://github.com/user-attachments/assets/089e3a25-f246-4664-a069-1366d8357fe3)

## 1. Install

```bash
pip install lium.io                              # Python 3.10 – 3.14
curl -fsSL https://lium.io/install.sh | bash     # or a binary, no Python needed (macOS and Linux)
```

## 2. Set your key

```bash
lium signup --email you@example.com   # new here: creates the account and saves its API key
lium init                             # have an account: opens the browser and saves a key
```

On a machine with no browser, create a key at https://lium.io/api-keys and run `lium init --api-key <key>`, or
`export LIUM_API_KEY=<key>`. `lium balance` shows your balance; `lium topup` and `lium fund` add to it.

## 3. Rent

```bash
lium ls                               # one row per GPU type: nodes, lowest price
lium ls --gpu H100                    # every H100 node
lium up 1 --name demo --ttl 6h        # rent number 1 of the last list
lium up --gpu A100 --name demo --ttl 6h   # or the cheapest A100 node
```

`lium up` shows the price and asks before it rents, waits until the pod runs and opens SSH. `--ttl 6h` removes the pod
after six hours, so a forgotten one stops billing. `lium ls` also filters by `--count`, `--country`, `--max-price` and
`--tier`; see `lium ls --help`.

The number in front of a row points at the last list you printed. In scripts use the node's name from the Id column.

## 4. Run something

```bash
lium exec demo "nvidia-smi"           # run a command
lium scp demo ./train.py              # copy a file to the pod
lium exec demo "python train.py" -d   # start a long job in the background
lium ssh demo                         # open a shell
lium ps                               # your pods, with what each has cost so far
```

Keep your work under `/root`: on the standard templates that is the pod's volume, the only path `lium bk` can back up.
`/workspace` and `/tmp` are plain container disk. An attached volume (`--volume`) sits under `/mnt` and outlives the pod.

## 5. Stop

```bash
lium rm demo
```

Removing the pod ends the billing and deletes its files. Copy out what you need first: `lium scp demo -d <remote file>`.

## From Python

Send one function to a GPU. The pod is rented for the call and removed after it:

```python
import lium

@lium.machine(machine="A100", requirements=["torch"])
def gpu_name() -> str:
    import torch
    return torch.cuda.get_device_name(0)

print(gpu_name())
```

Or keep the pod in your own hands:

```python
from lium.sdk import Lium

lium = Lium()
rented = lium.rent(gpu_type="A100", name="demo", confirmed_only=True)
pod = lium.wait_ready(rented.pod, timeout=600)
print(lium.exec(pod, command="nvidia-smi")["stdout"])
lium.down(pod)
```

More: [SDK guide](https://docs.lium.io/developers/sdk) and
[SDK reference](https://docs.lium.io/developers/sdk/reference).

## Scripts and agents

- `--format json` (or `--json`) prints JSON on stdout. A failure prints one JSON object with a stable `code` on stderr
  and exits non-zero: [exit codes](https://github.com/Datura-ai/lium/blob/main/docs/exit-codes.md).
- Without a terminal the CLI never waits for an answer. Pass `-y` to rent or remove, and `--json` to `lium up`:
  it returns when the pod is ready and prints it, with the SSH command in `.pod.ssh_command`.
- The whole path for an agent, from key to removal:
  [docs/agents.md](https://github.com/Datura-ai/lium/blob/main/docs/agents.md).

<!-- mcp-name: io.github.Datura-ai/lium -->

`lium mcp` lets Claude, Cursor or any MCP host rent and use GPUs with your key. With
[uv](https://docs.astral.sh/uv/) there is nothing to install:

```json
{"mcpServers": {"lium": {"command": "uvx", "args": ["--from", "lium.io[mcp]", "lium.io", "mcp"]}}}
```

## Everything else

The [full reference](https://github.com/Datura-ai/lium/blob/main/docs/reference.md) has every command, option and setting:

| You want to | Look at |
|---|---|
| Know a job's cost before renting | `lium quote <node> --hours 2` |
| Open Jupyter | `lium up 1 --jupyter`, or `lium update <pod> --jupyter` |
| Move a pod whose machine died | Standalone: `lium move <pod>` (if it says `move_unavailable`, move it on lium.io; for bare metal write to support@lium.io). Cluster members: after a low-balance stop, top up and reboot to keep the files. After a failed reboot on a healthy node, choose **Reboot**. Otherwise, use **Replace node** if available on the portal's cluster bar. |
| Keep data between pods | `lium volumes`, `lium bk` (backups) |
| Rent several nodes on one fast network | `lium clusters` |
| Share an account, or cap what a key may spend | `lium workspaces`, `lium keys` |
| See what you spent | `lium spend`, `lium billing history` |
| Ask for a GPU that is sold out | `lium request <GPU>` |
| Rent out your own GPUs | `lium mine`, `lium provider` ([provider docs](https://docs.lium.io/developers/cli/reference/provider)) |

Need help? Ask on [Discord](https://discord.gg/lium).

## Development

```bash
git clone https://github.com/Datura-ai/lium.git && cd lium
uv sync --frozen --extra dev --extra provider
uv run pytest test/ -q
```

A PR that changes `lium/` adds a file in `changelog.d/`. CI and releases are described in the
[reference](https://github.com/Datura-ai/lium/blob/main/docs/reference.md#development).

## License

MIT, see [LICENSE](LICENSE).
