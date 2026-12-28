"""Parsing logic for bk restore command."""

from typing import List

from lium.cli.utils import one_pod
from lium.sdk import PodInfo


def parse(pod_id: str, all_pods: List[PodInfo]) -> tuple[dict | None, str]:
    """Parse bk restore arguments."""

    pod = one_pod(pod_id, all_pods, "bk restore", literal=True)
    pod_name = pod.name or pod.huid

    return {"pod": pod, "pod_name": pod_name}, ""
