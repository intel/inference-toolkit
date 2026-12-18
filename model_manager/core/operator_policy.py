# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

"""CPU Pinning Operator — capacity for `cpu: auto`, the counterpart of nri_policy.auto_cpu().

The operator (https://github.com/intel/cpu-pinning-operator) runs the same NRI balloons plugin, but its
layout is not the one the nri_cpu_balloons role publishes. What this reads:
  - the nodes it pins: label cpu-pinning-operator.intel.com/balloons-enabled, and the widest span its
    balloons take there, cpu-pinning-operator.intel.com/max-span;
  - which NUMA node sets a balloon-span<N> takes: the node's BalloonsPolicy in the operator's namespace,
    read by nri_policy._tp_numa_sets (leaf types are preferCloseToDevices .../node/node<N>);
  - the free CPUs per NUMA node: the operator's documented metric cpu_pinning_cpu_assignment, one series
    per pinnable CPU with its numa label and owner (balloon="free" for unassigned), through Prometheus.

No pip dependencies: kubectl subprocess calls only, Prometheus through the API server's service proxy.
Without Prometheus (or without the metric), auto_cpu() returns None and the caller picks a fallback.
"""

from __future__ import annotations

import json
import os
import urllib.parse

from . import nri_policy

NAMESPACE = os.environ.get("MM_CPO_NAMESPACE", "cpu-pinning-operator-system")
# <namespace>/<service>:<port> of a Prometheus that scrapes the operator; the platform's by default.
PROMETHEUS = os.environ.get("MM_PROMETHEUS_SERVICE", "monitoring/kube-prometheus-stack-prometheus:9090")

_LABEL_ENABLED = "cpu-pinning-operator.intel.com/balloons-enabled"
_LABEL_MAX_SPAN = "cpu-pinning-operator.intel.com/max-span"
_PINNED_BY = "cpu-pinning-operator.intel.com/pinned-by"
_METRIC = "cpu_pinning_cpu_assignment"


def span(tp: int) -> int:
    """The span the operator's webhook gives a TP: rounded up to 1, 2, 4 or 8 (its match.Snap)."""
    return next((s for s in (1, 2, 4) if tp <= s), 8)


def schedulable_nodes(tp: int) -> list[str]:
    """Ready, schedulable nodes the operator pins whose balloons take span(tp) NUMA nodes."""
    nodes = nri_policy._kubectl_json("get", "nodes") or {}
    out: list[str] = []
    for node in nodes.get("items") or []:
        labels = node.get("metadata", {}).get("labels") or {}
        if labels.get(_LABEL_ENABLED) != "true" or (node.get("spec") or {}).get("unschedulable"):
            continue
        if not any(c.get("type") == "Ready" and c.get("status") == "True"
                   for c in (node.get("status") or {}).get("conditions") or []):
            continue
        try:
            max_span = int(str(labels.get(_LABEL_MAX_SPAN, "")).strip())
        except ValueError:
            continue
        if max_span >= span(tp):
            out.append(node["metadata"]["name"])
    return out


def _query(promql: str) -> list[dict] | None:
    """An instant query's result vector; None when Prometheus cannot be reached or answers an error."""
    namespace, _, rest = PROMETHEUS.partition("/")
    service, _, port = rest.partition(":")
    path = (f"/api/v1/namespaces/{namespace}/services/http:{service}:{port or '9090'}/proxy/api/v1/query?"
            + urllib.parse.urlencode({"query": promql}))
    try:
        doc = json.loads(nri_policy._kubectl("get", "--raw", path) or "{}")
    except ValueError:
        return None
    if doc.get("status") != "success":
        return None
    return (doc.get("data") or {}).get("result") or []


def _by_numa(result: list[dict]) -> dict[int, int]:
    return {int(r["metric"]["numa"]): int(float(r["value"][1])) for r in result if "numa" in r.get("metric", {})}


def _unplaced_cpu(node: str, placed: set[tuple[str, str]]) -> int:
    """CPUs requested by pods the operator pinned on `node` that its metric does not show yet (scraped every
    30 s or so): they could land on any NUMA node, so the caller takes them from every one."""
    pods = nri_policy._kubectl_json("get", "pods", "-A", "--field-selector", f"spec.nodeName={node}") or {}
    millis = 0
    for pod in pods.get("items") or []:
        meta = pod.get("metadata") or {}
        if ((pod.get("status") or {}).get("phase") not in ("Running", "Pending")
                or (meta.get("namespace", ""), meta.get("name", "")) in placed):
            continue
        if _PINNED_BY not in (meta.get("annotations") or {}):
            continue
        for c in (pod.get("spec") or {}).get("containers") or []:
            millis += nri_policy._cpu_str_to_millis(str(((c.get("resources") or {}).get("requests") or {})
                                                        .get("cpu", "0")))
    return -(-millis // 1000)


def free_per_numa(node: str) -> dict[int, int] | None:
    """Free pinnable CPUs per NUMA node of `node` (physical cores in physical-cores mode). The operator's leader
    exports the metric; around a leader change two replicas can disagree, so the max by (cpu) de-duplicates and a
    CPU any of them reports taken does not count as free. None when Prometheus has no series for the node."""
    total = _query(f'count by (numa) (max by (cpu, numa) ({_METRIC}{{node="{node}"}}))')
    if not total:
        return None
    free = _query(f'count by (numa) (max by (cpu, numa) ({_METRIC}{{node="{node}",balloon="free"}}) '
                  f'unless on (cpu) max by (cpu) ({_METRIC}{{node="{node}",balloon!="free"}}))')
    placed = _query(f'count by (workload_namespace, workload_pod) (max by (cpu, workload_namespace, workload_pod) '
                    f'({_METRIC}{{node="{node}",workload_pod!=""}}))')
    if free is None or placed is None:
        return None
    counts = {n: 0 for n in _by_numa(total)} | _by_numa(free)
    unplaced = _unplaced_cpu(node, {(r["metric"].get("workload_namespace", ""), r["metric"].get("workload_pod", ""))
                                    for r in placed})
    return {n: max(0, c - unplaced) for n, c in counts.items()}


def auto_cpu(tp: int, node: str = "") -> int | None:
    """CPU for a `cpu: auto` model, as nri_policy.auto_cpu sizes it: the most one replica can still get on
    the node with the least room, its best NUMA set split evenly. 0 = no node has room or none takes the
    span (also when no node is a candidate); None = the free CPUs are unknown on every candidate node (no Prometheus,
    or no operator metric)."""
    balloon = f"balloon-span{span(tp)}"
    candidates = [node] if node else schedulable_nodes(tp)
    if not candidates:
        nri_policy._warn(f"cpu-pinning-operator: no Ready node the operator pins takes a span-{span(tp)} balloon "
                         f"(tp={tp}; see the nodes' cpu-pinning-operator.intel.com/max-span label)")
        return 0
    sizes: list[int] = []
    known = False
    for n in candidates:
        free = free_per_numa(n)
        if free is None:
            continue
        known = True
        sets = nri_policy._tp_numa_sets(n, balloon, NAMESPACE)
        if not sets:
            nri_policy._warn(f"cpu-pinning-operator: '{n}' has no {balloon} NUMA sets in its BalloonsPolicy")
            continue
        sizes.append(max(min(free.get(x, 0) for x in s) * len(s) for s in sets))
    if not known:
        return None
    return min(sizes) if sizes else 0
