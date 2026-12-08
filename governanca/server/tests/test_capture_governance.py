import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import Fernet
from fastapi.routing import APIRoute
from sqlalchemy import delete, select

from governanca.server.capture_app.analytics import router as analytics_router
from governanca.server.capture_app.db import _initialize_postgres, connect, initialize, iso
from governanca.server.capture_app.integration import CAPTURE_PATHS, capture_app
from governanca.server.capture_app.main import (MachineAssignmentRequest, app as legacy_capture_app,
                                                conversation_delete_attempts, record_conversation_delete_attempt,
                                                request_machine_assignment)
from governanca.server.capture_app.machine_identity import Machine
from governanca.server.capture_app.schemas import ConversationDeleteAttemptCreate
from governanca.server.capture_app.settings import get_settings
from governanca.server.identity.database import _session_factory, session_factory
from governanca.server.identity.models import Department, Employee, GovernanceInvestigation, InternalSession, Organization
from governanca.server.identity.auth import EmployeeInfo, provision_department, provision_employee, provision_organization
from governanca.server.app import app


class CaptureRouteMountingTests(unittest.TestCase):
    def test_conversation_delete_attempt_routes_are_mounted(self):
        paths = {route.path for route in capture_app().router.routes if isinstance(route, APIRoute)}
        self.assertIn("/v1/conversation-delete-attempts", paths & CAPTURE_PATHS)
        self.assertIn("/v1/admin/conversation-delete-attempts", paths & CAPTURE_PATHS)

    def test_unarchive_route_is_mounted(self):
        path = "/v1/admin/machines/{installation_id}/unarchive"
        routes = [route for route in capture_app().router.routes
                  if isinstance(route, APIRoute) and route.path == path]
        self.assertIn(path, CAPTURE_PATHS)
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].methods, {"POST"})

    def test_governance_department_analytics_is_mounted(self):
        route = next((route for route in analytics_router.routes
                      if isinstance(route, APIRoute)
                      and route.path == "/v1/admin/analytics/departments"), None)
        self.assertIsNotNone(route)
        self.assertIn("/v1/admin/analytics/departments", CAPTURE_PATHS)
        mounted = [route for route in capture_app().router.routes
                   if isinstance(route, APIRoute)
                   and route.path == "/v1/admin/analytics/departments"]
        self.assertEqual(len(mounted), 1)

    def test_analytics_router_is_canonical_when_legacy_route_conflicts(self):
        analytics_route = next(route for route in analytics_router.routes
                               if isinstance(route, APIRoute)
                               and route.path == "/v1/admin/analytics/interactions")
        conflicting_route = APIRoute(analytics_route.path, lambda: None,
                                     methods=analytics_route.methods)
        with patch.object(legacy_capture_app.router, "routes",
                          [conflicting_route, *legacy_capture_app.router.routes]):
            routes = [route for route in capture_app().router.routes
                      if isinstance(route, APIRoute)
                      and route.path == analytics_route.path
                      and route.methods == analytics_route.methods]
        self.assertEqual(len(routes), 1)
        self.assertIs(routes[0].endpoint, analytics_route.endpoint)

    def test_collaborator_interaction_routes_are_mounted(self):
        expected = {
            ("/v1/admin/analytics/collaborators", frozenset({"GET"})),
            ("/v1/admin/analytics/collaborators/{employee_code}/interactions/search", frozenset({"POST"})),
            ("/v1/admin/analytics/collaborators/{employee_code}/export", frozenset({"GET"})),
            ("/v1/admin/analytics/collaborators/{employee_code}/interactions/{interaction_id}", frozenset({"GET"})),
        }
        routes = [route for route in capture_app().router.routes if isinstance(route, APIRoute)]
        mounted = {(route.path, frozenset(route.methods or ())) for route in routes}
        self.assertTrue(expected.issubset(mounted))
        self.assertTrue(all(path in CAPTURE_PATHS for path, _ in expected))


