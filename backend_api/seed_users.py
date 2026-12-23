import os
import secrets
import sqlite3
import logging
from .database import engine, Base, SessionLocal
from .models import Student, Counselor
from .security import hash_password

logger = logging.getLogger(__name__)


def _apply_sqlite_column_migrations():
    if not str(engine.url).startswith("sqlite"):
        return
    db_path = engine.url.database
    if not db_path or db_path == ":memory:":
        return

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # Check students.email
        cursor.execute("PRAGMA table_info(students);")
        student_cols = [row[1] for row in cursor.fetchall()]
        if "email" not in student_cols:
            cursor.execute("ALTER TABLE students ADD COLUMN email VARCHAR;")

        # Check counselors.name
        cursor.execute("PRAGMA table_info(counselors);")
        counselor_cols = [row[1] for row in cursor.fetchall()]
        if "name" not in counselor_cols:
            cursor.execute("ALTER TABLE counselors ADD COLUMN name VARCHAR;")

        # Check chat_sessions.counselor_id
        cursor.execute("PRAGMA table_info(chat_sessions);")
        session_cols = [row[1] for row in cursor.fetchall()]
        if "counselor_id" not in session_cols:
            cursor.execute("ALTER TABLE chat_sessions ADD COLUMN counselor_id INTEGER;")

        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"[Seed] Schema alter check note: {e}")


def ensure_schema_and_seed():
    Base.metadata.create_all(bind=engine)
    _apply_sqlite_column_migrations()

    # Demo seeding is strictly opt-in via environment variable to avoid
    # shipping or resetting weak hardcoded credentials in production.
    if os.environ.get("SEED_DEMO_USERS", "false").strip().lower() != "true":
        return

    student_password = os.environ.get("DEMO_STUDENT_PASSWORD", "")
    counselor_password = os.environ.get("DEMO_COUNSELOR_PASSWORD", "")

    if not student_password:
        student_password = secrets.token_urlsafe(16)
        logger.warning(
            "DEMO_STUDENT_PASSWORD not set while SEED_DEMO_USERS=true; "
            "generated a random password for newly seeded demo students."
        )
    if not counselor_password:
        counselor_password = secrets.token_urlsafe(16)
        logger.warning(
            "DEMO_COUNSELOR_PASSWORD not set while SEED_DEMO_USERS=true; "
            "generated a random password for newly seeded demo counselors."
        )

    db = SessionLocal()
    try:
        demo_students = [
            {
                "name": "Divyanshu",
                "reg_no": "21BCE1001",
                "email": "divyanshu@campus.edu",
                "phone": "+91-9876543211",
                "block": "BH-1",
                "room": "101",
            },
            {
                "name": "Varun",
                "reg_no": "21BCE1002",
                "email": "varun@campus.edu",
                "phone": "+91-9876543212",
                "block": "BH-2",
                "room": "202",
            },
            {
                "name": "Vedant",
                "reg_no": "21BCE1003",
                "email": "vedant@campus.edu",
                "phone": "+91-9876543213",
                "block": "BH-3",
                "room": "303",
            },
            {
                "name": "Siddhesh",
                "reg_no": "21BCE1004",
                "email": "siddhesh@campus.edu",
                "phone": "+91-9876543214",
                "block": "BH-1",
                "room": "104",
            },
            {
                "name": "Vihan",
                "reg_no": "21BCE1005",
                "email": "vihan@campus.edu",
                "phone": "+91-9876543215",
                "block": "BH-2",
                "room": "205",
            },
        ]

        for s_data in demo_students:
            existing = db.query(Student).filter(
                (Student.email == s_data["email"]) | (Student.reg_no == s_data["reg_no"])
            ).first()
            if not existing:
                student = Student(
                    name=s_data["name"],
                    reg_no=s_data["reg_no"],
                    email=s_data["email"],
                    phone=s_data["phone"],
                    block=s_data["block"],
                    room=s_data["room"],
                    password_hash=hash_password(student_password),
                )
                db.add(student)

        demo_counselors = [
            {
                "employee_id": "counselor_vkt",
                "name": "Dr. Vijay Kumar Trivedi",
            },
            {
                "employee_id": "counselor_kps",
                "name": "Dr. Kunwar Pratap Singh",
            },
        ]

        for c_data in demo_counselors:
            existing_c = db.query(Counselor).filter(Counselor.employee_id == c_data["employee_id"]).first()
            if not existing_c:
                counselor = Counselor(
                    employee_id=c_data["employee_id"],
                    name=c_data["name"],
                    password_hash=hash_password(counselor_password),
                )
                db.add(counselor)

        db.commit()
        logger.info("[Seed] Successfully verified demo students and counselors.")
    except Exception as e:
        db.rollback()
        logger.error(f"[Seed] Error seeding users: {e}")
    finally:
        db.close()


if __name__ == "__main__":
    ensure_schema_and_seed()
