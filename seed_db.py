import os
import secrets
from backend_api.database import SessionLocal, engine, Base
from backend_api.models import Student, ChatSession, Message, SessionStatus
from backend_api.security import hash_password


def seed_database():
    # Ensure tables exist
    Base.metadata.create_all(bind=engine)

    db = SessionLocal()
    try:
        student = db.query(Student).first()
        if not student:
            demo_pass = os.environ.get("DEMO_STUDENT_PASSWORD") or secrets.token_urlsafe(16)
            student = Student(
                name="Alex",
                reg_no="21BCE1001",
                email="alex@campus.edu",
                block="BH-3",
                room="405",
                phone="+91-9876543210",
                password_hash=hash_password(demo_pass),
            )
            db.add(student)
            db.commit()
            db.refresh(student)
            print(f"Created demo student: {student.name} ({student.reg_no})")

        session = db.query(ChatSession).filter(ChatSession.student_id == student.id).first()
        if not session:
            session = ChatSession(
                student_id=student.id,
                status=SessionStatus.LIVE_BOT,
            )
            db.add(session)
            db.commit()
            db.refresh(session)
            print(f"Created demo ChatSession #{session.id} (Status: {session.status})")
        else:
            session.status = SessionStatus.LIVE_BOT
            db.query(Message).filter(Message.session_id == session.id).delete()
            db.commit()
            print(f"ChatSession #{session.id} reset to {session.status} (Chat history cleared for fresh demo).")

        print(f"Database ready! You can test with Session ID: {session.id}")
    finally:
        db.close()


if __name__ == "__main__":
    seed_database()