@unittest.skipUnless(os.environ.get("HARNESS_TEST_DATABASE_URL"), "requires a disposable PostgreSQL database")
class CaptureGovernanceTests(unittest.IsolatedAsyncioTestCase):
    loop_factory = asyncio.SelectorEventLoop

    @classmethod
    def setUpClass(cls):
        os.environ["GOVERNANCA_DATABASE_URL"] = os.environ["HARNESS_TEST_DATABASE_URL"]
        os.environ["TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
        _session_factory.cache_clear()
        get_settings.cache_clear()

    async def asyncSetUp(self):
        self.previous_capture_ready = app.state.capture_store_ready
        app.state.capture_store_ready = True
        initialize(get_settings())
        self.org = f"org-{uuid4().hex}"
        self.department = f"dept-{uuid4().hex}"
        self.other_department = f"dept-{uuid4().hex}"
        self.viewer = f"viewer-{uuid4().hex}"
        self.approver = f"approver-{uuid4().hex}"
        self.denied = f"denied-{uuid4().hex}"
        self.other_employee = f"other-{uuid4().hex}"
        self.interaction_ids = [str(uuid4()) for _ in range(4)]
        await provision_organization(self.org, "Synthetic capture test")
        await provision_department(self.org, self.department, "Synthetic department")
        await provision_department(self.org, self.other_department, "Other synthetic department")
        self.viewer_password = await provision_employee(self.org, self.viewer, "collaborator", self.department)
        self.approver_password = await provision_employee(self.org, self.approver, "governance")
        self.denied_password = await provision_employee(self.org, self.denied, "collaborator", self.department)
        self.other_password = await provision_employee(self.org, self.other_employee, "collaborator", self.other_department)
        async with session_factory()() as session, session.begin():
            viewer = await session.scalar(select(Employee).where(Employee.code == self.viewer))
            self.assertIsNotNone(viewer)
            if viewer is None:
                self.fail("synthetic governance viewer was not provisioned")
            viewer.role = "governance"
        self.clients = {
            name: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.test")
            for name in ("anonymous", "viewer", "approver", "denied")
        }
        for name, code, password in (
            ("viewer", self.viewer, self.viewer_password),
            ("approver", self.approver, self.approver_password),
            ("denied", self.denied, self.denied_password),
        ):
            client = self.clients[name]
            headers = {"Origin": "https://app.test"}
            response = await client.post("/api/auth/login", json={
                "employee_code": code, "password": password}, headers=headers)
            self.assertEqual(response.status_code, 200)
            response = await client.post("/api/auth/change-password", json={
                "current_password": password, "new_password": "new test password 123"}, headers=headers)
            self.assertEqual(response.status_code, 200)
        self._seed_synthetic_interactions()

    def _seed_synthetic_interactions(self):
        timestamp = iso(datetime(2026, 10, 30, 12, tzinfo=timezone.utc))
        records = (
            (self.interaction_ids[0], self.viewer, self.department, "chatgpt_web"),
            (self.interaction_ids[1], self.viewer, self.department, "chatgpt_web"),
            (self.interaction_ids[2], self.viewer, self.department, "claude_web"),
            (self.interaction_ids[3], self.other_employee, self.other_department, "chatgpt_web"),
        )
        with connect(get_settings()) as db:
            for interaction_id, employee_id, department_code, platform in records:
                db.execute(
                    """INSERT INTO interactions (
                        interaction_id, client_event_id, request_fingerprint, device_installation_id,
                        platform, project_json, conversation_json, prompt_json, attachments_json,
                        adapter_version, status, observed_at, received_at, employee_id, department_code
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (interaction_id, str(uuid4()), "synthetic-test-fingerprint", str(uuid4()), platform,
                     json.dumps({}), json.dumps({}), json.dumps({"text": "synthetic prompt", "capture_status": "observed"}),
                     json.dumps([]), "test", "complete", timestamp, timestamp, employee_id, department_code),
                )
                db.execute(
                    """INSERT INTO responses (
                        response_id, interaction_id, client_event_id, request_fingerprint, text,
                        capture_status, observed_at, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid4()), interaction_id, str(uuid4()), "synthetic-response-fingerprint",
                     "synthetic response", "complete", timestamp, timestamp),
                )

    async def test_unarchive_is_scoped_audited_and_preserves_installation(self):
        installation_id = str(uuid4())
        url = f"/api/capture/v1/admin/machines/{installation_id}/unarchive"
        headers = {"Origin": "https://app.test"}
        timestamp = iso(datetime.now(timezone.utc))
        foreign_org = f"foreign-{uuid4().hex}"
        with connect(get_settings()) as db:
            db.execute("INSERT INTO public.organizations(id, code, name, created_at) VALUES (?, ?, ?, ?)",
                       (uuid4(), foreign_org, "Foreign test organization", datetime.now(timezone.utc)))
        try:
            with connect(get_settings()) as db:
                db.execute(
                    """INSERT INTO machines (installation_id, public_key_json, key_fingerprint,
                       created_at, employee_id, department_code, revoked_at, last_seen_at, capture_enabled)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (installation_id, '{}', 'original-key', timestamp, self.viewer,
                     self.department, timestamp, timestamp, 0),
                )
            self.assertEqual((await self.clients["anonymous"].post(url, headers=headers)).status_code, 401)
            self.assertEqual((await self.clients["denied"].post(url, headers=headers)).status_code, 403)
            self.assertEqual((await self.clients["viewer"].post(url)).status_code, 403)
            missing = url.replace(installation_id, str(uuid4()))
            self.assertEqual((await self.clients["viewer"].post(missing, headers=headers)).status_code, 404)
            with patch("governanca.server.capture_app.main.record_privacy_audit", side_effect=RuntimeError("audit unavailable")):
                with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                    await self.clients["viewer"].post(url, headers=headers)
            with connect(get_settings()) as db:
                self.assertEqual(db.execute("SELECT revoked_at FROM machines WHERE installation_id = ?",
                                            (installation_id,)).fetchone()["revoked_at"], timestamp)
                # Exercise the organization boundary using a real authenticated governance session.
                db.execute("UPDATE public.employees SET organization_id = (SELECT id FROM public.organizations WHERE code = ?) WHERE code = ?",
                           (foreign_org, self.approver))
            self.assertEqual((await self.clients["approver"].post(url, headers=headers)).status_code, 404)
            restored = await self.clients["viewer"].post(url, headers=headers)
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["status"], "unarchived")
            self.assertEqual((await self.clients["viewer"].post(url, headers=headers)).status_code, 409)
            with connect(get_settings()) as db:
                row = db.execute("SELECT * FROM machines WHERE installation_id = ?", (installation_id,)).fetchone()
                self.assertIsNone(row["revoked_at"])
                self.assertEqual((row["key_fingerprint"], row["employee_id"], row["last_seen_at"], row["capture_enabled"]),
                                 ('original-key', self.viewer, timestamp, 0))
                audits = db.execute("SELECT action, record_count FROM privacy_audit WHERE event_type = ? AND actor_id = ?",
                                    ('machine_unarchived', self.viewer)).fetchall()
                self.assertEqual([(row["action"], row["record_count"]) for row in audits],
                                 [(f"POST /v1/admin/machines/{installation_id}/unarchive", 1)])
        finally:
            with connect(get_settings()) as db:
                db.execute("DELETE FROM machines WHERE installation_id = ?", (installation_id,))
                db.execute("UPDATE public.employees SET organization_id = (SELECT id FROM public.organizations WHERE code = ?) WHERE code = ?",
                           (self.org, self.approver))
                db.execute("DELETE FROM public.organizations WHERE code = ?", (foreign_org,))

    async def test_capture_audit_upgrade_from_14_preserves_records_and_indexes(self):
        with connect(get_settings()) as db, db.transaction(force_rollback=True):
            db.execute("DELETE FROM schema_migrations WHERE version = '1.5'")
            db.execute("ALTER TABLE privacy_audit DROP CONSTRAINT privacy_audit_event_type_check")
            db.execute("""ALTER TABLE privacy_audit ADD CONSTRAINT privacy_audit_event_type_check
                       CHECK (event_type IN ('content_read', 'content_read_denied', 'employee_data_deleted', 'machine_archived'))""")
            db.execute("INSERT INTO schema_migrations(version, applied_at) VALUES ('1.4', ?) ON CONFLICT DO NOTHING", (iso(datetime.now(timezone.utc)),))
            db.execute("INSERT INTO privacy_audit(event_type, occurred_at, actor_id, action, record_count) VALUES (?, ?, ?, ?, ?)",
                       ('machine_archived', iso(datetime.now(timezone.utc)), self.viewer, 'preserved archive', 1))
            before = db.execute("SELECT * FROM privacy_audit ORDER BY audit_id").fetchall()
            indexes = db.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'governance_capture' ORDER BY indexname").fetchall()
            _initialize_postgres(db)
            _initialize_postgres(db)
            self.assertEqual(db.execute("SELECT * FROM privacy_audit ORDER BY audit_id").fetchall(), before)
            upgraded_indexes = db.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'governance_capture' ORDER BY indexname").fetchall()
            self.assertTrue(set(row["indexname"] for row in indexes).issubset(
                row["indexname"] for row in upgraded_indexes))
            self.assertIn("conversation_delete_attempts", {
                row["table_name"] for row in db.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'governance_capture'"
                ).fetchall()})
            self.assertEqual(db.execute(
                "SELECT COUNT(*) AS count FROM pg_indexes WHERE schemaname = 'governance_capture' "
                "AND indexname IN ('ix_conversation_delete_attempts_received_at', 'ix_conversation_delete_attempts_employee')"
            ).fetchone()["count"], 2)
            db.execute("INSERT INTO privacy_audit(event_type, occurred_at, actor_id, action, record_count) VALUES (?, ?, ?, ?, ?)",
                       ('machine_unarchived', iso(datetime.now(timezone.utc)), self.viewer, 'test upgrade', 1))

    async def test_conversation_delete_attempt_is_idempotent_and_governance_scoped(self):
        installation_id = str(uuid4())
        event_id = uuid4()
        occurred_at = datetime.now(timezone.utc)
        with connect(get_settings()) as db:
            db.execute("""INSERT INTO machines (installation_id, public_key_json, key_fingerprint,
                       created_at, employee_id, department_code) VALUES (?, ?, ?, ?, ?, ?)""",
                       (installation_id, '{}', 'synthetic-key', iso(occurred_at), self.viewer, self.department))
        machine = Machine(installation_id, self.viewer, 'synthetic-key', self.viewer, self.department, None)
        employee = EmployeeInfo(uuid4(), self.viewer, self.org, self.department, 'governance', False)
        payload = ConversationDeleteAttemptCreate(event_id=event_id, device_installation_id=installation_id,
            platform='claude_web', occurred_at=occurred_at)
        try:
            first = record_conversation_delete_attempt(payload, machine, employee, get_settings())
            duplicate = record_conversation_delete_attempt(payload, machine, employee, get_settings())
            self.assertEqual(first, {"status": "recorded", "duplicate": False})
            self.assertEqual(duplicate, {"status": "recorded", "duplicate": True})
            result = conversation_delete_attempts(httpx.Response(200), {"organization_code": self.org}, get_settings())
            self.assertEqual(result["items"], [{"person_name": self.viewer, "department_name": "Synthetic department",
                "platform": "claude_web", "occurred_at": iso(occurred_at)}])
            self.assertNotIn("event_id", result["items"][0])
        finally:
            with connect(get_settings()) as db:
                db.execute("DELETE FROM machines WHERE installation_id = ?", (installation_id,))

    async def test_collaborator_search_reads_only_the_selected_org_and_audits_content(self):
        client = self.clients["viewer"]
        anonymous_export = await self.clients["anonymous"].get(
            f"/api/capture/v1/admin/analytics/collaborators/{self.other_employee}/export")
        self.assertEqual(anonymous_export.status_code, 401)
        collaborator_export = await self.clients["denied"].get(
            f"/api/capture/v1/admin/analytics/collaborators/{self.other_employee}/export")
        self.assertEqual(collaborator_export.status_code, 403)

        collaborators = await client.get(
            "/api/capture/v1/admin/analytics/collaborators", params={"q": "other-"})
        self.assertEqual(collaborators.status_code, 200, collaborators.text)
        self.assertEqual([item["employee_code"] for item in collaborators.json()["items"]],
                         [self.other_employee])

        search = await client.post(
            f"/api/capture/v1/admin/analytics/collaborators/{self.other_employee}/interactions/search",
            json={"query": "synthetic response"},
            headers={"Origin": "https://app.test"},
        )
        self.assertEqual(search.status_code, 200, search.text)
        self.assertEqual(len(search.json()["items"]), 1)
        interaction_id = search.json()["items"][0]["interaction_id"]
        self.assertEqual(interaction_id, self.interaction_ids[3])

        detail = await client.get(
            f"/api/capture/v1/admin/analytics/collaborators/{self.other_employee}/interactions/{interaction_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["prompt"]["text"], "synthetic prompt")
        self.assertEqual([answer["text"] for answer in detail.json()["responses"]], ["synthetic response"])
        self.assertNotIn("source_ip", detail.json())
        self.assertNotIn("device_installation_id", detail.json())

        export = await client.get(
            f"/api/capture/v1/admin/analytics/collaborators/{self.other_employee}/export")
        self.assertEqual(export.status_code, 200, export.text)
        self.assertIn("attachment", export.headers["content-disposition"])
        self.assertEqual(export.json()["employee_code"], self.other_employee)
        self.assertEqual(len(export.json()["interactions"]), 1)
        self.assertEqual(export.json()["interactions"][0]["responses"][0]["text"], "synthetic response")

        with connect(get_settings()) as db:
            audits = db.execute(
                "SELECT action, record_count FROM privacy_audit WHERE actor_id = ? AND action LIKE ?",
                (self.viewer, f"%{self.other_employee}%"),
            ).fetchall()
        self.assertEqual([row["record_count"] for row in audits], [1, 1, 1, 1])
        self.assertTrue(all("synthetic response" not in row["action"] for row in audits))

    async def test_governance_employee_can_be_assigned_to_department_for_capture(self):
        code = f"governance-{uuid4().hex}"
        await provision_employee(self.org, code, "governance", self.department)

        with connect(get_settings()) as db:
            row = db.execute(
                "SELECT employee_id, department_code, active FROM machine_assignment_employees WHERE employee_id = ?",
                (code,),
            ).fetchone()

        if row is None:
            self.fail("governance employee missing from capture assignment directory")
        self.assertEqual((row["employee_id"], row["department_code"], row["active"]),
                         (code, self.department, 1))
        with connect(get_settings()) as db:
            self.assertIsNone(db.execute(
                "SELECT employee_id FROM employees WHERE employee_id = ?", (code,),
            ).fetchone())

    async def test_authenticated_employee_assignment_is_automatic_and_idempotent(self):
        installation_id = uuid4()
        with connect(get_settings()) as db:
            db.execute(
                """INSERT INTO machines (installation_id, public_key_json, key_fingerprint, created_at)
                   VALUES (?, '{}', 'synthetic-fingerprint', ?)""",
                (str(installation_id), iso(datetime.now(timezone.utc))),
            )
        async with session_factory()() as session:
            employee = await session.scalar(select(Employee).where(Employee.code == self.viewer))
        actor = EmployeeInfo(employee.id, self.viewer, self.org, self.department, "governance", False)
        machine = Machine(str(installation_id), None, "synthetic-fingerprint", None, None, None)
        payload = MachineAssignmentRequest(employee_id=self.viewer)
        first = request_machine_assignment(installation_id, payload, machine, actor, get_settings())
        second = request_machine_assignment(
            installation_id, payload,
            Machine(str(installation_id), self.viewer, "synthetic-fingerprint", self.viewer, self.department, None),
            actor, get_settings(),
        )
        self.assertEqual(first["status"], "assigned")
        self.assertEqual(second["status"], "assigned")
        with connect(get_settings()) as db:
            row = db.execute(
                "SELECT employee_id, department_code, requested_employee_id FROM machines WHERE installation_id = ?",
                (str(installation_id),),
            ).fetchone()
        self.assertEqual((row["employee_id"], row["department_code"], row["requested_employee_id"]),
                         (self.viewer, self.department, None))

    async def test_auditor_cannot_decide_machine_assignment(self):
        async with session_factory()() as session, session.begin():
            auditor = await session.scalar(select(Employee).where(Employee.code == self.denied))
            auditor.role = "auditor"
        installation_id = uuid4()
        for decision in ("approve", "reject"):
            response = await self.clients["denied"].post(
                f"/api/capture/v1/admin/machines/{installation_id}/assignment-request/{decision}",
                headers={"Origin": "https://app.test"},
            )
            self.assertEqual(response.status_code, 403, response.text)

    async def test_legacy_access_request_without_subject_cannot_grant_content_access(self):
        requested = await self.clients["viewer"].post(
            "/api/governance/investigations", headers={"Origin": "https://app.test"},
            json={"employee_code": self.other_employee},
        )
        self.assertEqual(requested.status_code, 200)
        async with session_factory()() as session, session.begin():
            case = await session.get(GovernanceInvestigation, UUID(requested.json()["id"]))
            case.target_employee_id = None
        listed = await self.clients["approver"].get("/api/governance/investigations")
        self.assertFalse(listed.json()["investigations"][0]["can_reject"])
        self.assertFalse(listed.json()["investigations"][0]["can_approve"])
        decision = await self.clients["approver"].post(
            f"/api/governance/investigations/{requested.json()['id']}/decision/approve",
            headers={"Origin": "https://app.test"},
        )
        self.assertEqual(decision.status_code, 405)

    async def asyncTearDown(self):
        for client in getattr(self, "clients", {}).values():
            await client.aclose()
        if hasattr(self, "interaction_ids"):
            with connect(get_settings()) as db:
                db.execute("DELETE FROM privacy_audit WHERE actor_id IN (?, ?)", (self.viewer, self.denied))
                db.execute("DELETE FROM interactions WHERE interaction_id IN (?, ?, ?, ?)", self.interaction_ids)
        if hasattr(self, "org"):
            async with session_factory()() as session, session.begin():
                org_id = await session.scalar(select(Organization.id).where(Organization.code == self.org))
                employee_ids = select(Employee.id).where(Employee.organization_id == org_id)

                await session.execute(delete(InternalSession).where(InternalSession.employee_id.in_(employee_ids)))
                await session.execute(delete(GovernanceInvestigation).where(GovernanceInvestigation.organization_id == org_id))
                await session.execute(delete(Employee).where(Employee.organization_id == org_id))
                await session.execute(delete(Department).where(Department.organization_id == org_id))
                await session.execute(delete(Organization).where(Organization.id == org_id))
        app.state.capture_store_ready = self.previous_capture_ready

    async def _login_routes_allowlist_and_deduplication(self):
        routes = [route for route in capture_app().router.routes if isinstance(route, APIRoute)]
        keys = [(route.path, frozenset(getattr(route, "methods", ()))) for route in routes]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(route.path in CAPTURE_PATHS for route in routes))
        self.assertIn(("/v1/admin/analytics/summary", frozenset({"GET"})), keys)
        self.assertIn(("/v1/admin/analytics/departments", frozenset({"GET"})), keys)
        self.assertIn(("/v1/admin/analytics/interactions", frozenset({"GET"})), keys)

    @patch("governanca.server.capture_app.analytics.datetime", wraps=datetime)
    async def test_governance_capture_access_is_scoped_and_audited(self, analytics_datetime):
        analytics_datetime.now.return_value = datetime(2026, 10, 30, 13, tzinfo=timezone.utc)
        await self._login_routes_allowlist_and_deduplication()
        anonymous = await self.clients["anonymous"].get(
            "/api/capture/v1/admin/analytics/interactions")
        self.assertEqual(anonymous.status_code, 401)
        denied = await self.clients["denied"].get(
            "/api/capture/v1/admin/analytics/interactions")
        self.assertEqual(denied.status_code, 403)
        async with session_factory()() as session, session.begin():
            auditor = await session.scalar(select(Employee).where(Employee.code == self.denied))
            auditor.role = "auditor"
        auditor_summary = await self.clients["denied"].get("/api/capture/v1/admin/analytics/summary")
        self.assertEqual(auditor_summary.status_code, 200, auditor_summary.text)
        self.assertNotIn("by_employee", auditor_summary.json())
        self.assertEqual((await self.clients["denied"].get(
            "/api/capture/v1/admin/analytics/departments")).status_code, 403)
        self.assertEqual((await self.clients["denied"].get(
            "/api/capture/v1/admin/analytics/interactions")).status_code, 403)

        client = self.clients["viewer"]
        summary = await client.get("/api/capture/v1/admin/analytics/summary")
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual({row["department_code"] for row in summary.json()["by_department"]},
                         {self.department, self.other_department})
        department_analytics = await client.get(
            "/api/capture/v1/admin/analytics/departments",
            params={"from": "2026-10-30T00:00:00Z", "to": "2026-10-31T00:00:00Z"},
        )
        self.assertEqual(department_analytics.status_code, 200, department_analytics.text)
        analytics_rows = department_analytics.json()["departments"]
        self.assertEqual(
            {(row["department_code"], row["platform"], row["interactions"])
             for row in analytics_rows},
            {(self.department, "chatgpt_web", 2), (self.department, "claude_web", 1),
             (self.other_department, "chatgpt_web", 1)},
        )
        self.assertNotIn(self.viewer, str(department_analytics.json()))
        self.assertNotIn("employee_id", str(department_analytics.json()))
        self.assertNotIn("person_name", str(department_analytics.json()))
        params = {
            "employee_id": self.viewer,
            "platform": "chatgpt_web",
            "from": "2026-10-30T00:00:00Z",
            "to": "2026-10-31T00:00:00Z",
            "limit": 1,
            "offset": 0,
        }
        first = await client.get("/api/capture/v1/admin/analytics/interactions", params=params)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["total"], 2)
        self.assertEqual(len(first.json()["items"]), 1)
        self.assertEqual(first.json()["items"][0]["platform"], "chatgpt_web")
        self.assertNotIn("prompt", first.json()["items"][0])
        self.assertNotIn("response", first.json()["items"][0])
        params["offset"] = 1
        second = await client.get("/api/capture/v1/admin/analytics/interactions", params=params)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertNotEqual(first.json()["items"][0]["interaction_id"], second.json()["items"][0]["interaction_id"])

        with connect(get_settings()) as db:
            list_audit = db.execute(
                """SELECT event_type, record_count FROM privacy_audit
                   WHERE actor_id = ? AND action = ? ORDER BY audit_id DESC LIMIT 1""",
                (self.viewer, "GET /v1/admin/analytics/interactions"),
            ).fetchone()
        self.assertIsNotNone(list_audit)
        self.assertEqual((list_audit["event_type"], list_audit["record_count"]), ("content_read", 1))

        missing_subject = await client.post("/api/governance/investigations", headers={"Origin": "https://app.test"},
                                            json={})
        self.assertEqual(missing_subject.status_code, 422)
        unknown_subject = await client.post("/api/governance/investigations", headers={"Origin": "https://app.test"},
                                            json={"employee_code": "unknown"})
        self.assertEqual(unknown_subject.status_code, 400)
        requested = await client.post("/api/governance/investigations", headers={"Origin": "https://app.test"},
                                      json={"employee_code": self.viewer})
        self.assertEqual(requested.status_code, 200, requested.text)
        case_id = requested.json()["id"]
        listed = await client.get("/api/governance/investigations")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["investigations"][0]["target_employee_code"], self.viewer)
        self.assertTrue(listed.json()["investigations"][0]["can_use"])
        self.assertFalse(listed.json()["investigations"][0]["can_approve"])
        self.assertFalse(listed.json()["investigations"][0]["can_reject"])
        not_requester = await self.clients["approver"].get(
            f"/api/capture/v1/interactions/{self.interaction_ids[0]}", params={"investigation_id": case_id})
        self.assertEqual(not_requester.status_code, 403)
        cannot_retarget = await client.post(f"/api/governance/investigations/{case_id}/subject",
                                            headers={"Origin": "https://app.test"},
                                            json={"employee_code": self.other_employee})
        self.assertEqual(cannot_retarget.status_code, 405)
        detail = await client.get(f"/api/capture/v1/interactions/{self.interaction_ids[0]}",
                                  params={"investigation_id": case_id})
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["prompt"]["text"], "synthetic prompt")
        self.assertEqual(detail.json()["responses"][0]["text"], "synthetic response")
        export = await client.get(
            f"/api/capture/v1/employees/{self.viewer}/export", params={"investigation_id": case_id})
        self.assertEqual(export.status_code, 200, export.text)
        self.assertIn("attachment", export.headers["content-disposition"])
        self.assertEqual(len(export.json()["interactions"]), 3)
        self.assertEqual({item["employee_id"] for item in export.json()["interactions"]}, {self.viewer})
        self.assertEqual(export.json()["interactions"][0]["responses"][0]["text"], "synthetic response")
        tv_feed = await client.get("/api/capture/v1/admin/analytics/tv-interactions")
        self.assertEqual(tv_feed.status_code, 200, tv_feed.text)
        self.assertEqual(datetime.fromisoformat(tv_feed.json()["period"]["to"]) -
                         datetime.fromisoformat(tv_feed.json()["period"]["from"]), timedelta(hours=1))
        self.assertEqual(len(tv_feed.json()["items"]), 4)
        self.assertEqual({item["employee_id"] for item in tv_feed.json()["items"]},
                         {self.viewer, self.other_employee})
        self.assertTrue(all("department_name" in item and item["prompt"] for item in tv_feed.json()["items"]))
        with connect(get_settings()) as db:
            tv_audit = db.execute(
                """SELECT event_type, record_count FROM privacy_audit
                   WHERE actor_id = ? AND action = ? ORDER BY audit_id DESC LIMIT 1""",
                (self.viewer, "GET /v1/admin/analytics/tv-interactions period=1h"),
            ).fetchone()
        self.assertIsNotNone(tv_audit)
        self.assertEqual((tv_audit["event_type"], tv_audit["record_count"]), ("content_read", 4))
        filtered_tv = await client.get("/api/capture/v1/admin/analytics/tv", params={"department_code": self.department})
        self.assertEqual(filtered_tv.status_code, 200, filtered_tv.text)
        self.assertEqual(filtered_tv.json()["totals"]["interactions"], 3)
        self.assertEqual({item["department_code"] for item in filtered_tv.json()["by_department"]}, {self.department})
        filtered_feed = await client.get("/api/capture/v1/admin/analytics/tv-interactions", params={"department_code": self.department})
        self.assertEqual(filtered_feed.status_code, 200, filtered_feed.text)
        self.assertEqual(len(filtered_feed.json()["items"]), 3)
        self.assertEqual({item["department_code"] for item in filtered_feed.json()["items"]}, {self.department})
        with connect(get_settings()) as db:
            filtered_audit = db.execute(
                """SELECT event_type, record_count FROM privacy_audit
                   WHERE actor_id = ? AND action = ? ORDER BY audit_id DESC LIMIT 1""",
                (self.viewer, f"GET /v1/admin/analytics/tv-interactions period=1h department_code={self.department}"),
            ).fetchone()
        self.assertIsNotNone(filtered_audit)
        self.assertEqual((filtered_audit["event_type"], filtered_audit["record_count"]), ("content_read", 3))
        out_of_scope = await client.get(f"/api/capture/v1/interactions/{self.interaction_ids[3]}",
                                        params={"investigation_id": case_id})
        self.assertEqual(out_of_scope.status_code, 403)

        with connect(get_settings()) as db:
            audit = db.execute(
                """SELECT event_type, action, record_count FROM privacy_audit
                   WHERE actor_id = ? AND action = ? ORDER BY audit_id DESC LIMIT 1""",
                (self.viewer, f"GET /v1/interactions/{self.interaction_ids[0]} investigation={case_id}"),
            ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual((audit["event_type"], audit["record_count"]), ("content_read", 1))
        with connect(get_settings()) as db:
            export_audit = db.execute(
                """SELECT event_type, record_count FROM privacy_audit
                   WHERE actor_id = ? AND action = ? ORDER BY audit_id DESC LIMIT 1""",
                (self.viewer, f"EXPORT /v1/employees/{self.viewer}/export investigation={case_id}"),
            ).fetchone()
        self.assertIsNotNone(export_audit)
        self.assertEqual((export_audit["event_type"], export_audit["record_count"]), ("content_read", 3))
