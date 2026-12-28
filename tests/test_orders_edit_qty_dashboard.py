from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import create_access_token, get_password_hash
from app.database import Base, get_db
from app.main import app
from app.models import User


def _setup():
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
    with TestingSessionLocal() as db:
        db.add(
            User(
                id="u-gokul",
                username="gokul",
                email="gokul20001116@gmail.com",
                full_name="Gokul",
                role="SUPER_ADMIN",
                permissions={"can_view_profits": True, "can_manage_workshops": True},
                password_hash=get_password_hash("Pass@123"),
                is_active=True,
            )
        )
        db.commit()

    token = create_access_token({"sub": "gokul", "role": "SUPER_ADMIN", "id": "u-gokul"})
    return TestClient(app), {"Authorization": f"Bearer {token}"}


def test_quantity_scaling_and_order_edit_and_dashboard_breakdowns():
    with patch("app.services.firestore_sync._has_service_account", return_value=False):
        client, hdr = _setup()
        try:
            # 1. Price suggestion scales by quantity (PLA 100g + 10% = 110g * Rs.2 = Rs.220 per unit -> qty 3 = Rs.660)
            sugg_1 = client.post(
                "/api/orders/suggest-price",
                headers=hdr,
                json={
                    "quantity": 1,
                    "production_items": [
                        {"material_type": "PLA", "model_weight_grams": "100.00", "wastage_percentage": "10.00"}
                    ],
                },
            )
            assert sugg_1.status_code == 200
            assert Decimal(str(sugg_1.json()["base_production_cost"])) == Decimal("220.00")

            sugg_3 = client.post(
                "/api/orders/suggest-price",
                headers=hdr,
                json={
                    "quantity": 3,
                    "production_items": [
                        {"material_type": "PLA", "model_weight_grams": "100.00", "wastage_percentage": "10.00"}
                    ],
                },
            )
            assert sugg_3.status_code == 200
            assert Decimal(str(sugg_3.json()["base_production_cost"])) == Decimal("660.00")

            # 2. Create order with quantity=2 -> base_production_cost = 440.00
            ord_res = client.post(
                "/api/orders",
                headers=hdr,
                json={
                    "customer_name": "Client A",
                    "customer_phone": "9999900001",
                    "model_name": "Gear",
                    "quantity": 2,
                    "agreed_selling_price": "1000.00",
                    "gst_applicable": True,
                    "place_of_supply": "Tamil Nadu",
                    "gst_rate": "18.00",
                    "production_items": [
                        {"material_type": "PLA", "model_weight_grams": "100.00", "wastage_percentage": "10.00"}
                    ],
                },
            )
            assert ord_res.status_code == 200
            ord_data = ord_res.json()
            assert ord_data["quantity"] == 2
            assert Decimal(str(ord_data["base_production_cost"])) == Decimal("440.00")

            # 3. Edit the order (quantity=3, agreed_selling_price=1500.00, model_name="Gear V2")
            edit_res = client.put(
                f"/api/orders/{ord_data['id']}",
                headers=hdr,
                json={
                    "model_name": "Gear V2",
                    "quantity": 3,
                    "agreed_selling_price": "1500.00",
                },
            )
            assert edit_res.status_code == 200
            edited = edit_res.json()
            assert edited["model_name"] == "Gear V2"
            assert edited["quantity"] == 3
            assert Decimal(str(edited["base_production_cost"])) == Decimal("660.00")
            assert Decimal(str(edited["agreed_selling_price"])) == Decimal("1500.00")

            # 4. Dashboard summary includes breakdowns and excludes cancelled orders
            dash = client.get("/api/reports/dashboard?filter_type=THIS_MONTH", headers=hdr).json()
            assert Decimal(str(dash["total_revenue"])) == Decimal("1500.00")
            assert Decimal(str(dash["revenue_breakdown"]["orders"])) == Decimal("1500.00")
            assert Decimal(str(dash["revenue_breakdown"]["workshops"])) == Decimal("0.00")
            assert Decimal(str(dash["expenses_breakdown"]["order_direct_costs"])) == Decimal("660.00")
            assert Decimal(str(dash["gross_contribution_breakdown"]["orders"])) == Decimal("840.00")
            assert dash["orders_breakdown"]["total"] == 1
            assert Decimal(str(dash["gst_breakdown"]["cgst"])) == Decimal("135.00")
            assert Decimal(str(dash["gst_breakdown"]["sgst"])) == Decimal("135.00")
        finally:
            app.dependency_overrides.clear()


def test_docs_disabled_and_all_data_endpoints_require_auth():
    with patch("app.services.firestore_sync._has_service_account", return_value=False):
        client, _ = _setup()
        try:
            # Public docs & schema must be disabled by default
            assert client.get("/docs").status_code == 404
            assert client.get("/redoc").status_code == 404
            assert client.get("/openapi.json").status_code == 404

            # Security headers present on responses
            health = client.get("/api/health")
            assert health.status_code == 200
            assert health.headers.get("x-content-type-options") == "nosniff"
            assert health.headers.get("x-frame-options") == "DENY"
            assert health.headers.get("cache-control") == "no-store"

            # All data endpoints require JWT
            for path in [
                "/api/orders",
                "/api/expenses",
                "/api/expenses/categories",
                "/api/customers",
                "/api/workshops",
                "/api/inventory",
                "/api/printers",
                "/api/settings",
                "/api/reports/dashboard",
                "/api/users",
                "/api/audit",
                "/api/gst/sales-register",
                "/api/backup",
            ]:
                assert client.get(path).status_code == 401, f"Expected 401 for {path}"
        finally:
            app.dependency_overrides.clear()
