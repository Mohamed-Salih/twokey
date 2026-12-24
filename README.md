# twokey

[![ci](https://github.com/Mohamed-Salih/twokey/actions/workflows/ci.yml/badge.svg)](https://github.com/Mohamed-Salih/twokey/actions/workflows/ci.yml)

An on-call agent for Kubernetes that investigates alone and needs a person to act.

When an alert fires, Claude reads the Deployment's rollout history, pods, logs, events and metrics, then writes a proposal: the likely cause, the evidence, and one action. Nothing happens until someone approves it.

```console
$ kubectl get proposals -n shop
NAME                 DEPLOYMENT   ACTION     DECISION   BY    PHASE   AGE
crashloop-0f3a91c2   api          rollback                            12s

$ kubectl twokey approve crashloop-0f3a91c2 -n shop
rollback on api: Revision 2 starts without DATABASE_URL and exits.
```

## How it works

```mermaid
flowchart LR
  A[Alertmanager] -->|webhook| B[agent<br/>read-only]
  B <-->|reads| K[(Kubernetes, Prometheus)]
  B <--> C[Claude]
  B -->|creates| P[Proposal]
  H[Person] -->|approves| P
  P --> E[executor<br/>no model, no logs]
  E -->|rollback, scale or restart| D[Deployment]
```

Like a safe with two keys: the agent holds one, a person holds the other.

## Why the split

Logs are written by applications, and applications repeat what users send them. So a log line can carry instructions aimed at the model. A better prompt lowers that risk but does not remove it. twokey assumes the model can be fooled and limits what that is worth.

| If the model... | then... |
|---|---|
| tries to change something | its service account can only read, and create proposals |
| approves its own proposal | an admission policy refuses decisions from any service account, even one with admin rights in the namespace |
| creates a proposal that is already approved | the same policy refuses it |
| looks at another namespace or workload | the tools take no such argument, and RBAC stops at the listed namespaces |
| invents evidence | every quote must appear word for word in what it read, or the proposal goes back |
| proposes something destructive | only rollback, scale (1 to `maxReplicas`) and restart exist |

And for the person approving:

- **A late approval does no harm.** The proposal records the Deployment's generation. If anything changed since, the executor refuses, and the patch itself carries the same check.
- **A proposal cannot change after you read it.** Its content is immutable, and a decision is final.
- **It never runs twice.** The executor claims a proposal before acting. After a crash it stays `Running` for a person to look at.
- **There is a trail.** The proposal keeps who approved what, and the API server's audit log has the same request.

## Install

Needs Kubernetes 1.30 or later, and a Claude API key.

```sh
git clone https://github.com/Mohamed-Salih/twokey && cd twokey
kubectl create namespace twokey
kubectl -n twokey create secret generic twokey \
  --from-literal=webhook-token="$(openssl rand -hex 24)" \
  --from-literal=anthropic-api-key="$ANTHROPIC_API_KEY"
helm install twokey chart -n twokey --set namespaces='{shop,payments}'
install kubectl-twokey /usr/local/bin/
```

Then point Alertmanager at it. Alerts need the labels `namespace` and `deployment`.

```yaml
receivers:
  - name: twokey
    webhook_configs:
      - url: http://twokey-agent.twokey/alerts
        send_resolved: false
        http_config:
          authorization: {credentials_file: /etc/alertmanager/twokey-token}
```

People who approve need `get` and `patch` on `proposals` in the namespace. Other settings are in [values.yaml](chart/values.yaml).

## Limits

- **Logs leave the cluster.** They go to the Claude API. Common secret formats are removed first, but that filter is a safety net, not a guarantee. Check your data rules before using it on real workloads. Claude Opus 5.6, the default model, requires 30-day data retention.
- **Deployments only.** No StatefulSets, nodes or databases.
- **Autoscaled Deployments.** Each autoscaler change moves the generation, so an approval often arrives too late and is refused.
- **Quoting is not understanding.** The check proves the evidence exists, not that the conclusion is right. That is what the person is for.
- **Metrics are not limited by namespace.** With `prometheusUrl` set, the model can query anything that Prometheus serves.
- **The queue is in memory.** If the agent restarts mid-investigation, the alert is picked up again when Alertmanager repeats it.
- **The tests use a scripted model.** They prove the guard rails, not how good the diagnosis is.

## Tests

```sh
pip install -r requirements.txt && python -m unittest tests.test_twokey

docker build -t twokey:e2e . && kind create cluster && kind load docker-image twokey:e2e
./tests/e2e.sh
```

The end-to-end test ships a broken release, sends the alert, and checks that nothing moves before approval, that neither service account can approve or forge a proposal, that approving rolls back, and that a late approval leaves a newer release alone.
