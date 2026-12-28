### Fixed
- `lium up --gpu X --template_id <name>` rents your template of that name; the name went to the API as it was and came back as a 422. SDK: `Lium.up()` and `Lium.rent()` take a template's name or HUID as well as its ID.
- `lium up --gpu` adds "Ask providers for it: lium request …" only when no node matched. Any other refusal keeps the API's own error code and exits 3, or 6 for balance, budget and permission, instead of `node_selection_failed` (exit 1).
- `lium port-forward <pod> <port>` reaches a port the pod does not publish through an SSH tunnel, also a server that listens on `127.0.0.1` in the pod. A published port is reached as before.
- `lium describe` prints the SSH command on one line below the table, so it can be pasted.
### Changed
- `lium exec` on one pod shows the command's output while it runs, not when it has ended. `--json`, `LIUM_OUTPUT=json`, `--detach` and several pods are unchanged. SDK: `Lium.exec(on_output=)`.
