import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .analytics import router as analytics_router
from .db import SCHEMA_VERSION, begin_write, connect, iso, json_dump, record_privacy_audit, utc_now
from .schemas import (
    ArtifactMetadataCreate,
    ConversationDeleteAttemptCreate,
    HealthResponse,
    InteractionAccepted,
    InteractionCreate,
    InteractionDetail,
    ResponseAccepted,
    ResponseCreate,
    StreamCaptureAccepted,
    StreamCaptureCreate,
)
from .security import (require_analytics_operator, require_capture_token,
                       require_content_viewer, require_governance_analytics, require_operator_token)
from .machine_identity import (Machine, enroll_machine, project_id_from_url,
                               require_machine_proof, require_machine_signature)
from .settings import Settings, get_settings
from governanca.server.identity.auth import EmployeeInfo

def fingerprint(payload: dict) -> str:
    payload = dict(payload)
    if payload.get("usage_context") == "unknown":
        payload.pop("usage_context")
    if payload.get("usage_context_source") == "unknown":
        payload.pop("usage_context_source")
    if payload.get("attachments_capture_status") == "unavailable":
        payload.pop("attachments_capture_status")
    if payload.get("attachments_truncated") is False:
        payload.pop("attachments_truncated")
    if payload.get("generated_materials") == {"capture_status": "unavailable", "items": [], "truncated": False}:
        payload.pop("generated_materials")
    if "attachments" in payload:
        payload["attachments"] = [{key: value for key, value in item.items()
                                   if key not in ("size_bytes", "source") or value is not None} for item in payload["attachments"]]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def protect_content_for_storage(request: Request, text: str, organization_code: str) -> str:
    protector = getattr(request.app.state, "protect_content", None)
    if protector is None:
        raise HTTPException(503, "Sensitive data storage inspection is unavailable")
    try:
        protected = await protector(text, organization_code)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "Sensitive data storage inspection is unavailable") from exc
    if not isinstance(protected, str):
        raise HTTPException(503, "Sensitive data storage inspection returned an invalid result")
    return protected


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(analytics_router)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {"loc": error.get("loc", []), "type": error.get("type", "value_error"),
         "msg": error.get("msg", "Invalid value")}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(status="ok", schema_version=SCHEMA_VERSION)


@app.get("/v1/stream-captures/recent")
def recent_stream_captures(scope: dict = Depends(require_operator_token),
                           settings: Settings = Depends(get_settings)) -> dict:
    with connect(settings) as db:
        rows = db.execute(
            """SELECT capture_id, device_installation_id, employee_id, department_code, machine_key_fingerprint,
                      platform, path, request_id, status_code, content_type, capture_status,
                      response_chars, bytes, chunks, frames, done_markers, protocol_done,
                      reader_done, reader_aborted_after_done, truncated, stream_elapsed_ms,
                      event_types_json, event_shapes_json, event_sequence_json, observed_at, received_at
               FROM stream_captures
               WHERE employee_id IN (SELECT employee.code FROM public.employees AS employee
                   WHERE employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?))
                 AND (CAST(? AS TEXT) IS NULL OR department_code = ?)
               ORDER BY received_at DESC LIMIT 20""",
            (scope["organization_code"], scope["department_code"], scope["department_code"])
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["event_types"] = json.loads(item.pop("event_types_json"))
        item["event_shapes"] = json.loads(item.pop("event_shapes_json"))
        item["event_sequence"] = json.loads(item.pop("event_sequence_json"))
        items.append(item)
    return {"items": items}


@app.get("/v1/artifact-metadata/recent")
def recent_artifact_metadata(scope: dict = Depends(require_operator_token),
                             settings: Settings = Depends(get_settings)) -> dict:
    with connect(settings) as db:
        rows = db.execute(
            """SELECT artifact_id, device_installation_id, employee_id, department_code, machine_key_fingerprint,
                      platform, source, mime_type, size_bytes, conversation_id,
                      conversation_context_source, size_source, observed_at, received_at
               FROM artifact_metadata
               WHERE employee_id IN (SELECT employee.code FROM public.employees AS employee
                   WHERE employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?))
                 AND (CAST(? AS TEXT) IS NULL OR department_code = ?)
               ORDER BY received_at DESC LIMIT 20""",
            (scope["organization_code"], scope["department_code"], scope["department_code"])
        ).fetchall()
    return {"items": [dict(row) for row in rows]}


class MachineEnrollment(BaseModel):
    installation_id: UUID
    public_key: dict


class MachineAssignmentRequest(BaseModel):
    employee_id: str = Field(min_length=1, max_length=128,
                             pattern=r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f])?$")


class MachineHealthBody(BaseModel):
    extension_version: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9.+-]+$")
    capture_enabled: bool


