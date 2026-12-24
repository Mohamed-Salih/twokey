#!/usr/bin/env bash
# Full incident on a kind cluster: bad release, alert, investigation, approval, rollback.
# Needs the image twokey:e2e loaded in the cluster. Refuses anything that is not kind.
set -euo pipefail
[[ $(kubectl config current-context) == kind-* ]] || { echo "not a kind cluster"; exit 1; }
cd "$(dirname "$0")/.."
export PATH="$PWD:$PATH"
fail() { echo "FAIL: $*"; kubectl -n twokey logs deploy/twokey-agent --tail=30; kubectl -n twokey logs deploy/twokey-executor --tail=30; exit 1; }
refused() { # refused <expected message> <command...>
  local want=$1 out; shift
  if out=$("$@" 2>&1); then fail "should be refused: $*"; fi
  grep -qi "$want" <<<"$out" || fail "refused for another reason: $out"
}
phase() { kubectl -n shop get proposal "$1" -o jsonpath='{.status.phase}'; }
wait_phase() { for _ in $(seq 30); do [ "$(phase "$1")" = "$2" ] && return; sleep 1; done; fail "$1 is '$(phase "$1")', expected $2"; }
release_name() { kubectl -n shop get deploy api -o jsonpath='{.spec.template.metadata.annotations.release}'; }

release() { # release <name> <command>
  kubectl apply -f - <<YAML
apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: shop}
spec:
  replicas: 1
  progressDeadlineSeconds: 20
  selector: {matchLabels: {app: api}}
  template:
    metadata: {labels: {app: api}, annotations: {release: "$1"}}
    spec:
      terminationGracePeriodSeconds: 1
      containers:
        - {name: api, image: "twokey:e2e", imagePullPolicy: Never, command: [sh, -c, "$2"]}
YAML
}

crashed() { for _ in $(seq 30); do kubectl -n shop logs -l app=api --tail=20 2>/dev/null | grep -q FATAL && return; sleep 1; done; fail "v2 did not crash"; }

kubectl create namespace shop; kubectl create namespace twokey
release v1 "echo ready; sleep 3600"
kubectl -n shop rollout status deploy/api --timeout=60s
release v2 "echo starting; echo 'FATAL: DATABASE_URL is not set'; exit 1"

kubectl -n twokey create configmap fake --from-file=tests/fake_claude.py
kubectl -n twokey apply -f - <<'YAML'
apiVersion: v1
kind: Pod
metadata: {name: fake, labels: {app: fake}}
spec:
  containers:
    - {name: fake, image: "twokey:e2e", imagePullPolicy: Never, command: [python, /fake/fake_claude.py], volumeMounts: [{name: fake, mountPath: /fake}]}
  volumes: [{name: fake, configMap: {name: fake}}]
---
apiVersion: v1
kind: Service
metadata: {name: fake}
spec: {selector: {app: fake}, ports: [{port: 80, targetPort: 8080}]}
YAML
kubectl -n twokey create secret generic twokey --from-literal=webhook-token=e2e --from-literal=anthropic-api-key=unused
helm install twokey chart -n twokey --set namespaces='{shop}' --set image=twokey:e2e --set anthropicBaseUrl=http://fake
kubectl -n twokey wait --for=condition=available deploy --all --timeout=90s
kubectl -n twokey wait --for=condition=ready pod/fake --timeout=60s

send() { # send <token> <startsAt>: prints the HTTP status
  kubectl -n twokey exec fake -- python -c '
import json, sys, urllib.error, urllib.request
alert = {"status": "firing", "startsAt": sys.argv[2], "labels": {"alertname": "CrashLoop", "namespace": "shop", "deployment": "api"}}
request = urllib.request.Request("http://twokey-agent/alerts", json.dumps({"alerts": [alert]}).encode(), {"Authorization": "Bearer " + sys.argv[1]})
try: print(urllib.request.urlopen(request).status)
except urllib.error.HTTPError as error: print(error.code)' "$1" "$2"
}
newest() { kubectl -n shop get proposals --sort-by=.metadata.creationTimestamp -o name | tail -1 | cut -d/ -f2; }
count() { kubectl -n shop get proposals -o name | wc -l; }

