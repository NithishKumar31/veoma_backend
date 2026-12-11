from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import User, Customer, DailyExpense
from app.services.firestore_sync import (
    serialize_model,
    register_firestore_sync,
    backfill_all_to_firestore,
)


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    register_firestore_sync()
    return SessionLocal


def test_serialize_excludes_images_pdfs_and_password_hash():
    user = User(
        id="u-1",
        username="surya",
        email="surya@veomalabs.com",
        full_name="Surya",
        role="SUPER_ADMIN",
        permissions={"orders": True},
        password_hash="secret_hash",
    )
    col, doc_id, data = serialize_model(user)
    assert col == "users"
    assert doc_id == "u-1"
    assert "password_hash" not in data
    assert data["email"] == "surya@veomalabs.com"

    expense = DailyExpense(
        id="exp-1",
        expense_code="EXP-001",
        expense_date=date(2026, 12, 11),
        category="Filament",
        description="PLA spool",
        amount=Decimal("450.50"),
        payment_method="UPI",
        receipt_url="/uploads/receipt.pdf",
    )
    col, doc_id, exp_data = serialize_model(expense)
    assert col == "daily_expenses"
    assert doc_id == "exp-1"
    assert "receipt_url" not in exp_data
    assert exp_data["amount"] == 450.50
    assert exp_data["expense_date"] == "2026-12-11"


def test_session_commit_syncs_and_rollback_skips():
    SessionLocal = _make_session()
    mock_client = MagicMock()
    mock_batch = MagicMock()
    mock_client.batch.return_value = mock_batch

    with patch("app.services.firestore_sync._has_service_account", return_value=True), \
         patch("app.services.firestore_sync.get_firestore_client", return_value=mock_client):
        # Rollback should NOT call Firestore
        with SessionLocal() as db:
            db.add(Customer(
                id="c-skip",
                customer_code="CUST-000",
                name="Rolled Back",
                phone="9999999999",
            ))
            db.flush()
            db.rollback()
        assert mock_batch.commit.call_count == 0

        # Commit should sync insert & delete
        with SessionLocal() as db:
            cust = Customer(
                id="c-1",
                customer_code="CUST-001",
                name="Veoma Client",
                phone="9876543210",
            )
            db.add(cust)
            db.commit()
            assert mock_batch.set.call_count == 1
            assert mock_batch.commit.call_count == 1

            db.delete(cust)
            db.commit()
            assert mock_batch.delete.call_count == 1
            assert mock_batch.commit.call_count == 2


def test_backfill_all_to_firestore():
    SessionLocal = _make_session()
    mock_client = MagicMock()
    mock_batch = MagicMock()
    mock_client.batch.return_value = mock_batch

    with patch("app.services.firestore_sync._has_service_account", return_value=False):
        with SessionLocal() as db:
            db.add(Customer(
                id="c-existing",
                customer_code="CUST-002",
                name="Existing Customer",
                phone="9123456789",
            ))
            db.commit()

    with patch("app.services.firestore_sync._has_service_account", return_value=True), \
         patch("app.services.firestore_sync.get_firestore_client", return_value=mock_client):
        with SessionLocal() as db:
            count = backfill_all_to_firestore(db, Base)

    assert count == 1
    mock_batch.set.assert_called_once()
    mock_batch.commit.assert_called_once()
