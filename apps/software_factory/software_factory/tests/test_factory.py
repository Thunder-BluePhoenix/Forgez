from __future__ import annotations

from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from software_factory import access, actions, sync
from software_factory.client import Controller
from software_factory.software_factory.report.factory_traceability import factory_traceability
from software_factory.tests.fake import FakeController

ORDER = "pilot-FZ-001"


def person(email: str, *roles: str) -> str:
    if not frappe.db.exists("User", email):
        user = frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": "T", "send_welcome_email": 0}
        ).insert()
        user.add_roles(*roles)
    return email


class TestFactory(IntegrationTestCase):
    def setUp(self) -> None:
        self.forgez = forgez = FakeController()
        # "self" of the client comes first, so that the stand-in sees whose token is used.
        call = patch.object(Controller, "_call", lambda client, *a, **k: forgez(client, *a, **k))
        self.queued: list[str] = []
        later = patch.object(actions, "enqueue", self.queued.append)
        for patched in (call, later):
            patched.start()
            self.addCleanup(patched.stop)
        self.addCleanup(frappe.db.rollback)
        self.addCleanup(frappe.set_user, "Administrator")
        address = "https://forgez.example.com/"
        known = {"pilot": address, "second": address, "pilot-a": address}
        config = patch.dict(frappe.local.conf, {"forgez_controllers": known})
        config.start()
        self.addCleanup(config.stop)
        with patch("software_factory.sync.frappe.enqueue"):
            self.project = frappe.get_doc(
                {
                    "doctype": "Factory Project",
                    "project_id": "pilot",
                    "reader_token": "reader-token",
                }
            ).insert()

    def sync(self) -> str:
        """Without the rollback of a failed sync, which would also undo the test's own records."""

        def unexpected(*_: Any) -> None:
            raise AssertionError(frappe.get_traceback())

        with (
            patch.object(frappe.db, "rollback"),
            patch.object(frappe, "log_error", unexpected),
        ):
            sync.sync_project("pilot")
        self.project.reload()
        return self.project.last_error or ""

    def requirement(self, *criteria: str) -> Any:
        return frappe.get_doc(
            {
                "doctype": "Factory Requirement",
                "title": "Names",
                "project": "pilot",
                "details": "Trim ledger names",
                "criteria": [{"criterion": c} for c in criteria or ("Blank is rejected",)],
            }
        ).insert()

    def state(self, name: str = ORDER) -> str:
        return frappe.db.get_value("Factory Work Order", name, "state")

    # The connection

    def test_a_project_is_checked_when_it_is_saved(self) -> None:
        self.assertEqual(self.project.controller_url, "https://forgez.example.com")
        for field, value, message in (
            ("reader_token", "wrong", "unknown operator token"),
            ("reader_token", "rahul-token", "read access only"),
        ):
            doc = frappe.get_doc("Factory Project", "pilot")
            doc.set(field, value)
            self.assertRaisesRegex(frappe.ValidationError, message, doc.save)
        self.forgez.project = "other"
        self.assertRaisesRegex(frappe.ValidationError, "another project", self.project.save)

    def test_saving_a_project_does_not_undo_what_a_sync_reported(self) -> None:
        old = frappe.get_doc("Factory Project", "pilot")
        self.forgez.halted = "halted by rahul"
        self.assertEqual(self.sync(), "")
        old.customer = "Acme"
        with patch("software_factory.sync.frappe.enqueue"):
            old.save()
        self.project.reload()
        self.assertEqual((self.project.state, self.project.customer), ("Stopped", "Acme"))

    # The copies

    def test_a_sync_copies_everything_once(self) -> None:
        self.forgez.task()
        self.forgez.to_review(1)
        for _ in range(2):
            self.assertEqual(self.sync(), "")
            order = frappe.get_doc("Factory Work Order", ORDER)
            self.assertEqual((order.state, order.cost_usd), ("REVIEW_PENDING", 0.5))
            counts = [
                frappe.db.count(doctype, {"project": "pilot"})
                for doctype in (sync.RUN, sync.CHECK, sync.APPROVAL, sync.POLICY, sync.EVENT)
            ]
            self.assertEqual(counts, [1, 2, 1, 1, 2])
        policy = frappe.get_doc("Factory Model Policy", "pilot-developer")
        self.assertEqual(policy.models[0].model, "provider/model")

    def test_nothing_is_read_again_while_nothing_changed(self) -> None:
        self.forgez.task()
        self.sync()
        self.forgez.calls.clear()
        self.sync()
        self.assertEqual(self.forgez.calls, ["GET /version", "GET /project"])

    def test_checks_are_followed_while_a_commit_is_in_ci(self) -> None:
        self.forgez.task()
        self.forgez.move(1, "CI_PENDING", head_sha="b" * 40, pr_number=7)
        self.forgez.checks[1] = [self.forgez.check("bench-test", "pending")]
        self.sync()
        self.forgez.checks[1] = [self.forgez.check("bench-test", "success")]
        self.sync()
        results = frappe.get_all("Factory CI Result", {"work_order": ORDER}, pluck="result")
        self.assertEqual(results, ["success"])

    def test_checks_that_gitea_did_not_give_are_fetched_later(self) -> None:
        self.forgez.task()
        self.forgez.to_review(1)
        self.forgez.gitea_down = True
        self.assertIn("no CI results for FZ-001", self.sync())
        self.assertEqual(self.state(), "REVIEW_PENDING")
        self.forgez.gitea_down = False
        self.assertEqual(self.sync(), "")
        self.assertEqual(frappe.db.count("Factory CI Result", {"work_order": ORDER}), 2)

    def test_an_unreachable_controller_leaves_the_copies(self) -> None:
        self.forgez.task()
        self.sync()
        before = self.project.last_synced_at
        self.forgez.down = True
        self.assertEqual(self.sync(), "no answer from the test")
        self.assertEqual((self.state(), self.project.last_synced_at), ("DRAFT", before))

    def test_a_restored_controller_replaces_what_it_no_longer_has(self) -> None:
        requirement = self.requirement()
        self.forgez.task(reference=f"{requirement.name}/1")
        self.forgez.to_review(1)
        self.forgez.task("Lost")
        self.sync()
        # An older database, in which another task then got the number 1.
        self.forgez.tasks.clear()
        self.forgez.audit.clear()
        self.forgez.task("Other", created_at=1_790_009_999.5)
        self.forgez.note(1, "x", at=1_790_009_999.5)
        self.forgez.note(1, "y", at=1_790_010_000.5)
        self.forgez.note(1, "z", at=1_790_010_001.5)
        self.assertEqual(self.sync(), "")
        orders = frappe.get_all("Factory Work Order", {"project": "pilot"}, ["name", "title"])
        self.assertEqual([(o.name, o.title) for o in orders], [(ORDER, "Other")])
        self.assertEqual(frappe.db.count("Factory Agent Run", {"project": "pilot"}), 0)
        reasons = frappe.get_all(
            "Factory Audit Event", {"project": "pilot"}, order_by="event_id", pluck="reason"
        )
        self.assertEqual(reasons, ["draft created", "x", "y", "z"])
        requirement.reload()
        self.assertEqual(requirement.status, "Open")

    def test_nobody_changes_a_copy(self) -> None:
        self.forgez.task()
        self.sync()
        order = frappe.get_doc("Factory Work Order", ORDER)
        order.state = "MERGED"
        self.assertRaisesRegex(frappe.ValidationError, "ForgeZ owns", order.save)
        self.assertRaisesRegex(frappe.ValidationError, "ForgeZ owns", order.delete)
        made = frappe.get_doc({"doctype": "Factory Approval", "project": "pilot"})
        with self.assertRaisesRegex(frappe.ValidationError, "ForgeZ owns"):
            made.insert(set_name="made-up")

    def test_agents_text_is_kept_as_written_and_links_are_checked(self) -> None:
        text = "if a<b and <script>alert(1)</script> c>d"
        self.forgez.task(acceptance=[text], reason=text, pr_url="javascript:alert(1)")
        self.assertEqual(self.sync(), "")
        order = frappe.get_doc("Factory Work Order", ORDER)
        self.assertEqual((order.reason, order.pr_url), (text, ""))
        self.assertEqual(frappe.parse_json(order.acceptance), [text])

    # Requirements

    def test_a_requirement_becomes_work_orders(self) -> None:
        requirement = self.requirement("a < b", "c")
        access.sign_in("pilot", "rahul-token")
        name = actions.create_work_order(requirement.name, "First", '["a < b"]')
        self.assertEqual((name, self.queued), (ORDER, ["pilot"]))
        # The page did not hear back and asks again.
        self.assertEqual(actions.create_work_order(requirement.name, "First", ["a < b"]), ORDER)
        self.assertEqual(len(self.forgez.tasks), 1)
        self.sync()
        requirement.reload()
        self.assertEqual(requirement.status, "Needs a person")
        self.assertEqual(frappe.db.get_value("Factory Work Order", ORDER, "created_by"), "rahul")

        requirement.criteria[0].criterion = "a <= b"
        self.assertRaisesRegex(frappe.ValidationError, f"cancel {ORDER} first", requirement.save)
        requirement.reload()
        requirement.priority = "High"
        requirement.save()

        self.forgez.move(1, "MERGED")
        self.sync()
        requirement.reload()
        self.assertEqual(requirement.status, "Partly done")
        second = actions.create_work_order(requirement.name, "Second", ["c"])
        self.assertEqual(self.forgez.tasks[2]["reference"], f"{requirement.name}/2")
        self.forgez.move(2, "MERGED")
        self.sync()
        requirement.reload()
        self.assertEqual((second, requirement.status), ("pilot-FZ-002", "Done"))
        requirement.criteria[1].criterion = "c, but better"
        requirement.save()
        self.assertEqual(requirement.status, "Partly done")

    def test_only_the_requirements_own_criteria_can_be_sent(self) -> None:
        requirement = self.requirement("a")
        access.sign_in("pilot", "rahul-token")
        for criteria in ([], ["b"]):
            with self.assertRaisesRegex(frappe.ValidationError, "at least one"):
                actions.create_work_order(requirement.name, "T", criteria)
        self.assertRaisesRegex(frappe.ValidationError, "the same", self.requirement, "a", " a ")

    def test_traceability(self) -> None:
        requirement = self.requirement("a", "b")
        self.forgez.task(acceptance=["b"], reference=f"{requirement.name}/1")
        self.forgez.to_review(1)
        self.sync()
        _, rows = factory_traceability.execute({"requirement": requirement.name})
        self.assertEqual([r["criterion"] for r in rows], ["a", "b"])
        self.assertNotIn("work_order", rows[0])
        shown = ("work_order", "qa", "ci", "approved_by", "pull")
        self.assertEqual(
            [rows[1][k] for k in shown], [ORDER, "Met", "1 of 1 passed", "rahul", "#7"]
        )

    # People

    def test_actions_carry_the_persons_own_sign_in(self) -> None:
        self.forgez.task()
        self.sync()
        viewer = person("viewer@example.com", "Factory Viewer")
        other = person("other@example.com", "Factory User")
        frappe.set_user(viewer)
        with self.assertRaisesRegex(frappe.PermissionError, "Sign in"):
            actions.act_on_work_order(ORDER, "approve", 1)
        with self.assertRaisesRegex(frappe.ValidationError, "does not know this token"):
            access.sign_in("pilot", "wrong")
        self.assertEqual(access.sign_in("pilot", "rahul-token")["operator"], "rahul")
        with self.assertRaisesRegex(frappe.ValidationError, "&lt;b&gt;2&lt;/b&gt;"):
            actions.act_on_work_order(ORDER, "approve", 9)
        actions.act_on_work_order(ORDER, "approve", 1)
        self.assertEqual(self.state(), "DRAFT")  # until the next sync
        frappe.set_user(other)
        with self.assertRaisesRegex(frappe.PermissionError, "Sign in"):
            actions.act_on_project("pilot", "halt")

    def test_only_the_configuration_says_where_tokens_go(self) -> None:
        self.forgez.task()
        self.sync()
        access.sign_in("pilot", "rahul-token")
        elsewhere = "https://elsewhere.example.com"
        doc = frappe.get_doc("Factory Project", "pilot")
        doc.controller_url = elsewhere
        with patch("software_factory.sync.frappe.enqueue"):
            doc.save()
        self.assertEqual(doc.controller_url, "https://forgez.example.com")
        # Not even a value that got into the database another way.
        doc.db_set("controller_url", elsewhere)
        self.forgez.addresses.clear()
        access.sign_in("pilot", "rahul-token")
        actions.act_on_work_order(ORDER, "approve", 1)
        self.sync()
        access.sign_out("pilot")
        self.assertEqual(self.forgez.addresses, {"https://forgez.example.com"})

        new = {"doctype": "Factory Project", "project_id": "new", "reader_token": "reader-token"}
        new["controller_url"] = elsewhere
        with self.assertRaisesRegex(frappe.ValidationError, "administrator"):
            frappe.get_doc(new).insert()
        with patch.dict(frappe.local.conf, {"forgez_controllers": {}}):
            self.forgez.calls.clear()
            with self.assertRaisesRegex(frappe.ValidationError, "administrator"):
                access.sign_in("pilot", "rahul-token")
            with patch.object(frappe, "log_error"), patch.object(frappe.db, "rollback"):
                sync.sync_project("pilot")
            self.assertEqual(self.forgez.calls, [])

    def test_a_sign_in_belongs_to_one_person_and_project(self) -> None:
        with patch("software_factory.sync.frappe.enqueue"):
            self.forgez.project = "pilot-a"
            frappe.copy_doc(self.project).update(
                {"project_id": "pilot-a", "reader_token": "reader-token"}
            ).insert()
        first = person("b@example.com", "Factory User")
        second = person("a-b@example.com", "Factory User")
        frappe.set_user(first)
        access.sign_in("pilot-a", "rahul-token")
        frappe.set_user(second)
        self.assertIsNone(access.signed_in("pilot"))
        self.assertRaises(frappe.PermissionError, access.as_person, "pilot")

    def test_only_a_session_is_kept_and_it_ends(self) -> None:
        access.sign_in("pilot", "rahul-token")
        doc = frappe.get_doc("Factory Sign In", access.signed_in("pilot")["name"])
        self.assertEqual(doc.get_password("session"), "session-rahul-token")
        doc.db_set("expires_at", "2020-01-01")
        self.assertIsNone(access.signed_in("pilot"))
        access.sign_in("pilot", "rahul-token")
        access.sign_out("pilot")
        self.assertIn("DELETE /sessions/current", self.forgez.calls)
        self.assertFalse(frappe.db.exists("Factory Sign In", doc.name))

    def test_roles_and_project_permissions(self) -> None:
        requirement = self.requirement()
        self.forgez.task()
        self.sync()
        nobody = person("nobody@example.com")
        viewer = person("viewer@example.com", "Factory Viewer")
        user = person("other@example.com", "Factory User")
        for who, reads, writes in ((nobody, 0, 0), (viewer, 1, 0), (user, 1, 1)):
            for ptype, allowed in (("read", reads), ("write", writes)):
                has = frappe.has_permission("Factory Requirement", ptype, requirement, user=who)
                self.assertEqual(bool(has), bool(allowed), (who, ptype))
            self.assertFalse(frappe.has_permission("Factory Sign In", "read", user=who))
        frappe.set_user(viewer)
        with self.assertRaises(frappe.PermissionError):
            actions.create_work_order(requirement.name, "T", ["Blank is rejected"])

        # Someone who may only see another project.
        frappe.set_user("Administrator")
        with patch("software_factory.sync.frappe.enqueue"):
            self.forgez.project = "second"
            frappe.copy_doc(self.project).update(
                {"project_id": "second", "reader_token": "reader-token"}
            ).insert()
        frappe.permissions.add_user_permission("Factory Project", "second", viewer)
        frappe.set_user(viewer)
        self.assertEqual(frappe.get_list("Factory Work Order"), [])
        self.assertEqual(factory_traceability.execute({})[1], [])
        for call in (
            lambda: access.sign_in("pilot", "rahul-token"),
            lambda: actions.act_on_work_order(ORDER, "cancel"),
            lambda: actions.sync_now("pilot"),
        ):
            self.assertRaises(frappe.PermissionError, call)
