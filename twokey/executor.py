"""Second key: run approved Proposals. Never talks to a model, never reads logs."""
import logging
import os
import time
from datetime import datetime, timezone

from kubernetes.client.exceptions import ApiException

from .kube import GROUP, PLURAL, VERSION, connect, revisions

log = logging.getLogger("executor")
MAX_REPLICAS = int(os.environ.get("MAX_REPLICAS", "20"))


class Refused(Exception):
    pass


def patch_for(spec, deployment, owned):
    """JSON patch for an action. The first operation makes the API refuse if the Deployment moved on."""
    observed = spec["observed"]
    if (deployment.metadata.uid, deployment.metadata.generation) != (observed["uid"], observed["generation"]):
        raise Refused("the Deployment changed since the investigation")
    guard = {"op": "test", "path": "/metadata/generation", "value": observed["generation"]}
    if spec["action"] == "rollback":
        if spec["revision"] not in owned:
            raise Refused(f"revision {spec['revision']} no longer exists")
        template = owned[spec["revision"]].spec.template
        (template.metadata.labels or {}).pop("pod-template-hash", None)
        return [guard, {"op": "replace", "path": "/spec/template", "value": template}]
    if spec["action"] == "scale":
        if not 1 <= spec["replicas"] <= MAX_REPLICAS:
            raise Refused(f"replicas must be between 1 and {MAX_REPLICAS}")
        return [guard, {"op": "replace", "path": "/spec/replicas", "value": spec["replicas"]}]
    if spec["action"] == "restart":
        annotations = dict(deployment.spec.template.metadata.annotations or {})
        annotations["kubectl.kubernetes.io/restartedAt"] = datetime.now(timezone.utc).isoformat()
        return [guard, {"op": "add", "path": "/spec/template/metadata/annotations", "value": annotations}]
    raise Refused(f"unknown action {spec['action']}")


def next_phase(proposal, now):
    """What to do with a proposal: a final phase, 'run', or None to leave it alone."""
    if (proposal.get("status") or {}).get("phase"):
        return None
    decision = (proposal.get("approval") or {}).get("decision")
    if decision == "deny":
        return "Denied"
    if now >= datetime.fromisoformat(proposal["spec"]["expiresAt"]):
        return "Expired"
    return "run" if decision == "approve" and proposal["spec"]["action"] != "none" else None


def process(proposal, apps, custom):
    phase = next_phase(proposal, datetime.now(timezone.utc))
    if not phase:
        return
    meta, spec = proposal["metadata"], proposal["spec"]
    namespace, name = meta["namespace"], meta["name"]

    def status(value, message, version=None):
        body = {"status": {"phase": value, "message": message[:500]}}
        if version:  # the API refuses the write if the proposal changed since we read it
            body["metadata"] = {"resourceVersion": version}
        custom.patch_namespaced_custom_object_status(GROUP, VERSION, namespace, PLURAL, name, body)
        log.info("%s/%s %s %s", namespace, name, value, message)

    if phase != "run":
        return status(phase, "", meta["resourceVersion"])
    # Claim it first. A crash after this leaves it Running for a person to look at: never run twice.
    status("Running", "", meta["resourceVersion"])
    try:
        deployment = apps.read_namespaced_deployment(spec["deployment"], namespace)
        apps.patch_namespaced_deployment(
            spec["deployment"], namespace, patch_for(spec, deployment, revisions(apps, namespace, deployment))
        )
    except Refused as reason:
        return status("Refused", str(reason))
    except ApiException as error:
        return status("Failed", f"{error.status} {error.reason}")
    status("Done", f"{spec['action']} approved by {proposal['approval']['by']}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    apps, _, custom = connect()
    while True:
        for namespace in os.environ["NAMESPACES"].split(","):
            try:
                for proposal in custom.list_namespaced_custom_object(GROUP, VERSION, namespace, PLURAL)["items"]:
                    process(proposal, apps, custom)
            except Exception:
                log.exception("round failed in %s", namespace)
        time.sleep(3)


if __name__ == "__main__":
    main()