@app.post("/v1/machines")
def register_machine(payload: MachineEnrollment, _employee: EmployeeInfo = Depends(require_capture_token),
                     settings: Settings = Depends(get_settings)) -> dict:
    return enroll_machine(payload.installation_id, payload.public_key, settings)


@app.post("/v1/machines/{installation_id}/assignment-request")
def request_machine_assignment(installation_id: UUID, payload: MachineAssignmentRequest,
                               machine: Machine | None = Depends(require_machine_proof),
                               employee_info: EmployeeInfo = Depends(require_capture_token),
                               settings: Settings = Depends(get_settings)) -> dict:
    if machine is None or machine.installation_id != str(installation_id):
        raise HTTPException(status_code=403, detail="Installation proof required")
    if payload.employee_id != employee_info.code:
        raise HTTPException(status_code=403, detail="Assignment must use the logged-in employee code")
    with connect(settings) as db:
        begin_write(db, "machines")
        employee = db.execute(
            """SELECT e.person_name, e.department_code FROM machine_assignment_employees e
               JOIN departments d ON d.department_code = e.department_code
                   AND d.organization_id = e.organization_id
               WHERE e.employee_id = ? AND e.active = 1 AND d.active = 1""",
            (payload.employee_id,),
        ).fetchone()
        if employee is None:
            raise HTTPException(status_code=404, detail="Active employee code not found")
        row = db.execute("SELECT employee_id, revoked_at, requested_employee_id, requested_at FROM machines WHERE installation_id = ?",
                         (str(installation_id),)).fetchone()
        if row is None or row["revoked_at"]:
            raise HTTPException(status_code=403, detail="Installation is unavailable")
        if row["employee_id"]:
            if row["employee_id"] != payload.employee_id:
                raise HTTPException(status_code=409, detail="Installation is assigned to another employee")
            return {"status": "assigned", "employee_id": payload.employee_id,
                    "person_name": employee["person_name"], "department_code": employee["department_code"]}
        if row["requested_employee_id"] and row["requested_employee_id"] != payload.employee_id:
            raise HTTPException(status_code=409, detail="Installation has another employee assignment")
        requested_at = row["requested_at"] or iso(utc_now())
        cursor = db.execute(
            """UPDATE machines SET person_name = ?, employee_id = ?, department_code = ?, assigned_at = ?,
                      requested_employee_id = NULL, requested_at = NULL
               WHERE installation_id = ? AND employee_id IS NULL AND revoked_at IS NULL
                 AND (requested_employee_id IS NULL OR requested_employee_id = ?)""",
            (employee["person_name"], payload.employee_id, employee["department_code"], requested_at,
             str(installation_id), payload.employee_id),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Installation assignment changed; try again")
    return {"status": "assigned", "employee_id": payload.employee_id,
            "person_name": employee["person_name"], "department_code": employee["department_code"],
            "assigned_at": requested_at}


@app.get("/v1/machines/{installation_id}")
def get_machine(installation_id: UUID, machine: Machine | None = Depends(require_machine_proof),
                settings: Settings = Depends(get_settings)) -> dict:
    if machine is None or machine.installation_id != str(installation_id):
        raise HTTPException(status_code=403, detail="Installation proof required")
    with connect(settings) as db:
        row = db.execute("SELECT installation_id, key_fingerprint, person_name, project_id, employee_id, department_code, requested_employee_id, requested_at FROM machines WHERE installation_id = ?",
                         (str(installation_id),)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Machine not enrolled")
    return dict(row)


@app.post("/v1/machines/{installation_id}/health")
def report_machine_health(installation_id: UUID, payload: MachineHealthBody,
                          machine: Machine | None = Depends(require_machine_signature),
                          employee: EmployeeInfo = Depends(require_capture_token),
                          settings: Settings = Depends(get_settings)) -> dict:
    if machine is None or machine.installation_id != str(installation_id):
        raise HTTPException(status_code=403, detail="Installation proof required")
    with connect(settings) as db:
        begin_write(db, "machines")
        cursor = db.execute(
            """UPDATE machines SET extension_version = ?, capture_enabled = ?
               WHERE installation_id = ? AND employee_id = ? AND revoked_at IS NULL""",
            (payload.extension_version, int(payload.capture_enabled), str(installation_id), machine.employee_id),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=403, detail="Installation is unavailable")
        heartbeat = db.execute(
            "SELECT heartbeat_interval_hours FROM public.organizations WHERE code = ?",
            (employee.organization_code,),
        ).fetchone()
    if heartbeat is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {"status": "recorded", "interval_hours": heartbeat["heartbeat_interval_hours"]}


@app.get("/v1/admin/machines/health")
def machine_health(response: Response,
                   scope: dict = Depends(require_governance_analytics),
                   settings: Settings = Depends(get_settings)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        rows = db.execute(
            """SELECT m.installation_id, COALESCE(e.display_name, e.code) AS person_name,
                      d.name AS department_name, m.last_seen_at, m.extension_version,
                      m.capture_enabled, m.revoked_at
               FROM machines m
               JOIN public.employees e ON e.code = COALESCE(m.employee_id, m.requested_employee_id)
               LEFT JOIN public.departments d ON d.id = e.department_id
                   AND d.organization_id = e.organization_id
               WHERE e.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
               ORDER BY person_name, m.created_at, m.installation_id""",
            (scope["organization_code"],),
        ).fetchall()
        heartbeat = db.execute(
            "SELECT heartbeat_interval_hours, heartbeat_stale_hours FROM public.organizations WHERE code = ?",
            (scope["organization_code"],),
        ).fetchone()
    return {"items": [dict(row) for row in rows], "heartbeat": dict(heartbeat)}


@app.post("/v1/conversation-delete-attempts", status_code=status.HTTP_201_CREATED)
def record_conversation_delete_attempt(
    payload: ConversationDeleteAttemptCreate,
    machine: Machine | None = Depends(require_machine_signature),
    employee: EmployeeInfo = Depends(require_capture_token),
    settings: Settings = Depends(get_settings),
) -> dict:
    if machine is None or str(payload.device_installation_id) != machine.installation_id:
        raise HTTPException(status_code=403, detail="Installation proof required")
    event_id = str(payload.event_id)
    occurred_at = iso(payload.occurred_at)
    with connect(settings) as db:
        begin_write(db, "conversation_delete_attempts")
        existing = db.execute(
            "SELECT device_installation_id, employee_id, department_code, platform, occurred_at "
            "FROM conversation_delete_attempts WHERE event_id = ?", (event_id,),
        ).fetchone()
        event = (machine.installation_id, employee.code, employee.department_code,
                 payload.platform, occurred_at)
        if existing:
            existing_event = tuple(existing[key] for key in (
                "device_installation_id", "employee_id", "department_code", "platform", "occurred_at"))
            if existing_event != event:
                raise HTTPException(status_code=409, detail="event_id was already used for another event")
            return {"status": "recorded", "duplicate": True}
        db.execute(
            """INSERT INTO conversation_delete_attempts
               (event_id, device_installation_id, employee_id, department_code, platform, occurred_at, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (event_id, *event, iso(utc_now())),
        )
    return {"status": "recorded", "duplicate": False}


@app.get("/v1/admin/conversation-delete-attempts")
def conversation_delete_attempts(
    response: Response,
    scope: dict = Depends(require_governance_analytics),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        rows = db.execute(
            """SELECT COALESCE(e.display_name, e.code) AS person_name, d.name AS department_name,
                      attempts.platform, attempts.occurred_at
               FROM conversation_delete_attempts AS attempts
               JOIN public.employees AS e ON e.code = attempts.employee_id
               LEFT JOIN public.departments AS d ON d.id = e.department_id
                   AND d.organization_id = e.organization_id
               WHERE e.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
               ORDER BY attempts.received_at DESC LIMIT 50""",
            (scope["organization_code"],),
        ).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.post("/v1/admin/machines/{installation_id}/archive")
def archive_machine_installation(
    installation_id: UUID,
    scope: dict = Depends(require_governance_analytics),
    employee: EmployeeInfo = Depends(require_capture_token),
    settings: Settings = Depends(get_settings),
) -> dict:
    with connect(settings) as db:
        begin_write(db, "machines", "privacy_audit")
        row = db.execute(
            """SELECT m.last_seen_at, m.revoked_at, o.heartbeat_stale_hours
               FROM machines m
               JOIN public.employees e ON e.code = COALESCE(m.employee_id, m.requested_employee_id)
               JOIN public.organizations o ON o.id = e.organization_id
               WHERE m.installation_id = ? AND o.code = ?""",
            (str(installation_id), scope["organization_code"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Installation not found")
        if row["revoked_at"]:
            raise HTTPException(status_code=409, detail="Installation is already archived")
        now = utc_now()
        if row["last_seen_at"]:
            try:
                last_seen = datetime.fromisoformat(row["last_seen_at"].replace("Z", "+00:00"))
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
            except ValueError as error:
                raise HTTPException(status_code=409, detail="Installation health is unavailable") from error
            if last_seen > now + timedelta(minutes=5) or last_seen > now - timedelta(hours=row["heartbeat_stale_hours"]):
                raise HTTPException(status_code=409, detail="Installation is not stale")
        cursor = db.execute(
            "UPDATE machines SET revoked_at = ? WHERE installation_id = ? AND revoked_at IS NULL",
            (iso(now), str(installation_id)),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Installation changed; refresh and try again")
        record_privacy_audit(db, "machine_archived", employee.code,
                             f"POST /v1/admin/machines/{installation_id}/archive", 1)
    return {"status": "archived", "installation_id": str(installation_id)}


@app.post("/v1/admin/machines/{installation_id}/unarchive")
def unarchive_machine_installation(
    installation_id: UUID,
    scope: dict = Depends(require_governance_analytics),
    employee: EmployeeInfo = Depends(require_capture_token),
    settings: Settings = Depends(get_settings),
) -> dict:
    with connect(settings) as db:
        begin_write(db, "machines", "privacy_audit")
        row = db.execute(
            """SELECT m.revoked_at FROM machines m
               JOIN public.employees e ON e.code = COALESCE(m.employee_id, m.requested_employee_id)
               JOIN public.organizations o ON o.id = e.organization_id
               WHERE m.installation_id = ? AND o.code = ?""",
            (str(installation_id), scope["organization_code"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Installation not found")
        if not row["revoked_at"]:
            raise HTTPException(status_code=409, detail="Installation is not archived")
        cursor = db.execute(
            "UPDATE machines SET revoked_at = NULL WHERE installation_id = ? AND revoked_at IS NOT NULL",
            (str(installation_id),),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Installation changed; refresh and try again")
        record_privacy_audit(db, "machine_unarchived", employee.code,
                             f"POST /v1/admin/machines/{installation_id}/unarchive", 1)
    return {"status": "unarchived", "installation_id": str(installation_id)}


@app.get("/v1/admin/machines/assignment-requests")
def list_machine_assignment_requests(
    scope: dict = Depends(require_analytics_operator),
    settings: Settings = Depends(get_settings),
) -> dict:
    with connect(settings) as db:
        rows = db.execute(
            """SELECT m.installation_id, m.key_fingerprint, m.requested_employee_id,
                      m.requested_at, m.employee_id AS assigned_employee_id, m.revoked_at,
                      e.person_name, e.department_code, e.active AS employee_active,
                      d.department_name, d.active AS department_active
               FROM machines m
               JOIN public.employees AS shared_employee ON shared_employee.code = m.requested_employee_id
               LEFT JOIN machine_assignment_employees e ON e.employee_id = m.requested_employee_id
                   AND e.organization_id = shared_employee.organization_id
               LEFT JOIN departments d ON d.department_code = e.department_code
                   AND d.organization_id = shared_employee.organization_id
               WHERE m.requested_employee_id IS NOT NULL
                 AND shared_employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
                 AND (CAST(? AS TEXT) IS NULL OR e.department_code = ?)
               ORDER BY m.requested_at, m.installation_id""",
            (scope["organization_code"], scope["department_code"], scope["department_code"]),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["can_approve"] = bool(
            item["person_name"] and item["department_code"] and item["employee_active"] == 1 and
            item["department_active"] == 1 and not item["assigned_employee_id"] and not item["revoked_at"]
        )
        items.append(item)
    return {"items": items}


@app.post("/v1/admin/machines/{installation_id}/assignment-request/approve")
def approve_machine_assignment_request(
    installation_id: UUID,
    scope: dict = Depends(require_governance_analytics),
    settings: Settings = Depends(get_settings),
) -> dict:
    with connect(settings) as db:
        begin_write(db, "machines")
        row = db.execute(
            """SELECT m.requested_employee_id, m.requested_at, m.key_fingerprint,
                      m.employee_id AS assigned_employee_id, m.revoked_at,
                      e.person_name, e.department_code, e.active AS employee_active, d.active AS department_active,
                      shared_employee.organization_id
               FROM machines m
               LEFT JOIN public.employees AS shared_employee ON shared_employee.code = m.requested_employee_id
               LEFT JOIN machine_assignment_employees e ON e.employee_id = m.requested_employee_id
                   AND e.organization_id = shared_employee.organization_id
               LEFT JOIN departments d ON d.department_code = e.department_code
                   AND d.organization_id = shared_employee.organization_id
               WHERE m.installation_id = ?
                 AND shared_employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)""",
            (str(installation_id), scope["organization_code"]),
        ).fetchone()
        if row is None or not row["requested_employee_id"]:
            raise HTTPException(status_code=404, detail="Pending assignment request not found")
        if scope["department_code"] and row["department_code"] != scope["department_code"]:
            raise HTTPException(status_code=404, detail="Pending assignment request not found")
        if (row["assigned_employee_id"] or row["revoked_at"] or not row["person_name"] or
                row["employee_active"] != 1 or row["department_active"] != 1):
            raise HTTPException(status_code=409, detail="Assignment request is no longer eligible")
        cursor = db.execute(
            """UPDATE machines
               SET person_name = ?, employee_id = requested_employee_id, department_code = ?, assigned_at = ?,
                   requested_employee_id = NULL, requested_at = NULL
               WHERE installation_id = ? AND requested_employee_id = ? AND requested_at = ?
                 AND employee_id IS NULL AND revoked_at IS NULL""",
            (row["person_name"], row["department_code"], iso(utc_now()), str(installation_id),
             row["requested_employee_id"], row["requested_at"]),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Assignment request changed; refresh and try again")
    return {"status": "approved", "installation_id": str(installation_id),
            "employee_id": row["requested_employee_id"], "person_name": row["person_name"]}


@app.post("/v1/admin/machines/{installation_id}/assignment-request/reject")
def reject_machine_assignment_request(
    installation_id: UUID,
    scope: dict = Depends(require_governance_analytics),
    settings: Settings = Depends(get_settings),
) -> dict:
    with connect(settings) as db:
        begin_write(db, "machines")
        row = db.execute(
            """SELECT m.requested_employee_id, m.requested_at, e.department_code,
                      shared_employee.organization_id
               FROM machines m
               LEFT JOIN public.employees AS shared_employee ON shared_employee.code = m.requested_employee_id
               LEFT JOIN machine_assignment_employees e ON e.employee_id = m.requested_employee_id
                   AND e.organization_id = shared_employee.organization_id
               WHERE m.installation_id = ?
                 AND shared_employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)""",
            (str(installation_id), scope["organization_code"]),
        ).fetchone()
        if (row is None or not row["requested_employee_id"] or
                (scope["department_code"] and row["department_code"] != scope["department_code"])):
            raise HTTPException(status_code=404, detail="Pending assignment request not found")
        cursor = db.execute(
            """UPDATE machines SET requested_employee_id = NULL, requested_at = NULL
               WHERE installation_id = ? AND requested_employee_id = ? AND requested_at = ?""",
            (str(installation_id), row["requested_employee_id"], row["requested_at"]),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Assignment request changed; refresh and try again")
    return {"status": "rejected", "installation_id": str(installation_id)}


@app.post(
    "/v1/interactions",
    response_model=InteractionAccepted,
    status_code=status.HTTP_201_CREATED,
)
async def create_interaction(
    payload: InteractionCreate,
    request: Request,
    response: Response,
    machine: Machine | None = Depends(require_machine_signature),
    employee: EmployeeInfo = Depends(require_capture_token),
    settings: Settings = Depends(get_settings),
) -> InteractionAccepted:
    project_id = project_id_from_url(payload.project.url)
    if machine and str(payload.device_installation_id) != machine.installation_id:
        raise HTTPException(status_code=409, detail="Machine and installation do not match")
    protected_prompt = await protect_content_for_storage(request, payload.prompt.text, employee.organization_code)
    body = payload.model_dump(mode="json")
    body["prompt"]["text"] = protected_prompt
    if machine:
        body["machine_key_fingerprint"] = machine.fingerprint
    request_fingerprint = fingerprint(body)
    received_at = utc_now()
    interaction_id = str(uuid4())
    source_ip = request.client.host if request.client else None
    with connect(settings) as db:
        begin_write(db, "capture_events", "interactions", "machines")
        existing = db.execute(
            "SELECT interaction_id, request_fingerprint, status, received_at FROM interactions WHERE client_event_id = ?",
            (str(payload.client_event_id),),
        ).fetchone()
        if existing:
            if existing["request_fingerprint"] != request_fingerprint:
                raise HTTPException(status_code=409, detail="client_event_id was already used with different content")
            response.status_code = status.HTTP_200_OK
            return InteractionAccepted(
                interaction_id=existing["interaction_id"],
                status=existing["status"],
                received_at=datetime.fromisoformat(existing["received_at"]),
                duplicate=True,
            )
        db.execute(
            """INSERT INTO interactions (
                interaction_id, client_event_id, request_fingerprint, device_installation_id,
                platform, account_label, project_json, conversation_json, prompt_json,
                attachments_json, adapter_version, status, observed_at, received_at, source_ip,
                attributed_person, project_id, machine_key_fingerprint,
                attachments_capture_status, attachments_truncated, employee_id, department_code,
                usage_context, usage_context_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                interaction_id,
                str(payload.client_event_id),
                request_fingerprint,
                str(payload.device_installation_id),
                payload.platform,
                payload.account_label,
                json_dump(payload.project.model_dump(mode="json")),
                json_dump(payload.conversation.model_dump(mode="json")),
                json_dump({**payload.prompt.model_dump(mode="json"), "text": protected_prompt}),
                json_dump([item.model_dump(mode="json") for item in payload.attachments]),
                payload.adapter_version,
                "request_captured",
                iso(payload.observed_at),
                iso(received_at),
                source_ip,
                machine.person_name if machine else None,
                project_id,
                machine.fingerprint if machine else None,
                payload.attachments_capture_status,
                int(payload.attachments_truncated),
                machine.employee_id if machine else None,
                machine.department_code if machine else None,
                payload.usage_context,
                payload.usage_context_source,
            ),
        )
        db.execute(
            "INSERT INTO capture_events(interaction_id, event_type, result, occurred_at) VALUES (?, ?, ?, ?)",
            (interaction_id, "request", "captured", iso(received_at)),
        )
    return InteractionAccepted(
        interaction_id=interaction_id,
        status="request_captured",
        received_at=received_at,
    )


def _response_interaction(db, interaction_id: UUID, machine: Machine | None, settings: Settings):
    interaction = db.execute(
        "SELECT interaction_id, device_installation_id, machine_key_fingerprint, department_code "
        "FROM interactions WHERE interaction_id = ?", (str(interaction_id),)
    ).fetchone()
    if interaction is None or (machine and (
        interaction["device_installation_id"] != machine.installation_id or
        interaction["machine_key_fingerprint"] != machine.fingerprint or
        (settings.app_env.lower() == "lab" and interaction["department_code"] != machine.department_code)
    )):
        raise HTTPException(status_code=404, detail="interaction not found")
    return interaction


@app.post(
    "/v1/interactions/{interaction_id}/response",
    response_model=ResponseAccepted,
    status_code=status.HTTP_201_CREATED,
)
async def create_response(
    interaction_id: UUID,
    payload: ResponseCreate,
    request: Request,
    response: Response,
    machine: Machine | None = Depends(require_machine_signature),
    employee: EmployeeInfo = Depends(require_capture_token),
    settings: Settings = Depends(get_settings),
) -> ResponseAccepted:
    with connect(settings) as db:
        _response_interaction(db, interaction_id, machine, settings)
    protected_text = await protect_content_for_storage(request, payload.text, employee.organization_code)
    received_at = utc_now()
    body = payload.model_dump(mode="json")
    body["text"] = protected_text
    request_fingerprint = fingerprint(body)
    with connect(settings) as db:
        begin_write(db, "capture_events", "interactions", "responses")
        _response_interaction(db, interaction_id, machine, settings)
        existing = db.execute(
            "SELECT interaction_id, request_fingerprint, capture_status, received_at FROM responses WHERE client_event_id = ?",
            (str(payload.client_event_id),),
        ).fetchone()
        if existing:
            if existing["interaction_id"] != str(interaction_id) or existing["request_fingerprint"] != request_fingerprint:
                raise HTTPException(status_code=409, detail="client_event_id was already used with different content")
            response.status_code = status.HTTP_200_OK
            return ResponseAccepted(
                interaction_id=interaction_id,
                status=existing["capture_status"],
                received_at=datetime.fromisoformat(existing["received_at"]),
                duplicate=True,
            )
        db.execute(
            """INSERT INTO responses (
                response_id, interaction_id, client_event_id, request_fingerprint,
                text, capture_status, adapter_version, observed_at, received_at, generated_materials_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid4()),
                str(interaction_id),
                str(payload.client_event_id),
                request_fingerprint,
                protected_text,
                payload.capture_status,
                payload.adapter_version,
                iso(payload.observed_at),
                iso(received_at),
                json_dump(payload.generated_materials.model_dump(mode="json")),
            ),
        )
        db.execute(
            "UPDATE interactions SET status = ? WHERE interaction_id = ?",
            (payload.capture_status, str(interaction_id)),
        )
        db.execute(
            "INSERT INTO capture_events(interaction_id, event_type, result, occurred_at) VALUES (?, ?, ?, ?)",
            (str(interaction_id), "response", payload.capture_status, iso(received_at)),
        )
    return ResponseAccepted(interaction_id=interaction_id, status=payload.capture_status, received_at=received_at)


@app.post(
    "/v1/stream-captures",
    response_model=StreamCaptureAccepted,
    status_code=status.HTTP_201_CREATED,
)
def create_stream_capture(
    payload: StreamCaptureCreate,
    response: Response,
    machine: Machine | None = Depends(require_machine_signature),
    settings: Settings = Depends(get_settings),
) -> StreamCaptureAccepted:
    if machine is None:
        raise HTTPException(status_code=403, detail="Assigned machine identity is required")
    if str(payload.device_installation_id) != machine.installation_id:
        raise HTTPException(status_code=409, detail="Machine and installation do not match")

    body = payload.model_dump(mode="json")
    body["machine_key_fingerprint"] = machine.fingerprint
    request_fingerprint = fingerprint(body)
    received_at = utc_now()
    capture_id = str(payload.capture_id)
    with connect(settings) as db:
        begin_write(db, "machines", "stream_captures")
        existing = db.execute(
            "SELECT request_fingerprint, received_at, attributed_person FROM stream_captures WHERE capture_id = ?",
            (capture_id,),
        ).fetchone()
        if existing:
            if existing["request_fingerprint"] != request_fingerprint:
                raise HTTPException(status_code=409, detail="capture_id was already used with different metadata")
            response.status_code = status.HTTP_200_OK
            return StreamCaptureAccepted(
                capture_id=payload.capture_id,
                status="stored",
                received_at=datetime.fromisoformat(existing["received_at"]),
                attributed_person=existing["attributed_person"],
                duplicate=True,
            )
        db.execute(
            """INSERT INTO stream_captures (
                capture_id, request_fingerprint, device_installation_id, attributed_person,
                machine_key_fingerprint, platform, path, request_id, status_code, content_type,
                capture_status, response_chars, bytes, chunks, frames, done_markers,
                protocol_done, reader_done, reader_aborted_after_done, truncated, stream_elapsed_ms,
                event_types_json, event_shapes_json, event_sequence_json, observed_at, received_at,
                employee_id, department_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                capture_id, request_fingerprint, machine.installation_id, machine.person_name,
                machine.fingerprint, payload.platform, payload.path, payload.request_id, payload.status_code,
                payload.content_type, payload.capture_status, payload.response_chars, payload.bytes,
                payload.chunks, payload.frames, payload.done_markers, int(payload.protocol_done),
                int(payload.reader_done), int(payload.reader_aborted_after_done), int(payload.truncated),
                payload.stream_elapsed_ms, json_dump(payload.event_types), json_dump(payload.event_shapes),
                json_dump(payload.event_sequence), iso(payload.observed_at), iso(received_at),
                machine.employee_id, machine.department_code,
            ),
        )
    return StreamCaptureAccepted(
        capture_id=payload.capture_id,
        status="stored",
        received_at=received_at,
        attributed_person=machine.person_name,
    )


@app.post("/v1/artifact-metadata", status_code=status.HTTP_201_CREATED)
def create_artifact_metadata(
    payload: ArtifactMetadataCreate,
    response: Response,
    machine: Machine | None = Depends(require_machine_signature),
    settings: Settings = Depends(get_settings),
) -> dict:
    if machine is None:
        raise HTTPException(status_code=403, detail="Assigned machine identity is required")
    if str(payload.device_installation_id) != machine.installation_id:
        raise HTTPException(status_code=409, detail="Machine and installation do not match")
    body = payload.model_dump(mode="json")
    for key in ("conversation_context", "size_source"):
        if body[key] is None:
            body.pop(key)
    body["machine_key_fingerprint"] = machine.fingerprint
    request_fingerprint = fingerprint(body)
    received_at = utc_now()
    artifact_id = str(payload.artifact_id)
    with connect(settings) as db:
        begin_write(db, "artifact_metadata", "machines")
        existing = db.execute(
            "SELECT request_fingerprint, received_at, attributed_person FROM artifact_metadata WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        if existing:
            if existing["request_fingerprint"] != request_fingerprint:
                raise HTTPException(status_code=409, detail="artifact_id was already used with different metadata")
            response.status_code = status.HTTP_200_OK
            return {"artifact_id": artifact_id, "status": "stored", "received_at": existing["received_at"],
                    "attributed_person": existing["attributed_person"], "duplicate": True}
        db.execute(
            """INSERT INTO artifact_metadata (
                artifact_id, request_fingerprint, device_installation_id, attributed_person,
                machine_key_fingerprint, platform, source, file_name, mime_type, size_bytes,
                conversation_id, conversation_context_source, size_source, observed_at, received_at,
                employee_id, department_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (artifact_id, request_fingerprint, machine.installation_id, machine.person_name,
             machine.fingerprint, payload.platform, payload.source, payload.file_name, payload.mime_type,
             payload.size_bytes,
             str(payload.conversation_context.conversation_id) if payload.conversation_context else None,
             payload.conversation_context.source if payload.conversation_context else None,
             payload.size_source, iso(payload.observed_at), iso(received_at),
             machine.employee_id, machine.department_code),
        )
    return {"artifact_id": artifact_id, "status": "stored", "received_at": iso(received_at),
            "attributed_person": machine.person_name, "duplicate": False}


@app.get(
    "/v1/interactions/{interaction_id}",
    response_model=InteractionDetail,
)
async def get_interaction(interaction_id: UUID, investigation_id: UUID, response: Response,
                    viewer: dict = Depends(require_content_viewer),
                    settings: Settings = Depends(get_settings)) -> InteractionDetail:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        row = db.execute("""SELECT i.* FROM interactions AS i
                         WHERE i.interaction_id = ?
                           AND EXISTS (SELECT 1 FROM public.employees AS employee
                                       WHERE employee.code = i.employee_id AND employee.organization_id =
                                         (SELECT id FROM public.organizations WHERE code = ?))
                           AND (CAST(? AS TEXT) IS NULL OR i.department_code = ?)""",
                         (str(interaction_id), viewer["organization_code"],
                          viewer["department_code"], viewer["department_code"])).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="interaction not found")
        from governanca.server.identity.investigations import InvestigationDenied, require_investigation_for_code
        try:
            await require_investigation_for_code(viewer["actor_id"], investigation_id, row["employee_id"])
        except InvestigationDenied:
            raise HTTPException(status_code=403, detail="active investigation required")
        responses = db.execute(
            "SELECT client_event_id, text, capture_status, adapter_version, observed_at, received_at, generated_materials_json FROM responses WHERE interaction_id = ? ORDER BY received_at",
            (str(interaction_id),),
        ).fetchall()
        events = db.execute(
            "SELECT event_type, result, error_code, occurred_at FROM capture_events WHERE interaction_id = ? ORDER BY occurred_at",
            (str(interaction_id),),
        ).fetchall()
        record_privacy_audit(db, "content_read", viewer["actor_sub"],
                             f"GET /v1/interactions/{interaction_id} investigation={investigation_id}", 1)
    return InteractionDetail(
        interaction_id=row["interaction_id"],
        client_event_id=row["client_event_id"],
        device_installation_id=row["device_installation_id"],
        platform=row["platform"],
        account_label=row["account_label"],
        attributed_person=row["attributed_person"],
        employee_id=row["employee_id"],
        department_code=row["department_code"],
        usage_context=row["usage_context"],
        usage_context_source=row["usage_context_source"],
        project_id=row["project_id"],
        machine_key_fingerprint=row["machine_key_fingerprint"],
        project=json.loads(row["project_json"]),
        conversation=json.loads(row["conversation_json"]),
        prompt=json.loads(row["prompt_json"]),
        attachments=json.loads(row["attachments_json"]),
        attachments_capture_status=row["attachments_capture_status"],
        attachments_truncated=bool(row["attachments_truncated"]),
        adapter_version=row["adapter_version"],
        status=row["status"],
        observed_at=datetime.fromisoformat(row["observed_at"]),
        received_at=datetime.fromisoformat(row["received_at"]),
        source_ip=row["source_ip"],
        responses=[{**{key: item[key] for key in item.keys() if key != "generated_materials_json"},
                    "generated_materials": json.loads(item["generated_materials_json"])} for item in responses],
        events=[
            {
                "event_type": item["event_type"],
                "result": item["result"],
                "error_code": item["error_code"],
                "occurred_at": datetime.fromisoformat(item["occurred_at"]),
            }
            for item in events
        ],
    )


@app.get("/v1/employees/{employee_code}/export")
async def export_employee_interactions(employee_code: str, investigation_id: UUID, response: Response,
                                       viewer: dict = Depends(require_content_viewer),
                                       settings: Settings = Depends(get_settings)):
    response.headers["Cache-Control"] = "no-store"
    from governanca.server.identity.investigations import InvestigationDenied, require_investigation_for_code
    try:
        await require_investigation_for_code(viewer["actor_id"], investigation_id, employee_code)
    except InvestigationDenied as exc:
        raise HTTPException(status_code=403, detail="active investigation required") from exc
    with connect(settings) as db:
        rows = db.execute(
            """SELECT i.interaction_id FROM interactions AS i
               WHERE i.employee_id = ? AND EXISTS (
                   SELECT 1 FROM public.employees AS employee
                   WHERE employee.code = i.employee_id
                     AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?))
               ORDER BY i.received_at, i.interaction_id""",
            (employee_code, viewer["organization_code"]),
        ).fetchall()
    interactions = [await get_interaction(UUID(row["interaction_id"]), investigation_id,
                                          Response(), viewer, settings) for row in rows]
    with connect(settings) as db:
        record_privacy_audit(db, "content_read", viewer["actor_sub"],
                             f"EXPORT /v1/employees/{employee_code}/export investigation={investigation_id}",
                             len(interactions))
    response.headers["Content-Disposition"] = 'attachment; filename="employee-interactions.json"'
    return {"employee_code": employee_code, "investigation_id": investigation_id,
            "exported_at": utc_now(), "interactions": interactions}
