"""Credits menu: look up a customer and view/print their credit statement."""
import io
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from . import accounting, audit, customer_credit, models, settings_store
from .database import get_db
from .deps import get_current_user, is_admin, is_staff, safe_back_url, url_with
from .pos import _invoice_taken, _money, _vat_of
from .sales import MANILA, SETTLE_METHODS, _resolve_settlement_datetime
from .search_utils import invoice_display_ilike
from .templating import templates

DR_BOOKLETS = ("DRS", "DRB")

router = APIRouter()

PAGE_SIZE = 15


def _settled_for(db: Session, sale_ids):
    if not sale_ids:
        return {}
    rows = (
        db.query(models.ReceivableSettlement.sale_id, func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
        .filter(models.ReceivableSettlement.sale_id.in_(sale_ids))
        .group_by(models.ReceivableSettlement.sale_id)
        .all()
    )
    return {sid: Decimal(amt) for sid, amt in rows}


@router.get("/credits", response_class=HTMLResponse)
def credits_search(
    request: Request,
    q: str = "",
    page: int = 1,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    q = (q or "").strip()
    page = max(page, 1)
    query = (
        db.query(models.Customer)
        .join(models.Sale, models.Sale.customer_id == models.Customer.id)
        .filter(models.Sale.receivable_amount > 0)
        .distinct()
    )
    if q:
        # Matches by customer name OR by a payment reference/cheque # recorded
        # against one of their credit sales — so a receipt in hand with just
        # a GCash/bank ref # on it is enough to find which customer (and
        # invoice) it was applied to, paid off or not.
        ref_customer_ids = (
            db.query(models.Sale.customer_id)
            .join(models.ReceivableSettlement, models.ReceivableSettlement.sale_id == models.Sale.id)
            .filter(
                or_(
                    models.ReceivableSettlement.ref_no.ilike(f"%{q}%"),
                    models.ReceivableSettlement.cheque_no.ilike(f"%{q}%"),
                )
            )
        )
        query = query.filter(
            or_(models.Customer.name.ilike(f"%{q}%"), models.Customer.id.in_(ref_customer_ids))
        )
    total = query.count()
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)
    customers = (
        query.order_by(models.Customer.name)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )

    # outstanding per listed customer, plus (only when searching) which of
    # their settlements actually matched the reference # typed in — shown so
    # a name-only match isn't confused with a ref-number hit.
    outstanding = {}
    ref_matches = {}
    for c in customers:
        sales = db.query(models.Sale).filter(models.Sale.customer_id == c.id, models.Sale.receivable_amount > 0).all()
        settled = _settled_for(db, [s.id for s in sales])
        bal = sum(((s.receivable_amount or 0) - settled.get(s.id, 0) for s in sales), Decimal("0"))
        outstanding[c.id] = bal
        if q:
            matches = (
                db.query(models.ReceivableSettlement)
                .filter(
                    models.ReceivableSettlement.sale_id.in_([s.id for s in sales]),
                    or_(
                        models.ReceivableSettlement.ref_no.ilike(f"%{q}%"),
                        models.ReceivableSettlement.cheque_no.ilike(f"%{q}%"),
                    ),
                )
                .all()
            )
            if matches:
                ref_matches[c.id] = matches

    return templates.TemplateResponse(
        "credits/search.html",
        {"request": request, "app_name": request.app.title, "user": user, "customers": customers,
         "outstanding": outstanding, "ref_matches": ref_matches, "q": q, "page": page, "pages": pages},
    )


@router.get("/credits/references", response_class=HTMLResponse)
def credit_references(
    request: Request, q: str = "", page: int = 1, undone: int = 0, undo_error: int = 0, back: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Every credit payment that has a reference # (or cheque #) on file,
    newest first — a straight list to scan or search, for when you're
    holding a receipt and want to confirm which customer/invoice it paid
    without knowing the customer's name."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    q = (q or "").strip()
    page = max(page, 1)

    has_ref = or_(
        func.coalesce(models.ReceivableSettlement.ref_no, "") != "",
        func.coalesce(models.ReceivableSettlement.cheque_no, "") != "",
    )
    query = (
        db.query(models.ReceivableSettlement)
        .join(models.Sale, models.ReceivableSettlement.sale_id == models.Sale.id)
        .outerjoin(models.Customer, models.Sale.customer_id == models.Customer.id)
        .filter(has_ref)
    )
    if q:
        query = query.filter(
            or_(
                models.ReceivableSettlement.ref_no.ilike(f"%{q}%"),
                models.ReceivableSettlement.cheque_no.ilike(f"%{q}%"),
                invoice_display_ilike(models.Sale.receipt_type, models.Sale.invoice_no, q),
                models.Customer.name.ilike(f"%{q}%"),
            )
        )
    total = query.count()
    # Across every matching payment, not just this page — so a search for one
    # customer or cheque # shows everything it paid in total.
    total_amount = query.with_entities(
        func.coalesce(func.sum(models.ReceivableSettlement.amount), 0)).scalar() or 0
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)
    settlements = (
        query.order_by(models.ReceivableSettlement.created_at.desc())
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )

    undoable = {st.id: (is_staff(user) and _settlement_is_undoable(db, st)) for st in settlements}

    return templates.TemplateResponse(
        "credits/references.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "settlements": settlements, "q": q, "page": page, "pages": pages, "total": total,
         "total_amount": total_amount, "undoable": undoable, "undone": undone, "undo_error": undo_error,
         "back": safe_back_url(back, "/credits")},
    )


