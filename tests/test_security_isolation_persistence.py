from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_access_token, get_password_hash
from app.database import Base, get_db
from app.main import app
from app.models import Customer, DailyExpense, Order, User
from app.services.firestore_sync import restore_from_firestore


def _setup_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    return client, TestingSessionLocal


def _seed_two_users(SessionLocal):
    with SessionLocal() as db:
        gokul = User(
            id="u-gokul",
            username="gokul",
            email="gokul20001116@gmail.com",
            full_name="Gokul",
            role="SUPER_ADMIN",
            permissions={"can_view_profits": True, "can_manage_workshops": True},
            password_hash=get_password_hash("Pass@123"),
            is_active=True,
        )
        other = User(
            id="u-other",
            username="alice",
            email="alice@veomalabs.com",
            full_name="Alice",
            role="SUB_ADMIN",
            permissions={"can_view_profits": True, "can_manage_workshops": True},
            password_hash=get_password_hash("Pass@123"),
            is_active=True,
        )
        db.add_all([gokul, other])
        db.commit()

    gokul_token = create_access_token({"sub": "gokul", "role": "SUPER_ADMIN", "id": "u-gokul"})
    other_token = create_access_token({"sub": "alice", "role": "SUB_ADMIN", "id": "u-other"})
    return {"Authorization": f"Bearer {gokul_token}"}, {"Authorization": f"Bearer {other_token}"}


def test_previously_public_endpoints_require_jwt():
    client, _ = _setup_client()
    try:
        assert client.get("/api/expenses/categories").status_code == 401
        assert client.get("/api/settings").status_code == 401
        assert client.post("/api/orders/suggest-price", json={"production_items": []}).status_code == 401
        assert client.get("/api/health").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_user_based_data_separation():
    client, SessionLocal = _setup_client()
    try:
        gokul_hdr, alice_hdr = _seed_two_users(SessionLocal)

        # Gokul creates an expense and an order
        exp_res = client.post(
            "/api/expenses",
            headers=gokul_hdr,
            json={
                "category": "Tea",
                "description": "Gokul team tea",
                "amount": "120.00",
                "payment_method": "UPI",
                "paid_by": "Gokul",
            },
        )
        assert exp_res.status_code == 200
        gokul_exp_id = exp_res.json()["id"]

        ord_res = client.post(
            "/api/orders",
            headers=gokul_hdr,
            json={
                "customer_name": "Gokul Client",
                "customer_phone": "9999900001",
                "model_name": "Gokul Bracket",
                "quantity": 1,
                "agreed_selling_price": "1500.00",
                "production_items": [
                    {"material_type": "PLA", "model_weight_grams": "100.00", "wastage_percentage": "10.00"}
                ],
            },
        )
        assert ord_res.status_code == 200
        gokul_order_id = ord_res.json()["id"]

        # Alice creates her own expense
        alice_exp_res = client.post(
            "/api/expenses",
            headers=alice_hdr,
            json={
                "category": "Travel",
                "description": "Alice cab",
                "amount": "300.00",
                "payment_method": "UPI",
                "paid_by": "Alice",
            },
        )
        assert alice_exp_res.status_code == 200

        # Gokul only sees Gokul's records
        gokul_exps = client.get("/api/expenses", headers=gokul_hdr).json()
        assert len(gokul_exps) == 1
        assert gokul_exps[0]["id"] == gokul_exp_id

        gokul_orders = client.get("/api/orders", headers=gokul_hdr).json()
        assert len(gokul_orders) == 1
        assert gokul_orders[0]["id"] == gokul_order_id

        # Alice only sees Alice's expense and zero orders
        alice_exps = client.get("/api/expenses", headers=alice_hdr).json()
        assert len(alice_exps) == 1
        assert alice_exps[0]["description"] == "Alice cab"

        alice_orders = client.get("/api/orders", headers=alice_hdr).json()
        assert len(alice_orders) == 0

        # Alice cannot fetch Gokul's order by ID
        assert client.get(f"/api/orders/{gokul_order_id}", headers=alice_hdr).status_code == 404

        # Dashboard summary is also isolated per user
        gokul_dash = client.get("/api/reports/dashboard?filter_type=THIS_MONTH", headers=gokul_hdr).json()
        alice_dash = client.get("/api/reports/dashboard?filter_type=THIS_MONTH", headers=alice_hdr).json()
        assert Decimal(str(gokul_dash["total_revenue"])) == Decimal("1500.00")
        assert Decimal(str(gokul_dash["general_expenses"])) == Decimal("120.00")
        assert Decimal(str(alice_dash["total_revenue"])) == Decimal("0.00")
        assert Decimal(str(alice_dash["general_expenses"])) == Decimal("300.00")
    finally:
        app.dependency_overrides.clear()


