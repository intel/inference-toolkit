# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""cpu: auto under the CPU Pinning Operator: free CPUs per NUMA node from its per-CPU metric."""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import k8s, nri_policy, operator_policy, policy  # noqa: E402
from core.config import Model  # noqa: E402

# A 2-NUMA node as the operator writes its BalloonsPolicy: one leaf type per NUMA node,
# balloon-span1 balances over them, balloon-span2 takes both.
POLICY = {"spec": {"balloonTypes": [
    {"name": "pkg0node0", "preferCloseToDevices": ["/sys/devices/system/node/node0"]},
    {"name": "pkg1node1", "preferCloseToDevices": ["/sys/devices/system/node/node1"]},
    {"name": "balloon-span1", "componentCreation": "balance-balloons",
     "components": [{"balloonType": "pkg0node0"}, {"balloonType": "pkg1node1"}]},
    {"name": "balloon-span2", "components": [{"balloonType": "pkg0node0"}, {"balloonType": "pkg1node1"}]},
]}}


def _node(name, max_span="2", enabled="true", ready="True"):
    return {"metadata": {"name": name, "labels": {"cpu-pinning-operator.intel.com/balloons-enabled": enabled,
                                                  "cpu-pinning-operator.intel.com/max-span": max_span}},
            "spec": {}, "status": {"conditions": [{"type": "Ready", "status": ready}]}}


def _cluster(monkeypatch, free, total=32, placed=(), pods=(), prometheus=True, nodes=None):
    """free: {node: {numa: free CPUs}}. The fake answers kubectl get nodes / pods / BalloonsPolicy and the
    Prometheus queries operator_policy makes through the service proxy; it returns the queries it saw."""
    nri_policy.clear_cache()
    queries: list[str] = []

    def vector(by_numa):
        return [{"metric": {"numa": str(n)}, "value": [0, str(c)]} for n, c in by_numa.items() if c]

    def raw(path):
        if not prometheus:
            return ""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)["query"][0]
        queries.append(q)
        node = q.split('node="')[1].split('"')[0]
        if 'balloon="free"' in q:
            result = vector(free[node])
        elif "workload_pod" in q:
            result = [{"metric": {"workload_namespace": ns, "workload_pod": p}, "value": [0, "4"]}
                      for ns, p in (x if isinstance(x, tuple) else ("", x) for x in placed)]
        else:
            result = vector({n: total for n in free[node]})
        return json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}})

    def kubectl(*a):
        if a[:2] == ("get", "--raw"):
            return raw(a[2])
        return json.dumps(kubectl_json(*a) or {})

    def kubectl_json(*a):
        if a[:2] == ("get", "nodes"):
            return {"items": nodes if nodes is not None else [_node(n) for n in free]}
        if a[:2] == ("get", "pods"):
            return {"items": list(pods)}
        if a[:2] == ("get", nri_policy._BALLOONSPOLICY_CRD):
            assert a[-1] == operator_policy.NAMESPACE
            return POLICY if a[2].startswith("node.") else None
        return None

    monkeypatch.setattr(nri_policy, "_kubectl", kubectl)
    monkeypatch.setattr(nri_policy, "_kubectl_json", kubectl_json)
    return queries


@pytest.mark.parametrize("tp, want", [(1, 1), (2, 2), (3, 4), (4, 4), (5, 8), (16, 8)])
def test_span_follows_the_operator_snap(tp, want):
    assert operator_policy.span(tp) == want


def test_schedulable_nodes_need_the_operator_and_the_span(monkeypatch):
    nodes = [_node("a"), _node("b", max_span="1"), _node("c", enabled="false"), _node("d", ready="False")]
    _cluster(monkeypatch, {}, nodes=nodes)
    assert operator_policy.schedulable_nodes(1) == ["a", "b"]
    assert operator_policy.schedulable_nodes(2) == ["a"]


