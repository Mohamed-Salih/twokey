"""The only things the model can do: read one Deployment's surroundings."""
import json
import os
import re
import urllib.parse
import urllib.request

from anthropic import beta_tool

from .kube import revisions

MAX_OUTPUT = 12_000
SECRET = re.compile(
    r"(?i)(authorization:\s*\w+\s+|(?:password|passwd|secret|token|api[_-]?key)[\"']?\s*[=:]\s*[\"']?)[^\s\"',;]+"
    r"|(://[^/\s:@]+:)[^@\s]+(?=@)"
)


def redact(text):
    return SECRET.sub(lambda m: (m[1] or m[2]) + "[redacted]", text)


def read_tools(apps, core, namespace, name):
    """Namespace and Deployment are fixed here. The model cannot choose to look elsewhere."""

    def owned_pods():
        selector = apps.read_namespaced_deployment(name, namespace).spec.selector.match_labels
        labels = ",".join(f"{key}={value}" for key, value in selector.items())
        return core.list_namespaced_pod(namespace, label_selector=labels).items

    @beta_tool
    def describe_deployment() -> str:
        """Replica counts, conditions and rollout history of the Deployment in alert. Start here."""
        deployment = apps.read_namespaced_deployment(name, namespace)
        history = [
            {
                "revision": number,
                "created": str(rs.metadata.creation_timestamp),
                "replicas": rs.status.replicas or 0,
                "ready": rs.status.ready_replicas or 0,
                "containers": [
                    # Names of variables only: their values may be secrets.
                    {"image": c.image, "command": c.command, "env": [e.name for e in c.env or []]}
                    for c in rs.spec.template.spec.containers
                ],
            }
            for number, rs in sorted(revisions(apps, namespace, deployment).items())
        ]
        return json.dumps({
            "desired": deployment.spec.replicas,
            "available": deployment.status.available_replicas or 0,
            "conditions": [f"{c.type}={c.status}: {c.message}" for c in deployment.status.conditions or []],
            "history": history,
        }, indent=1)

    @beta_tool
    def list_pods() -> str:
        """State, restarts and last exit of each pod of the Deployment."""
        pods = []
        for pod in owned_pods():
            for status in pod.status.container_statuses or []:
                waiting, last = status.state.waiting, status.last_state.terminated
                pods.append({
                    "pod": pod.metadata.name,
                    "container": status.name,
                    "ready": status.ready,
                    "restarts": status.restart_count,
                    "waiting": waiting and waiting.reason,
                    "last_exit": last and f"{last.reason} (code {last.exit_code})",
                })
        return json.dumps(pods, indent=1)

    @beta_tool
    def read_logs(pod: str, previous: bool) -> str:
        """Last 100 log lines of one pod of the Deployment.

        Args:
            pod: Pod name, from list_pods.
            previous: True to read the container that crashed before the current one.
        """
        if pod not in {p.metadata.name for p in owned_pods()}:
            raise ValueError("not a pod of this Deployment")
        return core.read_namespaced_pod_log(pod, namespace, previous=previous, tail_lines=100)

    @beta_tool
    def list_events() -> str:
        """Recent warnings about the pods of the Deployment."""
        names = {pod.metadata.name for pod in owned_pods()}
        events = core.list_namespaced_event(namespace, field_selector="type=Warning").items
        return "\n".join(
            f"{e.reason} x{e.count or 1}: {e.message}" for e in events if e.involved_object.name in names
        ) or "no warnings"

    @beta_tool
    def query_prometheus(query: str) -> str:
        """Run one instant PromQL query, for example error rate, latency or saturation.

        Args:
            query: PromQL expression. Always filter on the namespace in alert.
        """
        url = f"{os.environ['PROMETHEUS_URL']}/api/v1/query?" + urllib.parse.urlencode({"query": query})
        with urllib.request.urlopen(url, timeout=15) as response:
            return json.dumps(json.load(response)["data"]["result"][:50])

    tools = [describe_deployment, list_pods, read_logs, list_events]
    return tools + [query_prometheus] if os.environ.get("PROMETHEUS_URL") else tools
