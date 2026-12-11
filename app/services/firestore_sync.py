import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from firebase_admin import firestore
from sqlalchemy import event, inspect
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
    if not _has_service_account():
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
            batch.commit()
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
        batch.commit()
        total += len(ops[i:i + 450])

    return total
