### Changed
- MCP `run_command` marks pod output as data (`output_notice`); `list_pods` returns the ssh command with host key options (`pod_ssh_command`) as `ssh_cmd`.
- `lium up --dockerfile` leaves `.env*` (except `.env.example`, `.env.sample` and `.env.template`), `.git`, `.ssh`, `.aws`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `id_dsa*`, `.netrc` and `.npmrc` out of the build context at any depth unless the ignore file re-includes them with `!`.
- `lium rm all` asks the same confirmation as `lium rm --all`.
- `lium exec` escapes markup and drops control characters in pod text shown in its error lines.
