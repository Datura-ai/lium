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
    def __init__(self, rows=None, error=None, pod_totals=None, pod_error=None):
        self.rows, self.error, self.calls = rows or [], error, []
        self.pod_totals, self.pod_error, self.pod_calls = pod_totals or {}, pod_error, []

    def billing_statement(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"total": sum(r["total"] for r in self.rows), "pods": self.rows}

    def pod_statement(self, pod_id):
        self.pod_calls.append(pod_id)
        if self.pod_error:
            raise self.pod_error
        days = [{"amount": self.pod_totals[pod_id]}] if pod_id in self.pod_totals else []
        return {"pod_id": pod_id, "total": self.pod_totals.get(pod_id, 0.0), "days": days}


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
    assert view["spent_estimate_reason"] == "not_billed_yet"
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


def test_a_team_read_key_refused_the_account_statement_shows_each_pods_billed_total():
    # a team read key: 403 on GET /billing/statement, 200 on GET /pods/{id}/statement (arhangel66's repro, lium#512)
    pod = _pod("p1")
    lium = _Lium(error=RuntimeError("403 Forbidden"), pod_totals={"p1": 2.0})

    billed = display.billed_totals(lium, [pod])

    assert lium.pod_calls == ["p1"]
    view = display.compact_pod(pod, billed=billed)
    assert (view["spent_usd"], view["spent_estimated"], view["spent_estimate_reason"]) == (2.0, False, None)
    manifest = describe_display.build_manifest(pod, {}, billed=billed)
    assert (manifest["billing"]["spent_usd"], manifest["billing"]["spent_estimated"]) == (2.0, False)
    assert "$2.00" in _table_text([pod], billed) and "~" not in _table_text([pod], billed)


def test_team_statement_distinguishes_no_rows_from_a_recorded_zero():
    empty, free = _pod("empty"), _pod("free")
    lium = _Lium(error=RuntimeError("403 Forbidden"), pod_totals={"free": 0.0})
    billed = display.billed_totals(lium, [empty, free])

    for pod, estimated in [(empty, True), (free, False)]:
        manifest = describe_display.build_manifest(pod, {}, billed=billed)
        for view in (display.compact_pod(pod, billed=billed), manifest["billing"]):
            assert view["spent_estimated"] is estimated
            assert view["spent_estimate_reason"] == ("not_billed_yet" if estimated else None)
            assert round(view["spent_usd"]) == (20 if estimated else 0)
        out = io.StringIO()
        Console(file=out, width=160, force_terminal=False).print(describe_display.build_manifest_table(manifest))
        assert ("not billed yet" in out.getvalue()) is estimated
        assert ("~$" in _table_text([pod], billed)) is estimated


def test_an_unreadable_statement_says_so_and_not_that_the_pod_was_not_billed(monkeypatch):
    # GET /billing/statement and GET /pods/{id}/statement both 503: the estimate is labelled "could not be read"
    from lium.cli import ui
    from lium.cli.ps import command
    from lium.cli.themed_console import ThemedConsole

    pod = _pod("p1")
    billed = display.billed_totals(_Lium(error=RuntimeError("503"), pod_error=RuntimeError("503")), [pod])

    view = display.compact_pod(pod, billed=billed)
    assert view["spent_estimated"] is True and view["spent_estimate_reason"] == "statement_unavailable"
    manifest = describe_display.build_manifest(pod, {}, billed=billed)
    assert manifest["billing"]["spent_estimate_reason"] == "statement_unavailable"
    out = io.StringIO()
    Console(file=out, width=160, force_terminal=False).print(describe_display.build_manifest_table(manifest))
    assert "billing statement could not be read" in out.getvalue() and "not billed yet" not in out.getvalue()

    out = io.StringIO()
    piped = ThemedConsole(file=out, force_terminal=False, width=160)
    monkeypatch.setattr(command, "console", piped)
    monkeypatch.setattr(ui, "console", piped)
    command._render([pod], "table", wide=True, filtered=False, show_index=True, billed=billed)
    text = " ".join(out.getvalue().split())
    assert "the billing statement could not be read" in text and "no charge for that pod yet" not in text


def test_sort_by_spent_uses_the_billed_total():
    cheap_uptime, dear_uptime = _pod("p1", price=1.0), _pod("p2", price=5.0)
    billed = {"p1": 9.0, "p2": 0.5}  # p2 sat unavailable, billed at 0, most of its uptime
    ordered = selection.sort_pods([dear_uptime, cheap_uptime], "spent", billed=billed)
    assert [p.id for p in ordered] == ["p1", "p2"]


def test_ps_and_describe_show_billing_pauses_beside_the_status():
    paused, billed, pending = _pod("p1"), _pod("p2"), _pod("fast-deploy")
    paused.node_offline = True
    paused.billing_paused = True
    pending.status = "PENDING"
    totals = {paused.id: 0.0, billed.id: 20.0, pending.id: 0.0}

    assert _table_text([paused, billed, pending], totals).count("billing paused") == 1
    for pod, says_so in ((paused, True), (billed, False), (pending, False)):
        assert display.compact_pod(pod, billed=totals)["billing_paused"] is says_so
        manifest = describe_display.build_manifest(pod, billed=totals)
        out = io.StringIO()
        Console(file=out, width=160).print(describe_display.build_manifest_table(manifest))
        assert manifest["billing"]["paused"] is says_so
        assert (f"{pod.status} (billing paused)" in out.getvalue()) is says_so