def _statement_rows(db: Session, customer_id: int, show_paid: int = 0):
    """The statement's invoice rows and totals. Fully paid invoices are left
    out unless `show_paid` — the statement is what the customer still owes.
    Returns (rows, credit total, paid total, outstanding total, paid hidden)."""
    sales = (
        db.query(models.Sale)
        .filter(models.Sale.customer_id == customer_id, models.Sale.receivable_amount > 0)
        .order_by(models.Sale.id)
        .all()
    )
    settled = _settled_for(db, [s.id for s in sales])
    rows = []
    paid_hidden = 0
    orig_total = paid_total = out_total = Decimal("0")
    for s in sales:
        orig = s.receivable_amount or Decimal("0")
        paid = settled.get(s.id, Decimal("0"))
        outstanding = orig - paid
        if outstanding <= 0 and not show_paid:
            paid_hidden += 1
            continue
        rows.append({"sale": s, "orig": orig, "paid": paid, "outstanding": outstanding})
        orig_total += orig
        paid_total += paid
        out_total += outstanding
    return rows, orig_total, paid_total, out_total, paid_hidden


@router.get("/credits/{customer_id:int}", response_class=HTMLResponse)
def credit_statement(
    customer_id: int, request: Request, undone: int = 0, undo_error: int = 0, back: str = "",
    credit_error: int = 0, credit_done: int = 0, show_paid: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """`back` is the page the statement was opened from (the Credits list,
    Payment References, Collect Payment, a receipt, a cheque...) for its
    "← Back" button; without one it goes to the Credits list."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)

    rows, orig_total, paid_total, out_total, paid_hidden = _statement_rows(db, customer_id, show_paid)
    sales = [r["sale"] for r in rows]

    # Every individual payment AND return/exchange applied against these
    # invoices — so a customer can point at "I returned 5 hammers on the
    # 28th" instead of just seeing a Paid total that moved with no
    # explanation.
    settlements = (
        db.query(models.ReceivableSettlement)
        .filter(models.ReceivableSettlement.sale_id.in_([s.id for s in sales]))
        .order_by(models.ReceivableSettlement.created_at)
        .all()
    ) if sales else []

    # Older settlements (recorded before source_sale_id was tracked) don't
    # carry that link — this backfills a candidate list of this customer's
    # own refund/exchange transactions against these invoices, to match up
    # by amount below.
    related_returns = (
        db.query(models.Sale)
        .filter(models.Sale.original_sale_id.in_([s.id for s in sales]), models.Sale.txn_type.in_(("refund", "exchange")))
        .all()
    ) if sales else []

    # For a credit_note settlement, list exactly which product(s) came back —
    # a refund's lines are all returned; an exchange's are mixed, so only the
    # negative-qty side (what went back) counts as "returned" here.
    returned_items = {}
    for st in settlements:
        if st.method != "credit_note":
            continue
        source_sale = st.source_sale
        if not source_sale:
            source_sale = next(
                (r for r in related_returns if r.original_sale_id == st.sale_id and abs(r.total or 0) == st.amount),
                None,
            )
        if not source_sale:
            continue
        items = []
        for ln in source_sale.lines:
            if source_sale.txn_type == "refund" or (ln.qty or 0) < 0:
                items.append({"name": ln.product_name, "qty": abs(ln.qty or 0), "unit": ln.unit_name})
        returned_items[st.id] = items

    undoable = {st.id: (is_staff(user) and _settlement_is_undoable(db, st)) for st in settlements}

    return templates.TemplateResponse(
        "credits/statement.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "customer": customer, "rows": rows, "settlements": settlements, "returned_items": returned_items,
            "orig_total": orig_total, "paid_total": paid_total, "out_total": out_total,
            "undoable": undoable, "undone": undone, "undo_error": undo_error,
            "show_paid": show_paid, "paid_hidden": paid_hidden,
            "paid_toggle_url": url_with(str(request.url), show_paid=None if show_paid else 1,
                                        undone=None, undo_error=None, credit_error=None, credit_done=None),
            "back": safe_back_url(back, "/credits"),
            **_credit_ctx(db, user, customer), "credit_error": credit_error, "credit_done": credit_done,
            "methods": SETTLE_METHODS, "today_iso": datetime.now(MANILA).date().isoformat(),
        },
    )


def _credit_ctx(db: Session, user, customer) -> dict:
    rows = (
        db.query(models.CustomerCredit)
        .filter(models.CustomerCredit.customer_id == customer.id)
        .order_by(models.CustomerCredit.created_at, models.CustomerCredit.id)
        .all()
    )
    return {
        "credit_rows": rows,
        "credit_balance": sum((r.amount for r in rows), Decimal("0")),
        "credit_labels": customer_credit.KIND_LABELS,
        "credit_undoable": {r.id: is_staff(user) and _credit_undoable(db, r) for r in rows},
    }


@router.get("/credits/{customer_id:int}/pdf")
def credit_statement_pdf(customer_id: int, show_paid: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A simple downloadable PDF of the customer's credit statement — the
    same columns as the on-screen statement (Invoice #, Date, Sale Total,
    Credit, Paid, Outstanding), just as a file instead of print-to-PDF."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)

    stmt_rows, orig_total, paid_total, out_total, _ = _statement_rows(db, customer_id, show_paid)
    rows = [(r["sale"], r["orig"], r["paid"], r["outstanding"]) for r in stmt_rows]

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from .pdf_utils import letterhead

    biz = settings_store.get_all(db)
    as_of = rows[0][0].created_at.strftime("%b %d, %Y") if rows and rows[0][0].created_at else ""
    doc_meta = [f"As of: {as_of}"] if as_of else []

    party_lines = [customer.name]
    if customer.tin:
        party_lines.append(f"TIN {customer.tin}")
    if customer.address:
        party_lines.append(customer.address)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=18 * mm, bottomMargin=18 * mm, leftMargin=18 * mm, rightMargin=18 * mm)
    styles = getSampleStyleSheet()
    elements = letterhead(biz, "Statement of Account", doc_meta, "Customer", party_lines)

    table_data = [["Invoice #", "Date", "Sale Total", "Credit", "Paid", "Outstanding"]]
    for s, orig, paid, outstanding in rows:
        date_str = s.created_at.strftime("%b %d, %Y") if s.created_at else "-"
        table_data.append([s.invoice_no, date_str, f"{(s.total or 0):,.2f}", f"{orig:,.2f}", f"{paid:,.2f}", f"{outstanding:,.2f}"])
    table_data.append(["Totals", "", "", f"{orig_total:,.2f}", f"{paid_total:,.2f}", f"{out_total:,.2f}"])

    table = Table(table_data, colWidths=[70, 80, 85, 85, 85, 88], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F6FEB")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cccccc")),
        ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elements.append(table)
    elements.append(Spacer(1, 14))
    elements.append(Paragraph(f"<b>Outstanding balance: {out_total:,.2f}</b>", styles["Heading3"]))

    doc.build(elements)
    buf.seek(0)
    safe_name = "".join(c for c in customer.name if c.isalnum() or c in (" ", "_", "-")).strip() or "customer"
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}_statement.pdf"'},
    )


@router.get("/credits/{customer_id:int}/export.xlsx")
def credit_statement_excel(customer_id: int, show_paid: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Excel copy of the on-screen statement: one row per credit invoice
    (Invoice #, Date, Sale Total, Credit, Paid, Outstanding) plus totals."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)

    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    rows, orig_total, paid_total, out_total, _ = _statement_rows(db, customer_id, show_paid)
    sales = [r["sale"] for r in rows]

    biz = settings_store.get_all(db)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Statement"
    ws.append([biz.get("business_name") or "Statement of Account"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append(["Statement of Account"])
    ws.append([f"Customer: {customer.name}"])
    if customer.tin:
        ws.append([f"TIN: {customer.tin}"])
    if customer.address:
        ws.append([customer.address])
    if sales and sales[0].created_at:
        ws.append([f"As of {sales[0].created_at.strftime('%b %d, %Y')}"])
    ws.append([])

    ws.append(["Invoice #", "Date", "Sale Total", "Credit", "Paid", "Outstanding"])
    header_row = ws.max_row
    fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[header_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill

    money_fmt = '#,##0.00'
    for r in rows:
        s = r["sale"]
        ws.append([
            s.invoice_no,
            s.created_at.date() if s.created_at else None,
            float(s.total or 0), float(r["orig"]), float(r["paid"]), float(r["outstanding"]),
        ])
        ws.cell(row=ws.max_row, column=2).number_format = "mmm dd, yyyy"
        for col in range(3, 7):
            ws.cell(row=ws.max_row, column=col).number_format = money_fmt

    ws.append(["", "Totals", None, float(orig_total), float(paid_total), float(out_total)])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for col in range(3, 7):
        ws.cell(row=ws.max_row, column=col).number_format = money_fmt
    ws.append([])
    ws.append(["", "", "", "", "Outstanding balance", float(out_total)])
    ws.cell(row=ws.max_row, column=5).font = Font(bold=True)
    ws.cell(row=ws.max_row, column=6).font = Font(bold=True)
    ws.cell(row=ws.max_row, column=6).number_format = money_fmt

    for i, w in enumerate([14, 15, 15, 15, 18, 16], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)

    buf = io.BytesIO()
    wb.save(buf)
    safe_name = "".join(c for c in customer.name if c.isalnum() or c in (" ", "_", "-")).strip() or "customer"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}_statement.xlsx"'},
    )


def _outstanding_sales(db: Session, customer_id: int):
    """This customer's still-owed invoices, oldest first — settling the
    whole balance pays these off in the order they were incurred."""
    sales = (
        db.query(models.Sale)
        .filter(models.Sale.customer_id == customer_id, models.Sale.receivable_amount > 0)
        .order_by(models.Sale.id)
        .all()
    )
    settled = _settled_for(db, [s.id for s in sales])
    out = []
    for s in sales:
        outstanding = (s.receivable_amount or Decimal("0")) - settled.get(s.id, Decimal("0"))
        if outstanding > 0:
            out.append((s, outstanding))
    return out


def _si_open_amounts(db: Session, sales) -> dict:
    """How much of each DR an SI can still cover: what's been PAID on it
    (its total less what's still owed) minus what earlier SIs already
    covered — an SI is written for the payment collected, so a part-paid DR
    goes on an SI for the paid part now and the rest on a later SI when it's
    paid. A DR with nothing paid on it yet can go on an SI whole — the
    customer asked for the SI first and pays later (the SI is paperwork and
    VAT only; what's owed doesn't change). Voided SIs don't count.
    Returns {sale_id: amount}, amount > 0 only."""
    sales = list(sales)
    if not sales:
        return {}
    ids = [s.id for s in sales]
    settled = _settled_for(db, ids)
    covered = dict(
        db.query(models.SiApplication.dr_sale_id, func.sum(models.SiApplication.amount))
        .join(models.Sale, models.Sale.id == models.SiApplication.si_sale_id)
        .filter(models.SiApplication.dr_sale_id.in_(ids), models.Sale.is_voided.is_(False))
        .group_by(models.SiApplication.dr_sale_id).all()
    )
    out = {}
    for s in sales:
        owed = max((s.receivable_amount or Decimal("0")) - settled.get(s.id, Decimal("0")), Decimal("0"))
        paid = (s.total or Decimal("0")) - owed
        basis = (s.total or Decimal("0")) if paid <= 0 else paid   # unpaid: SI before payment
        open_amount = basis - Decimal(str(covered.get(s.id) or 0))
        if open_amount > 0:
            out[s.id] = open_amount
    return out


@router.get("/credits/collect", response_class=HTMLResponse)
def collect_payment(
    request: Request, q: str = "", customer_id: int = 0, si_error: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """One-page shortcut for the common case — search a customer, see what
    they still owe, tick some or all of it, pay right there — without
    detouring through their full statement first. Submits straight to the
    existing /pay-selected endpoint (same checkboxes-to-sale_ids shape the
    statement page's own picker already produces), so there's no second copy
    of the settlement/posting logic to keep in sync."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id) if customer_id else None
    return _render_collect(request, db, user, q=q, customer=customer, si_error=si_error)


def _render_collect(request: Request, db: Session, user, *, q: str = "", customer=None, si_error: str = "",
                    error: str = "", posted: dict = None, status_code: int = 200):
    """The Collect Payment page. `posted` is a payment that was just turned
    back — its ticks, method and cheque details are put back as typed."""
    q = (q or "").strip()
    matches = []
    match_totals = {}
    owed = []
    total = Decimal("0")
    si_eligible_ids = set()
    si_only = []
    si_open = {}
    if customer:
        owed = _outstanding_sales(db, customer.id)
        total = sum((o for _, o in owed), Decimal("0"))
        # A DR can have Output VAT recognized (an SI issued against it) for
        # what's been paid on it and no SI has covered yet — see
        # _si_open_amounts / issue_si. A plain SI invoice never needs this (it
        # already carries its own VAT from encoding). Fully-paid DRs are
        # listed below the outstanding ones for ticking: the shop encodes the
        # payment first and writes the SI when the customer collects it.
        owed_drs = [s for s, _ in owed if (s.receipt_type or "").upper() in DR_BOOKLETS]
        owed_ids = {s.id for s, _ in owed}
        si_only = [
            s for s in db.query(models.Sale)
            .filter(models.Sale.customer_id == customer.id,
                    models.Sale.is_voided.is_(False),
                    func.upper(models.Sale.receipt_type).in_(DR_BOOKLETS))
            .order_by(models.Sale.created_at.desc())
            .all()
            if s.id not in owed_ids
        ]
        si_open = _si_open_amounts(db, owed_drs + si_only)
        si_only = [s for s in si_only if s.id in si_open]
        si_eligible_ids = set(si_open)
    elif q:
        matches = (
            db.query(models.Customer)
            .join(models.Sale, models.Sale.customer_id == models.Customer.id)
            # A customer with a DR is listed even when fully paid, so an SI
            # can still be issued for it when they ask for one.
            .filter((models.Sale.receivable_amount > 0) | func.upper(models.Sale.receipt_type).in_(DR_BOOKLETS),
                    models.Customer.name.ilike(f"%{q}%"))
            .distinct()
            .order_by(models.Customer.name)
            .limit(20)
            .all()
        )
        match_totals = {c.id: sum((o for _, o in _outstanding_sales(db, c.id)), Decimal("0")) for c in matches}
    return templates.TemplateResponse(
        "credits/collect.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "q": q, "customer": customer, "matches": matches, "match_totals": match_totals,
            "owed": owed, "total": total, "methods": SETTLE_METHODS, "si_only": si_only,
            "si_eligible_ids": si_eligible_ids, "si_open": si_open, "si_error": si_error,
            "today_iso": datetime.now(MANILA).date().isoformat(),
            "is_admin": is_admin(user), "error": error, "posted": posted,
            "credit_balance": customer_credit.balance(db, customer.id) if customer else Decimal("0"),
        },
        status_code=status_code,
    )


@router.post("/credits/{customer_id:int}/issue-si")
def issue_si(
    customer_id: int, request: Request,
    dr_sale_ids: list[str] = Form([]), si_invoice_no: str = Form(""), si_date: str = Form(""),
    si_vat: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Issue a single consolidated SI recognizing Output VAT on one or more
    DR sales, at collection — a DR itself is never allowed to carry VAT
    (see pos._finalize_sale). Pure paperwork/VAT event: doesn't touch the
    DRs' own receivable/settlement history, which keeps working exactly as
    it does today via /pay-selected, completely independent of this.
    `si_date` optionally backdates the SI (and its Output VAT posting) to
    the day it was actually paid, instead of the day it's being encoded —
    same pattern as payment_date on /pay-selected."""
    def _back(err=None):
        suffix = f"&si_error={quote(err)}" if err else ""
        return RedirectResponse(f"/credits/collect?customer_id={customer_id}{suffix}", status_code=status.HTTP_302_FOUND)

    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits/collect", status_code=302)

    si_invoice_no = (si_invoice_no or "").strip()
    if not si_invoice_no:
        return _back("Enter the SI's own invoice number.")
    if _invoice_taken(db, si_invoice_no, "SI"):
        return _back(f"Invoice number '{si_invoice_no}' is already used in the SI booklet.")

    ids = {int(i) for i in dr_sale_ids if i.isdigit()}
    if not ids:
        return _back("Tick at least one Delivery Receipt to issue an SI for.")

    si_dt, date_err = _resolve_settlement_datetime(si_date)
    if date_err:
        return _back(date_err)

    # Re-derive eligibility server-side — never trust which boxes the client
    # says were checked. Same rule as the GET page: still outstanding for
    # this customer, a DR booklet, and not already covered by another SI.
    drs = (
        db.query(models.Sale)
        .filter(models.Sale.id.in_(ids), models.Sale.customer_id == customer.id)
        .all()
    )
    drs = [s for s in drs if not s.is_voided and (s.receipt_type or "").upper() in DR_BOOKLETS]
    # Each DR goes on the SI for only what's been paid on it and not yet
    # covered by another SI (see _si_open_amounts) — a part-paid DR's
    # remainder waits for a later SI.
    open_amounts = _si_open_amounts(db, drs)
    drs = [s for s in drs if s.id in open_amounts]
    if not drs:
        return _back("None of the selected invoices have a paid amount left to put on an SI — refresh and try again.")

    def share(dr):  # the part of this DR the SI covers, 1 = all of it
        return open_amounts[dr.id] / dr.total if dr.total else Decimal("1")

    subtotal = sum(((s.subtotal or Decimal("0")) * share(s) for s in drs), Decimal("0"))
    discount_total = sum(((s.discount_total or Decimal("0")) * share(s) for s in drs), Decimal("0"))
    total = sum((open_amounts[s.id] for s in drs), Decimal("0"))
    computed_vat = _vat_of(total)
    vat_amount = computed_vat
    # The SI is handwritten: when the VAT written on it differs from the
    # 12/112 computed here (rounding, or how it was worked out on paper),
    # the books follow what's written on the SI.
    raw_vat = (si_vat or "").replace(",", "").replace("₱", "").strip()
    if raw_vat:
        try:
            vat_amount = _money(Decimal(raw_vat))
        except Exception:
            return _back("Enter the VAT written on the SI as a number, e.g. 14174.68.")
        if vat_amount <= 0 or vat_amount >= total:
            return _back(f"The VAT written on the SI (₱{vat_amount:,.2f}) has to be more than ₱0 and less than the SI total ₱{total:,.2f}.")
    net_amount = total - vat_amount

    si = models.Sale(
        invoice_no=si_invoice_no, receipt_type="SI", txn_type="si",
        customer_id=customer.id, customer_name=customer.name, cashier_id=user.id,
        subtotal=_money(subtotal), discount_total=_money(discount_total),
        vat_amount=vat_amount, net_amount=net_amount, total=_money(total),
        receivable_amount=Decimal("0"),
    )
    if si_dt:
        si.created_at = si_dt
    for dr in drs:
        part = share(dr)
        for ln in dr.lines:
            # A part-paid DR's lines go on at that part (qty and amount scaled).
            si.lines.append(models.SaleLine(
                product_id=ln.product_id, product_name=ln.product_name, unit_name=ln.unit_name,
                unit_factor=ln.unit_factor,
                qty=ln.qty if part == 1 else (Decimal(str(ln.qty or 0)) * part).quantize(Decimal("0.001")),
                unit_price=ln.unit_price, discount=ln.discount if part == 1 else _money(Decimal(str(ln.discount or 0)) * part),
                line_total=ln.line_total if part == 1 else _money(Decimal(str(ln.line_total or 0)) * part),
                is_vat=True, price_tier=ln.price_tier, unit_cost=ln.unit_cost,
            ))
    db.add(si)
    db.flush()

    for dr in drs:
        db.add(models.SiApplication(si_sale_id=si.id, dr_sale_id=dr.id, amount=open_amounts[dr.id]))

    try:
        accounting.post_si_conversion(db, si, entered_by_id=user.id, txn_date=si_dt.date() if si_dt else None)
    except accounting.PostingError as e:
        db.rollback()
        return _back(str(e))

    audit.record(
        db, user=user, request=request, action="create", entity_type="sale",
        entity_id=si.id, entity_label=si.invoice_no,
        summary=f"Issued SI {si.invoice_no} — Output VAT ₱{vat_amount} on {len(drs)} DR(s): "
                + ", ".join(dr.invoice_no for dr in drs)
                + (f" (VAT as written on the SI; computed was ₱{computed_vat})" if vat_amount != computed_vat else ""),
    )
    db.commit()
    return RedirectResponse(f"/credits/collect?customer_id={customer_id}", status_code=status.HTTP_302_FOUND)


@router.get("/credits/{customer_id:int}/pay-full", response_class=HTMLResponse)
def pay_full_form(customer_id: int, request: Request, back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)
    owed = _outstanding_sales(db, customer_id)
    total = sum((o for _, o in owed), Decimal("0"))
    return templates.TemplateResponse(
        "credits/pay_full.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "customer": customer, "owed": owed, "total": total, "methods": SETTLE_METHODS, "error": None,
            "payment_date": "", "today_iso": datetime.now(MANILA).date().isoformat(),
            "back": safe_back_url(back, f"/credits/{customer_id}"),
        },
    )


def _apply_batch_payment(db: Session, user, customer, targets, method: str, ref_no, form) -> str | None:
    """Settles every (sale, outstanding) pair in `targets` in full — shared by
    Pay Full (all outstanding invoices) and Pay Selected (just the checked
    ones). Cheque opens ONE PDC for the combined total, with one
    PdcApplication row per invoice it's covering — a physical cheque is one
    piece of paper, not one per invoice. Returns an error string, or None on
    success (caller still has to commit)."""
    cheque_date = None
    if method == "cheque":
        raw_date = (form.get("cheque_date") or "").strip()
        try:
            cheque_date = date.fromisoformat(raw_date)
        except ValueError:
            return "Enter a valid cheque date (the date printed on the cheque)."

    payment_dt, date_err = _resolve_settlement_datetime(form.get("payment_date"))
    if date_err:
        return date_err

    if method == "cheque":
        total = sum((o for _, o in targets), Decimal("0"))
        pdc = models.PostDatedCheque(
            direction="received", amount=total,
            bank=(form.get("bank") or "").strip() or None,
            cheque_no=(form.get("cheque_no") or "").strip() or None,
            cheque_date=cheque_date,
            customer_id=customer.id,
            created_by=user.id,
        )
        db.add(pdc)
        db.flush()
        for sale, outstanding in targets:
            db.add(models.PdcApplication(pdc_id=pdc.id, sale_id=sale.id, amount=outstanding))
    else:
        for sale, outstanding in targets:
            settlement = models.ReceivableSettlement(
                sale_id=sale.id, method=method, amount=outstanding, ref_no=ref_no, cashier_id=user.id,
            )
            if payment_dt:
                settlement.created_at = payment_dt
            db.add(settlement)
            try:
                entry = accounting.post_receivable_settlement(
                    db, sale, amount=outstanding, method=method, entered_by_id=user.id,
                    txn_date=payment_dt.date() if payment_dt else None,
                )
                if entry:
                    settlement.journal_entry_id = entry.id
            except accounting.PostingError:
                pass
    return None


def _parse_amount(raw) -> Decimal | None:
    raw = (raw or "").replace(",", "").replace("₱", "").strip()
    if not raw:
        return None
    try:
        return Decimal(raw).quantize(Decimal("0.01"))
    except Exception:
        return Decimal("-1")


def _apply_collection(db: Session, user, customer, targets, method: str, ref_no, form,
                      received, use_credit: bool) -> str | None:
    """Collect Payment with the amount the customer actually handed over
    (cash / e-wallet / bank — not a cheque, which still covers the ticked
    invoices exactly). Pays the ticked invoices oldest first: their credit
    balance first when "use credit" is ticked, then the money received.
      - short: the last invoice reached is paid partly, the rest stays owed;
      - over:  whatever's left is kept as the customer's credit balance
               (Dr money / Cr Customer Deposits) — never as sales.
    Returns an error string, or None (caller commits)."""
    payment_dt, date_err = _resolve_settlement_datetime(form.get("payment_date"))
    if date_err:
        return date_err
    total = sum((o for _, o in targets), Decimal("0"))
    credit_left = customer_credit.balance(db, customer.id) if use_credit else Decimal("0")
    credit_left = max(min(credit_left, total), Decimal("0"))
    if received is None:
        received = total - credit_left
    if received < 0:
        return "Enter the amount received as a number, e.g. 66,720.00."
    if received == 0 and credit_left == 0:
        return "Enter the amount received."
    if method not in accounting.SALE_FUNCTION_KEYS and received > 0:
        return "Choose how the customer paid."

    money_left, credit_used = received, credit_left
    for sale, outstanding in targets:
        owed = outstanding
        take_credit = min(credit_left, owed)
        if take_credit > 0:
            st = models.ReceivableSettlement(sale_id=sale.id, method="customer_credit", amount=take_credit,
                                             ref_no="credit balance", cashier_id=user.id)
            if payment_dt:
                st.created_at = payment_dt
            db.add(st)
            db.flush()
            row = customer_credit.record(db, kind="applied", amount=take_credit, customer=customer, user=user,
                                         sale=sale, settlement=st, when=payment_dt)
            st.journal_entry_id = row.journal_entry_id
            credit_left -= take_credit
            owed -= take_credit
        take_money = min(money_left, owed)
        if take_money > 0:
            st = models.ReceivableSettlement(sale_id=sale.id, method=method, amount=take_money, ref_no=ref_no,
                                             cashier_id=user.id)
            if payment_dt:
                st.created_at = payment_dt
            db.add(st)
            try:
                entry = accounting.post_receivable_settlement(
                    db, sale, amount=take_money, method=method, entered_by_id=user.id,
                    txn_date=payment_dt.date() if payment_dt else None,
                )
                if entry:
                    st.journal_entry_id = entry.id
            except accounting.PostingError:
                pass
            money_left -= take_money
    if money_left > 0:
        invoices = ", ".join(s.invoice_no or "?" for s, _ in targets)
        customer_credit.record(db, kind="overpayment", amount=money_left, customer=customer, user=user,
                               method=method, ref_no=ref_no, note=f"Paid {received:,.2f} for {invoices}"[:255],
                               when=payment_dt)
    audit.record(
        db, user=user, action="create", entity_type="customer", entity_id=customer.id, entity_label=customer.name,
        summary=(f"Collected {received:,.2f} ({method}) on {len(targets)} invoice(s) owing {total:,.2f}"
                 + (f"; credit balance used {credit_used:,.2f}" if credit_used > 0 else "")
                 + (f"; {money_left:,.2f} kept as credit" if money_left > 0 else "")),
    )
    return None


@router.post("/credits/{customer_id:int}/pay-full")
def pay_full_submit(
    customer_id: int, request: Request,
    method: str = Form("cash"), ref_no: str = Form(""), payment_date: str = Form(""),
    cheque_date: str = Form(""), bank: str = Form(""), cheque_no: str = Form(""),
    back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)
    back = safe_back_url(back, f"/credits/{customer_id}")
    owed = _outstanding_sales(db, customer_id)
    total = sum((o for _, o in owed), Decimal("0"))

    method = (method or "cash").strip().lower()
    ref_no = (ref_no or "").strip() or None
    form = {"cheque_date": cheque_date, "payment_date": payment_date, "bank": bank, "cheque_no": cheque_no}

    if not owed:
        return RedirectResponse(back, status_code=status.HTTP_302_FOUND)

    error = _apply_batch_payment(db, user, customer, owed, method, ref_no, form)
    if error:
        return templates.TemplateResponse(
            "credits/pay_full.html",
            {
                "request": request, "app_name": request.app.title, "user": user,
                "customer": customer, "owed": owed, "total": total, "methods": SETTLE_METHODS, "error": error,
                "payment_date": payment_date or "", "today_iso": datetime.now(MANILA).date().isoformat(),
                "back": back,
            },
        )
    db.commit()
    return RedirectResponse(back, status_code=status.HTTP_302_FOUND)


@router.get("/credits/{customer_id:int}/pay-selected", response_class=HTMLResponse)
def pay_selected_form(
    customer_id: int, request: Request, sale_ids: list[int] = Query(default=[]), back: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)
    back = safe_back_url(back, f"/credits/{customer_id}")
    ids = set(sale_ids)
    owed = [(s, o) for s, o in _outstanding_sales(db, customer_id) if s.id in ids]
    if not owed:
        return RedirectResponse(back, status_code=status.HTTP_302_FOUND)
    total = sum((o for _, o in owed), Decimal("0"))
    return templates.TemplateResponse(
        "credits/pay_selected.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "customer": customer, "owed": owed, "total": total, "methods": SETTLE_METHODS, "error": None,
            "payment_date": "", "today_iso": datetime.now(MANILA).date().isoformat(),
            "back": back,
        },
    )


@router.post("/credits/{customer_id:int}/pay-selected")
def pay_selected_submit(
    customer_id: int, request: Request,
    sale_ids: list[str] = Form([]),
    method: str = Form("cash"), ref_no: str = Form(""), payment_date: str = Form(""),
    cheque_date: str = Form(""), bank: str = Form(""), cheque_no: str = Form(""),
    from_collect: str = Form(""), back: str = Form(""),
    amount_received: str = Form(""), use_credit: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)

    # Collect Payment comes back to that customer on its own screen, so the
    # next payment (or the next customer) is one click away.
    back = safe_back_url(back, f"/credits/collect?customer_id={customer_id}" if from_collect else f"/credits/{customer_id}")
    ids = {int(i) for i in sale_ids if i.isdigit()}
    owed = [(s, o) for s, o in _outstanding_sales(db, customer_id) if s.id in ids]
    if not owed:
        return RedirectResponse(back, status_code=status.HTTP_302_FOUND)
    total = sum((o for _, o in owed), Decimal("0"))

    method = (method or "cash").strip().lower()
    ref_no = (ref_no or "").strip() or None
    form = {"cheque_date": cheque_date, "payment_date": payment_date, "bank": bank, "cheque_no": cheque_no}

    received = _parse_amount(amount_received)
    if from_collect and method != "cheque" and (received is not None or use_credit):
        error = _apply_collection(db, user, customer, owed, method, ref_no, form, received, bool(use_credit))
    else:
        error = _apply_batch_payment(db, user, customer, owed, method, ref_no, form)
    if error and from_collect:
        # Back to Collect Payment itself, as it was — not the bare Pay
        # Selected screen, which would drop the method and cheque details.
        return _render_collect(request, db, user, customer=customer, error=error, status_code=400, posted={
            "sale_ids": sorted(ids), "method": method, "ref_no": ref_no or "",
            "payment_date": payment_date, "bank": bank, "cheque_no": cheque_no, "cheque_date": cheque_date,
            "amount_received": amount_received, "use_credit": bool(use_credit),
        })
    if error:
        return templates.TemplateResponse(
            "credits/pay_selected.html",
            {
                "request": request, "app_name": request.app.title, "user": user,
                "customer": customer, "owed": owed, "total": total, "methods": SETTLE_METHODS, "error": error,
                "payment_date": payment_date or "", "today_iso": datetime.now(MANILA).date().isoformat(),
                "back": back,
            },
        )
    db.commit()
    return RedirectResponse(back, status_code=status.HTTP_302_FOUND)


def _settlement_is_undoable(db: Session, settlement: models.ReceivableSettlement) -> bool:
    """Scoped narrow on purpose — this is for "oops, clicked the wrong
    invoice/amount," not a general delete tool:
      - credit_note settlements are a return/exchange applied as payment;
        undoing one would desync it from that transaction.
      - cheque settlements only exist because a PDC cleared — undoing one
        here wouldn't touch the cheque's own status, so it'd desync too.
        Reopen/void the cheque from the Cheques register instead. (No
        cancelled/bounced-PDC carve-out needed here, unlike the Delivery
        check below: settlement_id is only ever set inside pdc.clear_pdc,
        and a PDC can't bounce/cancel/delete once cleared — so any PDC this
        matches is guaranteed still live.)
      - a still-live Delivery pointing back at this settlement (settlement_id)
        is load-bearing for that COD collection — same desync risk. A
        cancelled delivery doesn't count: cancel_delivery never reverses the
        COD settlement it collected, so a cancelled one carries no live
        effect worth protecting (same reasoning as a cancelled return/PDC).
    Everything else — a plain Collect Payment / Pay Full / Pay Selected
    entry — is fair game."""
    # to_credit: the part of a paid invoice moved to the customer's credit
    # balance when its total was corrected down — undo the credit instead.
    if settlement.method in ("cheque", "credit_note", "to_credit"):
        return False
    if db.query(models.PostDatedCheque.id).filter(models.PostDatedCheque.settlement_id == settlement.id).first():
        return False
    if (
        db.query(models.Delivery.id)
        .filter(models.Delivery.settlement_id == settlement.id, models.Delivery.status != "cancelled")
        .first()
    ):
        return False
    return True


@router.post("/credits/settlements/{settlement_id:int}/undo")
def undo_settlement(settlement_id: int, request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    settlement = db.get(models.ReceivableSettlement, settlement_id)
    if not settlement:
        return RedirectResponse("/credits", status_code=302)

    sale = settlement.sale
    customer_id = sale.customer_id if sale else None
    # The page the Undo was clicked on: the statement or Payment References.
    back_url = safe_back_url(back, f"/credits/{customer_id}" if customer_id else "/credits")

    if not _settlement_is_undoable(db, settlement):
        return RedirectResponse(url_with(back_url, undo_error=1, undone=None), status_code=status.HTTP_302_FOUND)

    amount, method = settlement.amount, settlement.method
    invoice_no = sale.invoice_no if sale else "?"
    accounting.reverse_receivable_settlement(
        db, settlement, reason=f"Payment undone on {invoice_no}", entered_by_id=user.id,
    )
    audit.record(
        db, user=user, request=request, action="delete", entity_type="receivable_settlement",
        entity_id=settlement.id, entity_label=invoice_no,
        summary=f"Undid a {method} payment of {amount} on {invoice_no} — recorded by mistake",
    )
    db.delete(settlement)
    db.commit()
    return RedirectResponse(url_with(back_url, undone=1, undo_error=None), status_code=status.HTTP_302_FOUND)


def _credit_undoable(db: Session, row: models.CustomerCredit) -> bool:
    """Only the two that stand on their own: an overpayment (if the balance
    hasn't been spent below it) and a refund. Credit used on an invoice is
    undone through that payment's own Undo; one from a corrected invoice
    goes with that invoice."""
    if row.kind == "refund":
        return True
    if row.kind == "overpayment":
        return customer_credit.balance(db, row.customer_id) >= row.amount
    return False


@router.post("/credits/{customer_id:int}/credit/refund")
def refund_credit(
    customer_id: int, request: Request,
    amount: str = Form(""), method: str = Form("cash"), ref_no: str = Form(""), payment_date: str = Form(""),
    back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Pays a customer's credit balance back to them (Dr Customer Deposits /
    Cr the money account)."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)
    back_url = safe_back_url(back, f"/credits/{customer_id}")
    amt = _parse_amount(amount)
    bal = customer_credit.balance(db, customer_id)
    method = (method or "cash").strip().lower()
    payment_dt, date_err = _resolve_settlement_datetime(payment_date)
    if date_err or amt is None or amt <= 0 or amt > bal or method not in accounting.SALE_FUNCTION_KEYS or method == "cheque":
        return RedirectResponse(url_with(back_url, credit_error=1), status_code=status.HTTP_302_FOUND)
    customer_credit.record(db, kind="refund", amount=amt, customer=customer, user=user, method=method,
                           ref_no=(ref_no or "").strip() or None, when=payment_dt)
    audit.record(db, user=user, request=request, action="create", entity_type="customer", entity_id=customer.id,
                 entity_label=customer.name, summary=f"Refunded {amt:,.2f} of {customer.name}'s credit balance ({method})")
    db.commit()
    return RedirectResponse(url_with(back_url, credit_done=1), status_code=status.HTTP_302_FOUND)


@router.post("/credits/{customer_id:int}/credit/advance")
def record_advance(
    customer_id: int, request: Request,
    amount: str = Form(""), method: str = Form("cash"), ref_no: str = Form(""), payment_date: str = Form(""),
    note: str = Form(""), back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Money received with no invoice to pay — an advance, or extra paid on
    top of a collection already recorded. Kept as the customer's credit
    balance (Dr money / Cr Customer Deposits), never as sales."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    customer = db.get(models.Customer, customer_id)
    if not customer:
        return RedirectResponse("/credits", status_code=302)
    back_url = safe_back_url(back, f"/credits/{customer_id}")
    amt = _parse_amount(amount)
    method = (method or "cash").strip().lower()
    payment_dt, date_err = _resolve_settlement_datetime(payment_date)
    if date_err or amt is None or amt <= 0 or method not in accounting.SALE_FUNCTION_KEYS or method == "cheque":
        return RedirectResponse(url_with(back_url, credit_error=3), status_code=status.HTTP_302_FOUND)
    customer_credit.record(db, kind="overpayment", amount=amt, customer=customer, user=user, method=method,
                           ref_no=(ref_no or "").strip() or None, note=(note or "").strip()[:255] or None, when=payment_dt)
    audit.record(db, user=user, request=request, action="create", entity_type="customer", entity_id=customer.id,
                 entity_label=customer.name, summary=f"Recorded {amt:,.2f} ({method}) as {customer.name}'s credit balance")
    db.commit()
    return RedirectResponse(url_with(back_url, credit_done=3), status_code=status.HTTP_302_FOUND)


@router.post("/credits/credit/{credit_id:int}/undo")
def undo_credit(credit_id: int, request: Request, back: str = Form(""),
                db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    row = db.get(models.CustomerCredit, credit_id)
    if not row:
        return RedirectResponse("/credits", status_code=302)
    customer = row.customer
    back_url = safe_back_url(back, f"/credits/{customer.id}")
    if not _credit_undoable(db, row):
        return RedirectResponse(url_with(back_url, credit_error=2), status_code=status.HTTP_302_FOUND)
    label = customer_credit.KIND_LABELS.get(row.kind, row.kind)
    amount = abs(row.amount)
    customer_credit.undo(db, row, user=user, reason=f"{label} undone — {customer.name}")
    audit.record(db, user=user, request=request, action="delete", entity_type="customer", entity_id=customer.id,
                 entity_label=customer.name, summary=f"Undid credit balance entry: {label} {amount:,.2f} — recorded by mistake")
    db.commit()
    return RedirectResponse(url_with(back_url, credit_done=2), status_code=status.HTTP_302_FOUND)