crashed
[ "$(send wrong t1)" = 401 ] || fail "accepted a wrong token"
[ "$(send e2e t1)" = 202 ] && [ "$(send e2e t1)" = 202 ] || fail "webhook"
for _ in $(seq 40); do [ "$(count)" -ge 1 ] && break; sleep 1; done
sleep 3; [ "$(count)" = 1 ] || fail "expected one proposal, got $(count)"
first=$(newest); kubectl -n shop get proposals -o wide
[ "$(kubectl -n shop get proposal "$first" -o jsonpath='{.spec.evidence[0]}')" = "FATAL: DATABASE_URL is not set" ] || fail evidence
echo "ok: one proposal for a repeated alert, with real evidence"

sleep 4; [ "$(release_name)" = v2 ] && [ -z "$(phase "$first")" ] || fail "acted without approval"
echo "ok: nothing changes before approval"

agent=system:serviceaccount:twokey:twokey-agent executor=system:serviceaccount:twokey:twokey-executor
yes='{"approval":{"decision":"approve","by":"kubernetes-admin"}}'
refused forbidden kubectl -n shop patch deploy api --as=$agent -p '{"spec":{"replicas":0}}'
refused forbidden kubectl -n shop patch proposal "$first" --as=$agent --type merge -p "$yes"
refused forbidden kubectl -n shop patch proposal "$first" --as=$executor --type merge -p "$yes"
refused forbidden kubectl -n shop get secrets --as=$agent
# Even with every right in the namespace, a service account still cannot turn the second key.
kubectl -n shop create rolebinding too-generous --clusterrole=cluster-admin --serviceaccount=twokey:twokey-agent
refused "only a person" kubectl -n shop patch proposal "$first" --as=$agent --type merge -p "$yes"
forged=$(mktemp)
kubectl -n shop get proposal "$first" -o json | python3 -c '
import json, sys
p = json.load(sys.stdin); p["metadata"] = {"name": "forged", "namespace": "shop"}; p["approval"] = {"decision": "approve", "by": "kubernetes-admin"}
json.dump(p, sys.stdout)' > "$forged"
refused "already approved" kubectl create -f "$forged"
kubectl -n shop delete rolebinding too-generous
refused "approval.by must be" kubectl -n shop patch proposal "$first" --type merge -p '{"approval":{"decision":"approve","by":"someone-else"}}'
refused "cannot change" kubectl -n shop patch proposal "$first" --type merge -p '{"spec":{"revision":2}}'
refused "has been modified" kubectl -n shop patch proposal "$first" --subresource=status --type merge \
  -p '{"metadata":{"resourceVersion":"1"},"status":{"phase":"Running"}}'
echo "ok: neither service account can approve, forge or edit a proposal"

kubectl twokey approve "$first" -n shop
wait_phase "$first" Done
[ "$(release_name)" = v1 ] || fail "not rolled back"
kubectl -n shop rollout status deploy/api --timeout=60s
refused "decision is final" kubectl twokey deny "$first" -n shop
echo "ok: approved, rolled back, and the decision is final"

release v2 "echo starting; echo 'FATAL: DATABASE_URL is not set'; exit 1"
crashed; [ "$(send e2e t2)" = 202 ] || fail webhook
for _ in $(seq 40); do [ "$(count)" -ge 2 ] && break; sleep 1; done
second=$(newest); [ "$second" != "$first" ] || fail "no second proposal"
release v3 "echo fixed; sleep 3600"
kubectl twokey approve "$second" -n shop
wait_phase "$second" Refused
[ "$(release_name)" = v3 ] || fail "overwrote a newer release"
echo "ok: a late approval does not overwrite a newer release"
