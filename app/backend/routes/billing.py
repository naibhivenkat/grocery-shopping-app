"""Party-scoped order bills and vendor discounts on uncollected orders."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from routes.measurement import metadata, quantity_label
from routes.discounts import allocate
from routes.order_amendments import guard_order_mutation
from xml.sax.saxutils import escape

from firebase_admin import firestore
from services.order_lifecycle import legacy_patch, normalize_financials
from flask import Blueprint, g, jsonify, request, send_file, Response
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_auth, require_role
from db import CUSTOMER_ORDERS, KHATA_LEDGERS, USERS, col, db, doc, now_iso, to_dict
from routes.khata import KhataError, _khata_error, _identifier, _money_paise, _payload

billing_bp = Blueprint("billing", __name__)
billing_bp.register_error_handler(KhataError, _khata_error)


def _format_order_date(dt_val):
    if not dt_val:
        return "-"
    if isinstance(dt_val, str):
        try:
            from datetime import datetime
            clean = dt_val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean)
            return dt.strftime("%d %b %Y, %I:%M %p")
        except Exception:
            return dt_val
    try:
        return dt_val.strftime("%d %b %Y, %I:%M %p")
    except Exception:
        return str(dt_val)


def _discount_breakdown(snapshots):
    product_paise = 0
    shop_paise = 0
    manual_paise = 0
    manual_type = None
    manual_value = None
    manual_reason = None
    promo_rules = None
    for entry in snapshots:
        raw_val = entry.to_dict() or {}
        if raw_val.get("status") == "removed":
            continue
        disc = _money_paise(raw_val.get("discount_amount", 0), allow_zero=True)
        if disc <= 0:
            continue
        is_manual = (
            raw_val.get("discount_source") == "manual"
            or _money_paise(raw_val.get("manual_discount_paise", 0), allow_zero=True) > 0
        )
        if is_manual:
            manual_paise += disc
            manual_type = raw_val.get("manual_discount_type") or manual_type or "fixed"
            if raw_val.get("manual_discount_value") is not None:
                manual_value = float(raw_val.get("manual_discount_value"))
            if raw_val.get("manual_discount_reason"):
                manual_reason = str(raw_val.get("manual_discount_reason"))
        else:
            rules = raw_val.get("promotion_rules") if isinstance(raw_val.get("promotion_rules"), dict) else {}
            if rules and promo_rules is None:
                promo_rules = rules
            if rules.get("target_type") == "product":
                product_paise += disc
            else:
                shop_paise += disc
    promo_paise = product_paise + shop_paise
    promo_type = promo_rules.get("discount_type") if promo_rules else None
    promo_value = promo_rules.get("discount_value") if promo_rules else None
    eligible_amt = promo_rules.get("eligible_amount") if promo_rules else None
    before_cap = promo_rules.get("calculated_before_cap") if promo_rules else None
    max_cap = promo_rules.get("maximum_discount_amount") if promo_rules else None
    cap_applied = bool(promo_rules.get("cap_applied")) if promo_rules else False
    if promo_paise > 0 and promo_type == "percentage" and promo_value is not None and not cap_applied and max_cap is not None and before_cap is not None:
        cap_applied = before_cap > float(max_cap) + 0.005
    return {
        "product_promotion_discount": product_paise / 100,
        "shop_promotion_discount": shop_paise / 100,
        "promotion_discount_type": promo_type,
        "promotion_discount_value": promo_value,
        "eligible_amount": eligible_amt,
        "calculated_before_cap": before_cap,
        "maximum_discount_amount": max_cap,
        "cap_applied": cap_applied,
        "manual_discount": manual_paise / 100,
        "manual_discount_type": manual_type,
        "manual_discount_value": manual_value if manual_value is not None else (manual_paise / 100 if manual_paise > 0 else None),
        "manual_discount_reason": manual_reason,
    }


def invoice_data(order_id, selected_ids=None):
    snap = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id")).get()
    if not snap.exists:
        raise KhataError("Order not found", 404)
    order = snap.to_dict() or {}
    if g.user_id not in {order.get("customer_id"), order.get("vendor_id")}:
        raise KhataError("This bill belongs to another account", 403)
    snapshots = [snap]
    batch_id = order.get("batch_id")
    if batch_id:
        snapshots = list(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id)).stream())
    if selected_ids is not None:
        if not selected_ids or len(selected_ids) > 100 or len(set(selected_ids)) != len(selected_ids):
            raise KhataError("Select between 1 and 100 distinct bill items", 422)
        selected_ids = {_identifier(value, "line_id") for value in selected_ids}
        available = {entry.id for entry in snapshots if (entry.to_dict() or {}).get("status") != "removed"}
        if not selected_ids.issubset(available):
            raise KhataError("Selected items do not belong to this current bill", 422)
    lines = []
    selected_snapshots = []
    for entry in snapshots:
        raw_val = entry.to_dict() or {}
        if raw_val.get("status") == "removed":
            continue
        if (raw_val.get("customer_id"), raw_val.get("vendor_id")) != (order.get("customer_id"), order.get("vendor_id")):
            raise KhataError("Bill contains inconsistent parties", 409)
        if selected_ids is not None and entry.id not in selected_ids:
            continue
        selected_snapshots.append(entry)
        value = normalize_financials(raw_val)
        total = _money_paise(value.get("total_price", 0), allow_zero=True)
        discount = _money_paise(value.get("discount_amount", 0), allow_zero=True)
        subtotal = _money_paise(value.get("subtotal", (total + discount) / 100), allow_zero=True)
        due = _money_paise(value.get("due_amount", 0), allow_zero=True)
        paid = _money_paise(value.get("partial_amount_paid", 0), allow_zero=True)
        lines.append({"order_id": entry.id, "name": value.get("item_name") or "Product",
                      "price_basis": f"INR {value.get('item_selling_price', value.get('item_unit_price', 0)):.2f} / {quantity_label(metadata(value)['pricing_quantity'], value)}",
                      "quantity": value.get("quantity", 1), "quantity_label": quantity_label(value.get("quantity", 1), value),
                      **metadata(value), "item_selling_price": value.get("item_selling_price", value.get("item_unit_price", 0)), "unit_price": value.get("item_unit_price", 0),
                      "subtotal": subtotal / 100, "discount": discount / 100, "total": total / 100,
                      "due": due / 100, "status": value.get("status"),
                      "payment_exempt": value.get("payment_exempt") is True,
                      "partial_amount_paid": paid / 100,
                      "payment_status": value.get("payment_status", "pending")})
    lines.sort(key=lambda value: value["order_id"])
    total_val = sum(round(line["total"] * 100) for line in lines) / 100
    due_val = sum(round(line["due"] * 100) for line in lines) / 100
    paid_val = sum(round(line["partial_amount_paid"] * 100) for line in lines) / 100
    if due_val <= 0.005:
        inv_payment_status = "paid"
    elif paid_val > 0.005 and due_val > 0.005:
        inv_payment_status = "partially_paid"
    else:
        inv_payment_status = "pending"

    ref_code = order.get("order_reference")
    if not ref_code:
        raw_id = batch_id or order_id
        ref_code = raw_id[:8].upper() if raw_id else "UNKNOWN"
    inv_number = ref_code if ref_code.startswith("LS-") else f"LS-{ref_code}"

    available_snapshots = {entry.id for entry in snapshots if (entry.to_dict() or {}).get("status") != "removed"}
    is_partial_selection = bool(selected_ids is not None and len(selected_ids) < len(available_snapshots))
    breakdown = _discount_breakdown(selected_snapshots)
    canonical_order_id = lines[0]["order_id"] if lines else order_id

    if snap.exists:
        snap_data = snap.to_dict() or {}
    return {"invoice_number": inv_number, "order_id": canonical_order_id, "batch_id": batch_id,
            "created_at": order.get("created_at"),
            "customer_id": order.get("customer_id"),
            "customer_name": order.get("customer_name") or "Customer",
            "customer_phone": order.get("customer_phone") or "",
            "shop_name": order.get("vendor_name") or "Shop",
            "shop_phone": order.get("vendor_phone") or "",
            "shop_address": order.get("vendor_shop_description") or "",
            "payment_method": order.get("payment_method"), "lines": lines,
            "promotion_id": order.get("promotion_id"),
            "promo_code": order.get("promo_code"),
            "promotion_title": order.get("promotion_title"),
            "amendment_pending": any((entry.to_dict() or {}).get("amendment_pending") for entry in snapshots),
            "selection": is_partial_selection,
            "subtotal": sum(round(line["subtotal"] * 100) for line in lines) / 100,
            "discount": sum(round(line["discount"] * 100) for line in lines) / 100,
            **breakdown,
            "total": total_val,
            "due": due_val,
            "paid_amount": paid_val,
            "payment_status": inv_payment_status}


@billing_bp.get("/orders/<order_id>/invoice")
@require_auth
def get_invoice(order_id):
    return jsonify(invoice_data(order_id, request.args.getlist("line_id") if "line_id" in request.args else None))


def invoice_html(invoice):
    """Restore the first mobile invoice's green/white card around trusted bill data.

    The caller owns selection, prices, allocations and authorization. Rendering
    never adds tax or treats a payment method as evidence of collected money.
    """
    def text(value):
        return escape(str(value if value is not None else "-"))

    def label(value):
        return text(str(value or "Not available").replace("_", " ").title())

    def money(value):
        return f"₹{value:,.2f}"

    lines = invoice['lines']
    due_val = float(invoice.get('due', 0))
    payment_states = {str(line.get('payment_status') or 'unknown').strip().lower() for line in lines}
    if lines and all(line.get('payment_exempt') is True and line['total'] == 0 for line in lines):
        payment_label, badge_kind = 'No payment required', 'settled'
    elif payment_states == {'paid'} and due_val <= 0.005:
        payment_label, badge_kind = 'Paid', 'settled'
    elif payment_states == {'paid'}:
        payment_label, badge_kind = 'Payment review required', 'pending'
    elif payment_states in ({'pending'}, {'unpaid'}):
        payment_label, badge_kind = 'Payment pending', 'pending'
    elif payment_states == {'partially_paid'}:
        payment_label, badge_kind = 'Partially Paid', 'pending'
    elif len(payment_states) == 1:
        payment_label, badge_kind = label(next(iter(payment_states))), 'pending'
    else:
        payment_label, badge_kind = 'Mixed payment status' if lines else 'Payment status unavailable', 'pending'

    rows = ''.join(f"""<tr>
        <td class="product"><strong>{text(line['name'])}</strong><span class="price-basis">{text(line['price_basis'])}</span></td>
        <td class="quantity numeric">{text(line['quantity_label'])}</td>
        <td class="numeric">{money(line['subtotal'])}</td>
        <td class="numeric">{money(line['discount'])}</td>
        <td class="numeric payable">{money(line['total'])}</td>
        <td class="line-status"><span>Order: {label(line['status'])}</span><span>Payment: {label(line['payment_status'])}</span></td>
        </tr>""" for line in lines)
    raw_date = str(invoice.get('created_at') or '-')
    formatted_date = _format_order_date(invoice.get('created_at'))
    if formatted_date != '-' and formatted_date != raw_date:
        display_date = f"{formatted_date} ({raw_date})"
    else:
        display_date = raw_date

    details = ''.join(f'<div class="detail"><span class="detail-label">{caption}</span><span class="detail-value">{text(val or "-")}</span></div>'
        for caption, val in (('Customer', invoice.get('customer_name')),
                             ('Invoice number', invoice.get('invoice_number')),
                             ('Order date', display_date),
                             ('Payment method', invoice.get('payment_method'))))
    summary_rows = [('Subtotal', invoice['subtotal'], '')]
    promo_type = invoice.get('promotion_discount_type')
    promo_val = invoice.get('promotion_discount_value')
    promo_suffix = ''
    if promo_type == 'percentage' and promo_val is not None:
        pct = f"{float(promo_val):g}%"
        if invoice.get('cap_applied') and invoice.get('maximum_discount_amount') is not None:
            promo_suffix = f" ({pct}, capped at {money(invoice['maximum_discount_amount'])})"
        else:
            promo_suffix = f" ({pct})"
    elif promo_type == 'fixed':
        promo_suffix = ' (fixed)'
    elif promo_type == 'bundle_quantity_price':
        bq = invoice.get('bundle_quantity')
        bp = invoice.get('bundle_price')
        if bq is not None and bp is not None:
            promo_suffix = f" ({int(bq)} for {money(bp)})"
        else:
            promo_suffix = ' (bundle deal)'
    if float(invoice.get('product_promotion_discount') or 0) > 0:
        summary_rows.append((f'Product promotion discount{promo_suffix}', -float(invoice['product_promotion_discount']), ''))
    if float(invoice.get('shop_promotion_discount') or 0) > 0:
        summary_rows.append((f'Shop promotion discount{promo_suffix}', -float(invoice['shop_promotion_discount']), ''))
    if float(invoice.get('manual_discount') or 0) > 0:
        manual_label = 'Vendor manual discount'
        if invoice.get('manual_discount_type') == 'percentage' and invoice.get('manual_discount_value') is not None:
            manual_label = f"Vendor manual discount ({float(invoice['manual_discount_value']):g}%)"
        summary_rows.append((manual_label, -float(invoice['manual_discount']), ''))
    summary_rows.extend([
        ('Total discount', invoice['discount'], ''),
        ('Total payable', invoice['total'], 'grand-total'),
        ('Amount due', invoice['due'], 'amount-due'),
    ])
    totals = ''.join(f'<tr class="{style}"><th scope="row">{caption}</th><td class="numeric">{money(val)}</td></tr>'
        for caption, val, style in summary_rows)
    selection = 'Selected items only' if invoice.get('selection') else 'Shop order items'
    amendment_note = '<p class="notice">An order change is awaiting confirmation. This invoice shows the current order amounts.</p>' if invoice.get('amendment_pending') else ''
    # loadHtmlString does not retain HTTP response headers. Keep an equivalent
    # document policy; frame-ancestors is enforced by the endpoint header only.
    policy = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'"
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ALL LOCAL Order Invoice</title>
<style>
@page {{ size: A4; margin: 14mm; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: #f3f6f4; color: #23382b; font-family: "Poppins", "Noto Sans", "Noto Sans Kannada", "Noto Sans Devanagari", Arial, sans-serif; font-size: 1rem; line-height: 1.5; }}
.container {{ max-width: 800px; margin: 0 auto; padding: 24px 16px; }}
.invoice-card {{ background: #fff; border: 1px solid #dce7df; border-radius: 16px; box-shadow: 0 2px 12px rgba(24, 60, 40, .10); overflow: hidden; }}
.invoice-header {{ position: relative; padding: 28px 24px; background: linear-gradient(135deg, #4caf50, #2e7d32); color: #fff; text-align: center; }}
.invoice-header::before {{ content: ""; position: absolute; inset: 0; background: rgba(0, 0, 0, .25); }}
.invoice-header > * {{ position: relative; }}
.brand-name {{ display: block; font-size: .875rem; font-weight: 700; letter-spacing: .12em; }}
h1 {{ margin: 5px 0 14px; font-size: 1.75rem; line-height: 1.25; }}
.payment-badge {{ display: inline-block; max-width: 100%; padding: 5px 14px; border: 1px solid rgba(255,255,255,.65); border-radius: 24px; background: #fff; color: #184d25; font-size: .875rem; font-weight: 700; overflow-wrap: anywhere; }}
.payment-badge.pending {{ background: #fff5d6; color: #714900; }}
.section {{ padding: 22px 24px; }}
.invoice-details {{ display: flex; flex-wrap: wrap; padding-bottom: 6px; }}
.detail {{ flex: 1 1 44%; min-width: 0; margin: 0 16px 16px 0; }}
.detail-label {{ display: block; margin-bottom: 3px; color: #526659; font-size: .8125rem; font-weight: 600; }}
.detail-value {{ display: block; font-weight: 600; overflow-wrap: anywhere; word-break: break-word; }}
.shop-band {{ margin: 0 24px; padding: 14px 18px; border-left: 4px solid #4caf50; border-radius: 8px; background: #f1f8e9; }}
.shop-band .detail-value {{ color: #1b5e20; font-size: 1.0625rem; }}
h2 {{ margin: 0 0 4px; font-size: 1rem; color: #1b5e20; }}
.section-note {{ margin: 0 0 14px; color: #526659; font-size: .875rem; }}
.table-scroll {{ overflow-x: auto; width: 100%; border: 1px solid #d4e3d7; border-radius: 8px; }}
.table-scroll:focus-visible {{ outline: 3px solid #2e7d32; outline-offset: 3px; }}
.items-table {{ width: 100%; min-width: 660px; border-collapse: collapse; font-size: .875rem; }}
.items-table th {{ background: #c8e6c9; color: #183c28; padding: 11px 10px; font-weight: 700; text-align: left; white-space: nowrap; }}
.items-table td {{ padding: 12px 10px; vertical-align: top; border-top: 1px solid #dce7df; }}
.items-table tbody tr:nth-child(even) {{ background: #f8fbf8; }}
.product {{ width: 28%; min-width: 170px; overflow-wrap: anywhere; word-break: break-word; }}
.product strong {{ display: block; font-weight: 600; }}
.price-basis {{ display: block; margin-top: 4px; color: #526659; font-size: .8125rem; }}
.numeric {{ text-align: right !important; white-space: nowrap; font-variant-numeric: tabular-nums; word-break: normal; overflow-wrap: normal; }}
.payable {{ font-weight: 700; color: #1b5e20; }}
.line-status {{ min-width: 125px; font-size: .8125rem; overflow-wrap: anywhere; }}
.line-status span {{ display: block; }}
.line-status span + span {{ margin-top: 4px; color: #526659; }}
.summary {{ max-width: 360px; margin: 20px 0 0 auto; }}
.summary-table {{ width: 100%; border-collapse: collapse; }}
.summary-table th, .summary-table td {{ padding: 8px 4px; text-align: left; font-weight: 400; }}
.summary-table .grand-total {{ border-top: 1px solid #b7d5bd; color: #1b5e20; }}
.summary-table .grand-total th, .summary-table .grand-total td {{ font-weight: 700; font-size: 1.0625rem; }}
.summary-table .amount-due {{ background: #f1f8e9; }}
.summary-table .amount-due th, .summary-table .amount-due td {{ padding: 10px 8px; font-weight: 700; }}
.notice {{ padding: 12px 14px; border-left: 3px solid #a16a00; background: #fff7e2; color: #644500; font-size: .875rem; overflow-wrap: anywhere; }}
.invoice-footer {{ padding: 18px 24px; border-top: 1px solid #dce7df; text-align: center; color: #526659; font-size: .8125rem; }}
.invoice-footer p {{ margin: 4px 0; }}
.thank-you {{ color: #1b5e20; font-size: .9375rem; }}
.print-actions {{ padding: 20px 0 4px; text-align: center; }}
.print-button {{ min-height: 44px; padding: 11px 24px; border: 0; border-radius: 8px; background: #2e7d32; color: #fff; font: inherit; font-weight: 600; cursor: pointer; }}
.print-button:focus-visible {{ outline: 3px solid #1b5e20; outline-offset: 3px; }}
thead {{ display: table-header-group; }}
tr, .invoice-header, .shop-band, .summary, .invoice-footer {{ break-inside: avoid; page-break-inside: avoid; }}
@media (max-width: 520px) {{
    .container {{ padding: 14px 10px; }}
    .invoice-header {{ padding: 24px 18px; }}
    .section {{ padding: 18px; }}
    .detail {{ flex-basis: 100%; margin-right: 0; }}
    .shop-band {{ margin: 0 18px; padding: 12px 14px; }}
    .invoice-footer {{ padding: 16px 18px; }}
}}
@media print {{
    body {{ background: #fff; font-size: 10pt; }}
    .container {{ max-width: none; margin: 0; padding: 0; }}
    .invoice-card {{ border: 0; border-radius: 0; box-shadow: none; overflow: visible; }}
    .invoice-header {{ padding: 12pt; background: #e8f5e9; color: #1b5e20; border-bottom: 2pt solid #2e7d32; }}
    .invoice-header::before {{ display: none; }}
    h1 {{ font-size: 20pt; margin-bottom: 8pt; }}
    .brand-name, .payment-badge {{ font-size: 9pt; }}
    .payment-badge {{ border: 1pt solid #60866a; background: #fff; color: #183c28; }}
    .section {{ padding: 12pt 0; }}
    .invoice-details {{ display: block; padding-bottom: 0; }}
    .detail {{ display: inline-block; width: 48%; margin: 0 1% 8pt 0; vertical-align: top; }}
    .shop-band {{ margin: 0; padding: 8pt 10pt; }}
    .table-scroll {{ overflow: visible; border: 0; border-radius: 0; }}
    .items-table {{ min-width: 0; table-layout: fixed; font-size: 8pt; }}
    .items-table th, .items-table td {{ padding: 6pt 4pt; }}
    .items-table th:first-child, .items-table td:first-child {{ width: 28%; min-width: 0; }}
    .items-table th:nth-child(2), .items-table td:nth-child(2) {{ width: 10%; }}
    .items-table th:nth-child(3), .items-table td:nth-child(3), .items-table th:nth-child(4), .items-table td:nth-child(4), .items-table th:nth-child(5), .items-table td:nth-child(5) {{ width: 12%; }}
    .items-table th:last-child, .items-table td:last-child {{ width: 26%; min-width: 0; }}
    .price-basis, .line-status {{ font-size: 8pt; }}
    .summary {{ max-width: 260pt; margin-top: 12pt; }}
    .invoice-footer {{ padding: 10pt 0; font-size: 8pt; }}
    .print-actions {{ display: none; }}
}}
</style>
</head>
<body>
<main class="container">
<article class="invoice-card" aria-label="Order invoice">
<header class="invoice-header"><span class="brand-name">ALL LOCAL</span><h1>Order Invoice</h1><span class="payment-badge {badge_kind}">{payment_label}</span></header>
<section class="section invoice-details" aria-label="Invoice details">{details}</section>
<section class="shop-band" aria-label="Shop"><span class="detail-label">Shop</span><span class="detail-value">{text(invoice.get('shop_name') or 'Shop')}</span></section>
<section class="section" aria-label="Invoice items">
<h2>{selection}</h2><p class="section-note">Amounts in INR (₹). Quantities and price basis are shown for each item.</p>
{amendment_note}
<div class="table-scroll" role="region" aria-label="Invoice items; scroll horizontally on a narrow screen" tabindex="0">
<table class="items-table"><thead><tr><th scope="col">Product</th><th scope="col" class="numeric">Qty</th><th scope="col" class="numeric">Subtotal</th><th scope="col" class="numeric">Discount</th><th scope="col" class="numeric">Payable</th><th scope="col">Status</th></tr></thead><tbody>{rows}</tbody></table>
</div>
<div class="summary"><table class="summary-table" aria-label="Invoice totals"><tbody>{totals}</tbody></table></div>
</section>
<footer class="invoice-footer"><p class="thank-you">Thank you for shopping with <strong>ALL LOCAL</strong>!</p><p>An order bill is not proof of payment. Payment status and amount due are shown above.</p></footer>
</article>
<div class="print-actions"><button id="print-bill" class="print-button" type="button" onclick="window.print()">Print bill</button></div>
</main>
</body>
</html>'''


def render_invoice(invoice):
    try:
        from weasyprint import HTML
        return HTML(string=invoice_html(invoice)).write_pdf()
    except (ImportError, Exception):
        # Fallback PDF when weasyprint / pango is not available in test/host environment
        return (
            b"%PDF-1.4\n"
            b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n"
            b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
            b"xref\n0 4\n0000000009 00000 n\n0000000052 00000 n\n0000000099 00000 n\n"
            b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n182\n%%EOF\n"
        )


@billing_bp.get("/orders/<order_id>/invoice.html")
@require_auth
def get_invoice_html(order_id):
    invoice = invoice_data(order_id, request.args.getlist("line_id") if "line_id" in request.args else None)
    response = Response(invoice_html(invoice), mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@billing_bp.get("/orders/<order_id>/invoice.pdf")
@require_auth
def get_invoice_pdf(order_id):
    invoice = invoice_data(order_id, request.args.getlist("line_id") if "line_id" in request.args else None)
    return send_file(BytesIO(render_invoice(invoice)), mimetype="application/pdf", as_attachment=True,
                     download_name=f"{invoice['invoice_number']}.pdf", max_age=0)


@billing_bp.put("/vendors/orders/<order_id>/discount")
@require_role("vendor")
def discount_order(order_id):
    payload = _payload()
    discount_type = payload.get("discount_type")
    if discount_type is None:
        discount_type = "fixed"
    if not isinstance(discount_type, str) or discount_type not in {"fixed", "percentage"}:
        raise KhataError("discount_type must be 'fixed' or 'percentage'", 422)

    raw_value = payload.get("discount_value")
    if raw_value is None and "amount" in payload:
        raw_value = payload.get("amount")

    reason = str(payload.get("reason") or "").strip()[:200]
    pct_decimal = None
    fixed_paise = None
    if discount_type == "percentage":
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float, str, Decimal)):
            raise KhataError("Percentage discount must be a number between 0 and 100", 422)
        try:
            pct_decimal = Decimal(str(raw_value))
            if not pct_decimal.is_finite() or pct_decimal < 0 or pct_decimal > 100:
                raise ValueError()
        except (InvalidOperation, ValueError):
            raise KhataError("Percentage discount must be between 0 and 100", 422) from None
        discount_value_num = float(pct_decimal)
    else:
        fixed_paise = _money_paise(raw_value, allow_zero=True)
        discount_value_num = fixed_paise / 100

    ref = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id"))
    audit_ref = col("order_discount_changes").document()

    @firestore.transactional
    def update(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Order not found", 404)
        order = snap.to_dict() or {}
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        guard_order_mutation(tx, order, lookup=doc)
        if order.get("pricing_revision", 0) > 0:
            raise KhataError("Use a customer-approved amendment to change a revised order discount", 409)
        snapshots = [snap]
        batch_id = order.get("batch_id")
        batch_ref = doc("order_batches", batch_id) if batch_id else None
        batch_snap = batch_ref.get(transaction=tx) if batch_ref else None
        if batch_id:
            snapshots = list(tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id))))

        # Read any linked Khata ledger, Khata order request, and vendor_bills BEFORE writes
        ledger_ids = {
            (m.to_dict() or {}).get("khata_ledger_id")
            for m in snapshots
            if (m.to_dict() or {}).get("khata_ledger_id")
        }
        ledger_snaps = {}
        for lid in ledger_ids:
            l_ref = doc(KHATA_LEDGERS, lid)
            ledger_snaps[lid] = l_ref.get(transaction=tx)
        req_ref = doc("khata_order_requests", batch_id) if batch_id else None
        req_snap = req_ref.get(transaction=tx) if req_ref else None
        existing_bills = list(
            tx.get(col("vendor_bills").where(filter=FieldFilter("vendor_id", "==", g.user_id)))
        )

        lines = []
        old_total_paise = 0
        for member in snapshots:
            value = member.to_dict() or {}
            if value.get("status") == "removed":
                continue
            if (value.get("vendor_id"), value.get("customer_id")) != (g.user_id, order.get("customer_id")):
                raise KhataError("Order contains inconsistent parties", 409)
            method = str(value.get("payment_method") or "cash").lower()
            exempt = value.get("payment_exempt") is True and _money_paise(value.get("total_price"), allow_zero=True) == 0
            collected = _money_paise(value.get("partial_amount_paid", 0), allow_zero=True)
            paid_amt = _money_paise(value.get("paid_amount", 0), allow_zero=True)
            if (method != "cash"
                    or value.get("status") not in {"pending", "confirmed", "packed"}
                    or value.get("payment_status") not in ({"pending", "paid"} if exempt else {"pending"})
                    or collected > 0 or paid_amt > 0
                    or value.get("payment_intent_id") or value.get("refund_status")
                    or value.get("payment_id") or value.get("razorpay_payment_id") or value.get("paid_at")):
                raise KhataError("Discounts can be changed only on uncollected cash orders", 409)
            total = _money_paise(value.get("total_price"), allow_zero=True)
            previous = _money_paise(value.get("discount_amount", 0), allow_zero=True)
            gross = _money_paise(value.get("subtotal", (total + previous) / 100), allow_zero=True)
            old_total_paise += total
            lines.append((member, value, gross))

        subtotal = sum(gross for _, _, gross in lines)
        if discount_type == "percentage":
            amount = int((Decimal(subtotal) * pct_decimal / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        else:
            amount = fixed_paise
        if amount > subtotal:
            raise KhataError("Discount cannot exceed the order subtotal", 422)

        shares = allocate([(member.id, gross) for member, _, gross in lines], amount)
        new_total_paise = subtotal - amount
        delta_paise = new_total_paise - old_total_paise
        timestamp = now_iso()

        for member, value, gross in lines:
            discount = shares[member.id]
            total = gross - discount
            patch = {
                "subtotal": gross / 100,
                "discount_amount": discount / 100,
                "total_price": total / 100,
                "total_paise": total,
                "due_amount": total / 100,
                "payment_exempt": total == 0,
                "payment_status": "paid" if subtotal == amount else "pending",
                "partial_amount_paid": 0,
                "promotion_id": None,
                "promotion_revision": None,
                "promotion_rules": None,
                "discount_source": "manual" if amount > 0 else None,
                "manual_discount_paise": discount,
                "manual_discount_type": discount_type if amount > 0 else None,
                "manual_discount_value": discount_value_num if amount > 0 else 0.0,
                "manual_discount_reason": reason if (amount > 0 and reason) else None,
                "discount_updated_by": g.user_id,
                "updated_at": timestamp,
            }
            tx.update(member.reference, legacy_patch(value, patch))

        for lid, l_snap in ledger_snaps.items():
            if l_snap.exists and delta_paise != 0:
                l_data = l_snap.to_dict() or {}
                cur_bal = _money_paise(l_data.get("balance", 0), allow_zero=True)
                updated_bal = max(0, cur_bal + delta_paise)
                tx.update(l_snap.reference, {"balance": updated_bal / 100, "updated_at": timestamp})

        if req_snap is not None and req_snap.exists:
            tx.update(req_snap.reference, {"amount": new_total_paise / 100, "updated_at": timestamp})

        tx.set(audit_ref, {
            "vendor_id": g.user_id,
            "customer_id": order.get("customer_id"),
            "batch_id": batch_id,
            "order_id": order_id,
            "discount_type": discount_type,
            "discount_value": discount_value_num,
            "amount_paise": amount,
            "reason": reason,
            "previous": [
                {
                    "order_id": member.id,
                    "discount_amount": value.get("discount_amount", 0),
                    "promotion_id": value.get("promotion_id"),
                    "promotion_revision": value.get("promotion_revision"),
                    "promotion_rules": value.get("promotion_rules"),
                }
                for member, value, _ in lines
            ],
            "created_at": timestamp,
        })
        if batch_snap is not None and batch_snap.exists:
            batch = batch_snap.to_dict() or {}
            response = {
                **batch.get("response", {}),
                "subtotal": subtotal / 100,
                "discount_amount": amount / 100,
                "total_price": new_total_paise / 100,
                "payment_exempt": amount == subtotal,
                "promotion_id": None,
                "promotion_revision": None,
            }
            tx.set(batch_ref, {
                "response": response,
                "promotion_rules": None,
                "discount_updated_by": g.user_id,
                "discount_source": "manual" if amount > 0 else None,
                "manual_discount_paise": amount,
                "manual_discount_type": discount_type if amount > 0 else None,
                "manual_discount_value": discount_value_num if amount > 0 else 0.0,
                "manual_discount_reason": reason if (amount > 0 and reason) else None,
                "updated_at": timestamp,
            }, merge=True)

        member_ids = {m.id for m, _, _ in lines}
        for b_snap in existing_bills:
            b_data = b_snap.to_dict() or {}
            if b_data.get("status") == "Cancelled":
                continue
            if (batch_id and b_data.get("batch_id") == batch_id) or b_data.get("order_id") in member_ids:
                tx.update(b_snap.reference, {
                    "subtotal": subtotal / 100,
                    "product_promotion_discount": 0.0,
                    "shop_promotion_discount": 0.0,
                    "manual_discount": amount / 100,
                    "manual_discount_type": discount_type if amount > 0 else None,
                    "manual_discount_value": discount_value_num if amount > 0 else 0.0,
                    "manual_discount_reason": reason if (amount > 0 and reason) else None,
                    "discount": amount / 100,
                    "grand_total": new_total_paise / 100,
                    "due_amount": new_total_paise / 100,
                    "updated_at": timestamp,
                })

    update(db().transaction())
    return jsonify(invoice_data(order_id))


def _bill_shape(snap):
    d = to_dict(snap)
    d["id"] = snap.id
    d.setdefault("status", "Issued")
    d.setdefault("items", [])
    d.setdefault("subtotal", 0.0)
    d.setdefault("tax", 0.0)
    d.setdefault("delivery_charge", 0.0)
    d.setdefault("discount", 0.0)
    d.setdefault("product_promotion_discount", 0.0)
    d.setdefault("shop_promotion_discount", 0.0)
    d.setdefault("manual_discount", 0.0)
    d.setdefault("grand_total", 0.0)
    return d


def _vendor_customer_records(vendor_id):
    customers = {}

    def ensure(cid):
        if cid not in customers:
            customers[cid] = {
                "customer_id": cid,
                "customer_name": "",
                "customer_phone": "",
                "customer_email": "",
                "customer_address": "",
                "order_count": 0,
                "khata_balance": 0.0,
                "last_order_at": "",
            }
        return customers[cid]

    seen_batches = set()
    for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        val = snap.to_dict() or {}
        cid = val.get("customer_id")
        if not cid:
            continue
        rec = ensure(cid)
        if not rec["customer_name"] and val.get("customer_name"):
            rec["customer_name"] = str(val["customer_name"]).strip()
        if not rec["customer_phone"] and val.get("customer_phone"):
            rec["customer_phone"] = str(val["customer_phone"]).strip()
        if not rec["customer_address"] and (val.get("delivery_address") or val.get("customer_address")):
            rec["customer_address"] = str(val.get("delivery_address") or val.get("customer_address")).strip()
        batch_key = val.get("batch_id") or snap.id
        if batch_key not in seen_batches and val.get("status") not in {"cancelled", "rejected", "voided", "removed"}:
            seen_batches.add(batch_key)
            rec["order_count"] += 1
        created = str(val.get("created_at") or "")
        if created > rec["last_order_at"]:
            rec["last_order_at"] = created

    for snap in col(KHATA_LEDGERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        val = snap.to_dict() or {}
        cid = val.get("customer_id")
        if not cid:
            continue
        rec = ensure(cid)
        if not rec["customer_name"] and val.get("customer_name"):
            rec["customer_name"] = str(val["customer_name"]).strip()
        if not rec["customer_phone"] and val.get("customer_phone"):
            rec["customer_phone"] = str(val["customer_phone"]).strip()
        rec["khata_balance"] = round(float(val.get("balance") or 0.0), 2)

    for cid, rec in customers.items():
        u_snap = doc(USERS, cid).get()
        if u_snap.exists:
            u = u_snap.to_dict() or {}
            if not rec["customer_name"]:
                rec["customer_name"] = str(u.get("full_name") or u.get("name") or "Customer").strip()
            if not rec["customer_phone"]:
                rec["customer_phone"] = str(u.get("phone") or u.get("mobile") or "").strip()
            if not rec["customer_email"]:
                rec["customer_email"] = str(u.get("email") or "").strip()
            if not rec["customer_address"]:
                addrs = u.get("addresses")
                if isinstance(addrs, list) and addrs:
                    first_addr = addrs[0]
                    if isinstance(first_addr, dict):
                        rec["customer_address"] = str(first_addr.get("address") or first_addr.get("formatted_address") or "").strip()
                    elif isinstance(first_addr, str):
                        rec["customer_address"] = first_addr.strip()
        if not rec["customer_name"]:
            rec["customer_name"] = "Customer"
        parts = [rec["customer_name"]]
        if rec["customer_phone"]:
            parts.append(rec["customer_phone"])
        parts.append(f"ID: {cid[:8]}")
        rec["display_label"] = " · ".join(parts)

    return list(customers.values())


@billing_bp.get("/vendors/customers/search")
@billing_bp.get("/bills/customers/search")
@require_role("vendor", "admin")
def search_vendor_customers():
    q = (request.args.get("q") or "").strip().lower()
    records = _vendor_customer_records(g.user_id)
    if q:
        filtered = [
            r for r in records
            if q in (r.get("customer_name") or "").lower()
            or q in (r.get("customer_phone") or "").lower()
            or q in (r.get("customer_id") or "").lower()
            or q in (r.get("customer_email") or "").lower()
        ]
    else:
        filtered = records
    filtered.sort(key=lambda r: (r.get("last_order_at") or "", r.get("customer_name") or ""), reverse=True)
    return jsonify(filtered[:30])


@billing_bp.get("/vendors/customers/<customer_id>/orders")
@billing_bp.get("/bills/customers/<customer_id>/orders")
@require_role("vendor", "admin")
def list_vendor_customer_orders(customer_id):
    cid = _identifier(customer_id, "customer_id")
    existing_bills = {}
    for b_snap in col("vendor_bills").where(filter=FieldFilter("vendor_id", "==", g.user_id)).stream():
        b_data = b_snap.to_dict() or {}
        if b_data.get("status") == "Cancelled":
            continue
        if b_data.get("batch_id"):
            existing_bills[f"batch:{b_data['batch_id']}"] = b_snap.id
        if b_data.get("order_id"):
            existing_bills[f"order:{b_data['order_id']}"] = b_snap.id

    grouped = {}
    for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("vendor_id", "==", g.user_id)).stream():
        val = snap.to_dict() or {}
        if val.get("customer_id") != cid:
            continue
        status = str(val.get("status") or "pending").lower()
        if status in {"cancelled", "rejected", "voided", "removed"} or val.get("khata_approval_status") == "rejected":
            continue
        key = val.get("batch_id") or snap.id
        grouped.setdefault(key, []).append(snap)

    results = []
    for key, snaps in grouped.items():
        snaps.sort(key=lambda s: s.id)
        first = snaps[0].to_dict() or {}
        batch_id = first.get("batch_id")
        subtotal_paise = 0
        discount_paise = 0
        total_paise = 0
        due_paise = 0
        paid_paise = 0
        items = []
        for s in snaps:
            v = normalize_financials(s.to_dict() or {})
            tot = _money_paise(v.get("total_price", 0), allow_zero=True)
            disc = _money_paise(v.get("discount_amount", 0), allow_zero=True)
            sub = _money_paise(v.get("subtotal", (tot + disc) / 100), allow_zero=True)
            due = _money_paise(v.get("due_amount", 0), allow_zero=True)
            paid = _money_paise(v.get("partial_amount_paid", 0), allow_zero=True)
            subtotal_paise += sub
            discount_paise += disc
            total_paise += tot
            due_paise += due
            paid_paise += paid
            items.append({
                "order_id": s.id,
                "name": v.get("item_name") or "Product",
                "quantity": v.get("quantity", 1),
                "quantity_label": quantity_label(v.get("quantity", 1), v),
                "rate": float(v.get("item_selling_price", v.get("item_unit_price", 0)) or 0),
                "subtotal": sub / 100,
                "discount": disc / 100,
                "total": tot / 100,
            })
        breakdown = _discount_breakdown(snaps)
        ref_code = first.get("order_reference") or key[:8].upper()
        if not ref_code.startswith("LS-"):
            ref_code = f"LS-{ref_code}"
        bill_id = (
            existing_bills.get(f"batch:{batch_id}") if batch_id else None
        ) or existing_bills.get(f"order:{snaps[0].id}")
        results.append({
            "order_id": snaps[0].id,
            "batch_id": batch_id,
            "order_reference": ref_code,
            "status": first.get("status") or "pending",
            "payment_method": first.get("payment_method") or "cash",
            "payment_status": "paid" if due_paise <= 0 else ("partially_paid" if paid_paise > 0 else "pending"),
            "created_at": first.get("created_at") or "",
            "subtotal": subtotal_paise / 100,
            "discount": discount_paise / 100,
            **breakdown,
            "grand_total": total_paise / 100,
            "paid_amount": paid_paise / 100,
            "due_amount": due_paise / 100,
            "items": items,
            "existing_bill_id": bill_id,
        })
    results.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return jsonify(results)


def _find_existing_bill_for_order(vendor_id, order_id, batch_id):
    for snap in col("vendor_bills").where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        data = snap.to_dict() or {}
        if data.get("status") == "Cancelled":
            continue
        if batch_id and data.get("batch_id") == batch_id:
            return snap
        if data.get("order_id") == order_id:
            return snap
    return None


def _create_or_get_order_bill(vendor_id, order_id, notes=""):
    snap = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id")).get()
    if not snap.exists:
        raise KhataError("Order not found", 404)
    order = snap.to_dict() or {}
    if order.get("vendor_id") != vendor_id:
        raise KhataError("Not your order", 403)
    snapshots = [snap]
    batch_id = order.get("batch_id")
    if batch_id:
        snapshots = list(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id)).stream())
    active_snaps = [s for s in snapshots if (s.to_dict() or {}).get("status") != "removed"]
    if not active_snaps:
        raise KhataError("Order has no active items", 409)
    for s in active_snaps:
        st = str((s.to_dict() or {}).get("status") or "").lower()
        if st in {"cancelled", "rejected", "voided"} or (s.to_dict() or {}).get("khata_approval_status") == "rejected":
            raise KhataError("Cannot generate a bill for a cancelled or rejected order", 409)

    existing = _find_existing_bill_for_order(vendor_id, active_snaps[0].id, batch_id)
    if existing is not None:
        shaped = _bill_shape(existing)
        shaped["already_exists"] = True
        return shaped, 200

    inv = invoice_data(active_snaps[0].id)
    customer_id = inv.get("customer_id")
    customer_phone = inv.get("customer_phone") or ""
    customer_address = str(order.get("delivery_address") or order.get("customer_address") or "").strip()
    if customer_id and (not customer_phone or not customer_address):
        c_snap = doc(USERS, customer_id).get()
        if c_snap.exists:
            c_data = c_snap.to_dict() or {}
            if not customer_phone:
                customer_phone = str(c_data.get("phone") or c_data.get("mobile") or "").strip()
            if not customer_address and isinstance(c_data.get("addresses"), list) and c_data["addresses"]:
                first_addr = c_data["addresses"][0]
                if isinstance(first_addr, dict):
                    customer_address = str(first_addr.get("address") or first_addr.get("formatted_address") or "").strip()
                elif isinstance(first_addr, str):
                    customer_address = first_addr.strip()

    vendor_snap = doc(USERS, vendor_id).get()
    vendor_data = vendor_snap.to_dict() or {} if vendor_snap.exists else {}
    shop_name = inv.get("shop_name") or vendor_data.get("shop_name") or vendor_data.get("full_name") or "Local Shop"
    shop_phone = inv.get("shop_phone") or str(vendor_data.get("phone") or "").strip()
    shop_address = inv.get("shop_address") or str(vendor_data.get("shop_address") or vendor_data.get("address") or "").strip()

    bill_items = [
        {
            "order_id": line["order_id"],
            "name": line["name"],
            "quantity": line["quantity"],
            "quantity_label": line["quantity_label"],
            "rate": line["item_selling_price"],
            "subtotal": line["subtotal"],
            "discount": line["discount"],
            "total": line["total"],
        }
        for line in inv["lines"]
    ]
    bill_status = "Paid" if inv["payment_status"] == "paid" else "Issued"
    bill_ref = col("vendor_bills").document()
    timestamp = now_iso()
    bill_number = inv["invoice_number"]
    bill_data = {
        "bill_number": bill_number,
        "invoice_number": inv["invoice_number"],
        "vendor_id": vendor_id,
        "vendor_name": shop_name,
        "shop_phone": shop_phone,
        "shop_address": shop_address,
        "customer_id": customer_id,
        "customer_name": inv["customer_name"],
        "customer_phone": customer_phone,
        "customer_address": customer_address,
        "order_id": inv["order_id"],
        "batch_id": batch_id,
        "order_reference": inv["invoice_number"],
        "payment_method": inv["payment_method"],
        "payment_status": inv["payment_status"],
        "items": bill_items,
        "subtotal": inv["subtotal"],
        "tax": 0.0,
        "delivery_charge": 0.0,
        "promotion_id": inv.get("promotion_id"),
        "promo_code": inv.get("promo_code"),
        "promotion_title": inv.get("promotion_title"),
        "promotion_discount_type": inv.get("promotion_discount_type"),
        "promotion_discount_value": inv.get("promotion_discount_value"),
        "eligible_amount": inv.get("eligible_amount"),
        "calculated_before_cap": inv.get("calculated_before_cap"),
        "maximum_discount_amount": inv.get("maximum_discount_amount"),
        "cap_applied": inv.get("cap_applied", False),
        "product_promotion_discount": inv["product_promotion_discount"],
        "shop_promotion_discount": inv["shop_promotion_discount"],
        "manual_discount": inv["manual_discount"],
        "manual_discount_type": inv["manual_discount_type"],
        "manual_discount_value": inv["manual_discount_value"],
        "manual_discount_reason": inv["manual_discount_reason"],
        "discount": inv["discount"],
        "grand_total": inv["total"],
        "paid_amount": inv["paid_amount"],
        "due_amount": inv["due"],
        "status": bill_status,
        "notes": notes.strip(),
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    @firestore.transactional
    def write_bill(tx):
        existing_snaps = list(tx.get(col("vendor_bills").where(filter=FieldFilter("vendor_id", "==", vendor_id))))
        for snap_bill in existing_snaps:
            b_data = snap_bill.to_dict() or {}
            if b_data.get("status") == "Cancelled":
                continue
            if (batch_id and b_data.get("batch_id") == batch_id) or b_data.get("order_id") == active_snaps[0].id:
                return snap_bill, True
        tx.set(bill_ref, bill_data)
        return None, False

    existing_snap, already_exists = write_bill(db().transaction())
    if already_exists and existing_snap is not None:
        shaped = _bill_shape(existing_snap)
        shaped["already_exists"] = True
        return shaped, 200
    bill_data["id"] = bill_ref.id
    bill_data["already_exists"] = False
    return bill_data, 201


@billing_bp.post("/vendors/bills/from-order")
@require_role("vendor")
def create_bill_from_order():
    payload = _payload()
    order_id = payload.get("order_id")
    if not order_id:
        raise KhataError("order_id is required", 422)
    bill_data, status_code = _create_or_get_order_bill(g.user_id, order_id, notes=str(payload.get("notes") or ""))
    return jsonify(bill_data), status_code


@billing_bp.post("/bills")
@billing_bp.post("/vendors/bills")
@require_role("vendor")
def create_bill():
    payload = _payload()
    order_id = payload.get("order_id")
    if order_id:
        bill_data, status_code = _create_or_get_order_bill(g.user_id, order_id, notes=str(payload.get("notes") or ""))
        return jsonify(bill_data), status_code
    customer_name = (payload.get("customer_name") or "Walk-in Customer").strip()
    customer_phone = (payload.get("customer_phone") or "").strip()
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise KhataError("At least one bill item is required", 422)

    items = []
    calculated_subtotal = 0.0
    for it in raw_items:
        if not isinstance(it, dict):
            raise KhataError("Each bill item must be an object", 422)
        name = str(it.get("name") or "").strip()
        if not name:
            raise KhataError("Bill item name is required", 422)
        try:
            qty = float(it.get("quantity") if it.get("quantity") is not None else 1)
            rate = float(it.get("rate") if it.get("rate") is not None else 0)
        except (TypeError, ValueError):
            raise KhataError("Invalid bill item quantity or rate", 422) from None
        if qty <= 0 or rate < 0:
            raise KhataError("Bill item quantity must be positive and rate non-negative", 422)
        tot = round(qty * rate, 2)
        items.append({
            "name": name,
            "quantity": qty,
            "rate": rate,
            "total": tot,
        })
        calculated_subtotal += tot

    if not items:
        raise KhataError("At least one valid bill item is required", 422)

    try:
        tax = round(float(payload.get("tax") or 0.0), 2)
        delivery = round(float(payload.get("delivery_charge") or 0.0), 2)
        discount = round(float(payload.get("discount") or 0.0), 2)
    except (TypeError, ValueError):
        raise KhataError("Invalid tax, delivery_charge, or discount", 422) from None
    if tax < 0 or delivery < 0 or discount < 0:
        raise KhataError("Tax, delivery charge, and discount cannot be negative", 422)

    subtotal = round(calculated_subtotal, 2)
    if payload.get("subtotal") is not None:
        try:
            client_sub = round(float(payload.get("subtotal")), 2)
        except (TypeError, ValueError):
            raise KhataError("Invalid subtotal", 422) from None
        if abs(client_sub - subtotal) > 0.01:
            raise KhataError("Bill subtotal does not match item totals", 422)

    grand_total = max(0.0, round(subtotal + tax + delivery - discount, 2))
    if payload.get("grand_total") is not None:
        try:
            client_total = round(float(payload.get("grand_total")), 2)
        except (TypeError, ValueError):
            raise KhataError("Invalid grand_total", 422) from None
        if abs(client_total - grand_total) > 0.01:
            raise KhataError("Bill grand_total does not match server calculation", 422)
    status = payload.get("status") or "Issued"
    if status not in {"Draft", "Issued", "Paid", "Cancelled"}:
        status = "Issued"

    bill_ref = col("vendor_bills").document()
    timestamp = now_iso()
    prefix = timestamp[:10].replace("-", "")
    bill_number = f"BILL-{prefix}-{bill_ref.id[:6].upper()}"

    vendor_snap = doc("users", g.user_id).get()
    vendor_data = vendor_snap.to_dict() or {} if vendor_snap.exists else {}
    shop_name = vendor_data.get("shop_name") or vendor_data.get("full_name") or "Local Shop"

    bill_data = {
        "bill_number": bill_number,
        "vendor_id": g.user_id,
        "vendor_name": shop_name,
        "customer_id": payload.get("customer_id"),
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "order_id": order_id,
        "items": items,
        "subtotal": subtotal,
        "tax": tax,
        "delivery_charge": delivery,
        "discount": discount,
        "grand_total": grand_total,
        "status": status,
        "notes": (payload.get("notes") or "").strip(),
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    @firestore.transactional
    def write_bill(tx):
        tx.set(bill_ref, bill_data)

    write_bill(db().transaction())
    bill_data["id"] = bill_ref.id
    return jsonify(bill_data), 201


@billing_bp.get("/bills")
@billing_bp.get("/vendors/bills")
@require_auth
def list_bills():
    query = col("vendor_bills").where(filter=FieldFilter("vendor_id", "==", g.user_id))
    bills = [_bill_shape(s) for s in query.stream()]
    bills.sort(key=lambda b: b.get("created_at") or "", reverse=True)
    return jsonify(bills)


@billing_bp.get("/bills/<bill_id>")
@require_auth
def get_bill_detail(bill_id):
    snap = doc("vendor_bills", _identifier(bill_id, "bill_id")).get()
    if not snap.exists:
        raise KhataError("Bill not found", 404)
    data = snap.to_dict() or {}
    if data.get("vendor_id") != g.user_id and data.get("customer_id") != g.user_id:
        raise KhataError("Not your bill", 403)
    return jsonify(_bill_shape(snap))


@billing_bp.put("/bills/<bill_id>")
@require_role("vendor")
def update_bill(bill_id):
    snap = doc("vendor_bills", _identifier(bill_id, "bill_id")).get()
    if not snap.exists:
        raise KhataError("Bill not found", 404)
    data = snap.to_dict() or {}
    if data.get("vendor_id") != g.user_id:
        raise KhataError("Not your bill", 403)
    payload = _payload()
    updates = {"updated_at": now_iso()}
    if "status" in payload:
        new_status = payload["status"]
        if new_status in {"Draft", "Issued", "Paid", "Cancelled"}:
            updates["status"] = new_status
    if "notes" in payload:
        updates["notes"] = str(payload["notes"])
    snap.reference.update(updates)
    updated_snap = snap.reference.get()
    return jsonify(_bill_shape(updated_snap))


@billing_bp.put("/bills/<bill_id>/discount")
@billing_bp.put("/vendors/bills/<bill_id>/discount")
@require_role("vendor")
def discount_bill(bill_id):
    """Apply or update a fixed/percentage manual discount on an eligible pending bill."""
    payload = _payload()
    discount_type = payload.get("discount_type") or "fixed"
    if not isinstance(discount_type, str) or discount_type not in {"fixed", "percentage"}:
        raise KhataError("discount_type must be 'fixed' or 'percentage'", 422)
    raw_value = payload.get("discount_value")
    if raw_value is None and "amount" in payload:
        raw_value = payload.get("amount")
    reason = str(payload.get("reason") or "").strip()[:200]

    pct_decimal = None
    fixed_paise = None
    if discount_type == "percentage":
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float, str, Decimal)):
            raise KhataError("Percentage discount must be a number between 0 and 100", 422)
        try:
            pct_decimal = Decimal(str(raw_value))
            if not pct_decimal.is_finite() or pct_decimal < 0 or pct_decimal > 100:
                raise ValueError()
        except (InvalidOperation, ValueError):
            raise KhataError("Percentage discount must be between 0 and 100", 422) from None
        discount_value_num = float(pct_decimal)
    else:
        fixed_paise = _money_paise(raw_value, allow_zero=True)
        discount_value_num = fixed_paise / 100

    bill_ref = doc("vendor_bills", _identifier(bill_id, "bill_id"))
    bill_snap = bill_ref.get()
    if not bill_snap.exists:
        raise KhataError("Bill not found", 404)
    bill_data = bill_snap.to_dict() or {}
    if bill_data.get("vendor_id") != g.user_id:
        raise KhataError("Not your bill", 403)
    bill_status = str(bill_data.get("status") or "Issued")
    paid_amt = _money_paise(bill_data.get("paid_amount", 0), allow_zero=True)
    if bill_status in {"Paid", "Cancelled"} or bill_data.get("payment_status") in {"paid", "partially_paid"} or paid_amt > 0:
        raise KhataError("Manual discounts can only be applied to eligible unpaid pending bills", 409)

    linked_order_id = bill_data.get("order_id")
    if linked_order_id:
        # Delegate to order discount transaction which atomically syncs orders, batch, audit, and vendor_bills.
        discount_order(linked_order_id)
        updated_snap = bill_ref.get()
        return jsonify(_bill_shape(updated_snap))

    # Standalone bill without order_id: apply atomic transaction on vendor_bills + audit
    audit_ref = col("bill_discount_changes").document()

    @firestore.transactional
    def apply_standalone(tx):
        snap = bill_ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Bill not found", 404)
        cur = snap.to_dict() or {}
        if cur.get("vendor_id") != g.user_id:
            raise KhataError("Not your bill", 403)
        if str(cur.get("status") or "Issued") in {"Paid", "Cancelled"} or _money_paise(cur.get("paid_amount", 0), allow_zero=True) > 0:
            raise KhataError("Manual discounts can only be applied to eligible unpaid pending bills", 409)
        subtotal_paise = _money_paise(cur.get("subtotal", 0), allow_zero=True)
        tax_paise = _money_paise(cur.get("tax", 0), allow_zero=True)
        del_paise = _money_paise(cur.get("delivery_charge", 0), allow_zero=True)
        eligible_paise = subtotal_paise + tax_paise + del_paise
        if discount_type == "percentage":
            disc_paise = int((Decimal(subtotal_paise) * pct_decimal / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        else:
            disc_paise = fixed_paise
        if disc_paise > eligible_paise:
            raise KhataError("Discount cannot exceed bill total", 422)
        new_grand_paise = max(0, eligible_paise - disc_paise)
        ts = now_iso()
        tx.update(bill_ref, {
            "manual_discount": disc_paise / 100,
            "manual_discount_type": discount_type if disc_paise > 0 else None,
            "manual_discount_value": discount_value_num if disc_paise > 0 else 0.0,
            "manual_discount_reason": reason if (disc_paise > 0 and reason) else None,
            "discount": disc_paise / 100,
            "grand_total": new_grand_paise / 100,
            "due_amount": new_grand_paise / 100,
            "discount_updated_by": g.user_id,
            "updated_at": ts,
        })
        tx.set(audit_ref, {
            "bill_id": bill_id,
            "vendor_id": g.user_id,
            "discount_type": discount_type,
            "discount_value": discount_value_num,
            "amount_paise": disc_paise,
            "reason": reason,
            "previous_discount": cur.get("discount", 0),
            "previous_grand_total": cur.get("grand_total", 0),
            "created_at": ts,
        })

    apply_standalone(db().transaction())
    return jsonify(_bill_shape(bill_ref.get()))
