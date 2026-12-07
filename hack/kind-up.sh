#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Substrate on a kind cluster, ready for the Gym provider: the kubelet's container log size,
# the install, the sandbox class
# (the gVisor asset of GVISOR_ASSET_DIR when set, or the micro-VM assets and SandboxConfig),
# the router settings, NodePorts, the demo pools and the gym WorkerPools. Steps that are
# already done are skipped.
#   hack/kind-up.sh
# Environment: WORK, SUBSTRATE_DIR (default WORK/substrate), SUBSTRATE_REPO (the clone source,
# default the upstream repository; a fork for a branch under test) and SUBSTRATE_REF (default
# upstream/main; the remote is named upstream whatever SUBSTRATE_REPO is), RUNTIME (gvisor or
# microvm), GVISOR_ASSET_DIR (a gVisor asset to use in place of the install's), MICROVM_ASSET_DIR (an
# asset set ate-setup assembled earlier, bin/microvm-assets/<arch>/ with its .asset-versions
# stamp, for a host without egress to GitHub; downloaded when unset), POST_KIND_HOOK (a script
# run once the cluster exists, for a host firewall), POOL_REPLICAS / POOL_CPU / POOL_MEMORY
# (default 3 / 6 / 12Gi; with worker nodes, one pool of POOL_REPLICAS pinned to each worker node).
set -uo pipefail
# shellcheck source=hack/_lib.sh
. "$(dirname "$0")/_lib.sh"
SUBSTRATE_DIR="${SUBSTRATE_DIR:-$WORK/substrate}"; SUBSTRATE_REF="${SUBSTRATE_REF:-upstream/main}"
SUBSTRATE_REPO="${SUBSTRATE_REPO:-https://github.com/agent-substrate/substrate.git}"
POOL_REPLICAS="${POOL_REPLICAS:-3}"; POOL_CPU="${POOL_CPU:-6}"; POOL_MEMORY="${POOL_MEMORY:-12Gi}"

step "substrate at $SUBSTRATE_REF"
if [ ! -d "$SUBSTRATE_DIR/.git" ]; then
  git clone -q "$SUBSTRATE_REPO" "$SUBSTRATE_DIR" || fail CLONE
  git -C "$SUBSTRATE_DIR" remote rename origin upstream
fi
git -C "$SUBSTRATE_DIR" fetch -q upstream || fail FETCH
git -C "$SUBSTRATE_DIR" checkout -q --detach "$SUBSTRATE_REF" || fail CHECKOUT "$SUBSTRATE_REF"
echo "substrate at $(git -C "$SUBSTRATE_DIR" log -1 --format='%h %s')"
(cd "$SUBSTRATE_DIR" && go build -o "$BIN_DIR/kubectl-ate" ./cmd/kubectl-ate) || fail KUBECTL_ATE_BUILD
echo "kubectl-ate built into $BIN_DIR"
cd "$SUBSTRATE_DIR" || exit 1

step "kind cluster"
if kind get clusters 2>/dev/null | grep -qx kind; then
  echo "kind cluster exists"
else
  hack/create-kind-cluster.sh > "$LOG_DIR/kind-create.log" 2>&1 || { tail -20 "$LOG_DIR/kind-create.log"; fail KIND_CREATE; }
fi
kubectl get nodes -o wide --no-headers | awk '{print "node", $1, $2, $5, $6}'
if [ -n "${POST_KIND_HOOK:-}" ]; then
  bash "$POST_KIND_HOOK" > "$LOG_DIR/post-kind-hook.log" 2>&1 || { tail -10 "$LOG_DIR/post-kind-hook.log"; fail POST_KIND_HOOK; }
  echo "post-kind hook ok: $POST_KIND_HOOK"
fi
docker exec kind-control-plane crictl pull registry.k8s.io/pause:3.10 >/dev/null 2>&1 || fail NODE_EGRESS "the kind node cannot pull from registry.k8s.io; let the kind bridge forward (POST_KIND_HOOK)"
echo "node egress ok"

step "kubelet log size"
# The kubelet rotates a container log at 10Mi and keeps five files. A ladder arm writes more than
# that to ate-api-server, and the first lines of a fault rotate away before the records are copied.
for node in $(kind get nodes); do
  docker exec "$node" grep -q '^containerLogMaxSize:' /var/lib/kubelet/config.yaml && continue
  docker exec "$node" sh -c 'echo "containerLogMaxSize: 256Mi" >> /var/lib/kubelet/config.yaml && systemctl restart kubelet' || fail KUBELET_LOG_SIZE "$node"
