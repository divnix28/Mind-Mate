import os
import re
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from .database import get_db
from .models import Student, Counselor
from .security import (
    clear_auth_cookie,
    create_access_token,
    get_client_ip,
    get_current_principal,
    hash_password,
    password_needs_rehash,
    rate_limiter,
    set_auth_cookie,
    verify_dummy_password,
    verify_password,
)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication & Profiles"])

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_REGEX = re.compile(r"^\+?[0-9][0-9\-\s()]{6,19}$")
REG_NO_REGEX = re.compile(r"^[A-Za-z0-9\-/]{4,30}$")


# Strict Schemas (extra="forbid" blocks mass-assignment / role-escalation fields)
class StudentRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=100)
    reg_no: str = Field(..., min_length=4, max_length=30)
    email: str = Field(..., min_length=5, max_length=120)
    phone: str = Field(..., min_length=7, max_length=20)
    block: str = Field(..., min_length=1, max_length=40)
    room: str = Field(..., min_length=1, max_length=20)
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not EMAIL_REGEX.match(cleaned):
            raise ValueError("Invalid email address format.")
        return cleaned

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        cleaned = v.strip()
        if not PHONE_REGEX.match(cleaned):
            raise ValueError("Invalid phone number format.")
        return cleaned

    @field_validator("reg_no")
    @classmethod
    def validate_reg_no(cls, v: str) -> str:
        cleaned = v.strip().upper()
        if not REG_NO_REGEX.match(cleaned):
            raise ValueError("Invalid registration number format.")
        return cleaned


class StudentLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=5, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)


class CounselorLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


def _demo_endpoints_enabled() -> bool:
    return os.environ.get("ENABLE_DEMO_ENDPOINTS", "false").strip().lower() == "true"


def _demo_login_enabled() -> bool:
    return os.environ.get("ENABLE_DEMO_LOGIN", "false").strip().lower() == "true"


# 1. Student Registration (always creates lowest-privilege Student account)
@router.post("/student/register", status_code=status.HTTP_201_CREATED)
def register_student(
    req: StudentRegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    rate_limiter.enforce(f"student_register:ip:{client_ip}", max_requests=5, window_seconds=60)

    existing_reg = db.query(Student).filter(Student.reg_no == req.reg_no).first()
    existing_email = db.query(Student).filter(Student.email == req.email).first()
    if existing_reg or existing_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An account with this registration number or email already exists.",
        )

    new_student = Student(
        name=req.name.strip(),
        reg_no=req.reg_no,
        email=req.email,
        phone=req.phone,
        block=req.block.strip(),
        room=req.room.strip(),
        password_hash=hash_password(req.password),
    )
    db.add(new_student)
    db.commit()
    db.refresh(new_student)

    token = create_access_token(user_id=new_student.id, role="student")
    set_auth_cookie(response, token, request)

    return {
        "status": "success",
        "message": "Student account created successfully.",
        "role": "student",
        "access_token": token,
        "token_type": "bearer",
        "student": {
            "id": new_student.id,
            "name": new_student.name,
            "reg_no": new_student.reg_no,
            "email": new_student.email,
            "block": new_student.block,
            "room": new_student.room,
        },
    }


