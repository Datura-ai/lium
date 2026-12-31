"""Single source of truth for lium-miner-portal route paths.

Mirrored from ``lium-miner-portal/src/routes/``. A future portal migration
is a one-file change here.

Collateral / reclaim / switch-validator routes are intentionally absent:
the operator workflow that backs them was retired (collateral lifecycle
moved out of the portal, validators are no longer hot-swapped per
executor). Re-add only when a corresponding portal route is re-enabled.
"""

# Auth
LOGIN_EMAIL = "/auth/login-email"
LOGIN_FLEXIBLE = "/auth/login-flexible"
# second step for an account with an authenticator app (portal DAH-4455)
LOGIN_TOTP = "/auth/login-totp"
# the same second step in a browser page (passkey or code), polled by the CLI (DAH-7580)
CLI_LOGIN = "/auth/cli-login"
CLI_LOGIN_POLL = "/auth/cli-login/poll/{session_id}"
CLI_LOGIN_TOKEN = "/auth/cli-login/token"
LOGOUT = "/auth/logout"
ME = "/auth/me"
DISCORD_OAUTH_URL = "/auth/me/discord/oauth-url"
SET_EMAIL = "/auth/set-email"
SET_MACHINE_REQUEST_SUBSCRIPTION = "/auth/set-machine-request-subscription"
SET_PASSWORD = "/auth/set-password"

# Provider / miner
PROVIDER_OPT_IN = "/providers/opt-in"
MINER_OPT_IN = "/miners/opt-in"
MINERS = "/miners"
MINERS_OVERVIEW = "/miners/overview"

# Executors -- collection
EXECUTORS = "/executors"
PORT_CHECK = "/executors/port-check"
SYNC_EXECUTOR_MINER_PORTAL = "/executors/sync-executor-miner-portal"
SYNC_EXECUTOR_CENTRAL_MINER = "/executors/sync-executor-central-miner"
# Backward-compat alias for older snapshots that used "central-provider".
SYNC_EXECUTOR_CENTRAL_PROVIDER = "/executors/sync-executor-central-provider"

# Executors -- per-executor
EXECUTOR_BY_ID = "/executors/{id}"
UPDATE_PRICE = "/executors/{id}/update-price"
INTRO_PRICE = "/executors/{id}/intro-price"
UPDATE_GPU = "/executors/{id}/update-gpu"
UPDATE_TIER = "/executors/{id}/update-tier"
UPDATE_ADDRESS = "/executors/{id}/update-address"
EXECUTOR_PODS = "/executors/{id}/pods"
EXECUTOR_NOTICE_PERIOD = "/executors/{id}/notice-period"
EXECUTOR_MACHINE_ADDED = "/executors/{id}/machine-added"
EXECUTOR_MACHINE_REQUESTS = "/executors/{id}/machine-requests"
EXECUTOR_MIN_GPU_FOR_RENTAL = "/executors/{id}/min-gpu-count-for-rental"
EXECUTOR_VERIFICATION = "/executors/{id}/verification"

# Billing: the signed-in provider's own daily ledger (DAH-4627; `/billing` and `/billing/{hotkey}` are being retired)
PROVIDER_LEDGER_DAILY = "/provider-ledger/daily"

# Machine requests
MACHINE_REQUESTS = "/machine-requests"
MACHINE_REQUEST_BY_ID = "/machine-requests/{request_id}"

# Machines
MACHINES = "/machines"
ESTIMATED_REWARDS = "/machines/estimated-rewards"


__all__ = [
    "DISCORD_OAUTH_URL",
    "ESTIMATED_REWARDS",
    "EXECUTOR_BY_ID",
    "EXECUTOR_MACHINE_ADDED",
    "EXECUTOR_MACHINE_REQUESTS",
    "EXECUTOR_MIN_GPU_FOR_RENTAL",
    "EXECUTOR_NOTICE_PERIOD",
    "EXECUTOR_PODS",
    "EXECUTOR_VERIFICATION",
    "EXECUTORS",
    "CLI_LOGIN",
    "CLI_LOGIN_POLL",
    "CLI_LOGIN_TOKEN",
    "LOGIN_EMAIL",
    "LOGIN_FLEXIBLE",
    "LOGIN_TOTP",
    "LOGOUT",
    "MACHINE_REQUEST_BY_ID",
    "MACHINE_REQUESTS",
    "MACHINES",
    "ME",
    "MINER_OPT_IN",
    "MINERS",
    "MINERS_OVERVIEW",
    "PROVIDER_LEDGER_DAILY",
    "PROVIDER_OPT_IN",
    "SET_EMAIL",
    "SET_MACHINE_REQUEST_SUBSCRIPTION",
    "SET_PASSWORD",
    "SYNC_EXECUTOR_CENTRAL_MINER",
    "SYNC_EXECUTOR_CENTRAL_PROVIDER",
    "SYNC_EXECUTOR_MINER_PORTAL",
    "UPDATE_GPU",
    "UPDATE_ADDRESS",
    "UPDATE_PRICE",
    "UPDATE_TIER",
]
