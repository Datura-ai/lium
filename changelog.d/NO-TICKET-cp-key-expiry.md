### Changed
- `lium cp` between pods restricts its one-off SSH key where the destination's sshd supports `restrict` (OpenSSH 7.2+) and adds a six-minute `expiry-time` on OpenSSH 9.1 or newer when the destination can calculate it. The rsync on the source pod uses a 300-second I/O inactivity timeout (`--timeout=300`).
- SDK downloads made with `Lium.rsync(..., download=True)` add `--munge-links --no-owner --no-group --no-devices --no-specials --chmod=u-s,g-s` when the local rsync accepts them.
