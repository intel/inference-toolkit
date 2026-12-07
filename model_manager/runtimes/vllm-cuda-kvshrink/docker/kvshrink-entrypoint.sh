#!/usr/bin/env bash
# Copyright (C) 2025-2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
#
# Resolves CPU pinning from the container's own cgroup cpuset, then execs `vllm serve "$@"` (the remote
# pool daemon sets KVSHRINK_EXEC=python3). Upstream's setvars.sh reads the host-wide NUMA cpulist, which
# fails with EINVAL when the pod's cpuset is narrower.
#   VLLM_CPU_OMP_THREADS_BIND=auto|unset  the cpuset split evenly across --tensor-parallel-size ranks, '|'-separated
#   KVSHRINK_NUMA_NODE=auto|unset         the NUMA node holding most of those CPUs
#   KVSHRINK_RDMA_LOCAL_IP=<ip>           UCX_IB_GID_INDEX = the RoCE v2 GID of that IP. With several IPs on one NIC,
#                                         UCX otherwise advertises the lowest-index GID, which the peer may not route to.
#   KVSHRINK_PERSIST_INTERVAL_S=<s>        start kvshrink-persist.py, which persists the pool to IAXL_CACHE_DIR
#   IAXL_DSA_GD_ENABLE=1                  check /dev/gdrdrv, map the pod's DSA work queues to ranks
#                                         (KVSHRINK_DSA_WQS_PER_RANK each, into KVSHRINK_DSA_DEVICES), and check
#                                         that each queue's portal can be mapped
# Test hooks: KVSHRINK_CPUSET_FILE, KVSHRINK_NODE_DIR, KVSHRINK_SYSFS, KVSHRINK_NET_ADDR_FILE, KVSHRINK_PERSIST,
#             KVSHRINK_GDRDRV, KVSHRINK_DSA_DIR, KVSHRINK_DSA_PROBE=0 (skip the portal check)
set -euo pipefail

CPUSET_FILE="${KVSHRINK_CPUSET_FILE:-/sys/fs/cgroup/cpuset.cpus.effective}"
NODE_DIR="${KVSHRINK_NODE_DIR:-/sys/devices/system/node}"
# What to exec after the environment is resolved (default: the vLLM server).
EXEC_CMD="${KVSHRINK_EXEC:-vllm serve}"

# Tensor-parallel size from the arguments the chart renders (default 1).
tp=1
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    case "${args[i]}" in
        --tensor-parallel-size|-tp|--tp-size) tp="${args[i + 1]:-1}" ;;
        --tensor-parallel-size=*|--tp-size=*) tp="${args[i]#*=}" ;;
    esac
done
[[ "$tp" =~ ^[1-9][0-9]*$ ]] || { echo "kvshrink-entrypoint: bad tensor-parallel size '$tp'" >&2; exit 1; }

bind="${VLLM_CPU_OMP_THREADS_BIND:-auto}"
numa="${KVSHRINK_NUMA_NODE:-auto}"

if [[ "$bind" == auto || "$numa" == auto ]]; then
    cpus=""
    [[ -r "$CPUSET_FILE" ]] && cpus="$(tr -d '[:space:]' <"$CPUSET_FILE")"
    [[ -n "$cpus" ]] || cpus="$(awk '/^Cpus_allowed_list:/{print $2}' /proc/self/status)"
    [[ -n "$cpus" ]] || { echo "kvshrink-entrypoint: cannot read the pod's cpuset" >&2; exit 1; }

    resolved="$(python3 - "$cpus" "$tp" "$NODE_DIR" <<'PYEOF'
import collections, glob, os, sys

spec, tp, node_dir = sys.argv[1], int(sys.argv[2]), sys.argv[3]

def parse(s):
    out = set()
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out

def fmt(ids):
    out, start, prev = [], ids[0], ids[0]
    for c in ids[1:]:
        if c == prev + 1:
            prev = c
            continue
        out.append(f"{start}-{prev}" if start != prev else f"{start}")
        start = prev = c
    out.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ",".join(out)

ids = sorted(parse(spec))
if len(ids) < tp:
    sys.exit(f"cpuset '{spec}' has {len(ids)} CPU(s), fewer than tensor-parallel size {tp}")
