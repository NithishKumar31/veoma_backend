from unittest.mock import patch
import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.database import Base, get_db
from app.models import User
from app.auth import get_password_hash


@pytest.fixture(autouse=True)
def disable_live_firestore_sync():
    with patch("app.services.firestore_sync._has_service_account", return_value=False):
        yield


def _setup_test_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app), TestingSessionLocal


def test_firebase_login_existing_active_user():
    client, SessionLocal = _setup_test_client()
    try:
        with SessionLocal() as db:
            db.add(User(
                username="surya",
                email="surya@veomalabs.com",
                full_name="Surya",
                role="SUB_ADMIN",
                permissions={},
                password_hash=get_password_hash("Secret123!"),
                is_active=True,
            ))
            db.commit()

        mock_claims = {
            "uid": "firebase-uid-123",
            "email": "Surya@VeomaLabs.com",
            "name": "Surya",
            "firebase": {"sign_in_provider": "google.com"},
        }
        with patch("app.routers.auth.verify_firebase_id_token", return_value=mock_claims):
            res = client.post("/api/auth/firebase", json={"id_token": "fake-firebase-token"})

        assert res.status_code == 200
        body = res.json()
        assert body["token_type"] == "bearer"
        assert body["user"]["username"] == "surya"
        assert body["user"]["role"] == "SUB_ADMIN"

        me_res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
        assert me_res.status_code == 200
        assert me_res.json()["email"] == "surya@veomalabs.com"
    finally:
        app.dependency_overrides.clear()


def test_firebase_login_only_gokul_is_super_admin():
    client, _ = _setup_test_client()
    try:
        mock_claims = {
            "uid": "firebase-uid-gokul",
            "email": "gokul20001116@gmail.com",
            "name": "Gokul",
            "firebase": {"sign_in_provider": "google.com"},
        }
        with patch("app.routers.auth.verify_firebase_id_token", return_value=mock_claims):
            res = client.post("/api/auth/firebase", json={"id_token": "fake-token"})

        assert res.status_code == 200
        body = res.json()
        assert body["user"]["email"] == "gokul20001116@gmail.com"
        assert body["user"]["role"] == "SUPER_ADMIN"
    finally:
        app.dependency_overrides.clear()


def test_firebase_login_unknown_user_rejected_by_default():
    client, _ = _setup_test_client()
    try:
        mock_claims = {
            "uid": "firebase-uid-456",
            "email": "stranger@example.com",
            "firebase": {"sign_in_provider": "password"},
        }
        with patch("app.routers.auth.verify_firebase_id_token", return_value=mock_claims), \
             patch("app.routers.auth.FIREBASE_AUTO_CREATE_USER", False):
            res = client.post("/api/auth/firebase", json={"id_token": "fake-token"})

        assert res.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_firebase_login_auto_creates_user_when_enabled():
    client, _ = _setup_test_client()
    try:
        mock_claims = {
            "uid": "firebase-uid-789",
            "email": "newmember@veomalabs.com",
            "name": "New Member",
            "firebase": {"sign_in_provider": "google.com"},
        }
        with patch("app.routers.auth.verify_firebase_id_token", return_value=mock_claims), \
             patch("app.routers.auth.FIREBASE_AUTO_CREATE_USER", True):
            res = client.post("/api/auth/firebase", json={"id_token": "fake-token"})

        assert res.status_code == 200
        body = res.json()
        assert body["user"]["email"] == "newmember@veomalabs.com"
        assert body["user"]["role"] == "SUB_ADMIN"
    finally:
        app.dependency_overrides.clear()


def test_firebase_login_inactive_user_rejected():
    client, SessionLocal = _setup_test_client()
    try:
        with SessionLocal() as db:
            db.add(User(
                username="disabled_user",
                email="disabled@veomalabs.com",
                full_name="Disabled",
                role="SUB_ADMIN",
                permissions={},
                password_hash=get_password_hash("Secret123!"),
                is_active=False,
            ))
            db.commit()

        mock_claims = {
            "uid": "firebase-uid-000",
            "email": "disabled@veomalabs.com",
            "firebase": {"sign_in_provider": "password"},
        }
        with patch("app.routers.auth.verify_firebase_id_token", return_value=mock_claims):
            res = client.post("/api/auth/firebase", json={"id_token": "fake-token"})

        assert res.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_firebase_login_invalid_token_returns_401():
    client, _ = _setup_test_client()
    try:
        with patch(
            "app.routers.auth.verify_firebase_id_token",
            side_effect=HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Firebase ID token."),
        ):
            res = client.post("/api/auth/firebase", json={"id_token": "bad-token"})

        assert res.status_code == 401
    finally:
        app.dependency_overrides.clear()
