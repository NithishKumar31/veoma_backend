from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from ..database import get_db
from ..models import (
    Order, OrderProductionItem, OrderPayment, Customer, Printer,
    InventoryItem, InventoryMovement, User, MaterialRate
)
from ..schemas import (
    OrderCreate, OrderUpdate, OrderResponse, OrderStatusUpdate, OrderPaymentCreate,
    OrderPaymentResponse, PriceSuggestionRequest, PriceSuggestionResponse,
    OrderReconcileActualConsumption
)
from ..auth import get_current_user, log_audit, require_super_admin
from ..services.calculation import (
    calculate_production_item_cost, calculate_order_totals,
    suggest_selling_price, round_money
)
from ..services.invoice_pdf import generate_invoice_pdf
from ..config import SUPPLIER_STATE

router = APIRouter(prefix="/api/orders", tags=["Orders & Production"])

def generate_order_id(db: Session) -> str:
    year = datetime.utcnow().year
    count = db.query(Order).filter(Order.order_id.like(f"VOM-ORD-{year}-%")).count()
    return f"VOM-ORD-{year}-{count + 1:04d}"

def generate_payment_code(db: Session, order_id_str: str) -> str:
    count = db.query(OrderPayment).join(Order).filter(Order.order_id == order_id_str).count()
    return f"PAY-{order_id_str}-{count + 1:02d}"

