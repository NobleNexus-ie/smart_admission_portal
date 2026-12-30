"""Default school catalog seeding helper for empty non-production databases."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.school import School

DEFAULT_SCHOOLS: list[dict[str, Any]] = [
    {
        "name": "Delhi Public School, Noida",
        "board": "CBSE",
        "school_type": "private",
        "address": "Sector 30, Noida",
        "area": "Noida",
        "city": "Noida",
        "state": "Uttar Pradesh",
        "contact_email": "admissions@dpsnoida.edu",
        "phone": "0120-2450000",
        "description": "One of the leading CBSE schools in NCR with state-of-the-art facilities.",
        "status": "active",
        "facilities": ["Library", "Science Lab", "Sports Ground", "Swimming Pool", "Computer Lab"],
        "fee_range": "₹80,000 – ₹1,20,000/year",
        "grades_offered": ["Nursery", "LKG", "UKG", "Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6", "Grade 7", "Grade 8", "Grade 9", "Grade 10", "Grade 11", "Grade 12"],
        "required_documents": ["transfer_certificate", "previous_marksheet"],
    },
    {
        "name": "Ryan International School, Chennai",
        "board": "ICSE",
        "school_type": "private",
        "address": "OMR Road, Sholinganallur",
        "area": "Sholinganallur",
        "city": "Chennai",
        "state": "Tamil Nadu",
        "contact_email": "admissions@ryanchennai.edu",
        "phone": "044-2450000",
        "description": "A premier ICSE institution fostering holistic education.",
        "status": "active",
        "facilities": ["Library", "Science Lab", "Sports Ground", "Auditorium", "Music Room"],
        "fee_range": "₹60,000 – ₹90,000/year",
        "grades_offered": ["LKG", "UKG", "Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6", "Grade 7", "Grade 8", "Grade 9", "Grade 10"],
        "required_documents": ["transfer_certificate"],
    },
    {
        "name": "Kendriya Vidyalaya, Bangalore",
        "board": "CBSE",
        "school_type": "public",
        "address": "MEG Centre, Ulsoor",
        "area": "Ulsoor",
        "city": "Bangalore",
        "state": "Karnataka",
        "contact_email": "kv.bangalore@kvs.gov.in",
        "phone": "080-2556000",
        "description": "Government-run CBSE school with excellent academic record.",
        "status": "active",
        "facilities": ["Library", "Science Lab", "Sports Ground", "Computer Lab"],
        "fee_range": "₹5,000 – ₹10,000/year",
        "grades_offered": ["Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6", "Grade 7", "Grade 8", "Grade 9", "Grade 10", "Grade 11", "Grade 12"],
        "required_documents": ["transfer_certificate", "previous_marksheet", "migration_certificate"],
    },
    {
        "name": "Presidency School, Bangalore",
        "board": "State Board",
        "school_type": "private",
        "address": "Kempapura, Hebbal",
        "area": "Hebbal",
        "city": "Bangalore",
        "state": "Karnataka",
        "contact_email": "info@presidencyschool.com",
        "phone": "080-2333000",
        "description": "Well-known State Board school in North Bangalore.",
        "status": "active",
        "facilities": ["Library", "Science Lab", "Sports Ground"],
        "fee_range": "₹40,000 – ₹65,000/year",
        "grades_offered": ["LKG", "UKG", "Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6", "Grade 7", "Grade 8", "Grade 9", "Grade 10"],
    },
    {
        "name": "St. Mary's School, Pune",
        "board": "ICSE",
        "school_type": "private",
        "address": "Camp Area, Pune",
        "area": "Camp",
        "city": "Pune",
        "state": "Maharashtra",
        "contact_email": "admissions@stmaryspune.edu",
        "phone": "020-2612000",
        "description": "Heritage ICSE school with strong values and academic excellence.",
        "status": "inactive",
        "facilities": ["Library", "Chapel", "Science Lab", "Sports Ground"],
        "fee_range": "₹50,000 – ₹75,000/year",
        "grades_offered": ["Grade 1", "Grade 2", "Grade 3", "Grade 4", "Grade 5", "Grade 6", "Grade 7", "Grade 8", "Grade 9", "Grade 10"],
    },
]


async def ensure_default_schools_seeded(
    session: AsyncSession,
    *,
    app_env: str | None = None,
) -> int:
    """Insert ``DEFAULT_SCHOOLS`` if the ``schools`` table is empty in non-prod envs."""
    env = (app_env if app_env is not None else get_settings().APP_ENV or "").strip().lower()
    if env in {"prod", "production"}:
        return 0
    existing = await session.scalar(select(School.id).limit(1))
    if existing is not None:
        return 0
    for s in DEFAULT_SCHOOLS:
        session.add(School(id=uuid.uuid4(), **s))
    await session.commit()
    return len(DEFAULT_SCHOOLS)
