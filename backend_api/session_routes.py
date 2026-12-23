from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.orm import Session

from .connection_manager import manager
from .database import get_db
from .models import ChatSession, Message, SessionStatus, Student
from .security import get_current_principal, require_student

router = APIRouter(prefix="/api/v1/sessions", tags=["Session Lifecycle & Privacy"])


def _get_owned_session(session_id: int, student: Student, db: Session) -> ChatSession:
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Session #{session_id} not found.")
    if session.student_id != student.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access Denied: You do not own this chat session.",
        )
    return session


@router.post("/start", status_code=status.HTTP_201_CREATED)
def start_chat_session(
    current_student: Student = Depends(require_student),
    db: Session = Depends(get_db),
):
    """
    Creates a new, isolated confidential chat session bound strictly to the
    authenticated student (never trusting a caller-supplied student_id).
    """
    new_session = ChatSession(
        student_id=current_student.id,
        status=SessionStatus.LIVE_BOT,
        created_at=datetime.now(timezone.utc),
    )
    db.add(new_session)
    db.commit()
    db.refresh(new_session)

    return {
        "status": "success",
        "session_id": new_session.id,
        "session_status": new_session.status.value,
        "created_at": new_session.created_at.isoformat(),
        "student": {
            "id": current_student.id,
            "name": current_student.name,
            "reg_no": current_student.reg_no,
            "email": current_student.email,
            "location": f"Block {current_student.block}, Room {current_student.room}",
        },
    }


@router.get("/{session_id}")
def get_session_info(
    session_id: int = Path(..., gt=0),
    principal: dict = Depends(get_current_principal),
    db: Session = Depends(get_db),
):
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Session #{session_id} not found.")

    if principal["role"] == "student":
        if session.student_id != principal["user_id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access Denied: You do not own this chat session.",
            )
    elif principal["role"] == "counselor":
        # Counselors may check session status only (no student PII/messages returned)
        if session.status == SessionStatus.LIVE_COUNSELOR and session.counselor_id not in (None, principal["user_id"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access Denied: Session is assigned to another counselor.",
            )
    else:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden.")

    return {
        "session_id": session.id,
        "status": session.status.value,
        "is_escalated": session.status != SessionStatus.LIVE_BOT,
        "created_at": session.created_at.isoformat() if session.created_at else None,
    }


@router.get("/{session_id}/history")
def get_session_history(
    session_id: int = Path(..., gt=0),
    current_student: Student = Depends(require_student),
    db: Session = Depends(get_db),
):
    """
    Retrieves complete chronological message history ONLY for the owning student.
    """
    session = _get_owned_session(session_id, current_student, db)

    messages = (
        db.query(Message)
        .filter(Message.session_id == session.id)
        .order_by(Message.timestamp.asc())
        .all()
    )

    formatted_messages = [
        {
            "id": msg.id,
            "sender": msg.sender_type.value,
            "content": msg.content,
            "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
        }
        for msg in messages
    ]

    return {
        "session_id": session.id,
        "status": session.status.value,
        "messages": formatted_messages,
    }


@router.post("/{session_id}/escalate")
async def request_counselor_escalation(
    session_id: int = Path(..., gt=0),
    current_student: Student = Depends(require_student),
    db: Session = Depends(get_db),
):
    """
    Voluntary escalation: only the owning student can request a human counselor.
    """
    session = _get_owned_session(session_id, current_student, db)

    if session.status == SessionStatus.LIVE_BOT:
        session.status = SessionStatus.AWAITING_COUNSELOR
        session.escalation_msg_id = None
        session.escalated_at = datetime.now(timezone.utc)
        db.commit()

        await manager.broadcast_to_counselors(
            {
                "event": "NEW_MODERATE_RISK",
                "session_id": session.id,
                "trigger": "Student voluntarily requested human counselor",
            }
        )

    return {
        "status": "success",
        "session_id": session.id,
        "new_status": session.status.value,
    }


@router.post("/{session_id}/return_to_bot")
async def return_to_bot_companion(
    session_id: int = Path(..., gt=0),
    current_student: Student = Depends(require_student),
    db: Session = Depends(get_db),
):
    """
    Returns session to Tier 1 AI companion mode; only the owning student may invoke this.
    """
    session = _get_owned_session(session_id, current_student, db)

    session.status = SessionStatus.LIVE_BOT
    session.counselor_id = None
    session.escalation_msg_id = None
    session.escalated_at = None
    db.commit()

    await manager.send_to_role(
        session.id,
        "counselor",
        {
            "event": "STUDENT_RETURNED_TO_BOT",
            "session_id": session.id,
            "message": "The student has voluntarily switched back to Mind-Mate AI Companion mode. This counseling session is now concluded.",
        },
    )

    await manager.broadcast_to_counselors(
        {
            "event": "SESSION_RESOLVED",
            "session_id": session.id,
        }
    )

    return {
        "status": "success",
        "session_id": session.id,
        "new_status": session.status.value,
    }
