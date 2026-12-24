"""First key: receive Alertmanager webhooks, investigate, write a Proposal. Read-only on workloads."""
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anthropic
from kubernetes.client.exceptions import ApiException

from .investigate import investigate
from .kube import GROUP, PLURAL, VERSION, connect

log = logging.getLogger("agent")
work = queue.Queue(maxsize=50)
TTL = timedelta(minutes=int(os.environ.get("PROPOSAL_TTL_MINUTES", "60")))
NAMESPACES = set(os.environ.get("NAMESPACES", "").split(","))


def proposal_name(alert):
    """Same firing alert, same name: Alertmanager repeats itself, we should not."""
    key = json.dumps([alert.get("labels"), alert.get("startsAt")], sort_keys=True)
    base = re.sub(r"[^a-z0-9-]+", "-", alert["labels"].get("alertname", "alert").lower())[:40].strip("-")
    return f"{base or 'alert'}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def usable(alert):
    labels = alert.get("labels", {})
    return alert.get("status") == "firing" and labels.get("deployment") and labels.get("namespace") in NAMESPACES


def notify(text):
    if url := os.environ.get("WEBHOOK_URL"):
        data = json.dumps({"text": text}).encode()
        urllib.request.urlopen(
            urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}), timeout=10
        ).close()


def handle(alert, claude, apps, core, custom):
    labels, name = alert["labels"], proposal_name(alert)
    namespace = labels["namespace"]
    try:
        custom.get_namespaced_custom_object(GROUP, VERSION, namespace, PLURAL, name)
        return
    except ApiException as error:
        if error.status != 404:
            raise
    # Read before investigating: if anything changes meanwhile, the executor will refuse.
    target = apps.read_namespaced_deployment(labels["deployment"], namespace)
    text = json.dumps({"labels": labels, "annotations": alert.get("annotations", {})})
    found = investigate(claude, apps, core, namespace, labels["deployment"], text)
    custom.create_namespaced_custom_object(GROUP, VERSION, namespace, PLURAL, {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Proposal",
        "metadata": {"name": name},
        "spec": {
            **{key: found[key] for key in ("cause", "evidence", "action", "revision", "replicas")},
            "nextStep": found["next_step"],
            "deployment": labels["deployment"],
            "observed": {"uid": target.metadata.uid, "generation": target.metadata.generation},
            "expiresAt": (datetime.now(timezone.utc) + TTL).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    })
    log.info("proposal %s/%s action=%s", namespace, name, found["action"])
    decide = "" if found["action"] == "none" else f"\nApprove: kubectl twokey approve {name} -n {namespace}"
    notify(f"{labels.get('alertname')}: {found['cause']}\nProposed: {found['action']}{decide}")


class Webhook(BaseHTTPRequestHandler):
    def reply(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.reply(200 if self.path == "/healthz" else 404)

    def do_POST(self):
        given = self.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {os.environ['WEBHOOK_TOKEN']}".encode()):
            return self.reply(401)
        size = int(self.headers.get("Content-Length") or 0)
        if self.path != "/alerts" or not 0 < size <= 1_000_000:
            return self.reply(400)
        try:
            alerts = [a for a in json.loads(self.rfile.read(size))["alerts"] if usable(a)]
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(400)
        try:
            for alert in alerts:
                work.put_nowait(alert)
        except queue.Full:
            return self.reply(503)  # Alertmanager retries
        self.reply(202)

    def log_message(self, *args):
        pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    clients = connect()
    claude = anthropic.Anthropic()
    server = ThreadingHTTPServer(("", 8080), Webhook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    while True:
        alert = work.get()
        try:
            handle(alert, claude, *clients)
        except Exception:
            log.exception("could not handle %s", alert.get("labels"))


if __name__ == "__main__":
    main()