base, rem = divmod(len(ids), tp)
ranks, start = [], 0
for r in range(tp):
    n = base + (1 if r < rem else 0)
    ranks.append(fmt(ids[start:start + n]))
    start += n

counts = collections.Counter()
want = set(ids)
for path in glob.glob(os.path.join(node_dir, "node[0-9]*")):
    try:
        node = os.path.basename(path)[4:]
        with open(os.path.join(path, "cpulist")) as f:
            counts[node] += len(parse(f.read().strip()) & want)
    except OSError:
        pass
numa = counts.most_common(1)[0][0] if counts else "0"
print("|".join(ranks))
print(numa)
PYEOF
)"
    resolved_bind="$(sed -n 1p <<<"$resolved")"
    resolved_numa="$(sed -n 2p <<<"$resolved")"
    [[ "$bind" == auto ]] && bind="$resolved_bind"
    [[ "$numa" == auto ]] && numa="$resolved_numa"
fi

if [[ -n "${KVSHRINK_RDMA_LOCAL_IP:-}" && -z "${UCX_IB_GID_INDEX:-}" ]]; then
    gid="$(python3 - "$KVSHRINK_RDMA_LOCAL_IP" <<'PYEOF' || true
import glob, json, os, subprocess, sys
ip = sys.argv[1]
root = os.environ.get("KVSHRINK_SYSFS", "/sys")
if os.environ.get("KVSHRINK_NET_ADDR_FILE"):
    addr = json.load(open(os.environ["KVSHRINK_NET_ADDR_FILE"]))
else:
    addr = json.loads(subprocess.check_output(["ip", "-j", "-4", "addr"]))
nic = next((l["ifname"] for l in addr for a in l.get("addr_info", []) if a.get("local") == ip), None)
if not nic:
    sys.exit(1)
want = "0000:0000:0000:0000:0000:ffff:%02x%02x:%02x%02x" % tuple(int(x) for x in ip.split("."))
for dev in glob.glob(f"{root}/class/net/{nic}/device/infiniband/*"):
    ib = os.path.basename(dev)
    gids = glob.glob(f"{root}/class/infiniband/{ib}/ports/1/gids/*")
    for g in sorted(gids, key=lambda p: int(os.path.basename(p))):
        i = os.path.basename(g)
        if open(g).read().strip() == want:
            kind = open(f"{root}/class/infiniband/{ib}/ports/1/gid_attrs/types/{i}").read().strip()
            if kind == "RoCE v2":
                print(i)
                sys.exit(0)
sys.exit(1)
PYEOF
)"
    if [[ -n "$gid" ]]; then
        export UCX_IB_GID_INDEX="$gid"
        echo "kvshrink-entrypoint: RDMA local IP ${KVSHRINK_RDMA_LOCAL_IP} -> UCX_IB_GID_INDEX=${gid}" >&2
    else
        echo "kvshrink-entrypoint: WARNING: no RoCE v2 GID found for ${KVSHRINK_RDMA_LOCAL_IP}; UCX will choose one" >&2
    fi
fi

