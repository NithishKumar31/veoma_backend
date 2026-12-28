import os
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from .config import UPLOAD_DIR, COMPANY_NAME, COMPANY_TAGLINE, BASE_DIR
from .database import engine, Base, SessionLocal, ensure_schema_columns
from .seed import seed_data
from .services.firestore_sync import (
    register_firestore_sync, backfill_all_to_firestore, restore_from_firestore,
    assign_unowned_records_to_super_admin
)
from .routers import (
    auth, users, customers, orders, inventory, printers,
    expenses, salaries, workshops, gst, reports, settings, audit, backup,
    deletion_requests
)

register_firestore_sync()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Ensure tables & columns exist, restore persisted Firestore data, then seed defaults
    Base.metadata.create_all(bind=engine)
    ensure_schema_columns()
    with SessionLocal() as db:
        try:
            restore_from_firestore(db, Base)
        except Exception as exc:
            print(f"-> Firestore restore skipped/failed: {exc}")
        seed_data(db)
        assign_unowned_records_to_super_admin(db)
        try:
            backfill_all_to_firestore(db, Base)
        except Exception as exc:
            print(f"-> Firestore backfill skipped/failed: {exc}")
    yield
    # Shutdown

ENABLE_API_DOCS = os.getenv("ENABLE_API_DOCS", "false").lower() in ("1", "true", "yes")

app = FastAPI(
    title="Veoma Labs — Business Management System",
    description=f"{COMPANY_NAME} — {COMPANY_TAGLINE}. Complete ERP and Financial Management Application.",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_API_DOCS else None,
    redoc_url="/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_API_DOCS else None,
)

# CORS configuration (restrict to authorized frontend origins)
_default_origins = [
    "https://veoma-finance.web.app",
    "https://veoma-finance.firebaseapp.com",
    "https://veoma-backend.onrender.com",
    "http://localhost:5173",
    "http://localhost:3000",
    "http://localhost:8000",
    "http://localhost:8001",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8001",
]
_extra_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
ALLOWED_ORIGINS = list(dict.fromkeys(_default_origins + _extra_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-store"
    return response

# Static file serving for receipt uploads and model images
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# Include API Routers
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(customers.router)
app.include_router(orders.router)
app.include_router(inventory.router)
app.include_router(printers.router)
app.include_router(expenses.router)
app.include_router(salaries.router)
app.include_router(workshops.router)
app.include_router(gst.router)
app.include_router(reports.router)
app.include_router(settings.router)
app.include_router(audit.router)
app.include_router(backup.router)
app.include_router(deletion_requests.router)

@app.get("/api/health")
def health_check():
    return {
        "status": "healthy",
        "company": COMPANY_NAME,
        "tagline": COMPANY_TAGLINE,
        "app": "Veoma Labs Business Management System"
    }

# Serve Frontend static assets if built
FRONTEND_DIST = BASE_DIR.parent / "frontend" / "dist"
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        # Don't intercept API or upload routes
        if full_path.startswith("api") or full_path.startswith("uploads") or full_path.startswith("docs") or full_path.startswith("openapi.json"):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Not Found")
        file_path = FRONTEND_DIST / full_path
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path)
        return FileResponse(FRONTEND_DIST / "index.html")
