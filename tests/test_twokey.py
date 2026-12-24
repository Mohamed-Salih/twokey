import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import mock

os.environ["NAMESPACES"] = "shop"
from twokey import agent, executor
from twokey.investigate import NoProposal, investigate, problems
from twokey.tools import redact

GOOD = {
    "cause": "Bad image", "evidence": ["FATAL: DATABASE_URL is not set"], "action": "rollback",
    "revision": 1, "replicas": 0, "next_step": "Check the release",
}
SEEN = ['{"pod": "api-1"}', "starting\nFATAL: DATABASE_URL is not set\n"]


class Evidence(unittest.TestCase):
    def test_exact_quote_passes_even_if_wrapped(self):
        self.assertEqual(problems(GOOD, SEEN), [])
        self.assertEqual(problems({**GOOD, "evidence": ["starting FATAL: DATABASE_URL"]}, SEEN), [])

    def test_invented_short_or_missing_quote_is_refused(self):
        for evidence in (["OOMKilled at 10:42"], ["FATAL"], []):
            self.assertTrue(problems({**GOOD, "evidence": evidence}, SEEN), evidence)

    def test_text_must_fit_the_resource(self):
        self.assertTrue(problems({**GOOD, "cause": "x" * 2001}, SEEN))

    def test_action_needs_its_argument(self):
        self.assertTrue(problems({**GOOD, "revision": 0}, SEEN))
        self.assertTrue(problems({**GOOD, "action": "scale"}, SEEN))


class Redaction(unittest.TestCase):
    def test_secrets_do_not_leave(self):
        for text in ("password=hunter2hunter2", 'api_key: "hunter2hunter2"', "Authorization: Bearer hunter2hunter2",
                     "mysql://app:hunter2hunter2@db:3306/shop", '{"token": "hunter2hunter2"}'):
            self.assertNotIn("hunter2", redact(text), text)

    def test_ordinary_text_is_untouched(self):
        self.assertEqual(redact("GET /orders 500 in 12ms"), "GET /orders 500 in 12ms")


def reply(stop, *blocks):
    return NS(stop_reason=stop, content=[NS(type="tool_use", id=str(i), name=n, input=a) for i, (n, a) in enumerate(blocks)])


class Loop(unittest.TestCase):
    def run_loop(self, *replies):
        create = mock.Mock(side_effect=replies)
        tool = mock.Mock()
        tool.name = "read_logs"
        tool.call.return_value = SEEN[1]
        with mock.patch("twokey.investigate.read_tools", return_value=[tool]):
            claude = NS(beta=NS(messages=NS(create=create)))
            return investigate(claude, None, None, "shop", "api", "alert"), create

    def test_invented_evidence_is_sent_back(self):
        found, create = self.run_loop(
            reply("tool_use", ("read_logs", {})),
            reply("tool_use", ("propose", {**GOOD, "evidence": ["something it made up"]})),
            reply("tool_use", ("propose", GOOD)),
        )
        self.assertEqual(found, GOOD)
        answer = create.call_args.kwargs["messages"][4]["content"][0]
        self.assertTrue(answer["is_error"])
        self.assertIn("not an exact quote", answer["content"])

    def test_early_stop_never_yields_a_proposal(self):
        with self.assertRaises(NoProposal):
            self.run_loop(reply("max_tokens", ("propose", GOOD)))

    def test_gives_up(self):
        with self.assertRaises(NoProposal):
            self.run_loop(*[reply("end_turn")] * 15)


NOW = datetime(2027, 1, 20, 12, tzinfo=timezone.utc)


def proposal(decision=None, phase=None, action="rollback", expires="2027-01-20T13:00:00Z"):
    found = {"spec": {"action": action, "expiresAt": expires}}
    if decision:
        found["approval"] = {"decision": decision, "by": "ana"}
    if phase:
        found["status"] = {"phase": phase}
    return found


class Phases(unittest.TestCase):
    def test_only_a_fresh_approval_runs(self):
        late = "2027-01-20T12:00:00Z"
        for given, expected in (
            (proposal(), None),
            (proposal("approve"), "run"),
            (proposal("deny"), "Denied"),
            (proposal("approve", expires=late), "Expired"),
            (proposal(expires=late), "Expired"),
            (proposal("approve", phase="Running"), None),
            (proposal("approve", phase="Done"), None),
            (proposal("approve", action="none"), None),
        ):
            self.assertEqual(executor.next_phase(given, NOW), expected, given)


class Patches(unittest.TestCase):
    def setUp(self):
        template = NS(metadata=NS(annotations=None, labels={"app": "api", "pod-template-hash": "abc"}))
        self.deployment = NS(metadata=NS(uid="u1", generation=7), spec=NS(template=template))
        self.owned = {1: NS(spec=NS(template=template))}
        self.spec = {"action": "rollback", "revision": 1, "replicas": 0, "observed": {"uid": "u1", "generation": 7}}

    def patch(self, **changes):
        return executor.patch_for({**self.spec, **changes}, self.deployment, self.owned)

    def test_every_action_is_guarded(self):
        for changes in ({}, {"action": "scale", "replicas": 3}, {"action": "restart"}):
            self.assertEqual(self.patch(**changes)[0], {"op": "test", "path": "/metadata/generation", "value": 7})

    def test_rollback_drops_the_old_hash(self):
        self.assertEqual(self.patch()[1]["value"].metadata.labels, {"app": "api"})

    def test_refusals(self):
        for changes in ({"observed": {"uid": "u1", "generation": 6}}, {"observed": {"uid": "u2", "generation": 7}},
                        {"revision": 9}, {"action": "scale", "replicas": 0}, {"action": "scale", "replicas": 500},
                        {"action": "delete"}):
            with self.assertRaises(executor.Refused, msg=changes):
                self.patch(**changes)


class Alerts(unittest.TestCase):
    alert = {"status": "firing", "startsAt": "2027-01-20T12:00:00Z",
             "labels": {"alertname": "KubePodCrashLooping", "namespace": "shop", "deployment": "api"}}

    def test_repeats_share_a_name(self):
        self.assertEqual(agent.proposal_name(self.alert), agent.proposal_name(dict(self.alert)))
        self.assertNotEqual(agent.proposal_name(self.alert), agent.proposal_name({**self.alert, "startsAt": "later"}))
        self.assertRegex(agent.proposal_name(self.alert), r"^kubepodcrashlooping-[0-9a-f]{8}$")

    def test_only_firing_alerts_in_listed_namespaces(self):
        labels = self.alert["labels"]
        self.assertTrue(agent.usable(self.alert))
        self.assertFalse(agent.usable({**self.alert, "status": "resolved"}))
        self.assertFalse(agent.usable({**self.alert, "labels": {**labels, "namespace": "kube-system"}}))
        self.assertFalse(agent.usable({**self.alert, "labels": {"namespace": "shop"}}))


if __name__ == "__main__":
    unittest.main()
