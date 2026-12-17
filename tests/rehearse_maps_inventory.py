"""Offline replay of the saved production Maps owner inventory.

Run from the repository root with python -B -m tests.rehearse_maps_inventory.

The saved GitHub API pages are the only inputs.  All writes are confined to an
in-memory API double; credentials, network, email, git, and Pages are forbidden.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import unittest

import bass_maps_owner as owner
from bass_maps_case_intake import Intake
from bass_maps_cases import RECEIPT_VERSION, digest
from bass_pin_review import DUPLICATE
from hermes_bass_maps_cases import keep_followups, verify_receipt
from venue_review_cases import BOT

ROOT = Path(__file__).resolve().parents[1]
TARGETS = (55, *range(57, 65))


class OfflineInventoryApi:
    """Narrow GitHub API fixture. Mutation is isolated in this object's memory."""
    owner = "bristolbagpiper"
    stamp = "2026-12-12T12:00:00Z"

    def __init__(self, issues, comments):
        self.issues = {int(issue["number"]): copy.deepcopy(issue) for issue in issues}
        self.comments = {int(number): copy.deepcopy(items) for number, items in comments.items()}
        self.mutations = []
        self.target = None
        self.fail_close = False

    def url(self, number):
        return f"https://github.com/bristolbagpiper/BassBeerMap/issues/{number}"

    def unedited(self, comment):
        return comment.get("updated_at") == comment.get("created_at")

    def head(self):
        return "offline-fixture-head"

    def pages(self, endpoint="", query=""):
        if endpoint in ("", "state=all&") or query:
            return iter(copy.deepcopy(list(self.issues.values())))
        match = re.fullmatch(r"/(\d+)/comments", endpoint)
        if match:
            return iter(copy.deepcopy(self.comments.get(int(match[1]), [])))
        if endpoint == "/comments":
            return iter(copy.deepcopy([c for group in self.comments.values() for c in group]))
        raise AssertionError(f"Unexpected fixture page request: {endpoint!r} {query!r}")

    def request(self, method, endpoint, payload=None):
        match = re.fullmatch(r"/(\d+)", endpoint)
        if method == "GET" and match:
            return copy.deepcopy(self.issues[int(match[1])])
        if method == "GET" and endpoint.startswith("/comments/"):
            wanted = int(endpoint.rsplit("/", 1)[1])
            return copy.deepcopy(next(c for group in self.comments.values() for c in group if c["id"] == wanted))
        if method == "PATCH" and match:
            number = int(match[1])
            issue = self.issues[number]
            closure = {"state": "closed", "state_reason": "completed"}
            if DUPLICATE.search(issue["body"]) and owner.bot(issue.get("user")):
                labels = {label["name"] for label in issue.get("labels", [])}
                unmanaged = labels - {"Action required", "Investigating", "Blocked", "Approved"}
                allowed = (closure, dict(closure, labels=sorted(unmanaged)))
                if "Action required" in labels:
                    allowed += ({"labels": sorted(unmanaged | {"Blocked"})},)
            else:
                allowed = (closure,)
            if number != self.target or payload not in allowed:
                raise AssertionError("Only the selected issue may be closed")
            if self.fail_close and payload.get("state") == "closed":
                raise OSError("Simulated interruption before closure")
            self.mutations.append((method, number, copy.deepcopy(payload)))
            if "labels" in payload:
                issue["labels"] = [{"name": name} for name in payload["labels"]]
            if payload.get("state") == "closed":
                issue.update(closure, closed_by=BOT)
            return copy.deepcopy(issue)
        if method == "POST" and endpoint == f"/{self.target}/comments":
            number = self.target
            comment_id = max(c["id"] for group in self.comments.values() for c in group) + 1
            stamp = self.stamp
            comment = dict(id=comment_id, body=payload["body"], user=BOT, created_at=stamp, updated_at=stamp,
                           issue_url=f"https://api.github.com/repos/bristolbagpiper/BassBeerMap/issues/{number}",
                           html_url=f"{self.url(number)}#issuecomment-{comment_id}")
            self.mutations.append((method, number, copy.deepcopy(payload)))
            self.comments[number].append(comment)
            return copy.deepcopy(comment)
        raise AssertionError(f"Unexpected fixture request: {method} {endpoint}")