# DSA + GDRCopy copies between GPU memory and the pool (kv_offload.dsa_wqs): IAXL opens /dev/gdrdrv and the
# dedicated DSA work queues named in IAXL_DSA_WQS, per rank from KVSHRINK_DSA_DEVICES. The device plugin decides
# which queues the pod gets, so they are read from /dev/dsa here and split KVSHRINK_DSA_WQS_PER_RANK per rank.
# A missing driver or queue fails here, by name, instead of inside the first offload.
if [[ "${IAXL_DSA_GD_ENABLE:-0}" == 1 ]]; then
    gdrdrv="${KVSHRINK_GDRDRV:-/dev/gdrdrv}"
    if [[ ! -e "$gdrdrv" ]]; then
        echo "kvshrink-entrypoint: kv_offload.dsa_wqs needs the GDRCopy driver: ${gdrdrv} is not in the container." \
             "Load gdrdrv on the GPU node and expose it to GPU containers, or drop dsa_wqs." >&2
        exit 1
    fi
    if [[ -z "${KVSHRINK_DSA_DEVICES:-}" ]]; then
        per_rank="${KVSHRINK_DSA_WQS_PER_RANK:-1}"
        if [[ ! "$per_rank" =~ ^[1-9][0-9]*$ ]]; then
            echo "kvshrink-entrypoint: bad KVSHRINK_DSA_WQS_PER_RANK '$per_rank'" >&2
            exit 1
        fi
        dsa_dir="${KVSHRINK_DSA_DIR:-/dev/dsa}"
        mapfile -t wqs < <(find "$dsa_dir" -maxdepth 1 -name 'wq*.*' -printf '%f\n' 2>/dev/null | sort -V)
        need=$((per_rank * tp))
        if ((${#wqs[@]} < need)); then
            echo "kvshrink-entrypoint: kv_offload.dsa_wqs needs ${need} DSA work queue(s)" \
                 "(${per_rank} x ${tp} rank(s)), found ${#wqs[@]} in ${dsa_dir}:" \
                 "is the pod requesting dsa.intel.com/wq-user-dedicated?" >&2
            exit 1
        fi
        ranks=()
        for ((r = 0; r < tp; r++)); do
            ranks+=("$(IFS=,; echo "${wqs[*]:r * per_rank:per_rank}")")
        done
        KVSHRINK_DSA_DEVICES="$(IFS='|'; echo "${ranks[*]}")"
    fi
    # Map each queue's portal as IAXL does (open + mmap PROT_WRITE): a queue the pod has but cannot submit to
    # fails here with the reason, not inside the first offload.
    if [[ "${KVSHRINK_DSA_PROBE:-1}" == 1 ]]; then
        python3 - "${KVSHRINK_DSA_DIR:-/dev/dsa}" "$KVSHRINK_DSA_DEVICES" <<'PYEOF' || exit 1
import errno, mmap, os, re, sys
root, devices = sys.argv[1], sys.argv[2]
for wq in sorted(set(re.split(r"[|,\s]+", devices)) - {""}):
    path = os.path.join(root, wq)
    try:
        fd = os.open(path, os.O_RDWR)
        try:
            mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_WRITE).close()
        finally:
            os.close(fd)
    except OSError as e:
        why = {errno.EACCES: f"the container's user ({os.getuid()}) cannot open it: the device plugin mounts it as "
                             "root 0600, so containerd needs device_ownership_from_security_context: true",
               errno.EPERM: "the kernel refuses user-space submission to it without CAP_SYS_RAWIO (the idxd driver's "
                            "check for the DSA/IAA submission erratum, CVE-2024-21823, on this CPU and kernel)"}
        sys.exit(f"kvshrink-entrypoint: kv_offload.dsa_wqs: DSA work queue {path} is not usable: "
                 f"{why.get(e.errno, e.strerror)}. Drop dsa_wqs to copy with CUDA.")
PYEOF
    fi
    export KVSHRINK_DSA_DEVICES
    export IAXL_DSA_WQS="${IAXL_DSA_WQS:-${KVSHRINK_DSA_DEVICES%%|*}}"
    echo "kvshrink-entrypoint: DSA + GDRCopy on, KVSHRINK_DSA_DEVICES=${KVSHRINK_DSA_DEVICES}" >&2
fi

# A storage tier (kv_offload.storage): persist DDR groups to it in the background, for the life of the container.
if [[ -n "${KVSHRINK_PERSIST_INTERVAL_S:-}" ]]; then
    python3 "${KVSHRINK_PERSIST:-/usr/local/bin/kvshrink-persist.py}" &
fi

export VLLM_CPU_OMP_THREADS_BIND="$bind"
export KVSHRINK_NUMA_NODE="$numa"
echo "kvshrink-entrypoint: tp=${tp} VLLM_CPU_OMP_THREADS_BIND=${VLLM_CPU_OMP_THREADS_BIND} KVSHRINK_NUMA_NODE=${KVSHRINK_NUMA_NODE}" >&2

# shellcheck disable=SC2086  # EXEC_CMD is intentionally word-split ("vllm serve", "python3")
exec $EXEC_CMD "$@"
