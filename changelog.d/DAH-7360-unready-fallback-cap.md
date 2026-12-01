### Fixed
- `run_job`: when the pod did not become ready and its deletion failed, the fallback removal was scheduled at the budget/deadline cutoff, which replaces the rent's `termination_hours`, so a pod that booted late could run past it. The fallback is now no later than the rent plus `termination_hours`, and is not sent once that time has passed.
