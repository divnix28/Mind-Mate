import os
import re
import logging
from datetime import datetime, timezone
from urllib.parse import unquote
from dotenv import load_dotenv
from fastapi import FastAPI, Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

load_dotenv()

from .database import engine, Base, get_db
from .connection_manager import manager
from .auth_routes import router as auth_router
from .hitl_routes import router as hitl_router
from .session_routes import router as session_router
from .security import (
    authenticate_websocket,
    get_allowed_origin_regex,
    get_allowed_origins,
    rate_limiter,
)
from .seed_users import ensure_schema_and_seed
from .models import ChatSession, Message, SessionStatus, SenderType
from backend_api.anonymizer import PIIAnonymizer
from nlp_engine.risk_analyzer import RiskAnalyzer

Base.metadata.create_all(bind=engine)

MAX_WS_MESSAGE_CHARS = 4000
MAX_HISTORY_MESSAGES = 20
MAX_HISTORY_MSG_CHARS = 2000

BLOCKED_PATH_SUFFIXES = (".env", ".db", ".sqlite", ".sqlite3", ".py", ".pyc", ".pem", ".key")

app = FastAPI(
    title="Mind-Mate Real-Time Engine",
    description="3-Tier Mental Health Triage and WebSocket Routing",
)


@app.on_event("startup")
def startup_event():
    ensure_schema_and_seed()


