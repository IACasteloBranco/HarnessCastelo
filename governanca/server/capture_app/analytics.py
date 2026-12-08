from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field

from .db import connect, iso, record_privacy_audit, utc_now
from .security import require_analytics_operator, require_content_viewer, require_governance_analytics
from .settings import Settings, get_settings


router = APIRouter(prefix="/v1/admin/analytics", tags=["analytics"])
PAGE_SIZE = 25


class InteractionCursor(BaseModel):
    received_at: datetime
    interaction_id: str = Field(min_length=1, max_length=128)


class CollaboratorInteractionSearch(BaseModel):
    query: str | None = Field(default=None, max_length=256)
    platform: Literal["chatgpt_web", "claude_web"] | None = None
    start: datetime | None = None
    end: datetime | None = None
    cursor: InteractionCursor | None = None


def _literal_pattern(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _collaborator_row(db, organization_code: str, employee_code: str):
    return db.execute(
        """SELECT employee.code, COALESCE(employee.display_name, employee.code) AS display_name
           FROM public.employees employee
           WHERE employee.code = ?
             AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
             AND employee.role = 'collaborator'""",
        (employee_code, organization_code),
    ).fetchone()


def _normalize_period(start: datetime | None, end: datetime | None) -> tuple[datetime | None, datetime | None]:
    if start is not None and start.tzinfo is None:
        raise HTTPException(status_code=422, detail="from must include a timezone")
    if end is not None and end.tzinfo is None:
        raise HTTPException(status_code=422, detail="to must include a timezone")
    start = start.astimezone(timezone.utc) if start else None
    end = end.astimezone(timezone.utc) if end else None
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="from must be earlier than to")
    return start, end


def _interaction_filter(organization_code: str, department_code: str | None, start: datetime | None,
                        end: datetime | None) -> tuple[str, list[str]]:
    clauses: list[str] = ["EXISTS (SELECT 1 FROM public.employees AS employee "
                          "WHERE employee.code = i.employee_id AND employee.organization_id = "
                          "(SELECT id FROM public.organizations WHERE code = ?))"]
    values: list[str] = [organization_code]
    if department_code is not None:
        clauses.append("i.department_code = ?")
        values.append(department_code)
    if start is not None:
        clauses.append("i.received_at >= ?")
        values.append(iso(start))
    if end is not None:
        clauses.append("i.received_at < ?")
        values.append(iso(end))
    return (" AND ".join(clauses) or "1 = 1"), values


def _event_count(db, table: str, organization_code: str, department_code: str | None,
                 start: datetime | None, end: datetime | None) -> int:
    clauses: list[str] = ["employee_id IN (SELECT employee.code FROM public.employees AS employee "
                          "WHERE employee.organization_id = "
                          "(SELECT id FROM public.organizations WHERE code = ?))"]
    values: list[str] = [organization_code]
    if department_code is not None:
        clauses.append("department_code = ?")
        values.append(department_code)
    if start is not None:
        clauses.append("received_at >= ?")
        values.append(iso(start))
    if end is not None:
        clauses.append("received_at < ?")
        values.append(iso(end))
    where = " AND ".join(clauses) or "1 = 1"
    return db.execute(f"SELECT COUNT(*) AS count FROM {table} WHERE {where}", values).fetchone()["count"]


