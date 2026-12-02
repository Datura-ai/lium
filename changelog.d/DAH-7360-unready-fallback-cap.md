### Fixed
- `run_job`: when the pod did not become ready and its deletion failed, the cleanup only retries the removal sent right after the rent (when the budget or deadline cutoff is the earlier end); otherwise the rent's own `termination_hours` ends the pod, and `cleanup` reports `"unknown"`.