done
log_size_set() { for node in $(kind get nodes); do kubectl get --raw "/api/v1/nodes/$node/proxy/configz" 2>/dev/null | grep -q '"containerLogMaxSize":"256Mi"' || return 1; done; }
wait_for 120 "the kubelet log size" log_size_set || fail KUBELET_LOG_SIZE
echo "kubelet containerLogMaxSize 256Mi on $(kind get nodes | wc -l | tr -d ' ') nodes"

step "ate-system"
# The ingress router takes mTLS only; kubectl-ate and the provider present this identity.
INGRESS_CLIENT_ID=spiffe://cluster.local/ns/ate-system/sa/atenet-client
if kubectl -n ate-system get deploy ate-api-server >/dev/null 2>&1; then
  echo "ate-system present"
else
  if [ "$RUNTIME" = microvm ] && [ -n "${MICROVM_ASSET_DIR:-}" ]; then
    # ate-setup assembles the guest assets under bin/microvm-assets/<arch>/ and skips the download
    # when the stamp there matches its pins.
    A="bin/microvm-assets/$(arch)"
    if ! cmp -s "$MICROVM_ASSET_DIR/.asset-versions" "$A/.asset-versions"; then
      { mkdir -p "$A" && cp -a "$MICROVM_ASSET_DIR/." "$A/"; } || fail MICROVM_ASSETS "copying $MICROVM_ASSET_DIR to $A"
    fi
    echo "microvm assets seeded from $MICROVM_ASSET_DIR: $(tr '\n' ' ' < "$A/.asset-versions")"
  fi
  go run ./cmd/ate-setup --kind --credential-provider='{"name":"k8s.io"}' deploy ate-system \
    --sandbox-classes="$RUNTIME" --ingress-allowed-spiffe-ids="$INGRESS_CLIENT_ID" > "$LOG_DIR/install.log" 2>&1
  rc=$?
  # What postgres-0 waited for: its rollout takes from 10 s to more than the 60 s the install waits.
  {
    kubectl -n ate-system get events --sort-by=.metadata.creationTimestamp \
      -o custom-columns=CREATED:.metadata.creationTimestamp,LAST:.lastTimestamp,COUNT:.count,REASON:.reason,OBJECT:.involvedObject.name,MESSAGE:.message
    kubectl -n ate-system describe pod postgres-0
    kubectl -n ate-system logs postgres-0 -c postgres --previous
    for node in $(kind get nodes); do docker exec "$node" journalctl -u kubelet --no-pager | grep PostStartHook; done
    kubectl -n podcertificate-controller-system logs deploy/podcertificate-controller
  } > "$LOG_DIR/install-pods.log" 2>&1
  [ "$rc" = 0 ] || { tail -30 "$LOG_DIR/install.log"; fail INSTALL; }
fi
kubectl -n ate-system wait --for=condition=Available deploy --all --timeout=600s >/dev/null || { kubectl -n ate-system get pods; fail ATE_SYSTEM_PODS; }
pods_settled() { [ -z "$(kubectl -n ate-system get pods --no-headers 2>/dev/null | awk '$3 != "Running" && $3 != "Completed"')" ]; }
wait_for 300 "ate-system pods" pods_settled || { kubectl -n ate-system get pods; fail ATE_SYSTEM_PODS; }
echo "ate-system pods: $(kubectl -n ate-system get pods --no-headers | awk '$3=="Running"' | wc -l | tr -d ' ') running, $(kubectl -n ate-system get pods --no-headers | awk '$3=="Completed"' | wc -l | tr -d ' ') completed"

step "control-plane placement"
# With worker nodes, the stateless control-plane pods live on the control-plane node, where no
# sandbox runs: a few hundred sandboxes per node starved them into liveness kills otherwise.
WORKER_NODES=$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{.items[*].metadata.name}')
CP_DEPLOYS="ate-api-server atenet-router atenet-egress ate-controller k8s-credential-provider"
if [ -n "$WORKER_NODES" ]; then
  for d in $CP_DEPLOYS; do
    kubectl -n ate-system get deploy "$d" -o jsonpath='{.spec.template.spec.nodeSelector}' 2>/dev/null | grep -q control-plane && continue
    kubectl -n ate-system patch deploy "$d" --type=merge -p '{"spec":{"template":{"spec":{"nodeSelector":{"node-role.kubernetes.io/control-plane":""},"tolerations":[{"key":"node-role.kubernetes.io/control-plane","operator":"Exists","effect":"NoSchedule"}]}}}}' >/dev/null || fail CP_PIN "$d"
  done
  for d in $CP_DEPLOYS; do kubectl -n ate-system rollout status "deploy/$d" --timeout=300s >/dev/null || fail CP_ROLLOUT "$d"; done
  echo "control-plane pods by node: $(kubectl -n ate-system get pods -o wide --no-headers | awk '{print $7}' | sort | uniq -c | tr -s ' \n' ' ')"