def test_direct_delete_own_records_and_block_others():
    client, SessionLocal = _setup_client()
    try:
        gokul_hdr, alice_hdr = _seed_two_users(SessionLocal)

        # Alice creates an expense
        exp_res = client.post(
            "/api/expenses",
            headers=alice_hdr,
            json={
                "category": "Tea",
                "description": "Wrong entry",
                "amount": "50.00",
                "payment_method": "CASH",
                "paid_by": "Alice",
            },
        )
        assert exp_res.status_code == 200
        exp_id = exp_res.json()["id"]

        # Gokul cannot delete Alice's expense
        assert client.delete(f"/api/expenses/{exp_id}", headers=gokul_hdr).status_code == 404

        # Alice can delete her own expense directly without approval
        del_ok = client.delete(f"/api/expenses/{exp_id}", headers=alice_hdr)
        assert del_ok.status_code == 200
        assert len(client.get("/api/expenses", headers=alice_hdr).json()) == 0
    finally:
        app.dependency_overrides.clear()


def test_restore_from_firestore_hydrates_empty_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    fake_collections = {
        "users": [
            {
                "id": "u-gokul",
                "username": "gokul",
                "email": "gokul20001116@gmail.com",
                "full_name": "Gokul",
                "role": "SUPER_ADMIN",
                "permissions": {"can_view_profits": True},
                "is_active": True,
                "created_at": datetime(2026, 12, 13, 10, 0, 0),
            }
        ],
        "customers": [
            {
                "id": "c-1",
                "customer_code": "CUST-0001",
                "name": "Test Client",
                "phone": "9876543210",
                "customer_type": "INDIVIDUAL",
                "created_by": "u-gokul",
                "created_at": datetime(2026, 12, 13, 10, 5, 0),
                "updated_at": datetime(2026, 12, 13, 10, 5, 0),
            }
        ],
        "daily_expenses": [
            {
                "id": "e-1",
                "expense_code": "EXP-2026-0001",
                "expense_date": datetime(2026, 12, 13, 11, 0, 0),
                "category": "Tea",
                "description": "Persisted tea expense",
                "amount": 150.0,
                "payment_method": "UPI",
                "paid_by": "Gokul",
                "is_archived": False,
                "created_by": "u-gokul",
                "created_at": datetime(2026, 12, 13, 11, 0, 0),
            }
        ],
    }

    def fake_collection(name):
        col = MagicMock()
        docs = []
        for item in fake_collections.get(name, []):
            doc = MagicMock()
            doc.to_dict.return_value = item
            docs.append(doc)
        col.stream.return_value = docs
        return col

    fake_client = MagicMock()
    fake_client.collection.side_effect = fake_collection

    with patch("app.services.firestore_sync.get_firestore_client", return_value=fake_client):
        with SessionLocal() as db:
            restored_count = restore_from_firestore(db, Base)
            assert restored_count == 3

            gokul = db.query(User).filter(User.email == "gokul20001116@gmail.com").first()
            assert gokul is not None
            assert gokul.id == "u-gokul"

            cust = db.query(Customer).filter(Customer.id == "c-1").first()
            assert cust is not None
            assert cust.created_by == "u-gokul"

            exp = db.query(DailyExpense).filter(DailyExpense.id == "e-1").first()
            assert exp is not None
            assert exp.amount == Decimal("150.0")
            assert exp.created_by == "u-gokul"
