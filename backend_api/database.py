import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

# SQLite database file defaults to the root directory; override via DATABASE_URL env var
SQLALCHEMY_DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./mind_mate.db")

connect_args = {"check_same_thread": False} if SQLALCHEMY_DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args=connect_args)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

# Dependency to inject the DB session into our routes
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()