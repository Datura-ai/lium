### Added
- `lium ps` and `lium describe` say "billing paused" beside the status of a pod that is charged nothing right now, for example while its machine is down. JSON: `billing_paused` in `lium ps`, `billing.paused` in `lium describe`.
