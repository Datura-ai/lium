### Fixed
- `run_job`: when the pod did not become ready and its deletion failed, the job no longer schedules a removal in its place; the rent's own `termination_hours` ends the pod, and `cleanup` reports `"unknown"`.
