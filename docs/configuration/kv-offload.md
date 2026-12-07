# KV-cache offload (KVShrink)

## What is it?

The `vllm-cuda-kvshrink` runtime is `vllm-cuda` with [KVShrink / IAXL](https://github.com/intel/intel-accel-for-llm)
built in. vLLM spills KV-cache blocks from GPU memory into a DDR pool and reloads them when a request reuses the
prefix, so a GPU node holds longer contexts or more concurrent requests. The pool is either:

- **local**: in the vLLM pod, on the GPU node, or
- **remote**: in a pool daemon on another node, which the vLLM pod reaches over RDMA (RoCE). The pool node
  compresses the blocks, with the CPU or with Intel QAT and IAA.

Either can add a **storage tier**: a volume, on any storage backend of the platform, the pool persists to.

A model opts in with `kv_offload:` in `models.yaml`; model-manager renders the pool settings, sizes the pod's
memory, and in remote mode creates, waits for and removes the `<model>-kv-pool` daemon with the model.

## Prerequisites

| | Local pool | Remote pool |
|---|---|---|
| GPU node | NVIDIA GPU, `nvidia.com/gpu` advertised | the same, plus an RDMA NIC |
| Pool node | — | RDMA NIC that routes to the GPU node's; for QAT/IAA, Intel QAT (in-tree `qat_4xxx`, Linux 6.0+) and IAA with PASID enabled |
| Platform components | — | `accel_device_plugins` with `rdma` on both nodes (`rdma/hca`) and, for QAT/IAA, `qat`/`iaa` on the pool node (`qat.intel.com/dc`, `iaa.intel.com/wq-user-shared`) — see Toolkit Manager's `docs/deployment/install-platform.md` |
| Namespace | any | no `baseline`/`restricted` Pod Security enforcement: the pool daemon (and, without `remote.network`, the vLLM pod) runs on the host network, because UCX binds the NIC that owns the RDMA IP. With `enforce_pss: true`, deploy the model to another namespace |
| Container runtime | memlock unlimited (kubespray's default `containerd_limit_mem_lock: infinity`) | the same; for QAT/IAA, `device_ownership_from_security_context: true` (kubespray `containerd_extra_runtime_args`) so the non-root daemon can open the VFs and work queues |

RDMA itself (MLNX_OFED / DOCA-OFED, port up, RoCE v2 GIDs) is set up on the hosts beforehand.

## Build the image

There is no public image. Build `model_manager/runtimes/vllm-cuda-kvshrink/docker/` for the GPU node's kernel and
push it to a registry the nodes pull from:

```bash
cd model_manager/runtimes/vllm-cuda-kvshrink/docker
docker build --build-arg KERNEL_HEADERS_PACKAGE=linux-headers-<GPU node's uname -r> \
  -t <registry>/vllm-kvshrink:v0.29.0-556c832 .
docker push <registry>/vllm-kvshrink:v0.29.0-556c832
```

Then set it in `models.yaml`:

```yaml
runtimes:
  vllm-cuda-kvshrink:
    versions:
      "0.29.0":
        image: "<registry>/vllm-kvshrink:v0.29.0-556c832"
```

IAXL and vLLM must be a matched pair: IAXL main `556c832` (the Dockerfile's `KVSHRINK_GIT_REF`) targets vLLM 0.29.0
(`BASE_IMAGE`). On a mismatch the engine dies on the first prompt longer than one KV block with
`AssertionError: all GPU tensors must be contiguous`. Change both together, and the version key with them.

## Configure a model

```yaml
- name: nemotron-mini-4b-kvshrink
  model_id: nvidia/Nemotron-Mini-4B-Instruct
  runtime: vllm-cuda-kvshrink
  gpus: 1
  kv_offload:
    pool_gb: 256
```

| Key | Default | Meaning |
|---|---|---|
| `pool_gb` | required | DDR pool per TP rank (`IAXL_DDR_POOL_SIZE_GB`) |
| `scratch_gb` | 8 | scratch pool per rank (`IAXL_SCRATCH_POOL_SIZE_GB`) |
| `compression` | `cpu` | `cpu` (zlib), `off` (blocks stored raw), `qat`, `iaa` or `qat+iaa` |
| `qat_vfs` | required with QAT | QAT VFs per rank (`QAT_POLICY`), at most one per QAT PF |
| `qat_devices` | `0..qat_vfs-1` | `KVSHRINK_QAT_DEVICES`, `\|`-separated per rank; required when TP > 1 |
| `iaa_wqs` | required with IAA | IAA shared work queues, one per IAA device: IAXL uses every device on the node |
| `zip_threads` | QAT/IAA: vCPUs − 4 | `IAXL_OMP_THREAD_NUM`, threads driving the compressors |
| `cpu_zip_threads` | 4 (IAXL's) | `IAXL_CPU_ZIP_THREADS`, zlib workers with `compression: cpu` |
| `dsa_wqs` | — (off) | local pool only: dedicated DSA work queues per rank for the GPU↔DDR copies (DSA + GDRCopy, see [below](#dsa--gdrcopy-copies-local-pool)) |
| `remote.node`, `remote.ip`, `remote.client_ip` | — | remote mode: the pool node, its RDMA NIC IP, and the GPU node's RDMA NIC IP that routes to it (with `remote.network`: the vLLM pod's own address on that network, with its prefix) |
| `remote.network`, `remote.network_resource` | — | optional: a Multus NetworkAttachmentDefinition (`<namespace>/<name>` or `<name>`) giving the vLLM pod an SR-IOV VF of the RDMA NIC, and the extended resource its VFs are advertised as (see [below](#remote-pool-over-an-sr-iov-network)) |
| `remote.port` | 5555 | first of the 32 host ports the model takes on both nodes: the RDMA daemon's (`IAXL_RDMA_DAEMON_PORT`, then one per rank) and, from `port + 16`, IAXL's API (`IAXL_API_CONTROLLER_PORT`, `IAXL_API_WORKER_BASE_PORT`). Give models that share a pool node separate blocks |
| `remote.cpu` | 16 × TP | daemon vCPUs |
| `daemon_overhead_gb` | 32 | daemon memory per rank beside its pools |
| `storage.size_gb`, `storage.storage_class`, `storage.persist_interval_s` | —, cluster default, 60 | optional storage tier (T3): a volume the pool persists to (see [below](#storage-tier-t3)) |

On the host network (no `remote.network`), a remote pool also needs the model's `node:` (the GPU node that owns
`client_ip`), since the vLLM pod binds that address. `nemotron-mini-4b-kvshrink-rdma` in `models.yaml` is a remote
example to copy.

### Remote pool over an SR-IOV network

On the host network a GPU node runs one remote-pool model: KServe serves vLLM on port 8000 and does not support
another, and on the host network that port is the node's. With `remote.network`, the vLLM pod keeps its own network
and reaches the pool through an SR-IOV virtual function (VF) of the RDMA NIC that Multus attaches as `rdma0`, with
`client_ip` as a static address. Several remote-pool models then share a GPU node, and the pod needs no `node:`
(keep it when the address only routes from that node). The pool daemon stays on the pool node's host network.

```yaml
kv_offload:
  pool_gb: 400
  remote:
    node: worker2
    ip: 10.201.1.13                    # the pool node's RDMA NIC
    network: rdma-net                  # NetworkAttachmentDefinition, in the model's namespace here
    network_resource: nvidia.com/rdma_vf
    client_ip: 10.201.1.21/24          # this model's own, unused address on that network
```

Prerequisites, set up outside the stack (for example with the NVIDIA Network Operator): Multus; VFs created on the
GPU nodes' RDMA NICs and advertised by the SR-IOV network device plugin with `isRdma: true` as `network_resource`;
and a NetworkAttachmentDefinition of type `sriov` for that resource, with `"ipam": {"type": "static"}` and
`"capabilities": {"ips": true}`. A VF is needed, not a macvlan interface: IAXL finds its RDMA device through the
interface's PCI device (`/sys/class/net/<if>/device/infiniband`), which macvlan does not have.

The pre-flight checks that the network exists, that the pinned GPU node (if any) has a free VF, and that no other
model holds `client_ip`.

Deploy as any model: `./model-manager deploy nemotron-mini-4b-kvshrink --wait`. `--dry-run` prints the
`LLMInferenceService` and, in remote mode, the pool daemon's Deployment.

### DSA + GDRCopy copies (local pool)

A local pool moves KV blocks between GPU memory and its DDR pool over PCIe, with batched CUDA copies by default.
`dsa_wqs` moves them with Intel DSA instead: GDRCopy maps the GPU memory into a CPU-visible window (the GPU's BAR)
and DSA copies the scattered block fragments as one batch, off the CPU and the GPU's copy engines. IAXL falls back
to CUDA copies for a layout DSA cannot serve (an inner copy width that is not 8-byte aligned).

```yaml
kv_offload:
  pool_gb: 256
  dsa_wqs: 1          # dedicated DSA work queues per rank
```

- **Prerequisites, on each GPU node:** Intel DSA devices; the DSA device plugin (Toolkit Manager's
  `accel_device_plugins_nodes: {dsa: [<gpu node>]}`, which configures one dedicated user queue per device, as
  IAXL's `tools/setup_dsa.sh` does); the GDRCopy kernel driver (`gdrdrv`) loaded, with `/dev/gdrdrv` exposed to GPU
  containers; and a GPU that supports P2P DMA. IAXL: "Do not enable `IAXL_DSA_GD_ENABLE` on GPUs that do not
  support P2P DMA." GDRCopy's user space (`libgdrapi`) is in the image (the vLLM base image's).
- **What model-manager does:** sets `IAXL_DSA_GD_ENABLE=1`, requests `dsa_wqs × TP` of
  `dsa.intel.com/wq-user-dedicated` (a dedicated queue serves one process, so each rank gets its own), and
  counts them in the pre-flight when the model has a `node:`.
- **What the entrypoint does:** reads the queues the device plugin mounted (`/dev/dsa/wq*`), gives each rank
  `dsa_wqs` of them in `KVSHRINK_DSA_DEVICES` (IAXL maps rank `r`'s list to its `IAXL_DSA_WQS`), and stops the pod
  with a named error when `/dev/gdrdrv` or a queue is missing. Set `KVSHRINK_DSA_DEVICES` in the model's `env` to
  choose the queues yourself. The plugin does not pick queues by NUMA node: on a multi-socket node a rank may get
  a queue on the other socket.
- **Permissions:** IAXL maps each queue's portal and submits to it directly, and the entrypoint checks that it can
  before vLLM starts. Two things can stop it, both seen on a DSA 2.0 node (kernel 6.8):
  - the device plugin mounts the queues as `root 0600`, so the vLLM pod (UID 1000) cannot open them unless
    containerd sets `device_ownership_from_security_context: true` (as for QAT/IAA above);
  - the kernel refuses the portal mapping (`EPERM`) without `CAP_SYS_RAWIO`: the idxd driver's check for the
    DSA/IAA user-submission erratum (CVE-2024-21823) on CPUs and kernels it applies to. model-manager does not
    grant that capability, and the `baseline` and `restricted` Pod Security levels forbid it.

  Where either applies, the pod stops with the reason (`DSA work queue … is not usable: …`): drop `dsa_wqs`.
- **Not with a remote pool:** its vLLM pod copies nothing (the daemon writes the GPU memory over RDMA) and the
  daemon has no GPU; model-manager refuses `dsa_wqs` there.

#### Running the vLLM pod as root with CAP_SYS_RAWIO (manual, not supported by model-manager)

Every DSA and IAA device needs `CAP_SYS_RAWIO` for direct submission on a kernel with the erratum fix: the
driver marks both device types unsafe (`user_submission_safe = false`, `drivers/dma/idxd/init.c`, Linux 6.10 and
stable backports). IAXL's own `start.sh` gets past it by running as root in a `--privileged` container. To try DSA
the same way, run that one model's vLLM container as root with `CAP_SYS_RAWIO` added, in a namespace of its own.

> **Security.** `CAP_SYS_RAWIO` grants raw hardware access (I/O ports, physical memory through `/dev/mem` where
> it is present, MSRs). Running as root with it is close to root on the node, and it opts the pod out of the
> kernel's guard against the DSA/IAA erratum (INTEL-SA-01084, CVE-2024-21823: a denial of service through direct
> submission). Use it only to validate or benchmark DSA on nodes you control, with trusted workloads, in a
> namespace only administrators can deploy to. model-manager never renders this: the steps below change the
> deployed object by hand, and the platform's security posture (Pod Security `restricted` in `llm-inference`)
> does not cover that namespace.

1. **A namespace that allows it.** `baseline` and `restricted` Pod Security forbid added capabilities, and
   `llm-inference` enforces `restricted`:

   ```bash
   kubectl create namespace llm-dsa
   kubectl label namespace llm-dsa pod-security.kubernetes.io/enforce=privileged
   ```

   Give the model `namespace: llm-dsa` in `models.yaml`, with its `kv_offload.dsa_wqs`, as any local-pool model.
   Root opens the queues without containerd's `device_ownership_from_security_context`; `/dev/gdrdrv` is still
   needed in the container.

2. **Deploy without `--wait`.** The pod starts as UID 1000, so the entrypoint stops it (`DSA work queue … is not
   usable`) until step 3; `--wait` would roll the new model back when it does not turn Ready.

   ```bash
   ./model-manager deploy <model>
   ```

3. **Patch the vLLM container** right after, within the background reconciler's wait (`wait_timeout`, 900 s by
   default), so that it still registers the routing once the model turns Ready:

   ```bash
   kubectl -n llm-dsa patch llminferenceservice <model> --type=json -p='[{"op": "replace",
     "path": "/spec/template/containers/0/securityContext",
     "value": {"runAsUser": 0, "runAsGroup": 0, "runAsNonRoot": false, "allowPrivilegeEscalation": false,
               "capabilities": {"drop": ["ALL"], "add": ["SYS_RAWIO"]},
               "seccompProfile": {"type": "RuntimeDefault"}}}]'
   ```

   KServe rolls the workload Deployment (`<model>-kserve`) with the new security context.

4. **Check** that the entrypoint mapped the queues:

   ```bash
   kubectl -n llm-dsa logs deploy/<model>-kserve -c main | grep 'DSA + GDRCopy on'
   # kvshrink-entrypoint: DSA + GDRCopy on, KVSHRINK_DSA_DEVICES=wq6.0|wq8.0
   ```

5. **Patch again after every `model-manager deploy` of the model**, its re-runs and upgrades included.
   model-manager applies its own security context (server-side apply): `runAsUser: 1000` and `runAsNonRoot: true`
   come back, while the added `SYS_RAWIO` stays, which a non-root process does not get, so the entrypoint stops
   with `cannot open it` until the patch is applied again.

To go back to CUDA copies, drop `dsa_wqs`, deploy, and remove the capability the patch left:

```bash
kubectl -n llm-dsa patch llminferenceservice <model> --type=json \
  -p='[{"op": "remove", "path": "/spec/template/containers/0/securityContext/capabilities/add"}]'
```

Checked on a single-node cluster with DSA 2.0 devices and no GPU: the patch reaches the workload pod (root,
`SYS_RAWIO`) and the pod is admitted in a `privileged` namespace; a pod with that security context maps the
queues' portals, and a model-manager re-apply restores UID 1000 and keeps `SYS_RAWIO`, as above. The copies
themselves need a GPU node.

### Storage tier (T3)

`kv_offload.storage` adds a volume behind the DDR pool. IAXL writes the pool's groups to it (compressed, as they
sit in DDR) and, on a DDR miss, reloads a persisted group from it; persisted groups also survive a restart of the
pod that holds the pool.

```yaml
kv_offload:
  pool_gb: 256
  storage:
    size_gb: 2000                # the volume, ReadWriteOnce
    storage_class: local-path    # optional: the cluster's default StorageClass when unset
    persist_interval_s: 60       # optional, default 60
```

- **Where:** the pod that holds the pool mounts it at `/kvstore` (`IAXL_CACHE_DIR`), with `fsGroup` so the non-root
  process can write it: the vLLM pod (local pool) or the pool daemon (remote pool, on the pool node). It is the
  PersistentVolumeClaim `<model>-kv-store`, created before that pod and deleted on undeploy, or on a deploy without
  `storage`.
- **Persist policy:** IAXL writes to disk only when asked, and DDR eviction drops groups it has not written. The
  image's entrypoint starts `kvshrink-persist.py`, which calls IAXL's `POST /v1/cache/persist` on localhost every
  `persist_interval_s`, so groups reach the volume before eviction can drop them. IAXL never deletes persisted groups
  or bounds the disk, so a round is skipped while the volume is 90% full or more (`KVSHRINK_PERSIST_MAX_USED_PCT` in
  the model's `env`); size the volume for the history you want to keep. The check reads the file system the volume is
  on: classes that do not enforce a claim's size (`local-path`, most NFS) report the node's disk or the whole share,
  so there the store can outgrow `size_gb` and the 90% applies to that disk. Ceph RBD and CephFS enforce it.
- **Every storage backend:** without `storage_class` the claim takes the cluster's default class, which the
  platform's `storage_backend` sets:

  | `storage_backend` | Default class | Notes |
  |---|---|---|
  | `local-path` | `local-path` | node-local disk (`/opt/local-path-provisioner`): the fastest reload. The volume binds on first use, so the pod that holds the pool stays on that node. `size_gb` is not enforced |
  | `nfs` | the NFS class | shared over the network. `local-path` is installed too: set `storage_class: local-path` for node-local disk |
  | `ceph` | `ceph-block` (RBD) | replicated, survives the node; `ceph-fs` (CephFS) is also there |
  | `netapp-trident` | the ONTAP class | ONTAP NAS over NFS |
  | `custom` | `storage_custom_storageclass` | your CSI driver's class |

  ReadWriteOnce works on all of them: one process writes the store. The pre-flight checks that the named class, or a
  default class, exists.

## Sizing

- **Local:** the pod requests `memory + (pool_gb + scratch_gb) × TP`; `memory` is vLLM's own (category default
  64Gi). The CPU/memory pre-flight checks that a node has it free.
- **Remote:** the vLLM pod requests only `memory`; the daemon requests `(pool_gb + scratch_gb + daemon_overhead_gb) ×
  TP` and `remote.cpu`, reserved whether or not the pool has filled (IAXL grows the pool up to `pool_gb` and evicts
  from there). The pre-flight checks what is **free** on the pool node once its other pods' requests are counted
  (not the daemon it replaces): memory, CPU, `rdma/hca` and the QAT VFs and IAA work queues, and on the GPU node
  `rdma/hca` (host network) or a VF (`remote.network`). A memory shortfall names the largest `pool_gb` that fits.
- **Host ports:** the pre-flight reads the other remote-pool models' daemons (`app.kubernetes.io/component=kv-pool`)
  and refuses a second host-network one on the same GPU node, or a port block that collides with another on a shared
  node, naming a free `remote.port`.

Leave the OS and other pods their share: on a 512 GiB node, a 256–400 GiB pool is typical.

## Replicas

A local pool scales like any model: every replica holds its own pool in its own pod, so `replicas:` and
autoscaling work, and each replica requests `memory + (pool_gb + scratch_gb) × TP` on a GPU node. The replicas do
not share cached prefixes; prefix-aware routing (`epp`) sends a repeated prefix back to the replica that holds it.

A remote pool serves **one** vLLM instance. model-manager refuses a remote-pool model with `replicas` above 1 or with
autoscaling, before anything is applied (`--dry-run` included):

```text
Model 'my-model': a remote KV pool serves one vLLM instance, so 2 replicas would leave all but one replica unable
to register with the pool daemon (IAXL refuses a second client). ...
```

Why more replicas cannot work:

- **The daemon takes one client.** Each of its rank processes holds a single store, created from the KV caches of the
  first vLLM worker that registers, and refuses the next: `RuntimeError: kv_caches already registered`
  (`iaxl/remote_pool/rpc.py`). Its RDMA peers are named by rank only (`client0`, `daemon0`, …), with no instance
  identity to tell two vLLM pods apart.
- **The pool is not shared memory.** Each rank keeps its own DDR pool, LRU and database, in its own process, with
  no shared memory between processes (IAXL `doc/design/eviction.md`), so a second vLLM cannot attach to it either.
- **Every replica has the same address.** The replicas of an `LLMInferenceService` come from one pod spec, so they
  all carry the same `IAXL_RDMA_DAEMON_NIC_IPS` and `IAXL_RDMA_DAEMON_PORT` and connect to the same daemon: the
  first starts and the others fail at registration. Pods get random names, not ordinals, so there is no stable
  way to give each replica a daemon of its own.
- **On the host network**, replicas pinned to the same GPU node also collide on vLLM's port 8000 (above).

For more than one instance with a remote pool, deploy separate models (`my-model-0`, `my-model-1`, …), each with its
own daemon and `remote.port` block (and, on the host network, its own GPU node, or `remote.network` with its own
`client_ip`), and balance between their endpoints in front of them. Several daemons can share a pool node, each
reserving its full `(pool_gb + scratch_gb + daemon_overhead_gb) × TP`: the pools do not share memory, so ten
200 GiB pools need 2,400 GiB on the node, not 1 TB.

## Measured

B300 GPU node → Xeon 6980P pool node (8 QAT, 8 IAA) over 400G RoCE, Nemotron-Mini-4B (TP 1), IAXL `556c832` on
vLLM 0.29.0; 4 concurrent ~3,850-token prompts (2 GB of KV), offloaded then reloaded with identical output:

| Compression | Offload | Reload | Ratio |
|---|---:|---:|---:|
| `cpu` (4 threads) | 0.56 GB/s | 1.72 GB/s | 1.37× |
| `cpu`, `cpu_zip_threads: 12` | 1.48 GB/s | 4.16 GB/s | 1.37× |
| `off` | 4.73 GB/s | 8.33 GB/s | 1.00× |
| `qat+iaa` | 8.08 GB/s | 11.34 GB/s | 1.38× |

Compression buys pool capacity, not bandwidth; QAT/IAA are faster than storing raw because they move data by DMA.

## Known limits

- The storage tier is written by explicit persists, not on eviction: a group evicted from DDR between two rounds is
  lost. Persisted groups are never removed by IAXL, so a full volume stops new persists (they resume once space is
  freed, for example by deleting the claim on undeploy). Changing a model between local and remote pool with a
  node-local class needs an undeploy first: the claim stays bound to the node of the pod that used it.

- A remote-pool model runs one replica, without autoscaling; model-manager refuses more (see [Replicas](#replicas)).
  An IAXL pool daemon serves one vLLM instance, and KServe replicas cannot each get a daemon of their own.
- On the host network, one remote-pool model per GPU node (port 8000, above); `remote.network` lifts it. Several
  models can share a pool node, each with its own `remote.port` block, daemon and pool: pools are not shared.
- The pods take the node's whole cpuset share and pin OMP threads inside it (the image's entrypoint); `--cpu`
  sets the request.
- A burst larger than one scheduler step (`--max-num-batched-tokens`) offloaded only that step's requests with
  IAXL main on vLLM 0.29; keep benchmark bursts within one step.
- DSA + GDRCopy (`dsa_wqs`) is wired but not yet validated on a GPU node. Tested on a DSA 2.0 node without a GPU:
  the device plugin, the queue mapping, and that a pod can map a portal only as root with `CAP_SYS_RAWIO` there
  (see [Permissions](#dsa--gdrcopy-copies-local-pool)), which the vLLM pod does not have. The copies themselves
  are untested: measure them against the CUDA copies before relying on them.
- Not on OpenShift: the runtime has its own container command.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Runtime 'vllm-cuda-kvshrink' version '0.29.0' defines no image` | build and push the image, and set it (above) |
| `KV offload pre-flight: StorageClass ... was not found` / `No default StorageClass` | name an existing class in `storage.storage_class`, or install the platform's storage backend |
| `<model>-kv-store` stays `Pending` | `kubectl describe pvc`: a node-local class binds only when the pod is scheduled; otherwise the class cannot provision `size_gb` |
| Pool log `kvshrink-persist: skipped: /kvstore is N% full` | the volume is full: IAXL never removes persisted groups. Enlarge it (if the class can expand) or undeploy to start empty |
| `KV offload pre-flight: ... enforces Pod Security` | remote mode: use a namespace without `baseline`/`restricted` enforcement |
| Pool daemon `Pending` on `rdma/hca`, `qat.intel.com/dc` or `iaa.intel.com/wq-user-shared` | list that node under `accel_device_plugins_nodes` (`rdma`, `qat`, `iaa`) and re-run `install accel_device_plugins` |
| Daemon log `qat_zip: failed to start QAT user space` | the pod got no usable VF: check its `qat.intel.com/dc` request and `device_ownership_from_security_context` |
| vLLM log `UCX ERROR ... no route to <ip>` | the entrypoint logs the `UCX_IB_GID_INDEX` it chose for the RDMA IP; check `client_ip`/`ip` are on the RDMA NICs |
| First requests take seconds (`CuTeDSL JIT compilation`) | vLLM 0.29 compiles kernels per batch shape; warm up before measuring |