@app.middleware("http")
async def security_headers_and_dotfile_guard(request: Request, call_next):
    decoded_path = unquote(request.url.path).lower()
    segments = [seg for seg in decoded_path.split("/") if seg]
    if any(seg.startswith(".") for seg in segments) or decoded_path.endswith(BLOCKED_PATH_SUFFIXES):
        return JSONResponse(status_code=404, content={"detail": "Not found."})

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self' ws: wss:; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none';",
    )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=get_allowed_origins(),
    allow_origin_regex=get_allowed_origin_regex(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

anonymizer = PIIAnonymizer()
risk_analyzer = RiskAnalyzer()


@app.get("/api/v1/health")
def health_check():
    return {"status": "Active", "system": "Mind-Mate API Engine"}


# --- Tier 1 & 2: Student Portal ---
@app.websocket("/ws/student/{session_id}")
async def student_chat_endpoint(websocket: WebSocket, session_id: int, db: Session = Depends(get_db)):
    if session_id <= 0:
        await websocket.accept()
        await websocket.send_json({"event": "ACCESS_DENIED", "content": "Invalid session ID."})
        await websocket.close(code=1008)
        return

    student = authenticate_websocket(websocket, db, expected_role="student")
    if not student:
        await websocket.accept()
        await websocket.send_json({"event": "ACCESS_DENIED", "content": "Authentication required."})
        await websocket.close(code=1008)
        return

    chat_session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not chat_session:
        await websocket.accept()
        await websocket.send_json({"sender": "SYSTEM", "content": "Error: Chat session not found."})
        await websocket.close(code=1008)
        return

    if chat_session.student_id != student.id:
        await websocket.accept()
        await websocket.send_json({"event": "ACCESS_DENIED", "content": "Access Denied: Not your chat session."})
        await websocket.close(code=1008)
        return

    await manager.connect(websocket, session_id, "student")

    await websocket.send_json(
        {
            "event": "SESSION_STATE",
            "status": chat_session.status.value,
            "session_id": session_id,
        }
    )

    try:
        while True:
            data = await websocket.receive_text()
            if not data or not data.strip():
                continue

            allowed, _ = rate_limiter.check(f"ws_student:{student.id}:{session_id}", max_requests=20, window_seconds=10)
            if not allowed:
                await websocket.send_json({"sender": "SYSTEM", "content": "Slow down — please wait a moment before sending more messages."})
                continue

            if len(data) > MAX_WS_MESSAGE_CHARS:
                data = data[:MAX_WS_MESSAGE_CHARS]

            # Save raw message
            new_msg = Message(session_id=session_id, sender_type=SenderType.STUDENT, content=data)
            db.add(new_msg)
            db.commit()

            # Pass through privacy scrubber
            scrubbed_text = anonymizer.clean_text(data)

            db.refresh(chat_session)

            if chat_session.status == SessionStatus.LIVE_BOT:
                past_messages = (
                    db.query(Message)
                    .filter(
                        Message.session_id == session_id,
                        Message.id != new_msg.id,
                    )
                    .order_by(Message.timestamp.desc())
                    .limit(MAX_HISTORY_MESSAGES)
                    .all()
                )
                past_messages.reverse()

                chat_history = []
                for msg in past_messages:
                    role = "user" if msg.sender_type == SenderType.STUDENT else "assistant"
                    raw_content = (msg.content or "")[:MAX_HISTORY_MSG_CHARS]
                    safe_content = anonymizer.clean_text(raw_content) if role == "user" else raw_content
                    chat_history.append({"role": role, "content": safe_content})

                llm_response = await risk_analyzer.generate_triage_response(chat_history, scrubbed_text)

                if llm_response["risk_tier"] == 1:
                    safe_bot_reply = anonymizer.clean_text(llm_response["bot_reply"])
                    bot_msg = Message(session_id=session_id, sender_type=SenderType.BOT, content=safe_bot_reply)
                    db.add(bot_msg)
                    db.commit()
                    await websocket.send_json({"sender": "BOT", "content": safe_bot_reply})

                elif llm_response["risk_tier"] == 3:
                    chat_session.status = SessionStatus.CRITICAL_SOS
                    chat_session.escalation_msg_id = new_msg.id
                    chat_session.escalated_at = datetime.now(timezone.utc)

                    safe_bot_reply = anonymizer.clean_text(llm_response["bot_reply"])
                    bot_msg = Message(session_id=session_id, sender_type=SenderType.BOT, content=safe_bot_reply)
                    db.add(bot_msg)
                    db.commit()

                    await websocket.send_json({"sender": "BOT", "content": safe_bot_reply})
                    await websocket.send_json(
                        {
                            "sender": "SYSTEM",
                            "event": "CRITICAL_SOS_TRIGGERED",
                            "content": "Emergency support has been alerted. Your counselor is connecting live in this chat—please stay with us.",
                        }
                    )

                    sos_payload = {
                        "event": "CRITICAL_SOS_TRIGGERED",
                        "session_id": session_id,
                        "trigger": scrubbed_text[:200],
                        "message": "CRITICAL SOS: Imminent self-harm/suicide risk detected. Immediate dispatch required!",
                    }
                    await manager.broadcast_to_counselors(sos_payload)

                else:
                    chat_session.status = SessionStatus.AWAITING_COUNSELOR
                    chat_session.escalation_msg_id = new_msg.id
                    chat_session.escalated_at = datetime.now(timezone.utc)
                    db.commit()
                    await websocket.send_json(
                        {
                            "sender": "SYSTEM",
                            "content": "Routing you to a human counselor safely and anonymously...",
                        }
                    )
                    await manager.send_to_role(
                        session_id,
                        "counselor",
                        {
                            "event": "NEW_MODERATE_RISK",
                            "session_id": session_id,
                            "trigger": scrubbed_text[:200],
                        },
                    )
                    await manager.broadcast_to_counselors(
                        {
                            "event": "NEW_MODERATE_RISK",
                            "session_id": session_id,
                            "trigger": scrubbed_text[:200],
                        }
                    )

            elif chat_session.status == SessionStatus.AWAITING_COUNSELOR:
                suicide_detected = any(
                    re.search(pat, scrubbed_text, re.IGNORECASE)
                    for pat in [
                        r"\bkill\s+(?:my\s*)?s[le]{2,4}f\b",
                        r"\bkill\s+me\b",
                        r"\bend\s+(?:my\s*)?life\b",
                        r"\bsuicid[a-z]*\b",
                        r"\bwant\s+to\s+die\b",
                        r"\bhang\s+(?:my\s*)?s[le]{2,4}f\b",
                    ]
                )
                if suicide_detected:
                    chat_session.status = SessionStatus.CRITICAL_SOS
                    db.commit()
                    await websocket.send_json(
                        {
                            "sender": "SYSTEM",
                            "event": "CRITICAL_SOS_TRIGGERED",
                            "content": "Emergency support has been alerted. Your counselor is connecting with you right now.",
                        }
                    )
                    await manager.broadcast_to_counselors(
                        {
                            "event": "CRITICAL_SOS_TRIGGERED",
                            "session_id": session_id,
                            "trigger": scrubbed_text[:200],
                        }
                    )
                else:
                    await websocket.send_json(
                        {
                            "sender": "SYSTEM",
                            "content": "Your request is in the counselor queue. A campus counselor will join your session momentarily.",
                        }
                    )
                await manager.send_to_role(session_id, "counselor", {"sender": "STUDENT", "content": scrubbed_text})

            elif chat_session.status in [SessionStatus.LIVE_COUNSELOR, SessionStatus.CRITICAL_SOS]:
                if chat_session.status != SessionStatus.CRITICAL_SOS:
                    suicide_detected = any(
                        re.search(pat, scrubbed_text, re.IGNORECASE)
                        for pat in [
                            r"\bkill\s+(?:my\s*)?s[le]{2,4}f\b",
                            r"\bkill\s+me\b",
                            r"\bend\s+(?:my\s*)?life\b",
                            r"\bsuicid[a-z]*\b",
                            r"\bwant\s+to\s+die\b",
                            r"\bhang\s+(?:my\s*)?s[le]{2,4}f\b",
                            r"\bbetter\s+off\s+dead\b",
                        ]
                    )
                    if suicide_detected:
                        chat_session.status = SessionStatus.CRITICAL_SOS
                        chat_session.escalation_msg_id = new_msg.id
                        chat_session.escalated_at = datetime.now(timezone.utc)
                        db.commit()
                        await websocket.send_json(
                            {
                                "sender": "SYSTEM",
                                "event": "CRITICAL_SOS_TRIGGERED",
                                "content": "Emergency support has been alerted. Your counselor is live in this chat.",
                            }
                        )
                        sos_payload = {
                            "event": "CRITICAL_SOS_TRIGGERED",
                            "session_id": session_id,
                            "trigger": scrubbed_text[:200],
                            "message": "EMERGENCY: Student indicated imminent self-harm/suicide risk. Immediate dispatch required!",
                        }
                        await manager.broadcast_to_counselors(sos_payload)

                sent = await manager.send_to_role(session_id, "counselor", {"sender": "STUDENT", "content": scrubbed_text})
                if not sent:
                    logger.info(f"Student message in session {session_id} saved to DB (counselor socket inactive).")

    except WebSocketDisconnect:
        manager.disconnect(session_id, "student", websocket)
    except Exception as e:
        logger.exception(f"Unhandled error in student websocket for session {session_id}: {e}")
        manager.disconnect(session_id, "student", websocket)


# --- Tier 2: Counselor Portal ---
@app.websocket("/ws/counselor/{session_id}")
async def counselor_chat_endpoint(websocket: WebSocket, session_id: int, db: Session = Depends(get_db)):
    if session_id <= 0:
        await websocket.accept()
        await websocket.send_json({"event": "ACCESS_DENIED", "error": "INVALID_SESSION", "detail": "Invalid session ID."})
        await websocket.close(code=1008)
        return

    counselor = authenticate_websocket(websocket, db, expected_role="counselor")
    if not counselor:
        await websocket.accept()
        await websocket.send_json(
            {
                "event": "ACCESS_DENIED",
                "error": "UNAUTHORIZED",
                "detail": "Authorized counselor authentication is required.",
            }
        )
        await websocket.close(code=1008)
        return

    chat_session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if not chat_session:
        await websocket.accept()
        await websocket.send_json(
            {
                "event": "ACCESS_DENIED",
                "error": "SESSION_NOT_FOUND",
                "detail": f"Session #{session_id} does not exist in the database.",
            }
        )
        await websocket.close(code=1008)
        return

    if chat_session.status == SessionStatus.LIVE_BOT:
        await websocket.accept()
        await websocket.send_json(
            {
                "event": "ACCESS_DENIED",
                "error": "UNAUTHORIZED_ACCESS",
                "detail": f"Access Denied: Session #{session_id} is in confidential AI companion mode (Tier 1). Counselors cannot join unescalated student chats.",
            }
        )
        await websocket.close(code=1008)
        return

    if (
        chat_session.status == SessionStatus.LIVE_COUNSELOR
        and chat_session.counselor_id is not None
        and chat_session.counselor_id != counselor.id
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "event": "ACCESS_DENIED",
                "error": "SESSION_ASSIGNED",
                "detail": f"Access Denied: Session #{session_id} is assigned to another counselor.",
            }
        )
        await websocket.close(code=1008)
        return

    await manager.connect(websocket, session_id, "counselor")

    if chat_session.status == SessionStatus.AWAITING_COUNSELOR:
        chat_session.status = SessionStatus.LIVE_COUNSELOR
        chat_session.counselor_id = counselor.id
        db.commit()
        await manager.broadcast_to_counselors(
            {
                "event": "SESSION_CLAIMED",
                "session_id": session_id,
                "counselor_id": counselor.id,
            }
        )
        await manager.send_to_role(
            session_id,
            "student",
            {
                "sender": "SYSTEM",
                "content": "A licensed campus counselor has joined the session.",
            },
        )
    elif chat_session.status == SessionStatus.LIVE_COUNSELOR and chat_session.counselor_id is None:
        chat_session.counselor_id = counselor.id
        db.commit()
    elif chat_session.status == SessionStatus.CRITICAL_SOS:
        if not chat_session.counselor_id:
            chat_session.counselor_id = counselor.id
            db.commit()
        await websocket.send_json(
            {
                "event": "SESSION_STATE",
                "status": "CRITICAL_SOS",
                "session_id": session_id,
                "message": "Session is in CRITICAL SOS status.",
            }
        )
        await manager.send_to_role(
            session_id,
            "student",
            {
                "sender": "SYSTEM",
                "content": "A licensed campus counselor is actively connected to support you.",
            },
        )

    try:
        while True:
            data = await websocket.receive_text()
            if not data or not data.strip():
                continue

            allowed, _ = rate_limiter.check(f"ws_counselor:{counselor.id}:{session_id}", max_requests=30, window_seconds=10)
            if not allowed:
                continue

            if len(data) > MAX_WS_MESSAGE_CHARS:
                data = data[:MAX_WS_MESSAGE_CHARS]

            db.refresh(chat_session)

            if chat_session.status in [SessionStatus.LIVE_COUNSELOR, SessionStatus.CRITICAL_SOS]:
                new_msg = Message(session_id=session_id, sender_type=SenderType.COUNSELOR, content=data)
                db.add(new_msg)
                db.commit()
                sent = await manager.send_to_role(session_id, "student", {"sender": "COUNSELOR", "content": data})
                if not sent:
                    await websocket.send_json(
                        {
                            "event": "STUDENT_OFFLINE",
                            "detail": "Student is currently reconnecting. Your message has been saved in the transcript.",
                        }
                    )

    except WebSocketDisconnect:
        manager.disconnect(session_id, "counselor", websocket)
    except Exception as e:
        logger.exception(f"Unhandled error in counselor websocket for session {session_id}: {e}")
        manager.disconnect(session_id, "counselor", websocket)


# Register Sub-Routers
app.include_router(auth_router)
app.include_router(hitl_router)
app.include_router(session_router)

# Mount Dashboard Frontend (strictly isolated to hitl_dashboard/)
if os.path.exists("hitl_dashboard"):
    app.mount("/", StaticFiles(directory="hitl_dashboard", html=True), name="dashboard")