def load_fixture(issues_path, comments_path):
    issues = json.loads(issues_path.read_text(encoding="utf-8-sig"))
    comments = json.loads(comments_path.read_text(encoding="utf-8-sig"))
    if type(issues) is not list or type(comments) is not dict or any(type(items) is not list for items in comments.values()):
        raise ValueError("Use an issues array and a per-issue comments object")
    numbers = [str(issue["number"]) for issue in issues]
    if len(set(numbers)) != len(numbers) or set(numbers) != set(comments):
        raise ValueError("Supply one complete comment array for each distinct issue")
    return issues, comments


def public_snapshot():
    paths = ("pubs.csv", "directory-meta.json", "pub-coordinates.json", "venue-coordinates.json",
             "coordinate-verification.json", "venue-registry.json", "directory-release.json",
             "location-review.json", "latest-bass-directory.pdf", "index.html")
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in paths}


class ProductionInventoryRehearsal(unittest.TestCase):
    issues_path = ROOT / ".audit-fixture/issues.json"
    comments_path = ROOT / ".audit-fixture/comments.json"

    @classmethod
    def setUpClass(cls):
        cls.source_issues, cls.source_comments = load_fixture(cls.issues_path, cls.comments_path)
        cls.before_public = public_snapshot()

    def setUp(self):
        self.api = OfflineInventoryApi(self.source_issues, self.source_comments)
        self.workflow = type("OfflineWorkflow", (), {})()
        self.workflow.api = self.api
        self.workflow.root = ROOT
        self.workflow.head = self.api.head()
        self.workflow.registry = json.loads((ROOT / "venue-registry.json").read_text(encoding="utf-8"))
        self.workflow.bundle = json.loads((ROOT / "directory-release.json").read_text(encoding="utf-8"))
        self.workflow.public = lambda: True
        self.workflow.send = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("mail is forbidden"))
        self.workflow.assert_main = lambda: None

    def test_inventory_then_one_issue_reconciliation_and_repeat_noop(self):
        self.assertTrue(set(range(55, 77)) <= set(self.api.issues))
        original_issues = copy.deepcopy(self.api.issues)
        original_comments = copy.deepcopy(self.api.comments)
        stale = {}

        # The acceptance operation is deliberately one issue at a time. The CLI
        # exposes these opaque inventory fingerprints; no answer is inferred.
        for number in TARGETS:
            with self.subTest(issue=number):
                self.api.target = number
                issue = self.api.issues[number]
                self.assertEqual(issue["state"], "open")
                found = owner.context(self.workflow, number)
                state = found[1]
                stale[str(issue["id"])] = dict(issue=number, case=[state["venue"], state["binding"]],
                                                revision=state["revision"], status=state["status"], request=None)
                token = owner.reconciliation_token(found)
                self.assertRegex(token, r"^[0-9a-f]{64}$")
                self.assertEqual(owner.reconcile(self.workflow, number, token), "closed")
                self.assertEqual(self.api.issues[number]["state"], "closed")
                self.assertEqual(owner.reconcile(self.workflow, number, token), "already-reconciled")
                self.assertEqual([m[:2] for m in self.api.mutations if m[1] == number],
                                 [("POST", number), ("PATCH", number)])
                prior = self.api.comments[number][:-1]
                self.assertEqual(prior, original_comments[number])
                final = owner.read_journal(issue, self.api.comments[number], state["venue"])
                self.assertEqual((final["status"], final["question"], final["visits"]), ("complete", None, 2))
                self.assertEqual(final["last_owner_disposition"], state["last_owner_disposition"])
                self.assertTrue(all(final["fields"][key] == value for key, value in state["fields"].items()
                                    if value in owner.SETTLED))
                self.assertIn("Evidence-only disposition", self.api.comments[number][-1]["body"])
                print(f"{number} {token}")

        # The retained human decision and already-closed status survive intact.
        original_56 = next(c for c in self.source_comments["56"] if c.get("user", {}).get("login") != "github-actions[bot]")
        current_56 = next(c for c in self.api.comments[56] if c["id"] == original_56["id"])
        self.assertEqual(self.api.issues[56]["state"], "closed")
        self.assertEqual(current_56["body"], original_56["body"])

        # Newly queued inventory stays open and is not swept into reconciliation.
        for number in range(68, 77):
            self.assertEqual(self.api.issues[number]["state"], "open")
            self.assertEqual(len(self.api.comments[number]), 2)
            state = owner.context(self.workflow, number)[1]
            self.assertEqual((state["status"], state["due"], state["attempts"]),
                             ("scheduled", "2026-12-13T06:00:00+00:00", 0))
        for number in range(65, 68):
            self.assertEqual(self.api.issues[number]["state"], "open")
            self.assertEqual(self.api.comments[number], [])
        for number in set(self.api.issues) - set(TARGETS):
            self.assertEqual((self.api.issues[number], self.api.comments[number]),
                             (original_issues[number], original_comments[number]))

        # The next normal audit receipt refreshes the local cache even when its
        # rotating projection contains none of these venues.
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        identity = dict(source_commit=self.api.head(), release_id=self.workflow.bundle["release_id"])
        payload = dict(source=self.api.head(), release=identity["release_id"], cases=[], audit="a" * 32,
                       browser="b" * 32, part=1, finished=now.isoformat())
        receipt = dict(v=RECEIPT_VERSION, correlation="offline", run_id=1, audit=payload["audit"],
                       browser=payload["browser"], part=1, payload_sha256=digest(payload), cases=[])
        Intake(self.api, payload, (identity, self.workflow.bundle, self.workflow.registry), now=now).run(receipt)
        self.assertEqual({item["issue"] for item in receipt["completed_followups"]}, set(TARGETS))
        keep_followups(stale, payload, verify_receipt(receipt, payload, 1, "offline"))
        self.assertTrue(all(row["status"] == "complete" and row["request"] is None for row in stale.values()))

        self.assertEqual(public_snapshot(), self.before_public)

    def test_changed_inventory_missing_receipt_and_untrusted_evidence_hold(self):
        self.api.target = number = 55
        found = owner.context(self.workflow, number)
        expected = owner.reconciliation_token(found)
        original = copy.deepcopy(self.api.comments[number])
        for replacement in (original[:-1], [*original[:-1], dict(original[-1], user={"id": 42, "login": "other"})],
                            [*original[:-1], dict(original[-1], body="Updated evidence")],
                            [*original, dict(original[-1], id=9999999999, body="Use Maps CID 8311030097602660348",
                                            user=dict(id=85064083, login="bristolbagpiper", type="User"),
                                            html_url=f"{self.api.url(number)}#issuecomment-9999999999")]):
            self.api.comments[number] = replacement
            changed = owner.context(self.workflow, number)
            self.assertEqual(owner.reconcile(self.workflow, number, expected), "reconciliation-held")
            self.assertEqual(owner.reconcile(self.workflow, number, owner.reconciliation_token(changed)),
                             "reconciliation-held")
        self.api.comments[number] = original
        found[5]["extra_fixture_evidence"] = True
        self.assertEqual(owner.reconcile(self.workflow, number, expected), "reconciliation-held")
        self.assertEqual(self.api.mutations, [])

    def test_retry_after_recording_the_disposition_does_not_repeat_the_comment(self):
        self.api.target = number = 55
        expected = owner.reconciliation_token(owner.context(self.workflow, number))
        self.api.fail_close = True
        with self.assertRaisesRegex(OSError, "Simulated interruption"):
            owner.reconcile(self.workflow, number, expected)
        self.assertEqual(self.api.issues[number]["state"], "open")
        self.assertEqual([method for method, *_ in self.api.mutations], ["POST"])
        self.api.fail_close = False
        self.assertEqual(owner.reconcile(self.workflow, number, expected), "closed")
        self.assertEqual(owner.reconcile(self.workflow, number, expected), "already-reconciled")
        self.assertEqual([method for method, *_ in self.api.mutations], ["POST", "PATCH"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issues", type=Path, default=ProductionInventoryRehearsal.issues_path)
    parser.add_argument("--comments", type=Path, default=ProductionInventoryRehearsal.comments_path)
    args = parser.parse_args()
    ProductionInventoryRehearsal.issues_path = args.issues
    ProductionInventoryRehearsal.comments_path = args.comments
    unittest.main(argv=[__file__], verbosity=2)
