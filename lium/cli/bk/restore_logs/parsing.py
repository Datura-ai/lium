"""Parsing logic for bk restore-logs command."""

from typing import List

from lium.cli.utils import one_pod
from lium.sdk import PodInfo


def parse(pod_id: str | None, all_pods: List[PodInfo]) -> tuple[dict | None, str]:
    """Parse bk restore-logs arguments."""

    if not pod_id:
        return {"pod_name": None}, ""

    pod = one_pod(pod_id, all_pods, "bk restore-logs", literal=True)
    pod_name = pod.name or pod.huid

    return {"pod": pod, "pod_name": pod_name}, ""