# 2. Student Login (Email + Password, rate-limited)
@router.post("/student/login")
def login_student(
    req: StudentLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    email_clean = req.email.strip().lower()

    rate_limiter.enforce(f"student_login:ip:{client_ip}", max_requests=10, window_seconds=60)
    rate_limiter.enforce(f"student_login:acct_ip:{email_clean}:{client_ip}", max_requests=5, window_seconds=60)
    rate_limiter.enforce(f"student_login:acct:{email_clean}", max_requests=15, window_seconds=300)

    student = db.query(Student).filter(Student.email == email_clean).first()
    if not student:
        verify_dummy_password(req.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if not verify_password(req.password, student.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    # Upgrade legacy unsalted SHA-256 hash transparently on valid login
    if password_needs_rehash(student.password_hash):
        student.password_hash = hash_password(req.password)
        db.commit()

    token = create_access_token(user_id=student.id, role="student")
    set_auth_cookie(response, token, request)

    return {
        "status": "success",
        "message": f"Welcome back, {student.name}!",
        "role": "student",
        "access_token": token,
        "token_type": "bearer",
        "student": {
            "id": student.id,
            "name": student.name,
            "reg_no": student.reg_no,
            "email": student.email,
            "block": student.block,
            "room": student.room,
        },
    }


# 3. Counselor Login (Employee ID + Password, rate-limited)
@router.post("/counselor/login")
def login_counselor(
    req: CounselorLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    emp_id_clean = req.employee_id.strip()

    rate_limiter.enforce(f"counselor_login:ip:{client_ip}", max_requests=8, window_seconds=60)
    rate_limiter.enforce(f"counselor_login:acct_ip:{emp_id_clean}:{client_ip}", max_requests=5, window_seconds=60)
    rate_limiter.enforce(f"counselor_login:acct:{emp_id_clean}", max_requests=15, window_seconds=300)

    counselor = db.query(Counselor).filter(Counselor.employee_id == emp_id_clean).first()
    if not counselor:
        verify_dummy_password(req.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Counselor ID or password.",
        )

    if not verify_password(req.password, counselor.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Counselor ID or password.",
        )

    if password_needs_rehash(counselor.password_hash):
        counselor.password_hash = hash_password(req.password)
        db.commit()

    token = create_access_token(user_id=counselor.id, role="counselor")
    set_auth_cookie(response, token, request)

    return {
        "status": "success",
        "message": f"Welcome, {counselor.name or counselor.employee_id}!",
        "role": "counselor",
        "access_token": token,
        "token_type": "bearer",
        "counselor": {
            "id": counselor.id,
            "employee_id": counselor.employee_id,
            "name": counselor.name or counselor.employee_id,
        },
    }


# 4. Logout (clears HttpOnly auth cookie)
@router.post("/logout")
def logout(response: Response):
    clear_auth_cookie(response)
    return {"status": "success", "message": "Signed out successfully."}


# 5. Current authenticated principal
@router.get("/me")
def get_me(principal: dict = Depends(get_current_principal), db: Session = Depends(get_db)):
    if principal["role"] == "student":
        student = db.query(Student).filter(Student.id == principal["user_id"]).first()
        if not student:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account not found.")
        return {
            "role": "student",
            "user": {
                "id": student.id,
                "name": student.name,
                "reg_no": student.reg_no,
                "email": student.email,
                "block": student.block,
                "room": student.room,
            },
        }

    counselor = db.query(Counselor).filter(Counselor.id == principal["user_id"]).first()
    if not counselor:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account not found.")
    return {
        "role": "counselor",
        "user": {
            "id": counselor.id,
            "employee_id": counselor.employee_id,
            "name": counselor.name or counselor.employee_id,
        },
    }


# 6. Opt-in 1-Click Demo Login (Disabled by default; no passwords exposed to frontend)
@router.post("/demo-login/{role}")
def demo_login(
    role: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    if not _demo_login_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")

    client_ip = get_client_ip(request)
    rate_limiter.enforce(f"demo_login:ip:{client_ip}", max_requests=10, window_seconds=60)

    if role == "student":
        demo_email = os.environ.get("DEMO_STUDENT_EMAIL", "divyanshu@campus.edu").strip().lower()
        student = db.query(Student).filter(Student.email == demo_email).first()
        if not student:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Demo student account not found.")
        token = create_access_token(user_id=student.id, role="student")
        set_auth_cookie(response, token, request)
        return {
            "status": "success",
            "message": f"Welcome back, {student.name}!",
            "role": "student",
            "access_token": token,
            "token_type": "bearer",
            "student": {
                "id": student.id,
                "name": student.name,
                "reg_no": student.reg_no,
                "email": student.email,
                "block": student.block,
                "room": student.room,
            },
        }

    if role == "counselor":
        demo_emp_id = os.environ.get("DEMO_COUNSELOR_ID", "counselor_vkt").strip()
        counselor = db.query(Counselor).filter(Counselor.employee_id == demo_emp_id).first()
        if not counselor:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Demo counselor account not found.")
        token = create_access_token(user_id=counselor.id, role="counselor")
        set_auth_cookie(response, token, request)
        return {
            "status": "success",
            "message": f"Welcome, {counselor.name or counselor.employee_id}!",
            "role": "counselor",
            "access_token": token,
            "token_type": "bearer",
            "counselor": {
                "id": counselor.id,
                "employee_id": counselor.employee_id,
                "name": counselor.name or counselor.employee_id,
            },
        }

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")


# 7. Demo Student List (Disabled by default; no PII exposed even when enabled)
@router.get("/students/demo")
def get_demo_students(db: Session = Depends(get_db)):
    if not _demo_endpoints_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    students = db.query(Student).limit(10).all()
    return [
        {
            "id": s.id,
            "name": s.name,
            "reg_no": s.reg_no,
        }
        for s in students
    ]


# 7. Demo Counselor List (Disabled by default)
@router.get("/counselors/demo")
def get_demo_counselors(db: Session = Depends(get_db)):
    if not _demo_endpoints_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    counselors = db.query(Counselor).all()
    return [
        {
            "id": c.id,
            "employee_id": c.employee_id,
            "name": c.name or c.employee_id,
        }
        for c in counselors
    ]