@pytest.mark.parametrize("tp, want", [(1, 20), (2, 24)])
def test_auto_cpu_takes_the_freest_numa_set(monkeypatch, tp, want):
    # NUMA 0 has 20 free cores, NUMA 1 12: tp1 takes NUMA 0 whole, tp2 is limited by NUMA 1 (12 x 2).
    _cluster(monkeypatch, {"w1": {0: 20, 1: 12}})
    assert operator_policy.auto_cpu(tp) == want


def test_auto_cpu_sizes_to_the_smallest_node(monkeypatch):
    _cluster(monkeypatch, {"w1": {0: 20, 1: 20}, "w2": {0: 8, 1: 30}})
    assert operator_policy.auto_cpu(1) == 20 and operator_policy.auto_cpu(2) == 16


def test_a_numa_node_with_no_free_cpu_counts_as_zero(monkeypatch):
    _cluster(monkeypatch, {"w1": {0: 0, 1: 6}})  # Prometheus returns no series for NUMA 0
    assert operator_policy.free_per_numa("w1") == {0: 0, 1: 6}
    assert operator_policy.auto_cpu(2) == 0


def test_pods_the_metric_does_not_show_yet_are_taken_from_every_numa_node(monkeypatch):
    pinned = {"cpu-pinning-operator.intel.com/pinned-by": "cpu-pinning-operator"}
    pods = [{"metadata": {"name": "new", "annotations": pinned}, "status": {"phase": "Pending"},
             "spec": {"containers": [{"resources": {"requests": {"cpu": "4"}}}]}},
            {"metadata": {"name": "old", "annotations": pinned}, "status": {"phase": "Running"},
             "spec": {"containers": [{"resources": {"requests": {"cpu": "8"}}}]}},
            {"metadata": {"name": "other"}, "status": {"phase": "Running"},
             "spec": {"containers": [{"resources": {"requests": {"cpu": "2"}}}]}}]
    _cluster(monkeypatch, {"w1": {0: 20, 1: 12}}, placed=["old"], pods=pods)
    assert operator_policy.free_per_numa("w1") == {0: 16, 1: 8}  # only "new" is unplaced and pinned


def test_auto_cpu_is_unknown_without_prometheus(monkeypatch):
    _cluster(monkeypatch, {"w1": {0: 20, 1: 20}}, prometheus=False)
    assert operator_policy.auto_cpu(1) is None


def _auto(monkeypatch, tp):
    monkeypatch.setattr(k8s, "out", lambda *a: "")  # not deployed yet
    m = Model(name="m", namespace="n", kind="LLMInferenceService", cpu="auto")  # catalog default cpu: 8
    policy.resolve_auto_cpu(policy.CpuPinningOperator(), m, tp)
    return m.cpu


def test_resolve_auto_cpu_sizes_from_the_operator(monkeypatch):
    _cluster(monkeypatch, {"w1": {0: 20, 1: 12}})
    assert _auto(monkeypatch, 2) == "24"


def test_resolve_auto_cpu_without_prometheus_gives_each_numa_node_the_default(monkeypatch, capsys):
    _cluster(monkeypatch, {"w1": {0: 20, 1: 20}}, prometheus=False)
    assert _auto(monkeypatch, 2) == "16"
    assert "no free-CPU data from the CPU Pinning Operator" in capsys.readouterr().err


def test_resolve_auto_cpu_refuses_below_the_default(monkeypatch):
    _cluster(monkeypatch, {"w1": {0: 4, 1: 20}})
    assert _auto(monkeypatch, 2) == "8"  # 4 per NUMA node x 2 = the default: fits
    _cluster(monkeypatch, {"w1": {0: 3, 1: 20}})
    with pytest.raises(SystemExit):
        _auto(monkeypatch, 2)  # 3 x 2 = 6 < 8


def test_a_cpu_any_replica_reports_taken_is_not_free(monkeypatch):
    # Around a leader change two replicas can disagree; the free count excludes what either reports taken.
    queries = _cluster(monkeypatch, {"w1": {0: 20, 1: 12}})
    operator_policy.free_per_numa("w1")
    free_q = next(q for q in queries if 'balloon="free"' in q)
    assert 'unless on (cpu)' in free_q and 'balloon!="free"' in free_q


