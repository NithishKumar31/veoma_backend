import logging
import os
import secrets
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from firebase_admin import firestore
from sqlalchemy import Date, DateTime, Numeric, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .firebase_auth import _get_firebase_app, _has_service_account

logger = logging.getLogger(__name__)

# Never store password hashes, images, or PDFs/files in Firestore
EXCLUDED_FIELDS = {
    "password_hash",
    "image_url",
    "receipt_url",
    "pdf_url",
    "file_url",
    "image_path",
    "receipt_path",
    "pdf_path",
    "file_path",
}

_PENDING_KEY = "_firestore_pending_ops"
_RESTORING_KEY = "_firestore_restoring"
_warned_no_creds = False


def get_firestore_client():
    """Return a Firestore client if service account credentials are configured, else None."""
    global _warned_no_creds
    if not _has_service_account():
        if not _warned_no_creds:
            logger.warning(
                "Firestore sync skipped: set FIREBASE_CREDENTIALS_JSON or a valid FIREBASE_CREDENTIALS_PATH to enable Firestore."
            )
            _warned_no_creds = True
        return None
    try:
        app = _get_firebase_app()
        return firestore.client(app=app)
    except Exception:
        logger.exception("Failed to initialize Firestore client; skipping Firestore sync.")
        return None


def _serialize_value(value: Any) -> Any:
    """Convert SQLAlchemy column values into Firestore-compatible types."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    return value


def serialize_model(instance: Any) -> Tuple[str, str, Dict[str, Any]]:
    """Return (collection_name, doc_id, data_dict) for a SQLAlchemy model instance."""
    mapper = inspect(instance).mapper
    collection_name = instance.__tablename__

    pk_cols = mapper.primary_key
    doc_id = "_".join(str(getattr(instance, col.name)) for col in pk_cols)

    data: Dict[str, Any] = {}
    for col in mapper.column_attrs:
        name = col.key
        if name in EXCLUDED_FIELDS:
            continue
        val = getattr(instance, name)
        if isinstance(val, (bytes, bytearray, memoryview)):
            continue
        data[name] = _serialize_value(val)

    return collection_name, doc_id, data


def _queue_op(session: Session, op: Tuple[str, str, str, Optional[Dict[str, Any]]]) -> None:
    ops: List[Tuple[str, str, str, Optional[Dict[str, Any]]]] = session.info.setdefault(_PENDING_KEY, [])
    ops.append(op)


def _after_flush(session: Session, flush_context: Any) -> None:
    if session.info.get(_RESTORING_KEY) or not _has_service_account():
        return
    for obj in session.new:
        col, doc_id, data = serialize_model(obj)
        _queue_op(session, ("set", col, doc_id, data))
    for obj in session.dirty:
        if session.is_modified(obj, include_collections=False):
            col, doc_id, data = serialize_model(obj)
            _queue_op(session, ("set", col, doc_id, data))
    for obj in session.deleted:
        col, doc_id, _ = serialize_model(obj)
        _queue_op(session, ("delete", col, doc_id, None))


def _after_commit(session: Session) -> None:
    ops: List[Tuple[str, str, str, Optional[Dict[str, Any]]]] = session.info.pop(_PENDING_KEY, [])
    if not ops:
        return
    client = get_firestore_client()
    if client is None:
        return

    try:
        # Firestore batches support up to 500 operations
        for i in range(0, len(ops), 450):
            batch = client.batch()
            for kind, col, doc_id, data in ops[i:i + 450]:
                ref = client.collection(col).document(doc_id)
                if kind == "delete":
                    batch.delete(ref)
                else:
                    batch.set(ref, data, merge=True)
            batch.commit(timeout=10.0)
    except Exception:
        logger.exception("Failed to sync %d database operation(s) to Firestore.", len(ops))


def _after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)


def register_firestore_sync(session_factory_or_cls=Session) -> None:
    """Attach SQLAlchemy session listeners for automatic Firestore syncing."""
    if not event.contains(session_factory_or_cls, "after_flush", _after_flush):
        event.listen(session_factory_or_cls, "after_flush", _after_flush)
    if not event.contains(session_factory_or_cls, "after_commit", _after_commit):
        event.listen(session_factory_or_cls, "after_commit", _after_commit)
    if not event.contains(session_factory_or_cls, "after_rollback", _after_rollback):
        event.listen(session_factory_or_cls, "after_rollback", _after_rollback)


def backfill_all_to_firestore(db: Session, base_cls: Any) -> int:
    """Sync all existing rows across all mapped tables into Firestore."""
    client = get_firestore_client()
    if client is None:
        return 0

    total = 0
    ops: List[Tuple[str, str, Dict[str, Any]]] = []
    for mapper in base_cls.registry.mappers:
        model_cls = mapper.class_
        for row in db.query(model_cls).all():
            col, doc_id, data = serialize_model(row)
            ops.append((col, doc_id, data))

    for i in range(0, len(ops), 450):
        batch = client.batch()
        for col, doc_id, data in ops[i:i + 450]:
            batch.set(client.collection(col).document(doc_id), data, merge=True)
        batch.commit(timeout=10.0)
        total += len(ops[i:i + 450])

    return total


def _deserialize_value(col_type: Any, value: Any) -> Any:
    """Convert a Firestore document field value back into a SQLAlchemy-compatible Python type."""
    if value is None:
        return None
    if isinstance(col_type, Numeric):
        return Decimal(str(value))
    if isinstance(col_type, DateTime):
        if isinstance(value, datetime):
            return value.replace(tzinfo=None) if value.tzinfo is not None else value
        if isinstance(value, str):
            norm = value.strip()
            if norm.endswith("Z"):
                norm = norm[:-1] + "+00:00"
            return datetime.fromisoformat(norm).replace(tzinfo=None)
    if isinstance(col_type, Date):
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, str):
            return date.fromisoformat(value)
    return value


_USER_FK_FIELDS = {
    "created_by",
    "recorded_by",
    "performed_by",
    "user_id",
    "requested_by",
    "approved_by",
}

_CODE_UNIQUE_FIELDS = {
    "orders": "order_id",
    "daily_expenses": "expense_code",
    "customers": "customer_code",
    "workshops": "workshop_code",
}


_COLLECTION_ALIASES = {
    "daily_expenses": ["daily_expenses", "expenses"],
    "salary_records": ["salary_records", "salaries"],
}


def restore_from_firestore(db: Session, base_cls: Any) -> int:
    """Hydrate missing rows from Firestore into the local database in topological table order."""
    client = get_firestore_client()
    if client is None:
        return 0

    table_to_mapper = {
        mapper.class_.__tablename__: mapper
        for mapper in base_cls.registry.mappers
    }

    restored = 0
    user_id_remap: Dict[str, str] = {}
    email_to_user_id: Dict[str, str] = {}
    db.info[_RESTORING_KEY] = True
    try:
        from ..auth import get_password_hash
        from ..models import User

        for u in db.query(User).all():
            if u.email:
                email_to_user_id[u.email.strip().lower()] = u.id

        for table in base_cls.metadata.sorted_tables:
            mapper = table_to_mapper.get(table.name)
            if mapper is None:
                continue
            model_cls = mapper.class_
            col_map = {attr.key: attr.columns[0] for attr in mapper.column_attrs if attr.columns}

            collection_names = _COLLECTION_ALIASES.get(table.name, [table.name])
            docs = []
            for col_name in collection_names:
                docs.extend(list(client.collection(col_name).stream(timeout=10.0)))
            if not docs:
                continue

            for doc in docs:
                raw = doc.to_dict() or {}
                if "id" not in raw and len(mapper.primary_key) == 1 and mapper.primary_key[0].name == "id":
                    raw["id"] = doc.id
                pk_filter: Dict[str, Any] = {}
                for pk_col in mapper.primary_key:
                    if pk_col.name in raw:
                        pk_filter[pk_col.name] = _deserialize_value(pk_col.type, raw[pk_col.name])
                if not pk_filter or len(pk_filter) != len(mapper.primary_key):
                    continue

                if db.query(model_cls).filter_by(**pk_filter).first() is not None:
                    continue

                kwargs: Dict[str, Any] = {}
                for key, col in col_map.items():
                    if key in raw:
                        val = _deserialize_value(col.type, raw[key])
                        if key in _USER_FK_FIELDS and isinstance(val, str) and val in user_id_remap:
                            val = user_id_remap[val]
                        kwargs[key] = val

                owner_email = (raw.get("owner_email") or "").strip().lower()
                if owner_email and owner_email in email_to_user_id:
                    resolved_uid = email_to_user_id[owner_email]
                    if "created_by" in col_map and not kwargs.get("created_by"):
                        kwargs["created_by"] = resolved_uid
                    if "recorded_by" in col_map and not kwargs.get("recorded_by"):
                        kwargs["recorded_by"] = resolved_uid

                if table.name == "users":
                    email_val = (kwargs.get("email") or "").strip().lower()
                    username_val = (kwargs.get("username") or "").strip()
                    existing_user = None
                    if email_val:
                        existing_user = db.query(User).filter(User.email.ilike(email_val)).first()
                    if existing_user is None and username_val:
                        existing_user = db.query(User).filter(User.username == username_val).first()
                    if existing_user is not None:
                        old_id = kwargs.get("id")
                        if old_id and old_id != existing_user.id:
                            user_id_remap[old_id] = existing_user.id
                        if email_val:
                            email_to_user_id[email_val] = existing_user.id
                        continue

                    if "password_hash" not in kwargs:
                        if username_val == "admin":
                            pwd = os.getenv("SUPERADMIN_PASSWORD", "Veoma@Admin2026")
                        else:
                            pwd = secrets.token_urlsafe(32)
                        kwargs["password_hash"] = get_password_hash(pwd)

                    if email_val and kwargs.get("id"):
                        email_to_user_id[email_val] = kwargs["id"]

                try:
                    with db.begin_nested():
                        db.add(model_cls(**kwargs))
                        db.flush()
                    restored += 1
                except IntegrityError:
                    code_field = _CODE_UNIQUE_FIELDS.get(table.name)
                    if code_field and code_field in kwargs and "id" in kwargs:
                        kwargs[code_field] = f"{kwargs[code_field]}-{str(kwargs['id'])[:4]}"
                        try:
                            with db.begin_nested():
                                db.add(model_cls(**kwargs))
                                db.flush()
                            restored += 1
                        except IntegrityError:
                            logger.warning("Skipping conflicting Firestore row %s/%s", table.name, doc.id)
                    else:
                        logger.warning("Skipping conflicting Firestore row %s/%s", table.name, doc.id)

        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to restore data from Firestore.")
        raise
    finally:
        db.info.pop(_RESTORING_KEY, None)

    return restored


def assign_unowned_records_to_super_admin(db: Session) -> int:
    """Assign legacy records with NULL ownership to the configured SUPER_ADMIN_EMAIL user."""
    from ..config import SUPER_ADMIN_EMAIL
    from ..models import (
        Customer, DailyExpense, Employee, InventoryItem, Order,
        OrderPayment, RecurringExpense, RentRecord, SalaryRecord, User, Workshop
    )

    if not SUPER_ADMIN_EMAIL:
        return 0

    owner = db.query(User).filter(User.email.ilike(SUPER_ADMIN_EMAIL)).first()
    if not owner:
        return 0

    updated = 0
    for model_cls in (Order, Customer, DailyExpense, Workshop, InventoryItem, Employee, RecurringExpense):
        count = (
            db.query(model_cls)
            .filter(model_cls.created_by.is_(None))
            .update({model_cls.created_by: owner.id}, synchronize_session=False)
        )
        updated += count

    for model_cls in (OrderPayment, SalaryRecord, RentRecord):
        count = (
            db.query(model_cls)
            .filter(model_cls.recorded_by.is_(None))
            .update({model_cls.recorded_by: owner.id}, synchronize_session=False)
        )
        updated += count

    if updated:
        db.commit()
    return updated
