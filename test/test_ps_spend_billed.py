"""`lium ps` / `describe` Spend is what the billing statement debited, not uptime x price (DAH-8320).

Hours a pod was billed at 0 (its node unavailable) used to show as spend. Uptime x price is shown only
when the statement has no row for the pod, and then labelled as an estimate.
"""

import io
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from rich.console import Console

from lium.cli.describe import display as describe_display
from lium.cli.ps import display, selection
from lium.sdk import PodInfo

CREATED = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=10)


def _pod(pod_id: str, price: float = 2.0) -> PodInfo:
    executor = SimpleNamespace(
        ip="203.0.113.7", price_per_hour=price, gpu_type="A4000", gpu_count=1, specs={}, id="e",
        gpu_model="", driver_version="", max_cuda_version=None, link=None, nvlink=None, p2p=None,
        interconnect=None, location=None, tier=None, docker_in_docker=None,
        effective_download_speed_mbps=None, effective_upload_speed_mbps=None,
    )
    return PodInfo(
        id=pod_id, name="train", huid=f"huid-{pod_id}", status="RUNNING", ssh_cmd="ssh root@203.0.113.7 -p 20301",
        ports={"22": 20301}, created_at=CREATED.isoformat(), updated_at="", executor=executor,
        template={"name": "pytorch"}, removal_scheduled_at=None, jupyter_installation_status=None, jupyter_url=None,
    )


class _Lium:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.calls = rows or [], error, []

    def billing_statement(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"total": sum(r["total"] for r in self.rows), "pods": self.rows}


def _table_text(pods, billed) -> str:
    table, _ = display.build_pods_table(pods, billed=billed)
    out = io.StringIO()
    Console(file=out, width=160, force_terminal=False).print(table)
    return out.getvalue()


def test_an_unbilled_window_is_not_spend_ps_and_describe_show_the_statement_total():
    # 10 h at $2/h is $20 of uptime, but the node was unavailable for 7 h billed at 0: the ledger debited $6
    pod = _pod("p1")
    lium = _Lium(rows=[{"pod_id": "p1", "total": 6.0}])

    billed = display.billed_totals(lium, [pod])

    view = display.compact_pod(pod, billed=billed)
    assert (view["spent_usd"], view["spent_estimated"]) == (6.0, False)
    text = _table_text([pod], billed)
    assert "$6.00" in text and "$20.00" not in text and "~" not in text
    manifest = describe_display.build_manifest(pod, {}, billed=billed)
    assert (manifest["billing"]["spent_usd"], manifest["billing"]["spent_estimated"]) == (6.0, False)


def test_a_pod_with_no_statement_row_shows_a_labelled_uptime_estimate():
    pod = _pod("p1")
    billed = display.billed_totals(_Lium(rows=[]), [pod])

    view = display.compact_pod(pod, billed=billed)
    assert view["spent_estimated"] is True and round(view["spent_usd"]) == 20
    # uptime keeps running after CREATED was taken at import, so only the whole dollars are fixed
    assert re.search(r"~\$20\.\d\d", _table_text([pod], billed))
    manifest = describe_display.build_manifest(pod, {}, billed=billed)
    assert manifest["billing"]["spent_estimated"] is True and round(manifest["billing"]["spent_usd"]) == 20


def test_one_statement_call_covers_every_listed_pod_from_the_oldest_rental_day():
    older = _pod("p2")
    older.created_at = (CREATED - timedelta(days=3)).isoformat()
    lium = _Lium(rows=[{"pod_id": "p1", "total": 6.0}, {"pod_id": "p2", "total": 50.0}])

    billed = display.billed_totals(lium, [_pod("p1"), older])

    assert billed == {"p1": 6.0, "p2": 50.0}
    assert len(lium.calls) == 1
    assert lium.calls[0]["start_day"] == (CREATED - timedelta(days=3)).strftime("%Y-%m-%d")


def test_an_unreadable_statement_leaves_every_pod_on_the_labelled_estimate():
    pod = _pod("p1")
    billed = display.billed_totals(_Lium(error=RuntimeError("503")), [pod])
    assert billed is None
    assert display.compact_pod(pod, billed=billed)["spent_estimated"] is True


def test_sort_by_spent_uses_the_billed_total():
    cheap_uptime, dear_uptime = _pod("p1", price=1.0), _pod("p2", price=5.0)
    billed = {"p1": 9.0, "p2": 0.5}  # p2 sat unavailable, billed at 0, most of its uptime
    ordered = selection.sort_pods([dear_uptime, cheap_uptime], "spent", billed=billed)
    assert [p.id for p in ordered] == ["p1", "p2"]