@router.get("/summary")
def analytics_summary(
    response: Response,
    start: datetime | None = Query(default=None, alias="from"),
    end: datetime | None = Query(default=None, alias="to"),
    scope: dict = Depends(require_analytics_operator),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    start, end = _normalize_period(start, end)
    where, values = _interaction_filter(scope["organization_code"], scope["department_code"], start, end)
    with connect(settings) as db:
        rows = db.execute(
            f"""SELECT
                    COALESCE(i.employee_id, 'unknown') AS employee_id,
                    MAX(COALESCE(i.attributed_person, 'Não atribuído')) AS person_name,
                    COALESCE(i.department_code, 'unknown') AS department_code,
                    MAX(COALESCE(d.department_name, i.department_code, 'Não atribuído')) AS department_name,
                    COUNT(DISTINCT i.interaction_id) AS interactions,
                    COUNT(r.response_id) AS responses,
                    SUM(CASE WHEN r.capture_status = 'complete' THEN 1 ELSE 0 END) AS complete_responses,
                    SUM(CASE WHEN r.capture_status = 'incomplete' THEN 1 ELSE 0 END) AS incomplete_responses,
                    MAX(COALESCE(r.received_at, i.received_at)) AS last_activity_at
                FROM interactions i
                LEFT JOIN responses r ON r.interaction_id = i.interaction_id
                LEFT JOIN employees e ON e.employee_id = i.employee_id
                LEFT JOIN departments d ON d.department_code = i.department_code
                    AND d.organization_id = e.organization_id
                WHERE {where}
                GROUP BY COALESCE(i.employee_id, 'unknown'), COALESCE(i.department_code, 'unknown')
                ORDER BY interactions DESC, employee_id""",
            values,
        ).fetchall()
        streams = _event_count(db, "stream_captures", scope["organization_code"], scope["department_code"], start, end)
        artifacts = _event_count(db, "artifact_metadata", scope["organization_code"], scope["department_code"], start, end)

    employees = [{key: value for key, value in dict(row).items() if key != "person_name"} for row in rows]
    departments: dict[str, dict] = defaultdict(lambda: {
        "interactions": 0,
        "responses": 0,
        "complete_responses": 0,
        "incomplete_responses": 0,
        "last_activity_at": None,
    })
    for employee in employees:
        department = departments[employee["department_code"]]
        department["department_name"] = employee["department_name"]
        for field in ("interactions", "responses", "complete_responses", "incomplete_responses"):
            department[field] += employee[field]
        if employee["last_activity_at"] and (
                department["last_activity_at"] is None or
                employee["last_activity_at"] > department["last_activity_at"]):
            department["last_activity_at"] = employee["last_activity_at"]
    by_department = [
        {"department_code": code, **totals}
        for code, totals in sorted(departments.items())
    ]
    totals = {
        "interactions": sum(item["interactions"] for item in employees),
        "responses": sum(item["responses"] for item in employees),
        "complete_responses": sum(item["complete_responses"] for item in employees),
        "incomplete_responses": sum(item["incomplete_responses"] for item in employees),
        "stream_captures": streams,
        "artifact_metadata": artifacts,
    }
    result = {
        "period": {"from": iso(start) if start else None, "to": iso(end) if end else None},
        "department_scope": scope["department_code"],
        "totals": totals,
        "by_department": by_department,
    }
    if scope["role"] == "governance":
        result["by_employee"] = employees
    return result


@router.get("/departments")
def department_analytics(
    response: Response,
    start: datetime | None = Query(default=None, alias="from"),
    end: datetime | None = Query(default=None, alias="to"),
    scope: dict = Depends(require_governance_analytics),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    start, end = _normalize_period(start, end)
    where, values = _interaction_filter(scope["organization_code"], None, start, end)
    with connect(settings) as db:
        rows = db.execute(
            f"""SELECT
                    COALESCE(i.department_code, 'unknown') AS department_code,
                    MAX(COALESCE(d.department_name, i.department_code, 'Não atribuído')) AS department_name,
                    i.platform,
                    COUNT(DISTINCT i.interaction_id) AS interactions,
                    COUNT(r.response_id) AS responses,
                    SUM(CASE WHEN r.capture_status = 'complete' THEN 1 ELSE 0 END) AS complete_responses,
                    SUM(CASE WHEN r.capture_status = 'incomplete' THEN 1 ELSE 0 END) AS incomplete_responses
                FROM interactions i
                LEFT JOIN responses r ON r.interaction_id = i.interaction_id
                LEFT JOIN departments d ON d.department_code = i.department_code
                    AND d.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
                WHERE {where}
                GROUP BY COALESCE(i.department_code, 'unknown'), i.platform
                ORDER BY department_name, i.platform""",
            [scope["organization_code"], *values],
        ).fetchall()
    return {
        "period": {"from": iso(start) if start else None, "to": iso(end) if end else None},
        "departments": [dict(row) for row in rows],
    }


@router.get("/tv")
def tv_analytics(
    response: Response,
    department_code: str | None = Query(default=None, min_length=1, max_length=128),
    start: datetime | None = Query(default=None, alias="from"),
    end: datetime | None = Query(default=None, alias="to"),
    scope: dict = Depends(require_governance_analytics),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    start, end = _normalize_period(start, end)
    where, values = _interaction_filter(scope["organization_code"], department_code, start, end)
    with connect(settings) as db:
        totals = db.execute(
            f"""SELECT COUNT(DISTINCT i.interaction_id) AS interactions,
                       COUNT(DISTINCT i.employee_id) AS employees,
                       COUNT(DISTINCT i.department_code) AS departments,
                       COUNT(DISTINCT r.response_id) AS responses,
                       COUNT(DISTINCT CASE WHEN r.capture_status = 'complete' THEN r.response_id END) AS complete_responses,
                       COUNT(DISTINCT CASE WHEN r.capture_status = 'incomplete' THEN r.response_id END) AS incomplete_responses,
                       MAX(COALESCE(r.received_at, i.received_at)) AS last_activity_at
                FROM interactions i
                LEFT JOIN responses r ON r.interaction_id = i.interaction_id
                WHERE {where}""",
            values,
        ).fetchone()
        rows = db.execute(
            f"""SELECT COALESCE(i.department_code, 'unknown') AS department_code,
                       MAX(COALESCE(d.department_name, i.department_code, 'Não atribuído')) AS department_name,
                       i.platform,
                       COUNT(DISTINCT i.interaction_id) AS interactions
                FROM interactions i
                LEFT JOIN employees e ON e.employee_id = i.employee_id
                LEFT JOIN departments d ON d.department_code = i.department_code
                    AND d.organization_id = e.organization_id
                WHERE {where}
                GROUP BY COALESCE(i.department_code, 'unknown'), i.platform
                ORDER BY interactions DESC, department_name""",
            values,
        ).fetchall()

    departments: dict[str, dict] = {}
    platforms: dict[str, int] = defaultdict(int)
    for row in rows:
        item = dict(row)
        department = departments.setdefault(item["department_code"], {
            "department_code": item["department_code"],
            "department_name": item["department_name"],
            "interactions": 0,
        })
        department["interactions"] += item["interactions"]
        platforms[item["platform"] or "unknown"] += item["interactions"]

    return {
        "period": {"from": iso(start) if start else None, "to": iso(end) if end else None},
        "totals": dict(totals),
        "by_department": sorted(departments.values(), key=lambda item: (-item["interactions"], item["department_name"])),
        "by_platform": [{"platform": platform, "interactions": count}
                        for platform, count in sorted(platforms.items(), key=lambda item: -item[1])],
    }


@router.get("/tv-interactions")
async def tv_interactions(response: Response,
                          department_code: str | None = Query(default=None, min_length=1, max_length=128),
                          viewer: dict = Depends(require_content_viewer),
                          settings: Settings = Depends(get_settings)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    cutoff = iso(now - timedelta(hours=1))
    until = iso(now)
    department_clause = " AND i.department_code = ?" if department_code else ""
    department_values = (department_code,) if department_code else ()
    with connect(settings) as db:
        rows = db.execute(
            """SELECT i.interaction_id, i.employee_id,
                      COALESCE(e.display_name, i.attributed_person, i.employee_id, 'Não atribuído') AS person_name,
                      i.department_code, COALESCE(d.name, i.department_code, 'Não atribuído') AS department_name,
                      i.platform, i.received_at, i.prompt_json
               FROM interactions i
               LEFT JOIN public.employees e ON e.code = i.employee_id
               LEFT JOIN public.departments d ON d.code = i.department_code
                   AND d.organization_id = e.organization_id
               WHERE i.received_at >= ? AND i.received_at <= ? AND EXISTS (
                   SELECT 1 FROM public.employees AS employee
                   WHERE employee.code = i.employee_id
                     AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?))""" + department_clause + " ORDER BY i.received_at DESC",
                   (cutoff, until, viewer["organization_code"], *department_values),
        ).fetchall()
        responses = db.execute(
            """SELECT r.interaction_id, r.text, r.capture_status, r.received_at
               FROM responses r
               JOIN interactions i ON i.interaction_id = r.interaction_id
               WHERE i.received_at >= ? AND i.received_at <= ? AND EXISTS (
                   SELECT 1 FROM public.employees AS employee
                   WHERE employee.code = i.employee_id
                     AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?))""" + department_clause + " ORDER BY r.received_at",
                   (cutoff, until, viewer["organization_code"], *department_values),
        ).fetchall()
        responses_by_interaction = {}
        for item in responses:
            responses_by_interaction.setdefault(item["interaction_id"], []).append({
                "text": item["text"], "capture_status": item["capture_status"],
                "received_at": item["received_at"]})
        audit_action = "GET /v1/admin/analytics/tv-interactions period=1h"
        if department_code:
            audit_action += f" department_code={department_code}"
        record_privacy_audit(db, "content_read", viewer["actor_sub"], audit_action, len(rows))
    return {"period": {"from": cutoff, "to": until},
            "items": [{"interaction_id": row["interaction_id"], "employee_id": row["employee_id"],
                       "person_name": row["person_name"], "department_code": row["department_code"],
                       "department_name": row["department_name"], "platform": row["platform"],
                       "received_at": row["received_at"], "prompt": json.loads(row["prompt_json"]),
                       "responses": responses_by_interaction.get(row["interaction_id"], [])} for row in rows]}


@router.get("/interactions")
def search_interactions(
    response: Response,
    department_code: str | None = Query(default=None, min_length=1, max_length=128),
    employee_id: str | None = Query(default=None, min_length=1, max_length=128),
    platform: Literal["chatgpt_web", "claude_web"] | None = Query(default=None),
    start: datetime | None = Query(default=None, alias="from"),
    end: datetime | None = Query(default=None, alias="to"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    scoped_department = viewer["department_code"]
    start, end = _normalize_period(start, end)
    clauses = ["EXISTS (SELECT 1 FROM public.employees AS employee "
        "WHERE employee.code = i.employee_id AND employee.organization_id = "
        "(SELECT id FROM public.organizations WHERE code = ?))"]
    values: list[str | int] = [viewer["organization_code"]]
    if scoped_department:
        clauses.append("i.department_code = ?")
        values.append(scoped_department)
    for column, value in (("i.department_code", department_code), ("i.employee_id", employee_id),
                          ("i.platform", platform)):
        if value is not None:
            clauses.append(f"{column} = ?")
            values.append(value)
    if start is not None:
        clauses.append("i.received_at >= ?")
        values.append(iso(start))
    if end is not None:
        clauses.append("i.received_at < ?")
        values.append(iso(end))
    where = " AND ".join(clauses) or "1 = 1"
    with connect(settings) as db:
        rows = db.execute(
            f"""SELECT i.interaction_id, i.employee_id,
                       COALESCE(i.attributed_person, e.person_name, 'Não atribuído') AS person_name,
                       i.department_code, COALESCE(d.department_name, i.department_code, 'Não atribuído') AS department_name,
                       i.platform, i.status, i.received_at
                FROM interactions i
                LEFT JOIN employees e ON e.employee_id = i.employee_id
                LEFT JOIN departments d ON d.department_code = i.department_code
                    AND d.organization_id = e.organization_id
                WHERE {where}
                ORDER BY i.received_at DESC, i.interaction_id
                LIMIT ? OFFSET ?""",
            [*values, limit, offset],
        ).fetchall()
        total = db.execute(f"SELECT COUNT(*) AS count FROM interactions i WHERE {where}", values).fetchone()["count"]
        record_privacy_audit(db, "content_read", viewer["actor_sub"],
                             "GET /v1/admin/analytics/interactions", len(rows))
    return {
        "items": [{
            "interaction_id": row["interaction_id"],
            "employee_id": row["employee_id"],
            "person_name": row["person_name"],
            "department_code": row["department_code"],
            "department_name": row["department_name"],
            "platform": row["platform"],
            "status": row["status"],
            "received_at": row["received_at"],
        } for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/collaborators")
def search_collaborators(
    response: Response,
    q: str = Query(min_length=2, max_length=128),
    limit: int = Query(default=25, ge=1, le=100),
    after_name: str | None = Query(default=None, max_length=255),
    after_code: str | None = Query(default=None, max_length=128),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="Search text must contain at least 2 characters")
    pattern = _literal_pattern(query)
    if (after_name is None) != (after_code is None):
        raise HTTPException(status_code=422, detail="Both collaborator cursor fields are required")
    where = """employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
                 AND employee.role = 'collaborator'
                 AND (COALESCE(employee.display_name, employee.code) ILIKE ? ESCAPE '\\'
                      OR employee.code ILIKE ? ESCAPE '\\')"""
    values = [viewer["organization_code"], pattern, pattern]
    if after_name is not None and after_code is not None:
        where += " AND (COALESCE(employee.display_name, employee.code) > ? OR " \
                 "(COALESCE(employee.display_name, employee.code) = ? AND employee.code > ?))"
        values.extend((after_name, after_name, after_code))
    with connect(settings) as db:
        rows = db.execute(
            f"""SELECT employee.code AS employee_code,
                       COALESCE(employee.display_name, employee.code) AS display_name,
                       COALESCE(department.name, 'Sem departamento') AS department_name
                FROM public.employees employee
                LEFT JOIN public.departments department ON department.id = employee.department_id
                WHERE {where}
                ORDER BY display_name, employee.code
                LIMIT ?""",
            [*values, limit + 1],
        ).fetchall()
        has_more = len(rows) > limit
        items = rows[:limit]
        targets = ",".join(item["employee_code"] for item in items) or "none"
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"GET /v1/admin/analytics/collaborators organization={viewer['organization_code']} targets={targets}",
            len(items),
        )
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = {"display_name": last["display_name"], "employee_code": last["employee_code"]}
    return {
        "items": [dict(row) for row in items],
        "limit": limit,
        "next_cursor": next_cursor,
    }


@router.post("/collaborators/{employee_code}/interactions/search")
def search_collaborator_interactions(
    response: Response,
    body: CollaboratorInteractionSearch,
    employee_code: str = Path(..., min_length=1, max_length=128),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    start, end = _normalize_period(body.start, body.end)
    cursor_at, _ = _normalize_period(body.cursor.received_at, None) if body.cursor else (None, None)
    query = body.query.strip() if body.query else ""
    if body.query is not None and len(query) < 2:
        raise HTTPException(status_code=422, detail="Search text must contain at least 2 characters")

    where = ["i.employee_id = ?"]
    values: list[str | int] = [employee_code]
    if body.platform:
        where.append("i.platform = ?")
        values.append(body.platform)
    if start:
        where.append("i.received_at >= ?")
        values.append(iso(start))
    if end:
        where.append("i.received_at < ?")
        values.append(iso(end))
    if body.cursor:
        cursor_at = iso(cursor_at)
        where.append("(i.received_at < ? OR (i.received_at = ? AND i.interaction_id > ?))")
        values.extend((cursor_at, cursor_at, body.cursor.interaction_id))
    if query:
        pattern = _literal_pattern(query)
        prompt_text = "i.prompt_json::jsonb ->> 'text'" if settings.uses_postgres else "json_extract(i.prompt_json, '$.text')"
        where.append(f"""(LOWER(COALESCE({prompt_text}, '')) LIKE LOWER(?) ESCAPE '\\'
                     OR EXISTS (SELECT 1 FROM responses r WHERE r.interaction_id = i.interaction_id
                                AND LOWER(r.text) LIKE LOWER(?) ESCAPE '\\'))""")
        values.extend((pattern, pattern))
    where_sql = " AND ".join(where)

    with connect(settings) as db:
        if _collaborator_row(db, viewer["organization_code"], employee_code) is None:
            raise HTTPException(status_code=404, detail="collaborator not found")
        rows = db.execute(
            f"""SELECT i.interaction_id, i.employee_id, i.department_code, i.platform, i.status, i.received_at
                FROM interactions i
                JOIN public.employees employee ON employee.code = i.employee_id
                WHERE employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
                  AND employee.role = 'collaborator' AND {where_sql}
                ORDER BY i.received_at DESC, i.interaction_id ASC
                LIMIT ?""",
            [viewer["organization_code"], *values, PAGE_SIZE + 1],
        ).fetchall()
        has_more = len(rows) > PAGE_SIZE
        items = rows[:PAGE_SIZE]
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"POST /v1/admin/analytics/collaborators/{employee_code}/interactions/search "
            f"organization={viewer['organization_code']}",
            len(items),
        )
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = {"received_at": last["received_at"], "interaction_id": last["interaction_id"]}
    return {
        "items": [dict(row) for row in items],
        "next_cursor": next_cursor,
    }


@router.get("/collaborators/{employee_code}/export")
def export_collaborator_interactions(
    response: Response,
    employee_code: str = Path(..., min_length=1, max_length=128),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        collaborator = _collaborator_row(db, viewer["organization_code"], employee_code)
        if collaborator is None:
            raise HTTPException(status_code=404, detail="collaborator not found")
        rows = db.execute(
            """SELECT i.interaction_id, i.employee_id, i.platform, i.status, i.received_at, i.prompt_json,
                      r.response_id, r.text AS response_text
               FROM interactions i
               JOIN public.employees employee ON employee.code = i.employee_id
               LEFT JOIN responses r ON r.interaction_id = i.interaction_id
               WHERE i.employee_id = ? AND employee.role = 'collaborator'
                 AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)
               ORDER BY i.received_at, i.interaction_id, r.received_at, r.response_id""",
            (employee_code, viewer["organization_code"]),
        ).fetchall()
        interactions = {}
        for row in rows:
            interaction = interactions.get(row["interaction_id"])
            if interaction is None:
                prompt = json.loads(row["prompt_json"])
                interaction = {
                    "interaction_id": row["interaction_id"],
                    "employee_code": row["employee_id"],
                    "platform": row["platform"],
                    "status": row["status"],
                    "received_at": row["received_at"],
                    "prompt": {"text": prompt.get("text")},
                    "responses": [],
                }
                interactions[row["interaction_id"]] = interaction
            if row["response_id"] is not None:
                interaction["responses"].append({"text": row["response_text"]})
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"EXPORT /v1/admin/analytics/collaborators/{employee_code} "
            f"organization={viewer['organization_code']}",
            len(interactions),
        )
    response.headers["Content-Disposition"] = 'attachment; filename="collaborator-interactions.json"'
    return {"employee_code": employee_code, "exported_at": utc_now(),
            "interactions": list(interactions.values())}


def _export_collaborators(db, organization_code: str, department_code: str | None = None) -> list[dict]:
    where = "employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?) " \
            "AND employee.role = 'collaborator'"
    values = [organization_code]
    if department_code is not None:
        where += " AND i.department_code = ?"
        values.append(department_code)
    rows = db.execute(
        f"""SELECT i.interaction_id, i.employee_id, i.department_code, i.platform, i.status,
                   i.received_at, i.prompt_json, r.response_id, r.text AS response_text,
                   employee.display_name
            FROM interactions i
            JOIN public.employees employee ON employee.code = i.employee_id
            LEFT JOIN responses r ON r.interaction_id = i.interaction_id
            WHERE {where}
            ORDER BY employee.code, i.received_at, i.interaction_id, r.received_at, r.response_id""",
        values,
    ).fetchall()
    collaborators = {}
    for row in rows:
        collaborator = collaborators.setdefault(row["employee_id"], {
            "employee_code": row["employee_id"],
            "display_name": row["display_name"] or row["employee_id"],
            "interactions": [],
        })
        interactions = collaborator["interactions"]
        if not interactions or interactions[-1]["interaction_id"] != row["interaction_id"]:
            prompt = json.loads(row["prompt_json"])
            interactions.append({
                "interaction_id": row["interaction_id"],
                "department_code": row["department_code"],
                "platform": row["platform"],
                "status": row["status"],
                "received_at": row["received_at"],
                "prompt": {"text": prompt.get("text")},
                "responses": [],
            })
        if row["response_id"] is not None:
            interactions[-1]["responses"].append({"text": row["response_text"]})
    return list(collaborators.values())


@router.get("/departments/{department_code}/export")
def export_department_interactions(
    response: Response,
    department_code: str = Path(..., min_length=1, max_length=128),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        collaborators = _export_collaborators(db, viewer["organization_code"], department_code)
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"EXPORT /v1/admin/analytics/departments/{department_code} "
            f"organization={viewer['organization_code']}",
            sum(len(item["interactions"]) for item in collaborators),
        )
    response.headers["Content-Disposition"] = 'attachment; filename="department-interactions.json"'
    return {"department_code": department_code, "exported_at": utc_now(), "collaborators": collaborators}


@router.get("/collaborators/export")
def export_all_collaborator_interactions(
    response: Response,
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        collaborators = _export_collaborators(db, viewer["organization_code"])
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"EXPORT /v1/admin/analytics/collaborators organization={viewer['organization_code']}",
            sum(len(item["interactions"]) for item in collaborators),
        )
    response.headers["Content-Disposition"] = 'attachment; filename="all-collaborator-interactions.json"'
    return {"exported_at": utc_now(), "collaborators": collaborators}


@router.get("/collaborators/{employee_code}/interactions/{interaction_id}")
def collaborator_interaction_detail(
    response: Response,
    employee_code: str = Path(..., min_length=1, max_length=128),
    interaction_id: str = Path(..., min_length=1, max_length=128),
    viewer: dict = Depends(require_content_viewer),
    settings: Settings = Depends(get_settings),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with connect(settings) as db:
        row = db.execute(
            """SELECT i.interaction_id, i.employee_id, i.platform, i.received_at, i.prompt_json
               FROM interactions i
               JOIN public.employees employee ON employee.code = i.employee_id
               WHERE i.interaction_id = ? AND i.employee_id = ?
                 AND employee.role = 'collaborator'
                 AND employee.organization_id = (SELECT id FROM public.organizations WHERE code = ?)""",
            (interaction_id, employee_code, viewer["organization_code"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="interaction not found")
        responses = db.execute(
            "SELECT text FROM responses WHERE interaction_id = ? ORDER BY received_at, response_id",
            (interaction_id,),
        ).fetchall()
        record_privacy_audit(
            db, "content_read", viewer["actor_sub"],
            f"GET /v1/admin/analytics/collaborators/{employee_code}/interactions/{interaction_id} "
            f"organization={viewer['organization_code']}",
            1,
        )
    prompt = json.loads(row["prompt_json"])
    return {
        "interaction_id": row["interaction_id"],
        "employee_code": row["employee_id"],
        "platform": row["platform"],
        "received_at": row["received_at"],
        "prompt": {"text": prompt.get("text")},
        "responses": [{"text": item["text"]} for item in responses],
    }
