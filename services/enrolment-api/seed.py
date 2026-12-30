"""
Seed script — loads sample schools, staff, parents, and applications.

Usage:
    cd services/enrolment-api
    python seed.py
    python seed.py --schools-only

Requires the database to be running (docker-compose up db or DATABASE_URL env var).
"""
import argparse
import asyncio
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.database import Base
from app.models.application import Application
from app.models.application_school import ApplicationSchool
from app.models.parent import Parent
from app.models.parent_profile import ParentProfile
from app.models.school import School
from app.models.school_staff import SchoolStaff
from app.utils.tokens import hash_password


def _normalize_async_database_url(url: str) -> str:
    """Ensure postgres/postgresql URLs use the asyncpg SQLAlchemy driver."""
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url


SCHOOLS = [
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


async def seed(*, schools_only: bool = False, database_url: str | None = None):
    settings = get_settings()
    db_url = _normalize_async_database_url(database_url or settings.DATABASE_URL)
    engine = create_async_engine(db_url, echo=False)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with async_session() as session:
            school_ids = []
            schools_added = 0

            # Idempotently upsert schools by (name, city)
            for s in SCHOOLS:
                existing_school = await session.scalar(
                    select(School).where(School.name == s["name"], School.city == s["city"])
                )
                if existing_school:
                    if not existing_school.school_type and s.get("school_type"):
                        existing_school.school_type = s["school_type"]
                    school_ids.append(existing_school.id)
                    print(f"  = School exists: {s['name']} ({s['board']})")
                    continue

                school = School(id=uuid.uuid4(), **s)
                session.add(school)
                school_ids.append(school.id)
                schools_added += 1
                print(f"  + School: {s['name']} ({s['board']})")

            if schools_only:
                await session.commit()
                print(f"\nSchools seed complete! Added {schools_added} of {len(SCHOOLS)} schools.")
                return

            staff_password_hash = hash_password("Staff@123")
            parent_password_hash = hash_password("Parent@123")

            # Create staff for each active school if missing
            for i, sid in enumerate(school_ids):
                s = SCHOOLS[i]
                if s["status"] != "active":
                    continue
                slug = s["name"].lower().replace(" ", "").replace(",", "")[:12]

                admin_email = f"admin@{slug}.edu"
                existing_admin = await session.scalar(
                    select(SchoolStaff).where(SchoolStaff.email == admin_email)
                )
                if not existing_admin:
                    staff = SchoolStaff(
                        id=uuid.uuid4(),
                        school_id=sid,
                        email=admin_email,
                        password_hash=staff_password_hash,
                        name=f"Admin - {s['name'].split(',')[0]}",
                        role="school_admin",
                        permissions=["view", "review", "approve", "reject", "request_info", "manage_staff"],
                    )
                    session.add(staff)
                    print(f"  + Staff: {staff.email} (password: Staff@123)")
                else:
                    print(f"  = Staff exists: {admin_email}")

                reviewer_email = f"reviewer@{slug}.edu"
                existing_reviewer = await session.scalar(
                    select(SchoolStaff).where(SchoolStaff.email == reviewer_email)
                )
                if not existing_reviewer:
                    reviewer = SchoolStaff(
                        id=uuid.uuid4(),
                        school_id=sid,
                        email=reviewer_email,
                        password_hash=staff_password_hash,
                        name=f"Reviewer - {s['name'].split(',')[0]}",
                        role="reviewer",
                        permissions=["view", "review", "approve", "reject", "request_info"],
                    )
                    session.add(reviewer)
                    print(f"  + Staff: {reviewer.email} (password: Staff@123)")
                else:
                    print(f"  = Staff exists: {reviewer_email}")

            # Create test parents if missing
            parents_data = [
                ("parent1@test.com", "Rajesh Kumar", "9876543210", "Noida", "Uttar Pradesh"),
                ("parent2@test.com", "Priya Sharma", "9876543211", "Chennai", "Tamil Nadu"),
                ("parent3@test.com", "Amit Singh", "9876543212", "Bangalore", "Karnataka"),
            ]

            parent_ids = []
            for email, name, phone, city, state in parents_data:
                existing_parent = await session.scalar(
                    select(Parent).where(Parent.email == email)
                )
                if existing_parent:
                    parent_ids.append(existing_parent.id)
                    existing_profile = await session.scalar(
                        select(ParentProfile).where(ParentProfile.parent_id == existing_parent.id)
                    )
                    if not existing_profile:
                        profile = ParentProfile(
                            id=uuid.uuid4(),
                            parent_id=existing_parent.id,
                            full_name=name,
                            phone=phone,
                            city=city,
                            state=state,
                            address=f"123, Sector 15, {city}",
                            profile_complete=True,
                        )
                        session.add(profile)
                    print(f"  = Parent exists: {email}")
                    continue

                parent = Parent(
                    id=uuid.uuid4(),
                    email=email,
                    password_hash=parent_password_hash,
                    is_verified=True,
                )
                session.add(parent)
                parent_ids.append(parent.id)

                profile = ParentProfile(
                    id=uuid.uuid4(),
                    parent_id=parent.id,
                    full_name=name,
                    phone=phone,
                    city=city,
                    state=state,
                    address=f"123, Sector 15, {city}",
                    profile_complete=True,
                )
                session.add(profile)
                print(f"  + Parent: {email} (password: Parent@123) — {name}")

            # Ensure IDs are flushed before querying ApplicationSchool
            await session.flush()

            # Create sample applications if not already present for (parent_id, school_id)
            app_data = [
                (parent_ids[0], school_ids[0], "Arun Kumar", "2018-03-15", "Male", "Grade 1", "pending"),
                (parent_ids[0], school_ids[1], "Arun Kumar", "2018-03-15", "Male", "Grade 1", "approved"),
                (parent_ids[1], school_ids[0], "Meera Sharma", "2019-06-20", "Female", "LKG", "pending"),
                (parent_ids[1], school_ids[2], "Meera Sharma", "2019-06-20", "Female", "LKG", "rejected"),
                (parent_ids[2], school_ids[0], "Vikram Singh", "2017-11-10", "Male", "Grade 2", "info_requested"),
                (parent_ids[2], school_ids[3], "Vikram Singh", "2017-11-10", "Male", "Grade 2", "pending"),
            ]

            apps_added = 0
            for pid, sid, student, dob, gender, grade, status in app_data:
                existing_link = await session.scalar(
                    select(ApplicationSchool.id)
                    .join(Application, Application.id == ApplicationSchool.application_id)
                    .where(Application.parent_id == pid, ApplicationSchool.school_id == sid)
                )
                if existing_link:
                    continue

                app_id = uuid.uuid4()
                application = Application(
                    id=app_id,
                    parent_id=pid,
                    form_data={
                        "student_full_name": student,
                        "date_of_birth": dob,
                        "gender": gender,
                        "grade_applying_for": grade,
                        "nationality": "Indian",
                        "emergency_contact_name": "Self",
                        "emergency_contact_phone": "9876543210",
                    },
                    status=status if status != "pending" else "pending",
                    method="form",
                    submitted_at=datetime.now(timezone.utc),
                )
                session.add(application)

                app_school = ApplicationSchool(
                    id=uuid.uuid4(),
                    application_id=app_id,
                    school_id=sid,
                    status=status,
                )
                session.add(app_school)
                apps_added += 1
                print(f"  + Application: {student} → {SCHOOLS[school_ids.index(sid)]['name']} ({status})")

            await session.commit()
            print("\nSeed complete!")
            print(f"  {schools_added} new schools (of {len(SCHOOLS)})")
            print(f"  {len(parents_data)} parents ensured")
            print(f"  {apps_added} new applications (of {len(app_data)})")
            print("\nTest credentials:")
            print("  Parents: parent1@test.com / parent2@test.com / parent3@test.com  (password: Parent@123)")
            print("  Staff: admin@delhipublic.edu / reviewer@delhipublic.edu  (password: Staff@123)")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotent seed script for enrolment-api")
    parser.add_argument(
        "--schools-only",
        action="store_true",
        help="Seed only the schools catalog (safe for staging/production without test users)",
    )
    args = parser.parse_args()
    asyncio.run(seed(schools_only=args.schools_only))


if __name__ == "__main__":
    main()