@router.post("/suggest-price", response_model=PriceSuggestionResponse)
def get_price_suggestion(
    req: PriceSuggestionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Calculate production costs for items
    calculated_items = []
    base_prod_total = Decimal("0.00")
    post_proc_total = Decimal("0.00")

    for p in req.production_items:
        # Fetch current rate from DB if available
        rate_record = db.query(MaterialRate).filter(MaterialRate.material_type == p.material_type.upper()).first()
        base_rate = rate_record.base_rate_per_gram if rate_record else None
        post_rate = rate_record.post_processing_rate_per_gram if rate_record else None

        item_calc = calculate_production_item_cost(
            material_type=p.material_type,
            model_weight_grams=p.model_weight_grams,
            wastage_percentage=p.wastage_percentage,
            post_processing_required=p.post_processing_required,
            custom_base_rate=base_rate,
            custom_post_rate=post_rate
        )
        calculated_items.append(item_calc)
        base_prod_total += item_calc["production_cost"]
        post_proc_total += item_calc["post_processing_cost"]

    qty = Decimal(str(max(1, int(req.quantity or 1))))
    base_prod_total = round_money(base_prod_total * qty)
    post_proc_total = round_money(post_proc_total * qty)

    des_cost = req.designing_cost if req.designing_required else Decimal("0.00")
    total_direct_cost = round_money(
        base_prod_total + post_proc_total + des_cost +
        req.courier_charge + req.packing_cost + req.other_direct_costs
    )

    suggested = suggest_selling_price(
        total_direct_cost=total_direct_cost,
        target_profit_amount=req.target_profit_amount,
        target_profit_margin_pct=req.target_profit_margin_pct
    )

    profit = round_money(suggested - total_direct_cost)
    margin = round_money((profit / suggested * Decimal("100.0"))) if suggested > 0 else Decimal("0.00")

    return {
        "base_production_cost": round_money(base_prod_total),
        "post_processing_cost": round_money(post_proc_total),
        "total_direct_cost": total_direct_cost,
        "suggested_selling_price": suggested,
        "estimated_profit": profit,
        "estimated_margin_pct": margin
    }

@router.get("", response_model=List[OrderResponse])
def list_orders(
    search: Optional[str] = None,
    order_status: Optional[str] = None,
    payment_status: Optional[str] = None,
    customer_id: Optional[str] = None,
    gst_applicable: Optional[bool] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    query = db.query(Order).join(Customer).filter(Order.created_by == current_user.id)

    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            (Order.order_id.ilike(search_filter)) |
            (Order.model_name.ilike(search_filter)) |
            (Customer.name.ilike(search_filter)) |
            (Customer.phone.ilike(search_filter))
        )
    if order_status:
        query = query.filter(Order.order_status == order_status)
    if payment_status:
        query = query.filter(Order.payment_status == payment_status)
    if customer_id:
        query = query.filter(Order.customer_id == customer_id)
    if gst_applicable is not None:
        query = query.filter(Order.gst_applicable == gst_applicable)
    if start_date:
        query = query.filter(Order.order_date >= datetime.fromisoformat(start_date))
    if end_date:
        end_dt = datetime.fromisoformat(end_date)
        if len(end_date.strip()) == 10:
            end_dt = datetime.combine(end_dt.date(), datetime.max.time())
        query = query.filter(Order.order_date <= end_dt)

    orders = query.order_by(Order.order_date.desc()).all()

    # Populate customer name and phone
    res = []
    for o in orders:
        ord_dict = OrderResponse.from_orm(o)
        ord_dict.customer_name = o.customer.name if o.customer else None
        ord_dict.customer_phone = o.customer.phone if o.customer else None
        ord_dict.customer_gstin = o.customer.gstin if o.customer else None
        res.append(ord_dict)
    return res

@router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    res = OrderResponse.from_orm(order)
    res.customer_name = order.customer.name if order.customer else None
    res.customer_phone = order.customer.phone if order.customer else None
    res.customer_gstin = order.customer.gstin if order.customer else None
    return res

@router.post("", response_model=OrderResponse)
def create_order(
    order_in: OrderCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # 1. Resolve or create customer
    customer = None
    clean_gstin = order_in.customer_gstin.strip().upper() if order_in.customer_gstin and order_in.customer_gstin.strip() else None

    if order_in.customer_id:
        customer = db.query(Customer).filter(
            Customer.id == order_in.customer_id,
            Customer.created_by == current_user.id
        ).first()
        if customer and clean_gstin and not customer.gstin:
            customer.gstin = clean_gstin
            if customer.customer_type == "INDIVIDUAL":
                customer.customer_type = "BUSINESS"
            db.flush()
    elif order_in.customer_phone and order_in.customer_name:
        customer = db.query(Customer).filter(
            Customer.phone == order_in.customer_phone.strip(),
            Customer.created_by == current_user.id
        ).first()
        if not customer:
            from .customers import generate_customer_code
            customer = Customer(
                customer_code=generate_customer_code(db),
                name=order_in.customer_name.strip(),
                phone=order_in.customer_phone.strip(),
                email=order_in.customer_email.strip() if order_in.customer_email else None,
                address=order_in.customer_address,
                gstin=clean_gstin,
                customer_type="BUSINESS" if clean_gstin else "INDIVIDUAL",
                created_by=current_user.id
            )
            db.add(customer)
            db.flush()
        elif clean_gstin and not customer.gstin:
            customer.gstin = clean_gstin
            if customer.customer_type == "INDIVIDUAL":
                customer.customer_type = "BUSINESS"
            db.flush()

    if not customer:
        raise HTTPException(status_code=400, detail="Valid customer or customer details required")

    order_code = generate_order_id(db)

    # 2. Calculate production items
    calculated_items_data = []
    total_estimated_by_material = {}

    for item in order_in.production_items:
        mat_type = item.material_type.upper().strip()
        rate_record = db.query(MaterialRate).filter(MaterialRate.material_type == mat_type).first()
        base_rate = rate_record.base_rate_per_gram if rate_record else None
        post_rate = rate_record.post_processing_rate_per_gram if rate_record else None

        calc = calculate_production_item_cost(
            material_type=mat_type,
            model_weight_grams=item.model_weight_grams,
            wastage_percentage=item.wastage_percentage,
            post_processing_required=item.post_processing_required,
            custom_base_rate=base_rate,
            custom_post_rate=post_rate
        )
        calculated_items_data.append({
            "printer_id": item.printer_id.strip() if item.printer_id and item.printer_id.strip() else None,
            "material_type": mat_type,
            "printing_hours": item.printing_hours,
            "notes": item.notes,
            **calc
        })

        # Sum total estimated grams per material for stock deduction
        total_estimated_by_material[mat_type] = total_estimated_by_material.get(mat_type, Decimal("0.00")) + calc["total_estimated_grams"]

    order_qty = max(1, int(order_in.quantity or 1))
    for mat_type in total_estimated_by_material:
        total_estimated_by_material[mat_type] = round_money(total_estimated_by_material[mat_type] * Decimal(str(order_qty)))

    # 3. Calculate order totals, profit before shared expenses, and GST
    order_totals = calculate_order_totals(
        production_items=calculated_items_data,
        designing_required=order_in.designing_required,
        designing_cost=order_in.designing_cost,
        courier_charge=order_in.courier_charge,
        packing_cost=order_in.packing_cost,
        other_direct_costs=order_in.other_direct_costs,
        agreed_selling_price=order_in.agreed_selling_price,
        gst_applicable=order_in.gst_applicable,
        place_of_supply=order_in.place_of_supply,
        gst_rate=order_in.gst_rate,
        quantity=order_qty
    )

    # 4. Create Order instance
    order = Order(
        order_id=order_code,
        customer_id=customer.id,
        order_date=order_in.order_date or datetime.utcnow(),
        expected_delivery_date=order_in.expected_delivery_date,
        model_name=order_in.model_name.strip(),
        image_url=order_in.image_url,
        description=order_in.description,
        quantity=order_qty,
        order_status="PENDING",
        designing_required=order_in.designing_required,
        designing_cost=order_totals["designing_cost"],
        courier_charge=order_totals["courier_charge"],
        packing_cost=order_totals["packing_cost"],
        other_direct_costs=order_totals["other_direct_costs"],
        base_production_cost=order_totals["base_production_cost"],
        post_processing_cost=order_totals["post_processing_cost"],
        total_direct_cost=order_totals["total_direct_cost"],
        agreed_selling_price=order_in.agreed_selling_price,
        gross_profit=order_totals["gross_profit"],
        profit_margin_pct=order_totals["profit_margin_pct"],
        gst_applicable=order_totals["gst_applicable"],
        place_of_supply=order_totals["place_of_supply"],
        taxable_value=order_totals["taxable_value"],
        gst_rate=order_totals["gst_rate"],
        cgst_amount=order_totals["cgst_amount"],
        sgst_amount=order_totals["sgst_amount"],
        igst_amount=order_totals["igst_amount"],
        total_invoice_amount=order_totals["total_invoice_amount"],
        invoice_number=f"INV-{order_code}" if order_totals["gst_applicable"] else None,
        payment_status="UNPAID",
        total_paid=Decimal("0.00"),
        remaining_balance=order_totals["total_invoice_amount"] if order_totals["gst_applicable"] else order_in.agreed_selling_price,
        production_notes=order_in.production_notes,
        created_by=current_user.id
    )
    db.add(order)
    db.flush()

    # 5. Add OrderProductionItems
    for c_item in calculated_items_data:
        p_item = OrderProductionItem(
            order_id=order.id,
            printer_id=c_item["printer_id"] if c_item.get("printer_id") else None,
            material_type=c_item["material_type"],
            model_weight_grams=c_item["model_weight_grams"],
            wastage_percentage=c_item["wastage_percentage"],
            total_estimated_grams=c_item["total_estimated_grams"],
            base_rate_per_gram=c_item["base_rate_per_gram"],
            post_processing_rate_per_gram=c_item["post_processing_rate_per_gram"],
            post_processing_required=c_item["post_processing_required"],
            production_cost=c_item["production_cost"],
            post_processing_cost=c_item["post_processing_cost"],
            printing_hours=c_item["printing_hours"],
            notes=c_item["notes"]
        )
        db.add(p_item)

    # 6. Automatic Inventory Deduction with 10% wastage allowance & low-stock override check
    for mat_type, est_grams in total_estimated_by_material.items():
        inv_item = db.query(InventoryItem).filter(
            InventoryItem.material_type == mat_type,
            InventoryItem.is_active == True,
            InventoryItem.created_by == current_user.id
        ).first()

        if inv_item:
            prev_stock = inv_item.current_stock_grams
            new_stock = prev_stock - est_grams
            inv_item.current_stock_grams = new_stock

            movement = InventoryMovement(
                inventory_item_id=inv_item.id,
                movement_type="ORDER_RESERVATION",
                quantity_grams=-est_grams,
                previous_stock_grams=prev_stock,
                new_stock_grams=new_stock,
                reference_type="ORDER",
                reference_id=order.order_id,
                reason=f"Estimated material consumption (including 10% wastage) for order {order.order_id}",
                performed_by=current_user.id
            )
            db.add(movement)

            if new_stock < inv_item.min_threshold_grams:
                log_audit(
                    db=db,
                    user=current_user,
                    action="OVERRIDE",
                    module="INVENTORY",
                    record_id=inv_item.id,
                    remarks=f"Low-stock warning bypassed for {mat_type}: Available {prev_stock}g, requested {est_grams}g, remaining {new_stock}g."
                )

    # 7. Record initial advance payment if provided
    if order_in.initial_payment and order_in.initial_payment.amount > Decimal("0.00"):
        pay_code = generate_payment_code(db, order.order_id)
        payment = OrderPayment(
            order_id=order.id,
            payment_code=pay_code,
            amount=order_in.initial_payment.amount,
            payment_date=order_in.initial_payment.payment_date or datetime.utcnow(),
            payment_method=order_in.initial_payment.payment_method,
            transaction_ref=order_in.initial_payment.transaction_ref,
            notes=order_in.initial_payment.notes,
            recorded_by=current_user.id
        )
        db.add(payment)
        order.total_paid = order_in.initial_payment.amount
        bill_total = order.total_invoice_amount if order.gst_applicable else order.agreed_selling_price
        order.remaining_balance = round_money(bill_total - order.total_paid)
        if order.total_paid >= bill_total and bill_total > Decimal("0.00"):
            order.payment_status = "FULLY_PAID"
        elif order.total_paid > Decimal("0.00"):
            order.payment_status = "PARTIALLY_PAID"

    log_audit(
        db=db,
        user=current_user,
        action="CREATE",
        module="ORDERS",
        record_id=order.id,
        new_value={"order_id": order.order_id, "price": str(order.agreed_selling_price)},
        remarks=f"Created order {order.order_id}"
    )

    db.commit()
    db.refresh(order)

    res = OrderResponse.from_orm(order)
    res.customer_name = customer.name
    res.customer_phone = customer.phone
    res.customer_gstin = customer.gstin
    return res


@router.put("/{order_id}", response_model=OrderResponse)
@router.patch("/{order_id}", response_model=OrderResponse)
def update_order(
    order_id: str,
    order_up: OrderUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    prev_summary = {
        "model_name": order.model_name,
        "quantity": order.quantity,
        "agreed_selling_price": str(order.agreed_selling_price),
        "order_status": order.order_status,
    }

    # Update customer if provided
    clean_gstin = order_up.customer_gstin.strip().upper() if order_up.customer_gstin and order_up.customer_gstin.strip() else None
    if order_up.customer_id:
        customer = db.query(Customer).filter(
            Customer.id == order_up.customer_id,
            Customer.created_by == current_user.id
        ).first()
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")
        order.customer_id = customer.id
    else:
        customer = order.customer

    if customer:
        if order_up.customer_name is not None and order_up.customer_name.strip():
            customer.name = order_up.customer_name.strip()
        if order_up.customer_phone is not None and order_up.customer_phone.strip():
            customer.phone = order_up.customer_phone.strip()
        if order_up.customer_email is not None:
            customer.email = order_up.customer_email
        if order_up.customer_address is not None:
            customer.address = order_up.customer_address
        if clean_gstin is not None:
            customer.gstin = clean_gstin
            if customer.customer_type == "INDIVIDUAL":
                customer.customer_type = "BUSINESS"

    # Track previous estimated material usage for inventory delta
    old_qty = max(1, int(order.quantity or 1))
    old_material_grams: dict[str, Decimal] = {}
    for p_item in order.production_items:
        mt = p_item.material_type.upper()
        old_material_grams[mt] = old_material_grams.get(mt, Decimal("0.00")) + (p_item.total_estimated_grams * Decimal(str(old_qty)))

    # Update scalar order fields
    if order_up.model_name is not None:
        order.model_name = order_up.model_name.strip()
    if order_up.order_date is not None:
        order.order_date = order_up.order_date
    if order_up.expected_delivery_date is not None:
        order.expected_delivery_date = order_up.expected_delivery_date
    if order_up.description is not None:
        order.description = order_up.description
    if order_up.quantity is not None:
        order.quantity = max(1, int(order_up.quantity))
    if order_up.image_url is not None:
        order.image_url = order_up.image_url
    if order_up.order_status is not None:
        order.order_status = order_up.order_status
    if order_up.production_notes is not None:
        order.production_notes = order_up.production_notes
    if order_up.designing_required is not None:
        order.designing_required = order_up.designing_required
    if order_up.designing_cost is not None:
        order.designing_cost = order_up.designing_cost
    if order_up.courier_charge is not None:
        order.courier_charge = order_up.courier_charge
    if order_up.packing_cost is not None:
        order.packing_cost = order_up.packing_cost
    if order_up.other_direct_costs is not None:
        order.other_direct_costs = order_up.other_direct_costs
    if order_up.agreed_selling_price is not None:
        order.agreed_selling_price = order_up.agreed_selling_price
    if order_up.gst_applicable is not None:
        order.gst_applicable = order_up.gst_applicable
    if order_up.place_of_supply is not None:
        order.place_of_supply = order_up.place_of_supply
    if order_up.gst_rate is not None:
        order.gst_rate = order_up.gst_rate

    new_qty = max(1, int(order.quantity or 1))
    new_material_grams: dict[str, Decimal] = {}

    if order_up.production_items is not None:
        # Replace production items
        for old_item in list(order.production_items):
            db.delete(old_item)
        db.flush()

        items_for_totals = []
        for item in order_up.production_items:
            mat_type = item.material_type.upper().strip()
            rate_record = db.query(MaterialRate).filter(MaterialRate.material_type == mat_type).first()
            base_rate = rate_record.base_rate_per_gram if rate_record else None
            post_rate = rate_record.post_processing_rate_per_gram if rate_record else None

            calc = calculate_production_item_cost(
                material_type=mat_type,
                model_weight_grams=item.model_weight_grams,
                wastage_percentage=item.wastage_percentage,
                post_processing_required=item.post_processing_required,
                custom_base_rate=base_rate,
                custom_post_rate=post_rate
            )
            p_item = OrderProductionItem(
                order_id=order.id,
                printer_id=item.printer_id.strip() if item.printer_id and item.printer_id.strip() else None,
                material_type=mat_type,
                model_weight_grams=calc["model_weight_grams"],
                wastage_percentage=calc["wastage_percentage"],
                total_estimated_grams=calc["total_estimated_grams"],
                base_rate_per_gram=calc["base_rate_per_gram"],
                post_processing_rate_per_gram=calc["post_processing_rate_per_gram"],
                post_processing_required=calc["post_processing_required"],
                production_cost=calc["production_cost"],
                post_processing_cost=calc["post_processing_cost"],
                printing_hours=item.printing_hours,
                notes=item.notes
            )
            db.add(p_item)
            items_for_totals.append(calc)
            new_material_grams[mat_type] = new_material_grams.get(mat_type, Decimal("0.00")) + (calc["total_estimated_grams"] * Decimal(str(new_qty)))
    else:
        items_for_totals = [
            {
                "production_cost": p.production_cost,
                "post_processing_cost": p.post_processing_cost,
            }
            for p in order.production_items
        ]
        for p in order.production_items:
            mt = p.material_type.upper()
            new_material_grams[mt] = new_material_grams.get(mt, Decimal("0.00")) + (p.total_estimated_grams * Decimal(str(new_qty)))

    # Adjust inventory by delta if material usage changed
    all_mats = set(old_material_grams.keys()) | set(new_material_grams.keys())
    for mat_type in all_mats:
        delta = round_money(new_material_grams.get(mat_type, Decimal("0.00")) - old_material_grams.get(mat_type, Decimal("0.00")))
        if delta != Decimal("0.00"):
            inv_item = db.query(InventoryItem).filter(
                InventoryItem.material_type == mat_type,
                InventoryItem.is_active == True,
                InventoryItem.created_by == current_user.id
            ).first()
            if inv_item:
                prev_stock = inv_item.current_stock_grams
                new_stock = prev_stock - delta
                inv_item.current_stock_grams = new_stock
                db.add(InventoryMovement(
                    inventory_item_id=inv_item.id,
                    movement_type="ORDER_RECONCILE",
                    quantity_grams=-delta,
                    previous_stock_grams=prev_stock,
                    new_stock_grams=new_stock,
                    reference_type="ORDER",
                    reference_id=order.order_id,
                    reason=f"Order edit adjustment for {order.order_id}",
                    performed_by=current_user.id
                ))

    # Recalculate order totals
    order_totals = calculate_order_totals(
        production_items=items_for_totals,
        designing_required=order.designing_required,
        designing_cost=order.designing_cost,
        courier_charge=order.courier_charge,
        packing_cost=order.packing_cost,
        other_direct_costs=order.other_direct_costs,
        agreed_selling_price=order.agreed_selling_price,
        gst_applicable=order.gst_applicable,
        place_of_supply=order.place_of_supply or SUPPLIER_STATE,
        gst_rate=order.gst_rate,
        quantity=new_qty
    )
    order.designing_cost = order_totals["designing_cost"]
    order.base_production_cost = order_totals["base_production_cost"]
    order.post_processing_cost = order_totals["post_processing_cost"]
    order.total_direct_cost = order_totals["total_direct_cost"]
    order.gross_profit = order_totals["gross_profit"]
    order.profit_margin_pct = order_totals["profit_margin_pct"]
    order.taxable_value = order_totals["taxable_value"]
    order.cgst_amount = order_totals["cgst_amount"]
    order.sgst_amount = order_totals["sgst_amount"]
    order.igst_amount = order_totals["igst_amount"]
    order.total_invoice_amount = order_totals["total_invoice_amount"]
    if order.gst_applicable and not order.invoice_number:
        order.invoice_number = f"INV-{order.order_id}"
    elif not order.gst_applicable:
        order.invoice_number = None

    bill_total = order.total_invoice_amount if order.gst_applicable else order.agreed_selling_price
    order.remaining_balance = round_money(bill_total - order.total_paid)
    if order.total_paid >= bill_total and bill_total > Decimal("0.00"):
        order.payment_status = "FULLY_PAID"
    elif order.total_paid > Decimal("0.00"):
        order.payment_status = "PARTIALLY_PAID"
    else:
        order.payment_status = "UNPAID"

    log_audit(
        db=db,
        user=current_user,
        action="UPDATE",
        module="ORDERS",
        record_id=order.id,
        previous_value=prev_summary,
        new_value={
            "model_name": order.model_name,
            "quantity": order.quantity,
            "agreed_selling_price": str(order.agreed_selling_price),
            "order_status": order.order_status,
        },
        remarks=f"Updated order {order.order_id}"
    )
    db.commit()
    db.refresh(order)

    res = OrderResponse.from_orm(order)
    res.customer_name = order.customer.name if order.customer else None
    res.customer_phone = order.customer.phone if order.customer else None
    res.customer_gstin = order.customer.gstin if order.customer else None
    return res

@router.patch("/{order_id}/status", response_model=OrderResponse)
def update_order_status(
    order_id: str,
    status_update: OrderStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    old_status = order.order_status
    order.order_status = status_update.order_status
    if status_update.notes:
        existing_notes = order.production_notes or ""
        order.production_notes = f"{existing_notes}\n[{datetime.utcnow().strftime('%d-%m-%Y %H:%M')}] Status -> {status_update.order_status}: {status_update.notes}".strip()

    log_audit(
        db=db,
        user=current_user,
        action="STATUS_CHANGE",
        module="ORDERS",
        record_id=order.id,
        previous_value={"status": old_status},
        new_value={"status": order.order_status},
        remarks=f"Status changed from {old_status} to {order.order_status}"
    )
    db.commit()
    db.refresh(order)

    res = OrderResponse.from_orm(order)
    res.customer_name = order.customer.name if order.customer else None
    res.customer_phone = order.customer.phone if order.customer else None
    res.customer_gstin = order.customer.gstin if order.customer else None
    return res

@router.post("/{order_id}/payments", response_model=OrderPaymentResponse)
def record_order_payment(
    order_id: str,
    pay_in: OrderPaymentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if pay_in.amount <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Payment amount must be greater than zero")

    # Duplicate payment prevention: check if same amount with same transaction_ref exists
    if pay_in.transaction_ref:
        dup = db.query(OrderPayment).filter(
            OrderPayment.order_id == order.id,
            OrderPayment.transaction_ref == pay_in.transaction_ref.strip()
        ).first()
        if dup:
            raise HTTPException(status_code=400, detail="Duplicate payment detected with this transaction reference")

    pay_code = generate_payment_code(db, order.order_id)
    payment = OrderPayment(
        order_id=order.id,
        payment_code=pay_code,
        amount=pay_in.amount,
        payment_date=pay_in.payment_date or datetime.utcnow(),
        payment_method=pay_in.payment_method,
        transaction_ref=pay_in.transaction_ref,
        notes=pay_in.notes,
        recorded_by=current_user.id
    )
    db.add(payment)

    # Recalculate total paid & balance
    db.flush()
    all_payments = db.query(OrderPayment).filter(OrderPayment.order_id == order.id).all()
    total_paid = sum((p.amount for p in all_payments), Decimal("0.00"))
    order.total_paid = total_paid
    bill_total = order.total_invoice_amount if order.gst_applicable else order.agreed_selling_price
    order.remaining_balance = round_money(bill_total - total_paid)

    if total_paid >= bill_total and bill_total > Decimal("0.00"):
        order.payment_status = "FULLY_PAID"
    elif total_paid > Decimal("0.00"):
        order.payment_status = "PARTIALLY_PAID"
    else:
        order.payment_status = "UNPAID"

    log_audit(
        db=db,
        user=current_user,
        action="CREATE",
        module="PAYMENTS",
        record_id=payment.id,
        new_value={"order_id": order.order_id, "amount": str(payment.amount), "method": payment.payment_method},
        remarks=f"Payment of ₹{payment.amount} recorded for {order.order_id}"
    )
    db.commit()
    db.refresh(payment)
    return payment

@router.post("/{order_id}/reconcile-consumption")
def reconcile_actual_consumption(
    order_id: str,
    reconcile_in: OrderReconcileActualConsumption,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    p_item = db.query(OrderProductionItem).filter(
        OrderProductionItem.id == reconcile_in.production_item_id,
        OrderProductionItem.order_id == order.id
    ).first()
    if not p_item:
        raise HTTPException(status_code=404, detail="Production item not found on this order")

    old_actual = p_item.actual_consumed_grams
    est_grams = p_item.total_estimated_grams
    new_actual = reconcile_in.actual_consumed_grams

    # Calculate difference between what was already deducted and new actual
    # If this is the first reconciliation, previously deducted was estimated grams
    previously_deducted = old_actual if old_actual is not None else est_grams
    diff = new_actual - previously_deducted

    p_item.actual_consumed_grams = new_actual
    if reconcile_in.notes:
        p_item.notes = f"{p_item.notes or ''} [Reconcile: {new_actual}g] {reconcile_in.notes}".strip()

    # Adjust stock: if diff > 0, we used more than estimated, so deduct diff; if diff < 0, add back abs(diff)
    if diff != Decimal("0.00"):
        inv_item = db.query(InventoryItem).filter(
            InventoryItem.material_type == p_item.material_type,
            InventoryItem.is_active == True,
            InventoryItem.created_by == current_user.id
        ).first()
        if inv_item:
            prev_stock = inv_item.current_stock_grams
            new_stock = prev_stock - diff
            inv_item.current_stock_grams = new_stock

            movement = InventoryMovement(
                inventory_item_id=inv_item.id,
                movement_type="ORDER_RECONCILE",
                quantity_grams=-diff,
                previous_stock_grams=prev_stock,
                new_stock_grams=new_stock,
                reference_type="ORDER",
                reference_id=order.order_id,
                reason=f"Actual consumption reconciliation for {order.order_id} ({prev_stock}g -> {new_stock}g)",
                performed_by=current_user.id
            )
            db.add(movement)

    log_audit(
        db=db,
        user=current_user,
        action="UPDATE",
        module="INVENTORY",
        record_id=p_item.id,
        previous_value={"consumed": str(previously_deducted)},
        new_value={"consumed": str(new_actual), "adjustment": str(-diff)},
        remarks=f"Reconciled material consumption for order {order.order_id}"
    )

    db.commit()
    return {
        "message": "Consumption reconciled successfully",
        "previous_grams": previously_deducted,
        "actual_consumed_grams": new_actual,
        "stock_adjustment_grams": -diff
    }

@router.delete("/{order_id}")
def delete_order(
    order_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    order_code = order.order_id
    db.delete(order)
    log_audit(
        db=db,
        user=current_user,
        action="DELETE",
        module="ORDERS",
        record_id=order_code,
        remarks=f"Deleted order {order_code}"
    )
    db.commit()
    return {"message": f"Order {order_code} successfully deleted"}

def _build_invoice_payload(order: Order) -> dict:
    # Build line items
    items = []
    if order.designing_required and order.designing_cost > 0:
        items.append({
            "description": f"Designing ({order.model_name})",
            "qty": "1 job",
            "price": order.designing_cost,
            "total": order.designing_cost
        })

    printing_price = order.agreed_selling_price - (order.designing_cost if order.designing_required else Decimal("0.00"))
    if printing_price <= Decimal("0.00"):
        printing_price = order.agreed_selling_price

    items.append({
        "description": f"Printing({order.model_name})",
        "qty": f"{order.quantity} pcs" if order.quantity > 1 else "1 job",
        "price": printing_price,
        "total": printing_price
    })

    # Calculations
    subtotal = order.taxable_value if order.gst_applicable and order.taxable_value > 0 else order.agreed_selling_price
    gst_val = (order.cgst_amount + order.sgst_amount + order.igst_amount) if order.gst_applicable else Decimal("0.00")
    total_val = subtotal + gst_val
    courier_val = order.courier_charge
    grand_total = total_val + courier_val

    cust = order.customer
    inv_no = order.invoice_number or f"VOM{order.order_date.strftime('%Y%m')}{order.order_id[-3:] if len(order.order_id) >= 3 else '001'}"

    return {
        "order_id": order.order_id,
        "company_name": "VEOMA LABS",
        "company_gstin": "33HGMPK9319D1Z7",
        "company_address": "97, Kundalakeshi street, Camp road, Tambaram",
        "account_no": "282101000006844",
        "account_name": "GOKUL K",
        "branch_name": "SELAIYUR, IOB",
        "phone": "+91 70101 77745",
        "email": "layercraft3dprint@gmail.com",
        "signatory_name": "GOKUL KITTUSAMY",
        "signatory_title": "Founder & CEO",
        "notice": "***Seperate shipping charges will be applicable",
        "invoice_no": inv_no,
        "invoice_date": order.order_date.strftime("%d/%m/%Y"),
        "customer_name": (cust.name if cust else order.customer_name).upper(),
        "customer_address": (cust.address if cust and cust.address else (order.place_of_supply or "Tamil Nadu")).upper(),
        "customer_gstin": cust.gstin if cust and cust.gstin else None,
        "items": items,
        "subtotal": subtotal,
        "gst": gst_val,
        "total": total_val,
        "courier_charge": courier_val,
        "grand_total": grand_total
    }

@router.get("/{order_id}/invoice-data")
def get_order_invoice_data(
    order_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    payload = _build_invoice_payload(order)
    # Convert Decimals to floats for JSON serialization
    payload["subtotal"] = float(payload["subtotal"])
    payload["gst"] = float(payload["gst"])
    payload["total"] = float(payload["total"])
    payload["courier_charge"] = float(payload["courier_charge"])
    payload["grand_total"] = float(payload["grand_total"])
    for itm in payload["items"]:
        itm["price"] = float(itm["price"])
        itm["total"] = float(itm["total"])
    return payload

@router.get("/{order_id}/invoice-pdf")
def download_order_invoice_pdf(
    order_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    order = db.query(Order).filter(
        ((Order.id == order_id) | (Order.order_id == order_id)),
        Order.created_by == current_user.id
    ).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    payload = _build_invoice_payload(order)
    pdf_stream = generate_invoice_pdf(payload)

    filename = f"Invoice_{payload['invoice_no']}.pdf"
    return StreamingResponse(
        pdf_stream,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'}
    )