else
  echo "one node: nothing to place"
fi

step "sandbox class $RUNTIME"
if [ "$RUNTIME" = microvm ]; then
  docker exec kind-control-plane test -e /dev/kvm || fail KVM "the kind nodes have no /dev/kvm; the cluster must be created on a host where docker can use the device"
  # deploy ate-system --sandbox-classes=microvm staged the assets and applied the SandboxConfig.
  kubectl get sandboxconfig microvm >/dev/null 2>&1 || fail MICROVM_SANDBOXCONFIG "no SandboxConfig microvm after the install; see $LOG_DIR/install.log"
  echo "microvm SandboxConfig version $(kubectl get sandboxconfig microvm -o jsonpath='{.spec.defaultVersion}'), $(arch) assets; kvm nodes: $(kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}={.status.capacity.ate\.dev/kvm} {end}')"
elif [ -n "${GVISOR_ASSET_DIR:-}" ]; then
  bash "$REPO/hack/gvisor-asset.sh" "$GVISOR_ASSET_DIR" > "$LOG_DIR/gvisor-asset.log" 2>&1 || { tail -10 "$LOG_DIR/gvisor-asset.log"; fail GVISOR_ASSET; }
  tail -1 "$LOG_DIR/gvisor-asset.log"
else
  echo "page size $(getconf PAGESIZE): stock gVisor asset, SandboxConfig gvisor-default version $(kubectl get sandboxconfig gvisor-default -o jsonpath='{.spec.defaultVersion}')"
fi

step "router"
if kubectl -n ate-system get deploy atenet-router -o jsonpath='{.spec.template.spec.containers[0].args}' | grep -q -- "--parked-request-budget"; then
  echo "router args present"
else
  kubectl -n ate-system patch deploy atenet-router --type=json -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--route-timeout=30m30s"},{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--parked-request-budget=10m"},{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--extproc-max-requests=8192"},{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--parked-request-max=4096"}]' >/dev/null || fail ROUTER_PATCH
  kubectl -n ate-system rollout status deploy/atenet-router --timeout=300s >/dev/null || fail ROUTER_ROLLOUT
fi
echo "router args: $(kubectl -n ate-system get deploy atenet-router -o jsonpath='{.spec.template.spec.containers[0].args}' | tr ',' '\n' | grep -E 'route-timeout|parked|extproc' | tr -d '"[]' | tr '\n' ' ')"

step "nodeports"
kubectl apply -f "$REPO/manifests/nodeports.yaml" >/dev/null || fail NODEPORTS
bash "$REPO/hack/kind-api-access.sh" >/dev/null || fail API_HOST_ACCESS
NODE_IP=$(docker inspect -f '{{.NetworkSettings.Networks.kind.IPAddress}}' kind-control-plane); printf '%s' "$NODE_IP" > "$RUN_DIR/node-ip"
A=000; R=000
for _ in $(seq 1 12); do
  A=$(curl -sk -m 5 -o /dev/null -w '%{http_code}' "https://$NODE_IP:30443/")
  # The router requires a client certificate, so a bare handshake fails; the listener presenting
  # its own certificate is the check.
  R=$(echo | timeout 10 openssl s_client -connect "$NODE_IP:30080" 2>/dev/null | grep -c 'BEGIN CERTIFICATE')
  [ "$A" != 000 ] && [ "$R" != 0 ] && break
  sleep 5
done
if [ "$A" = 000 ] || [ "$R" = 0 ]; then fail NODEPORTS "api $A router certificates $R after 60 s"; fi
echo "node ip $NODE_IP; api np https $A, router np mtls (certificates $R), prometheus np http $(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://$NODE_IP:30090/-/ready")"

