"""What both halves share: the Proposal resource and a few Kubernetes helpers."""
from kubernetes import client, config

GROUP, VERSION, PLURAL = "twokey.mohamed-salih.github.io", "v1alpha1", "proposals"
REVISION = "deployment.kubernetes.io/revision"


def connect():
    config.load_incluster_config()
    return client.AppsV1Api(), client.CoreV1Api(), client.CustomObjectsApi()


def revisions(apps, namespace, deployment):
    """ReplicaSets of a Deployment, by revision number."""
    owned = {}
    for rs in apps.list_namespaced_replica_set(namespace).items:
        owners = rs.metadata.owner_references or []
        if any(owner.uid == deployment.metadata.uid for owner in owners):
            owned[int((rs.metadata.annotations or {}).get(REVISION, 0))] = rs
    return owned
