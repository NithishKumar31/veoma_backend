from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from ..database import get_db
from ..models import DeletionRequest, Order, DailyExpense, User
from ..schemas import DeletionRequestCreate, DeletionRequestReview, DeletionRequestResponse
from ..auth import get_current_user, require_super_admin, log_audit

router = APIRouter(prefix="/api/deletion-requests", tags=["Deletion Approvals"])


def _verify_record_for_request(db: Session, module: str, record_id: str, current_user: User) -> str:
    """Ensure target record exists and the user is allowed to request its deletion. Returns canonical record_id."""
    if module == "ORDERS":
        order = db.query(Order).filter(
            ((Order.id == record_id) | (Order.order_id == record_id)),
            Order.created_by == current_user.id,
        ).first()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        return order.id
    if module == "EXPENSES":
        exp = db.query(DailyExpense).filter(
            DailyExpense.id == record_id,
            DailyExpense.created_by == current_user.id,
        ).first()
        if not exp:
            raise HTTPException(status_code=404, detail="Expense not found")
        return exp.id
    if module == "USERS":
        if current_user.role != "SUPER_ADMIN":
            raise HTTPException(status_code=403, detail="Only Super Admin can request user deletion")
        target = db.query(User).filter(User.id == record_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        return target.id
    raise HTTPException(status_code=400, detail=f"Unsupported module '{module}' for deletion request")


def verify_and_consume_deletion_approval(
    db: Session,
    module: str,
    record_ids: List[str],
    user: User,
) -> DeletionRequest:
    """Require an APPROVED DeletionRequest for the given record and mark it EXECUTED."""
    approved = db.query(DeletionRequest).filter(
        DeletionRequest.module == module,
        DeletionRequest.record_id.in_(record_ids),
        DeletionRequest.requested_by == user.id,
        DeletionRequest.status == "APPROVED",
    ).order_by(DeletionRequest.reviewed_at.desc()).first()

    if approved:
        approved.status = "EXECUTED"
        approved.executed_at = datetime.utcnow()
        return approved

    pending = db.query(DeletionRequest).filter(
        DeletionRequest.module == module,
        DeletionRequest.record_id.in_(record_ids),
        DeletionRequest.requested_by == user.id,
        DeletionRequest.status == "PENDING",
    ).first()
    if pending:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Deletion request is pending Admin approval.",
        )

    rejected = db.query(DeletionRequest).filter(
        DeletionRequest.module == module,
        DeletionRequest.record_id.in_(record_ids),
        DeletionRequest.requested_by == user.id,
        DeletionRequest.status == "REJECTED",
    ).first()
    if rejected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Deletion request was rejected by Admin.",
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Deletion requires Admin approval. Submit a deletion request and wait for Admin approval before deleting.",
    )


@router.post("", response_model=DeletionRequestResponse)
def create_deletion_request(
    req_in: DeletionRequestCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    module = req_in.module.upper().strip()
    canonical_id = _verify_record_for_request(db, module, req_in.record_id.strip(), current_user)

    existing_pending = db.query(DeletionRequest).filter(
        DeletionRequest.module == module,
        DeletionRequest.record_id == canonical_id,
        DeletionRequest.requested_by == current_user.id,
        DeletionRequest.status == "PENDING",
    ).first()
    if existing_pending:
        return existing_pending

    del_req = DeletionRequest(
        module=module,
        record_id=canonical_id,
        requested_by=current_user.id,
        reason=req_in.reason,
        status="PENDING",
    )
    db.add(del_req)
    db.flush()

    log_audit(
        db=db,
        user=current_user,
        action="CREATE",
        module="DELETION_REQUESTS",
        record_id=del_req.id,
        new_value={"module": module, "target_record_id": canonical_id, "status": "PENDING"},
        remarks=f"Requested deletion for {module} record {canonical_id}",
    )
    db.commit()
    db.refresh(del_req)
    return del_req


@router.get("", response_model=List[DeletionRequestResponse])
def list_deletion_requests(
    status_filter: Optional[str] = None,
    module: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(DeletionRequest)
    if current_user.role != "SUPER_ADMIN":
        query = query.filter(DeletionRequest.requested_by == current_user.id)
    if status_filter:
        query = query.filter(DeletionRequest.status == status_filter.upper().strip())
    if module:
        query = query.filter(DeletionRequest.module == module.upper().strip())
    return query.order_by(DeletionRequest.created_at.desc()).all()


@router.post("/{request_id}/approve", response_model=DeletionRequestResponse)
def approve_deletion_request(
    request_id: str,
    review: Optional[DeletionRequestReview] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    del_req = db.query(DeletionRequest).filter(DeletionRequest.id == request_id).first()
    if not del_req:
        raise HTTPException(status_code=404, detail="Deletion request not found")
    if del_req.status != "PENDING":
        raise HTTPException(status_code=400, detail=f"Deletion request is already {del_req.status}")

    del_req.status = "APPROVED"
    del_req.approved_by = admin.id
    del_req.review_remarks = review.review_remarks if review else None
    del_req.reviewed_at = datetime.utcnow()

    log_audit(
        db=db,
        user=admin,
        action="UPDATE",
        module="DELETION_REQUESTS",
        record_id=del_req.id,
        previous_value={"status": "PENDING"},
        new_value={"status": "APPROVED", "target_record_id": del_req.record_id},
        remarks=f"Approved deletion request for {del_req.module} {del_req.record_id}",
    )
    db.commit()
    db.refresh(del_req)
    return del_req


@router.post("/{request_id}/reject", response_model=DeletionRequestResponse)
def reject_deletion_request(
    request_id: str,
    review: Optional[DeletionRequestReview] = None,
    db: Session = Depends(get_db),
    admin: User = Depends(require_super_admin),
):
    del_req = db.query(DeletionRequest).filter(DeletionRequest.id == request_id).first()
    if not del_req:
        raise HTTPException(status_code=404, detail="Deletion request not found")
    if del_req.status != "PENDING":
        raise HTTPException(status_code=400, detail=f"Deletion request is already {del_req.status}")

    del_req.status = "REJECTED"
    del_req.approved_by = admin.id
    del_req.review_remarks = review.review_remarks if review else None
    del_req.reviewed_at = datetime.utcnow()

    log_audit(
        db=db,
        user=admin,
        action="UPDATE",
        module="DELETION_REQUESTS",
        record_id=del_req.id,
        previous_value={"status": "PENDING"},
        new_value={"status": "REJECTED", "target_record_id": del_req.record_id},
        remarks=f"Rejected deletion request for {del_req.module} {del_req.record_id}",
    )
    db.commit()
    db.refresh(del_req)
    return del_req
