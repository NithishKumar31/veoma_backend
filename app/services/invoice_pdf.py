import io
import os
from decimal import Decimal
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib import colors

def generate_invoice_pdf(order_data: dict) -> io.BytesIO:
    """
    Generates a pixel-perfect PDF invoice matching the Elarchi Labs / Veoma Labs format:
    - Deep purple geometric header & footer banners with dotted matrix pattern
    - Cyan isometric 3D logo
    - Right-aligned company header & banking details
    - Left-aligned 'TO:' customer details
    - Rounded deep-purple table header: DESCRIPTION, QTY, PRICE, TOTAL
    - Sub Total, GST, Total, Courier Charge, Grand Total
    - Contact phone, email, signature block with Gokul Kittusamy / Founder & CEO
    """
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4 # 595.27 x 841.89

    # Palette (matching UI invoice preview)
    BLUE_DARK = colors.HexColor("#0b1e4d")
    BLUE_MID = colors.HexColor("#16367a")
    BLUE_LIGHT = colors.HexColor("#2563eb")
    CYAN_LIGHT = colors.HexColor("#06b6d4")
    CYAN_DARK = colors.HexColor("#0284c7")
    GREEN_CHECK = colors.HexColor("#16a34a")
    TEXT_BLACK = colors.HexColor("#111827")
    TEXT_MUTED = colors.HexColor("#4b5563")
    LINE_GRAY = colors.HexColor("#d1d5db")

    def _fmt_num(val) -> str:
        d = Decimal(str(val if val is not None else 0))
        if d == d.to_integral_value():
            return f"{int(d):,}"
        return f"{d:,.2f}"

    def _draw_rupee_right(value_str: str, right_x: float, y: float, font_name: str, font_size: float):
        """Draw crisp vector ₹ symbol immediately before a right-aligned amount."""
        c.setFont(font_name, font_size)
        num_w = c.stringWidth(value_str, font_name, font_size)
        c.drawRightString(right_x, y, value_str)

        # Position rupee symbol just left of the number
        s = font_size * 0.72
        rx = right_x - num_w - s * 0.95
        ry = y
        c.saveState()
        c.setStrokeColor(TEXT_BLACK)
        c.setLineWidth(max(0.75, font_size * 0.085))
        c.setLineCap(1)
        c.setLineJoin(1)
        # Top horizontal bar & middle horizontal bar
        c.line(rx, ry + s * 0.95, rx + s * 0.78, ry + s * 0.95)
        c.line(rx, ry + s * 0.65, rx + s * 0.78, ry + s * 0.65)
        # Curved bowl from top-left to mid-left
        p = c.beginPath()
        p.moveTo(rx + s * 0.22, ry + s * 0.95)
        p.curveTo(rx + s * 0.72, ry + s * 0.95, rx + s * 0.72, ry + s * 0.35, rx + s * 0.12, ry + s * 0.35)
        p.lineTo(rx + s * 0.68, ry)
        c.drawPath(p, fill=0, stroke=1)
        c.restoreState()

    # =========================================================================
    # 1. TOP GEOMETRIC BLUE BANNER WITH DOTTED TEXTURE
    # =========================================================================
    # Layer 1: Dark background wedge across the top
    p1 = c.beginPath()
    p1.moveTo(0, height)
    p1.lineTo(width, height)
    p1.lineTo(width, height - 45)
    p1.lineTo(width * 0.45, height - 70)
    p1.lineTo(0, height - 125)
    p1.close()
    c.setFillColor(BLUE_DARK)
    c.drawPath(p1, fill=1, stroke=0)

    # Layer 2: Secondary blue wedge overlay
    p2 = c.beginPath()
    p2.moveTo(0, height)
    p2.lineTo(width * 0.58, height)
    p2.lineTo(width * 0.28, height - 95)
    p2.lineTo(0, height - 125)
    p2.close()
    c.setFillColor(BLUE_MID)
    c.drawPath(p2, fill=1, stroke=0)

    # Dotted Halftone Pattern on the left facet
    c.setFillColor(colors.HexColor("#ffffff"))
    c.setFillAlpha(0.25)
    dot_spacing = 7
    for row in range(12):
        for col in range(24):
            x = 40 + col * dot_spacing + (row * 3.5)
            y = height - 15 - (row * dot_spacing)
            # Only draw dots within the polygon region
            if x < width * 0.38 and y > height - 110:
                c.circle(x, y, 1.0, fill=1, stroke=0)
    c.setFillAlpha(1.0)

    # =========================================================================
    # 2. BOTTOM RIGHT GEOMETRIC BLUE BANNER WITH DOTTED TEXTURE
    # =========================================================================
    bp1 = c.beginPath()
    bp1.moveTo(width * 0.48, 0)
    bp1.lineTo(width, 0)
    bp1.lineTo(width, 60)
    bp1.lineTo(width * 0.65, 35)
    bp1.close()
    c.setFillColor(BLUE_DARK)
    c.drawPath(bp1, fill=1, stroke=0)

    bp2 = c.beginPath()
    bp2.moveTo(width * 0.62, 0)
    bp2.lineTo(width, 0)
    bp2.lineTo(width, 50)
    bp2.lineTo(width * 0.75, 18)
    bp2.close()
    c.setFillColor(BLUE_MID)
    c.drawPath(bp2, fill=1, stroke=0)

    # Bottom Dotted pattern
    c.setFillColor(colors.HexColor("#ffffff"))
    c.setFillAlpha(0.25)
    for row in range(6):
        for col in range(15):
            x = width * 0.68 + col * dot_spacing - (row * 2.5)
            y = 5 + (row * dot_spacing)
            if x < width - 10:
                c.circle(x, y, 0.9, fill=1, stroke=0)
    c.setFillAlpha(1.0)

    # =========================================================================
    # 3. COMPANY BRANDING & LOGO (TOP RIGHT)
    # =========================================================================
    company_name = order_data.get("company_name", "VEOMA LABS")
    gstin = order_data.get("company_gstin", "33HGMPK9319D1Z7")
    address = order_data.get("company_address", "97, Kundalakeshi street, Camp road, Tambaram")
    account_no = order_data.get("account_no", "282101000006844")
    account_name = order_data.get("account_name", "GOKUL K")
    branch_name = order_data.get("branch_name", "SELAIYUR, IOB")
    phone = order_data.get("phone", "+91 70101 77745")
    email = order_data.get("email", "layercraft3dprint@gmail.com")
    signatory = order_data.get("signatory_name", "GOKUL KITTUSAMY")
    signatory_title = order_data.get("signatory_title", "Founder & CEO")
    notice = order_data.get("notice", "***Seperate shipping charges will be applicable")

    # Draw Veoma Labs Squircle Logo with 'V' (Left of company name)
    logo_size = 32
    name_width = c.stringWidth(company_name, "Helvetica-Bold", 20)
    logo_x = (width - 50) - name_width - logo_size - 14
    logo_y = 704

    # Rounded squircle background with blue/cyan split matching UI logo
    c.setFillColor(CYAN_DARK)
    c.roundRect(logo_x, logo_y, logo_size, logo_size, 8, fill=1, stroke=0)
    c.setFillColor(CYAN_LIGHT)
    c.roundRect(logo_x + 2, logo_y + 2, logo_size - 4, (logo_size - 4) * 0.55, 6, fill=1, stroke=0)
    # White 'V' in the center
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 18)
    c.drawCentredString(logo_x + (logo_size / 2), logo_y + 9, "V")

    # Company Name & letter-spaced INVOICE
    c.setFillColor(TEXT_BLACK)
    c.setFont("Helvetica-Bold", 20)
    c.drawRightString(width - 50, 724, company_name)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawRightString(width - 50, 707, "I N V O I C E")

    # Invoice Date & Invoice No
    c.setFont("Helvetica", 9)
    inv_date = order_data.get("invoice_date", datetime.utcnow().strftime("%d/%m/%Y"))
    inv_no = order_data.get("invoice_no", "VOM2026017")
    c.drawRightString(width - 50, 686, f"Invoice Date: {inv_date}")
    c.drawRightString(width - 50, 672, f"Invoice no : {inv_no}")

    # GST & Address Details
    c.setFont("Helvetica-Bold", 8.5)
    c.drawRightString(width - 50, 654, f"GST No. - {gstin}")
    c.setFont("Helvetica", 8)
    c.drawRightString(width - 50, 640, f"Address - {address}")

    # Payment Method & Green Checkmark (non-overlapping)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawRightString(width - 66, 616, "PAYMENT METHOD - CASH / BANK")
    c.setStrokeColor(GREEN_CHECK)
    c.setLineWidth(1.5)
    c.line(width - 61, 619, width - 58, 615)
    c.line(width - 58, 615, width - 51, 624)

    c.setFont("Helvetica", 8)
    c.drawRightString(width - 50, 600, f"Account No: {account_no}")
    c.drawRightString(width - 50, 586, f"Account Name: {account_name}")
    c.drawRightString(width - 50, 572, f"Branch Name: {branch_name}")

    # =========================================================================
    # 4. CUSTOMER "TO:" SECTION (TOP LEFT)
    # =========================================================================
    cust_name = (order_data.get("customer_name") or "CUSTOMER").upper()
    cust_address = (order_data.get("customer_address") or "TAMIL NADU").upper()
    cust_gstin = order_data.get("customer_gstin")

    c.setFont("Helvetica-Bold", 9)
    c.drawString(50, 686, "TO:")
    c.drawString(50, 668, cust_name)

    c.setFont("Helvetica", 8.5)
    curr_y = 654
    for raw_line in cust_address.split("\n"):
        line = raw_line.strip()
        while line:
            chunk = line[:42]
            if len(line) > 42 and " " in chunk:
                chunk = chunk.rsplit(" ", 1)[0]
            c.drawString(50, curr_y, chunk)
            curr_y -= 13
            line = line[len(chunk):].strip()

    if cust_gstin and cust_gstin != "None":
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(50, curr_y - 2, f"GST No. - {cust_gstin}")

    # =========================================================================
    # 5. LINE ITEMS TABLE
    # =========================================================================
    table_top = 530
    table_x = 50
    table_w = width - 100 # 495 pt
    header_h = 24

    # Pill-Shaped Deep Navy Header Bar
    c.setFillColor(BLUE_DARK)
    c.roundRect(table_x, table_top - header_h, table_w, header_h, 12, fill=1, stroke=0)

    # Column Titles
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(table_x + 18, table_top - 16, "DESCRIPTION")
    c.drawString(table_x + 250, table_top - 16, "QTY")
    c.drawRightString(table_x + 380, table_top - 16, "PRICE")
    c.drawRightString(table_x + table_w - 20, table_top - 16, "TOTAL")

    # Populate Line Items
    items = order_data.get("items", [])
    row_y = table_top - 46
    line_h = 24

    c.setFillColor(TEXT_BLACK)
    for itm in items:
        desc = itm.get("description", "")
        qty_str = itm.get("qty", "1 job")
        price_val = itm.get("price", Decimal("0.00"))
        tot_val = itm.get("total", Decimal("0.00"))

        c.setFont("Helvetica-Bold", 9)
        desc_display = desc if len(desc) <= 34 else desc[:31] + "..."
        c.drawString(table_x + 18, row_y, desc_display)
        c.setFont("Helvetica", 9)
        c.drawString(table_x + 250, row_y, str(qty_str))
        c.drawRightString(table_x + 380, row_y, _fmt_num(price_val))
        c.setFont("Helvetica-Bold", 9)
        c.drawRightString(table_x + table_w - 20, row_y, _fmt_num(tot_val))

        row_y -= line_h

    # Horizontal Line Below Table Items
    c.setStrokeColor(LINE_GRAY)
    c.setLineWidth(0.8)
    table_bottom_y = row_y + 10
    c.line(table_x + 6, table_bottom_y, table_x + table_w - 6, table_bottom_y)

    # =========================================================================
    # 6. TOTALS & SUMMARY SECTION (RIGHT-ALIGNED)
    # =========================================================================
    subtotal = order_data.get("subtotal", Decimal("61000.00"))
    gst_val = order_data.get("gst", Decimal("10980.00"))
    total_val = order_data.get("total", Decimal("71980.00"))
    courier_val = order_data.get("courier_charge", Decimal("4510.00"))
    grand_total = order_data.get("grand_total", Decimal("76490.00"))

    totals_y = table_bottom_y - 24
    label_x = table_x + 250
    value_x = table_x + table_w - 20

    c.setFont("Helvetica-Bold", 9)
    c.drawString(label_x, totals_y, "SUB TOTAL")
    _draw_rupee_right(_fmt_num(subtotal), value_x, totals_y, "Helvetica-Bold", 9)

    totals_y -= 20
    c.drawString(label_x, totals_y, "GST")
    _draw_rupee_right(_fmt_num(gst_val), value_x, totals_y, "Helvetica-Bold", 9)

    totals_y -= 22
    c.setFont("Helvetica-Bold", 10)
    c.drawString(label_x, totals_y, "TOTAL")
    _draw_rupee_right(_fmt_num(total_val), value_x, totals_y, "Helvetica-Bold", 10)

    # Separator Line Above Courier
    totals_y -= 14
    c.setStrokeColor(LINE_GRAY)
    c.setLineWidth(0.8)
    c.line(label_x, totals_y, table_x + table_w - 6, totals_y)

    totals_y -= 20
    c.setFont("Helvetica-Bold", 9)
    c.drawString(label_x, totals_y, "Courier charge")
    _draw_rupee_right(_fmt_num(courier_val), value_x, totals_y, "Helvetica-Bold", 9)

    totals_y -= 26
    c.setFont("Helvetica-Bold", 11)
    c.drawString(label_x, totals_y, "GRAND TOTAL")
    _draw_rupee_right(_fmt_num(grand_total), value_x, totals_y, "Helvetica-Bold", 11)

    # =========================================================================
    # 7. FOOTER & SIGNATURE SECTION
    # =========================================================================
    footer_y = 100

    # Left: Contact Info
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(TEXT_BLACK)
    c.drawString(50, footer_y + 36, phone)
    c.drawString(50, footer_y + 20, email)
    c.setFont("Helvetica-Oblique", 7.5)
    c.setFillColor(TEXT_MUTED)
    c.drawString(50, footer_y + 4, notice)

    # Right: Hand-drawn Authentic Signature & Signatory
    sig_center_x = width - 140

    sig_img_path = os.path.join(os.path.dirname(__file__), "..", "assets", "signature.png")
    if os.path.exists(sig_img_path):
        sig_w = 76
        sig_h = 76 * (128 / 228)  # ~42.7 points
        c.drawImage(
            sig_img_path,
            sig_center_x - (sig_w / 2),
            footer_y + 46,
            width=sig_w,
            height=sig_h,
            mask="auto",
            preserveAspectRatio=True,
        )

    # Solid horizontal divider line under signature (matching reference)
    c.setStrokeColor(TEXT_BLACK)
    c.setLineWidth(1.1)
    c.line(sig_center_x - 65, footer_y + 43, sig_center_x + 65, footer_y + 43)

    c.setFont("Helvetica-Bold", 10.5)
    c.setFillColor(TEXT_BLACK)
    c.drawCentredString(sig_center_x, footer_y + 26, signatory.upper())
    c.setFont("Helvetica", 8.5)
    c.drawCentredString(sig_center_x, footer_y + 12, signatory_title)

    c.save()
    buffer.seek(0)
    return buffer
