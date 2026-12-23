from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.orm import Session

from backend_api.anonymizer import PIIAnonymizer
from .connection_manager import manager
from .database import get_db
from .models import (
    ChatSession,
    Counselor,
    Message,
    SOSAuditLog,
    SenderType,
    SessionStatus,
    Student,
)
from .security import rate_limiter, require_counselor

router = APIRouter(prefix="/api/v1/hitl", tags=["Human-in-the-Loop"])
anonymizer = PIIAnonymizer()


def _enforce_counselor_session_access(session: ChatSession, counselor: Counselor) -> None:
    if session.status == SessionStatus.LIVE_BOT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: Session is in confidential Tier 1 AI companion mode.",
        )
    if (
        session.status == SessionStatus.LIVE_COUNSELOR
        and session.counselor_id is not None
        and session.counselor_id != counselor.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: Session is currently assigned to another counselor.",
        )


def _record_audit_log(db: Session, session_id: int, counselor_id: int, action: str) -> None:
    db.add(
        SOSAuditLog(
            session_id=session_id,
            counselor_id=counselor_id,
            action=action,
            created_at=datetime.now(timezone.utc),
        )
    )


@router.get("/queue")
def get_escalation_queue(
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    """
    Returns sessions requiring counselor intervention for the AUTHENTICATED counselor.
    Tier 1 private AI sessions (LIVE_BOT) are NEVER returned.
    Active LIVE_COUNSELOR sessions are ONLY visible to the counselor who claimed them.
    """
    query = db.query(ChatSession).filter(
        (ChatSession.status.in_([SessionStatus.AWAITING_COUNSELOR, SessionStatus.CRITICAL_SOS]))
        | (
            (ChatSession.status == SessionStatus.LIVE_COUNSELOR)
            & ((ChatSession.counselor_id == current_counselor.id) | (ChatSession.counselor_id.is_(None)))
        )
    )

    sessions = query.order_by(ChatSession.created_at.desc()).all()

    queue_items = []
    for s in sessions:
        preview = "Flagged for counselor review"
        trigger_msg = None
        if s.escalation_msg_id:
            trigger_msg = db.query(Message).filter(Message.id == s.escalation_msg_id).first()

        if not trigger_msg:
            trigger_msg = (
                db.query(Message)
                .filter(
                    Message.session_id == s.id,
                    Message.sender_type == SenderType.STUDENT,
                )
                .order_by(Message.timestamp.desc())
                .first()
            )

        if trigger_msg:
            preview = anonymizer.clean_text(trigger_msg.content)
            if len(preview) > 60:
                preview = preview[:57] + "..."

        msg_count = db.query(Message).filter(Message.session_id == s.id).count()

        queue_items.append(
            {
                "id": s.id,
                "status": s.status.value,
                "preview": preview,
                "message_count": msg_count,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "counselor_id": s.counselor_id,
                "counselor_name": s.counselor.name if s.counselor else None,
            }
        )

    return queue_items


@router.get("/session/{session_id}/transcript")
def get_counselor_session_transcript(
    session_id: int = Path(..., gt=0),
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")

    _enforce_counselor_session_access(session, current_counselor)

    query = db.query(Message).filter(
        Message.session_id == session_id,
        Message.sender_type.in_([SenderType.STUDENT, SenderType.COUNSELOR]),
    )

    if session.escalation_msg_id:
        query = query.filter(Message.id > session.escalation_msg_id)
    elif session.escalated_at:
        query = query.filter(Message.timestamp >= session.escalated_at)
    else:
        query = query.filter(Message.sender_type == SenderType.COUNSELOR)

    messages = query.order_by(Message.timestamp.asc()).all()

    formatted = []
    for msg in messages:
        content = anonymizer.clean_text(msg.content) if msg.sender_type == SenderType.STUDENT else msg.content
        formatted.append(
            {
                "id": msg.id,
                "sender": msg.sender_type.value,
                "content": content,
                "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
            }
        )

    return {
        "session_id": session.id,
        "status": session.status.value,
        "counselor_id": session.counselor_id,
        "messages": formatted,
    }


@router.post("/sos/close/{session_id}")
async def close_sos_incident(
    session_id: int = Path(..., gt=0),
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")

    _enforce_counselor_session_access(session, current_counselor)

    session.status = SessionStatus.LIVE_COUNSELOR
    session.counselor_id = session.counselor_id or current_counselor.id
    _record_audit_log(db, session.id, current_counselor.id, "SOS_CLOSED")
    db.commit()

    await manager.send_to_role(
        session_id,
        "student",
        {
            "sender": "SYSTEM",
            "event": "SOS_RESOLVED",
            "content": "The emergency SOS protocol has been closed by your counselor. You remain in safe communication.",
        },
    )

    await manager.broadcast_to_counselors(
        {
            "event": "SOS_RESOLVED",
            "session_id": session_id,
            "message": "Critical SOS closed. Emergency matter marked safe and resolved.",
        }
    )

    return {
        "status": "success",
        "session_id": session_id,
        "new_status": session.status.value,
        "message": f"Critical SOS for session #{session_id} has been stopped and marked safe.",
    }


@router.post("/resolve/{session_id}")
async def resolve_counselor_session(
    session_id: int = Path(..., gt=0),
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")

    _enforce_counselor_session_access(session, current_counselor)

    session.status = SessionStatus.LIVE_BOT
    session.counselor_id = None
    session.escalation_msg_id = None
    session.escalated_at = None
    _record_audit_log(db, session.id, current_counselor.id, "SESSION_RESOLVED")
    db.commit()

    await manager.send_to_role(
        session_id,
        "student",
        {
            "sender": "SYSTEM",
            "content": "Counseling session completed. Returned to Mind-Mate AI Companion mode.",
        },
    )

    await manager.send_to_role(
        session_id,
        "counselor",
        {
            "event": "STUDENT_RETURNED_TO_BOT",
            "session_id": session_id,
            "message": "Session resolved and student safely returned to AI companion.",
        },
    )

    await manager.broadcast_to_counselors(
        {
            "event": "SESSION_RESOLVED",
            "session_id": session_id,
        }
    )

    return {
        "status": "success",
        "message": f"Session #{session_id} resolved and returned to AI companion mode.",
    }


@router.get("/sos/details/{session_id}")
def get_sos_details(
    session_id: int = Path(..., gt=0),
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    """
    Read-only emergency dispatch details for an escalated session.
    Strictly blocked for Tier 1 (LIVE_BOT) sessions and logged to SOSAuditLog.
    """
    rate_limiter.enforce(f"sos_details:counselor:{current_counselor.id}", max_requests=20, window_seconds=60)

    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")

    _enforce_counselor_session_access(session, current_counselor)

    student = db.query(Student).filter(Student.id == session.student_id).first()
    if not student:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student record not found.")

    _record_audit_log(db, session.id, current_counselor.id, "SOS_DETAILS_VIEWED")
    db.commit()

    return {
        "student_name": student.name,
        "reg_no": student.reg_no,
        "location": f"Block {student.block}, Room {student.room}",
        "phone": student.phone,
        "email": student.email or "N/A",
    }


@router.post("/sos/unmask/{session_id}")
async def trigger_sos_unmask(
    session_id: int = Path(..., gt=0),
    current_counselor: Counselor = Depends(require_counselor),
    db: Session = Depends(get_db),
):
    rate_limiter.enforce(f"sos_unmask:counselor:{current_counselor.id}", max_requests=10, window_seconds=60)

    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found.")

    _enforce_counselor_session_access(session, current_counselor)

    student = db.query(Student).filter(Student.id == session.student_id).first()
    if not student:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student record not found.")

    _record_audit_log(db, session.id, current_counselor.id, "SOS_UNMASK_TRIGGERED")

    if session.status != SessionStatus.CRITICAL_SOS:
        session.status = SessionStatus.CRITICAL_SOS
        db.commit()

        await manager.send_to_role(
            session_id,
            "student",
            {
                "event": "SOS_DISPATCH_TRIGGERED",
                "sender": "SYSTEM",
                "content": "Campus emergency team has been alerted for physical support. Your counselor remains live with you in this chat.",
            },
        )

        await manager.broadcast_to_counselors(
            {
                "event": "CRITICAL_SOS_TRIGGERED",
                "session_id": session_id,
                "message": f"Emergency campus dispatch unmasked for Session #{session_id}.",
            }
        )
    else:
        db.commit()

    return {
        "alert": "CRITICAL SOS TRIGGERED",
        "student_name": student.name,
        "reg_no": student.reg_no,
        "location": f"Block {student.block}, Room {student.room}",
        "phone": student.phone,
        "email": student.email or "N/A",
    }
