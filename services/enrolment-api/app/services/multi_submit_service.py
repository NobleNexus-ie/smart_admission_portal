from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.application import Application
from app.models.application_document import ApplicationDocument
from app.models.application_school import ApplicationSchool
from app.models.enums import ApplicationSchoolStatus
from app.models.school import School
from app.models.school_staff import SchoolStaff
from app.services.notification_service import notify
from app.services.chatbot_validation import validate_application_form
from app.services.chatbot_observability import trace_persistence
from app.utils.errors import AppError

logger = logging.getLogger(__name__)
settings = get_settings()


class MultiSubmitService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def submit_to_multiple(
        self,
        application_id: UUID,
        school_ids: list[UUID],
        parent_id: UUID,
    ) -> list[dict]:
        unique_school_ids = list(dict.fromkeys(school_ids))
        if not unique_school_ids:
            raise AppError(400, "At least one school must be selected")

        result = await self.db.execute(
            select(Application).where(
                Application.id == application_id,
                Application.parent_id == parent_id,
            )
        )
        app = result.scalar_one_or_none()
        if not app:
            raise AppError(404, "Application not found")
        if app.status not in ("draft", "submitted"):
            raise AppError(400, "Application cannot be submitted in its current state")

        if app.method == "agentic":
            validated_form, validation_errors = validate_application_form(
                app.form_data or {}, require_required=True
            )
            if validation_errors:
                raise AppError(
                    422,
                    "Chatbot application contains invalid or missing values",
                    [{"field": key, "message": reason} for key, reason in validation_errors.items()],
                )
            app.form_data = validated_form
            docs = (
                await self.db.scalars(
                    select(ApplicationDocument).where(
                        ApplicationDocument.application_id == application_id
                    )
                )
            ).all()
            uploaded_categories = {d.category for d in docs}
            missing_docs = [
                cat for cat in ("birth_cert", "photo") if cat not in uploaded_categories
            ]
            if missing_docs:
                raise AppError(
                    422,
                    "Required documents are missing",
                    [{"field": cat, "message": "Required document not uploaded"} for cat in missing_docs],
                )

        school_result = await self.db.execute(
            select(School).where(School.id.in_(unique_school_ids), School.status == "active")
        )
        schools = {s.id: s for s in school_result.scalars().all()}

        if len(schools) != len(unique_school_ids):
            missing = set(unique_school_ids) - set(schools.keys())
            raise AppError(400, f"Some schools are not active or do not exist: {missing}")

        existing = await self.db.execute(
            select(ApplicationSchool).where(
                ApplicationSchool.application_id == application_id,
                ApplicationSchool.school_id.in_(unique_school_ids),
            )
        )
        existing_map = {asch.school_id: asch for asch in existing.scalars().all()}

        now = datetime.now(timezone.utc)
        submitted = []
        newly_submitted_ids: list[UUID] = []
        for sid in unique_school_ids:
            if sid in existing_map:
                asch = existing_map[sid]
                if asch.submitted_at is None:
                    asch.submitted_at = now
                    newly_submitted_ids.append(sid)
                submitted.append(
                    {
                        "school_id": str(sid),
                        "school_name": schools[sid].name,
                        "status": asch.status,
                    }
                )
            else:
                app_school = ApplicationSchool(
                    application_id=application_id,
                    school_id=sid,
                    status=ApplicationSchoolStatus.PENDING.value,
                    submitted_at=now,
                )
                self.db.add(app_school)
                newly_submitted_ids.append(sid)
                submitted.append(
                    {
                        "school_id": str(sid),
                        "school_name": schools[sid].name,
                        "status": "pending",
                    }
                )

        if app.status != "submitted" or newly_submitted_ids:
            app.status = "submitted"
            app.submitted_at = app.submitted_at or now
            await trace_persistence(self.db, "multi_application_submit")

        student_name = (
            app.form_data.get("student_full_name")
            or app.form_data.get("student_name")
            or "Student"
        )
        grade = app.form_data.get("grade_applying_for", "N/A")

        for sid in newly_submitted_ids:
            school = schools[sid]
            staff_result = await self.db.execute(
                select(SchoolStaff).where(SchoolStaff.school_id == sid)
            )
            staff_members = staff_result.scalars().all()
            for staff in staff_members:
                if staff.email:
                    await notify(
                        self.db,
                        template="app_received",
                        recipient_email=staff.email,
                        variables={
                            "student_name": student_name,
                            "grade": grade,
                            "review_url": f"{settings.FRONTEND_URL}/staff/applications",
                        },
                    )

        return submitted
