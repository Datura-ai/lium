### Fixed
- `lium gpu-splitting check` and `setup` say "already set up" and stop when Docker's storage already meets every
  requirement. Before, they planned a new disk or an XFS image file. `--device`, `--file` and `--size` still plan one.
- `lium gpu-splitting verify` checks the data-root Docker uses, also when it is not `/var/lib/docker`.