def test_pods_are_matched_by_namespace_and_name(monkeypatch):
    # ns-a/model is in the metric; the newly pinned ns-b/model is not, so it still counts against every NUMA node.
    pinned = {"cpu-pinning-operator.intel.com/pinned-by": "cpu-pinning-operator"}
    pods = [{"metadata": {"name": "model", "namespace": ns, "annotations": pinned}, "status": {"phase": "Running"},
             "spec": {"containers": [{"resources": {"requests": {"cpu": "4"}}}]}} for ns in ("ns-a", "ns-b")]
    _cluster(monkeypatch, {"w1": {0: 20, 1: 12}}, placed=[("ns-a", "model")], pods=pods)
    assert operator_policy.free_per_numa("w1") == {0: 16, 1: 8}


def test_no_node_takes_the_span_is_zero_not_unknown(monkeypatch, capsys):
    _cluster(monkeypatch, {}, nodes=[_node("w1", max_span="1")])
    assert operator_policy.auto_cpu(2) == 0
    assert "no Ready node the operator pins takes a span-2 balloon" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _auto(monkeypatch, 2)  # refused, not the default x tp fallback


@pytest.mark.parametrize("cpu, want", [("8", "8"), ("7500m", "8"), ("7.5", "8")])
def test_cpu_is_rounded_up_to_whole_cores(cpu, want, capsys):
    m = Model(name="m", namespace="n", cpu=cpu)
    _, rendered = policy.CpuPinningOperator().annotations(m, 1)
    assert rendered == want
    assert ("rounded up" in capsys.readouterr().err) == (cpu != want)


@pytest.mark.parametrize("env, requested, cluster, want", [
    # The GPU path follows the CPU models' policy: kubelet-static, then NRI balloons, then the operator.
    ({}, "", {"operator"}, True),
    ({}, "", {"operator", "nri"}, False),                 # both installed: CPU models take nri-balloons
    ({}, "", {"operator", "static"}, False),              # static CPU manager on the node wins
    ({}, "", set(), False),
    ({"MM_NRI_ENABLED": "false"}, "", {"operator"}, False),                                       # legacy opt-out
    ({"MM_NRI_ENABLED": "false", "MM_CPU_POLICY": "cpu-pinning-operator"}, "", {"nri"}, True),     # explicit wins
    ({}, "cpu-pinning-operator", {"nri"}, True),
    ({"MM_CPU_POLICY": "nri-balloons"}, "", {"operator"}, False),
])
def test_gpu_pinning_follows_the_cpu_policy_detection(monkeypatch, capsys, env, requested, cluster, want):
    for k in ("MM_NRI_ENABLED", "MM_CPU_POLICY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(policy, "probe_node", lambda node="": "w1")
    monkeypatch.setattr(policy, "kubelet_config", lambda node: {"cpuManagerPolicy": "static" if "static" in cluster else "none"})
    monkeypatch.setattr(k8s, "succeeds", lambda *a: ("nri" in cluster and "daemonset" in a)
                        or ("operator" in cluster and any("cpu-pinning-operator" in x for x in a)))
    assert policy.operator_pins_gpu(requested, "w1") is want
    assert policy.resolve_policy(requested, "w1").name.startswith("cpu-pinning-operator") is want  # same answer
    capsys.readouterr()


def test_the_gpu_check_prints_nothing(monkeypatch, capsys):
    for k in ("MM_NRI_ENABLED", "MM_CPU_POLICY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(policy, "probe_node", lambda node="": "w1")
    monkeypatch.setattr(policy, "kubelet_config", lambda node: {"cpuManagerPolicy": "none"})
    monkeypatch.setattr(k8s, "succeeds", lambda *a: False)
    assert policy.operator_pins_gpu("", "w1") is False
    assert capsys.readouterr().err == ""  # not the CPU path's "deploying best-effort" warning