step "demo pools and gym pools"
# The demo of each class carries the install's worker image for that class; the gym pools
# reuse it. The micro-VM demo also builds a golden snapshot, so its success means a guest
# booted, checkpointed and restored on this host.
if [ "$RUNTIME" = microvm ]; then
  # No gVisor demo pool on a micro-VM run: its two workers would only take room on a small host.
  kubectl get namespace ate-demo-sandbox >/dev/null 2>&1 || kubectl create namespace ate-demo-sandbox >/dev/null || fail NAMESPACE
elif kubectl get workerpool -n ate-demo-sandbox sandbox-workerpool >/dev/null 2>&1; then
  echo "demo sandbox present"
else
  go run ./cmd/ate-setup --kind deploy demo sandbox > "$LOG_DIR/demo-sandbox.log" 2>&1 || { tail -10 "$LOG_DIR/demo-sandbox.log"; fail DEMO_SANDBOX; }
fi
if [ "$RUNTIME" = microvm ]; then
  if kubectl get workerpool -n ate-demo-counter-microvm counter-microvm >/dev/null 2>&1; then
    echo "demo counter-microvm present"
  else
    go run ./cmd/ate-setup --kind deploy demo counter-microvm > "$LOG_DIR/demo-counter-microvm.log" 2>&1 || { tail -15 "$LOG_DIR/demo-counter-microvm.log"; fail DEMO_COUNTER_MICROVM; }
    echo "demo counter-microvm golden: $(kubectl ate get actor-templates -a ate-demo-counter-microvm 2>/dev/null | awk 'NR>1 {print $3}' | head -1)"
  fi
  WI=$(kubectl get workerpool -n ate-demo-counter-microvm counter-microvm -o jsonpath='{.spec.workerImage}')
else
  WI=$(kubectl get workerpool -n ate-demo-sandbox sandbox-workerpool -o jsonpath='{.spec.workerImage}')
fi
[ -n "$WI" ] || fail WORKER_IMAGE
# Capacity comes from the limits; the requests only place the pod, so the CPU request stays small
# (a one-node kind on a 4-CPU runner has no spare core). A micro-VM worker's memory request equals
# its limit: the guest RAM plus the VMM reserve has to be there. A gVisor worker's actors page in
# what they touch.
if [ "$RUNTIME" = microvm ]; then POOL_MEMORY_REQUEST="$POOL_MEMORY"; else POOL_MEMORY_REQUEST="${POOL_MEMORY_REQUEST:-$POOL_MEMORY}"; fi
render_pool() { # render_pool NAME [NODE]
  cat <<POOL
apiVersion: ate.dev/v1
kind: WorkerPool
metadata:
  name: $1
  namespace: ate-demo-sandbox
  labels:
    workload: gym
spec:
  replicas: $POOL_REPLICAS
  sandboxClasses:
  - name: $RUNTIME
  template:
${2:+    nodeSelector:
      kubernetes.io/hostname: $2
}    resources:
      limits:
        cpu: "$POOL_CPU"
        memory: $POOL_MEMORY
      requests:
        cpu: 250m
        memory: $POOL_MEMORY_REQUEST
  workerImage: $WI
POOL
}
POOLS="$RUN_DIR/gym-workerpools.yaml"; : > "$POOLS"; n_pools=0
if [ -n "$WORKER_NODES" ]; then
  for n in $WORKER_NODES; do n_pools=$((n_pools + 1)); render_pool "gym-workerpool-$n_pools" "$n" >> "$POOLS"; echo "---" >> "$POOLS"; done
  echo "gym pools: $n_pools, one per worker node, $POOL_REPLICAS workers each"
else
  render_pool gym-workerpool >> "$POOLS"; n_pools=1
fi
kubectl apply -f "$POOLS" >/dev/null || fail GYM_POOL
WANT=$((POOL_REPLICAS * n_pools))
active_workers() { [ "$(kubectl ate get workers 2>/dev/null | awk '$2 ~ /^gym-workerpool/ && $3=="WORKER_STATE_ACTIVE"' | wc -l | tr -d ' ')" -ge "$WANT" ]; }
wait_for 600 "gym workers" active_workers || { kubectl get pods -n ate-demo-sandbox; fail GYM_POOL_WORKERS; }
echo "gym workers active: $(kubectl ate get workers | awk '$2 ~ /^gym-workerpool/ && $3=="WORKER_STATE_ACTIVE"' | wc -l | tr -d ' ') of $WANT ($RUNTIME, cpu $POOL_CPU / $POOL_MEMORY each)"
step "kind-up done"
