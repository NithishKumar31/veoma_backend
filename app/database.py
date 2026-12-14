from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.engine import Engine
from .config import DATABASE_URL

# Configure engine with connect_args for SQLite WAL mode and foreign key enforcement
connect_args = {}
if "sqlite" in DATABASE_URL:
    connect_args = {"check_same_thread": False}

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True
)

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if "sqlite" in DATABASE_URL:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def ensure_schema_columns():
    """Add missing ownership columns to existing databases without destructive migrations."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    target_tables = [
        "customers",
        "printers",
        "inventory_items",
        "employees",
        "recurring_expenses",
        "workshops",
    ]
    with engine.begin() as conn:
        for table in target_tables:
            if table not in existing_tables:
                continue
            cols = {c["name"] for c in inspector.get_columns(table)}
            if "created_by" not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN created_by VARCHAR(36)"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
