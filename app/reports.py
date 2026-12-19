"""Reports: cross-module summaries that don't live neatly in one module —
Profit & Loss (ties Sales, COGS and Expenses together) and Inventory
Valuation. The hub also points at the exportable lists other modules
already have (Sales, Expenses, Purchases, Cheques).
"""
import io
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import and_, case, func, not_
from sqlalchemy.orm import Session, aliased

from . import models, pricing, settings_store
from .database import get_db
from .deps import get_current_user, is_admin, is_staff, safe_back_url, url_with
from .products import low_stock_expr
from .search_utils import multi_word_ilike
from .templating import templates

router = APIRouter()

MANILA = ZoneInfo("Asia/Manila")
ZERO = Decimal("0")


def _today() -> date:
    return datetime.now(MANILA).date()


def _local_date(col):
    return func.date(func.timezone("Asia/Manila", col))


def _parse_date(s: str):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _resolve_period(days: int, date_from: str, date_to: str):
    """Same custom-range-overrides-preset logic as the Dashboard, duplicated
    here rather than imported since each module owns its own small helpers."""
    today = _today()
    df, dt = _parse_date(date_from), _parse_date(date_to)
    custom = bool(df and dt)
    if custom:
        if dt > today:
            dt = today
        if df > dt:
            df, dt = dt, df
        if (dt - df).days > 365:
            df = dt - timedelta(days=365)
        return df, dt, custom
    if days not in (7, 30, 90):
        days = 30
    return today - timedelta(days=days - 1), today, custom


@router.get("/reports", response_class=HTMLResponse)
def reports_hub(request: Request, user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    return templates.TemplateResponse(
        "reports/hub.html",
        {"request": request, "app_name": request.app.title, "user": user},
    )


# Payroll is entered as journal entries (Accounting → Journal Entries), not
# through Expenses: one payday splits into salaries, deductions and cash. These
# accounts' posted entries count as expenses here so the operational P&L,
# Dashboard and Weekly Summary carry payroll like the ledger P&L does.
PAYROLL_ACCOUNT_CODES = ("6200", "6210", "6220", "6230")


def payroll_by_account(db: Session, period_start: date, period_end: date) -> list:
    """[{"name", "amount"}] — net debits on the payroll accounts in the
    period, by journal date. Drafts are left out; a reversed entry and its
    reversal net to zero. Only manual journal entries (and their reversals)
    count: an Expense whose category posts to one of these accounts (e.g.
    "Salaries - Inventory Count" → 6200) is already counted as an Expense."""
    original = aliased(models.JournalEntry)
    rows = (
        db.query(models.Account.name, func.coalesce(func.sum(models.JournalLine.debit - models.JournalLine.credit), 0))
        .join(models.JournalLine, models.JournalLine.account_id == models.Account.id)
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .outerjoin(original, models.JournalEntry.is_reversal_of_id == original.id)
        .filter(
            models.Account.code.in_(PAYROLL_ACCOUNT_CODES),
            models.JournalEntry.status != "draft",
            models.JournalEntry.txn_date.between(period_start, period_end),
            (models.JournalEntry.source_type == "manual")
            | ((models.JournalEntry.source_type == "reversal") & (original.source_type == "manual")),
        )
        .group_by(models.Account.code, models.Account.name)
        .order_by(models.Account.code)
        .all()
    )
    return [{"name": name, "amount": Decimal(str(amt or 0))} for name, amt in rows if amt]


def payroll_total(db: Session, period_start: date, period_end: date) -> Decimal:
    return sum((r["amount"] for r in payroll_by_account(db, period_start, period_end)), Decimal("0"))


def _ledger_shrinkage(db: Session, period_start: date, period_end: date) -> Decimal:
    """Net inventory shrinkage for the period (losses minus gains), from the
    accounts mapped as INV_ADJ_LOSS and INV_ADJ_GAIN, by journal date.
    Drafts are left out; a reversed entry and its reversal cancel out."""
    def net(function_key: str) -> Decimal:
        mapping = db.query(models.AccountMapping).filter(models.AccountMapping.function_key == function_key).first()
        if not mapping:
            return Decimal("0")
        value = (
            db.query(func.coalesce(func.sum(models.JournalLine.debit - models.JournalLine.credit), 0))
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id == mapping.account_id,
                    models.JournalEntry.status != "draft",
                    models.JournalEntry.txn_date.between(period_start, period_end))
            .scalar()
        )
        return Decimal(str(value or 0))
    # Loss account is debit-normal, gain account credit-normal: both nets are
    # debit − credit, so adding them gives losses − gains.
    if (db.query(models.AccountMapping.account_id).filter_by(function_key="INV_ADJ_LOSS").scalar()
            == db.query(models.AccountMapping.account_id).filter_by(function_key="INV_ADJ_GAIN").scalar()):
        return net("INV_ADJ_LOSS").quantize(Decimal("0.01"))
    return (net("INV_ADJ_LOSS") + net("INV_ADJ_GAIN")).quantize(Decimal("0.01"))


# Revenue account codes counted as Other income (below Gross Profit).
OTHER_INCOME_CODES = ("4500", "4899")


def _pl_data(db: Session, period_start: date, period_end: date):
    """The P&L straight from the ledger — the same journal entries Accounting
    → Profit & Loss adds up, so the two always agree to the peso. (It used
    to be rebuilt from receipts and expense records with its own rules for
    VAT, voids, refunds and SIs, and never quite matched the books.)

    Sales = revenue accounts, net of VAT and returns (Inventory Gain left
    out — it's netted into cost below). Cost of goods sold = Cost of Sales
    accounts, plus inventory shrinkage net of gains. Expenses = expense
    accounts, shown by Expense category where an entry came from an Expense
    record, otherwise by account (payroll, etc.). Everything by journal
    date; drafts are left out, a reversed entry and its reversal cancel.
    "unbooked" lists receipts and expenses in the period that never reached
    the books, so a gap in the ledger shows instead of hiding."""
    JE, JL, Acc = models.JournalEntry, models.JournalLine, models.Account
    in_period = (JE.status != "draft", JE.txn_date.between(period_start, period_end))
    gain_id = db.query(models.AccountMapping.account_id).filter_by(function_key="INV_ADJ_GAIN").scalar()
    loss_id = db.query(models.AccountMapping.account_id).filter_by(function_key="INV_ADJ_LOSS").scalar()

    def total(account_type, exclude=None):
        q = (db.query(func.coalesce(func.sum(JL.debit - JL.credit), 0))
             .join(JE, JL.entry_id == JE.id).join(Acc, JL.account_id == Acc.id)
             .filter(Acc.account_type == account_type, *in_period))
        if exclude:
            q = q.filter(JL.account_id != exclude)
        return Decimal(str(q.scalar() or 0)).quantize(Decimal("0.01"))

    # Other income (Rental Income, …) = revenue accounts coded 4500–4899:
    # money earned outside selling goods, shown below Gross Profit instead of
    # inside Sales. (4900 Inventory Gain is netted into cost of goods sold.)
    other_income_ids = [a.id for a in db.query(Acc).filter(
        Acc.account_type == "revenue", Acc.code >= OTHER_INCOME_CODES[0], Acc.code <= OTHER_INCOME_CODES[1])]
    other_rows = (
        db.query(Acc.name, func.sum(JL.credit - JL.debit))
        .join(JL, JL.account_id == Acc.id).join(JE, JL.entry_id == JE.id)
        .filter(Acc.id.in_(other_income_ids or [-1]), *in_period)
        .group_by(Acc.code, Acc.name).order_by(Acc.code).all()
    )
    other_income_lines = [{"name": n, "amount": Decimal(str(a or 0)).quantize(Decimal("0.01"))} for n, a in other_rows if a]
    other_income = sum((r["amount"] for r in other_income_lines), ZERO)

    sales = -total("revenue", exclude=gain_id) - other_income
    cogs = total("cost_of_sales", exclude=loss_id)
    shrinkage = _ledger_shrinkage(db, period_start, period_end)
    total_cogs = cogs + shrinkage
    gross_profit = sales - total_cogs

    # Expenses: an entry from an Expense record (or the reversal of one, when
    # it's voided or edited) is listed under that Expense's category; any
    # other entry (payroll, manual) under its account's name.
    original = aliased(JE)
    expense_id = case((JE.source_type == "expense", JE.source_id),
                      (original.source_type == "expense", original.source_id), else_=None)
    rows = (
        db.query(Acc.name, models.ExpenseCategory.name, func.sum(JL.debit - JL.credit))
        .select_from(JL)
        .join(JE, JL.entry_id == JE.id).join(Acc, JL.account_id == Acc.id)
        .outerjoin(original, JE.is_reversal_of_id == original.id)
        .outerjoin(models.Expense, models.Expense.id == expense_id)
        .outerjoin(models.ExpenseCategory, models.Expense.category_id == models.ExpenseCategory.id)
        .filter(Acc.account_type == "expense", *in_period)
        .group_by(Acc.name, models.ExpenseCategory.name)
        .all()
    )
    by_name = {}
    for account_name, category_name, amount in rows:
        key = category_name or account_name
        by_name[key] = by_name.get(key, Decimal("0")) + Decimal(str(amount or 0))
    expenses_by_category = sorted(
        [{"name": k, "amount": v.quantize(Decimal("0.01"))} for k, v in by_name.items() if v],
        key=lambda r: r["amount"], reverse=True,
    )
    total_expenses = sum((r["amount"] for r in expenses_by_category), ZERO)

    return {
        "revenue": sales,
        "goods_sales": sales,
        "cogs": cogs,
        "shrinkage": shrinkage,
        "total_cogs": total_cogs,
        "gross_profit": gross_profit,
        "expenses_by_category": expenses_by_category,
        "total_expenses": total_expenses,
        "other_income": other_income,
        "other_income_lines": other_income_lines,
        "net_profit": gross_profit + other_income - total_expenses,
        "unbooked": _unbooked(db, period_start, period_end),
    }


def _unbooked(db: Session, period_start: date, period_end: date) -> dict:
    """Receipts and expenses dated in the period with no posted journal
    entry — they're missing from the ledger, so from this P&L too."""
    JE = models.JournalEntry
    posted_sales = db.query(JE.source_id).filter(JE.source_type == "sale", JE.status.in_(("posted", "reversed")))
    sales = (
        db.query(models.Sale)
        .filter(models.Sale.is_voided.is_(False),
                _local_date(models.Sale.created_at).between(period_start, period_end),
                ~models.Sale.id.in_(posted_sales))
        .order_by(models.Sale.created_at).all()
    )
    posted_exp = db.query(JE.source_id).filter(JE.source_type == "expense", JE.status.in_(("posted", "reversed")))
    expenses = (
        db.query(models.Expense)
        .filter(models.Expense.is_voided.is_(False),
                models.Expense.expense_date.between(period_start, period_end),
                ~models.Expense.id.in_(posted_exp))
        .order_by(models.Expense.expense_date).all()
    )
    return {"sales": sales, "expenses": expenses}


@router.get("/reports/profit-loss", response_class=HTMLResponse)
def profit_loss(
    request: Request,
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    data = _pl_data(db, period_start, period_end)

    return templates.TemplateResponse(
        "reports/profit_loss.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            **data,
        },
    )


@router.get("/reports/profit-loss/export")
def export_profit_loss(
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    data = _pl_data(db, period_start, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "P&L"
    header_fill = PatternFill("solid", fgColor="1F6FEB")

    def header_row(cells):
        ws.append(cells)
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill

    ws.append([f"Profit & Loss — {period_start.isoformat()} to {period_end.isoformat()}"])
    ws.append([])
    header_row(["Line", "Amount"])
    ws.append(["Sales (net of VAT, returns & exchanges — from the books)", float(data["revenue"])])
    ws.append(["Cost of goods sold — goods sold", float(-data["cogs"])])
    ws.append(["Cost of goods sold — inventory shrinkage (net of gains)", float(-data["shrinkage"])])
    ws.append(["Less: Total cost of goods sold", float(-data["total_cogs"])])
    ws.append(["Gross Profit (from goods sold)", float(data["gross_profit"])])
    ws.append([])
    header_row(["Expenses by category", "Amount"])
    for row in data["expenses_by_category"]:
        ws.append([row["name"], float(row["amount"])])
    ws.append(["Total Expenses", float(data["total_expenses"])])
    ws.append([])
    for row in data["other_income_lines"]:
        ws.append([f"Other income — {row['name']}", float(row["amount"])])
    ws.append(["Net Profit (Gross Profit + Other income − Expenses)", float(data["net_profit"])])

    for cell in ws["A"]:
        if cell.value in ("Total Expenses", "Net Profit (Gross Profit + Other income − Expenses)"):
            cell.font = Font(bold=True)
    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 18

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"profit_loss_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _qty_expr():
    return models.Product.beginning_stock + models.Product.stock_qty


def _valuation_rows(db: Session):
    products = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    rows = []
    for p in products:
        qty = Decimal(str(p.total_qty or 0))
        cost_val = qty * Decimal(str(p.cost_price or 0))
        retail_val = qty * Decimal(str(p.selling_price or 0))
        rows.append({
            "product": p,
            "category": p.category.name if p.category else "Uncategorized",
            "qty": qty,
            "cost_value": cost_val,
            "retail_value": retail_val,
        })
    return rows


INV_COST_PAGE_SIZE = 50


def _cost_change_lookup(db: Session):
    """Latest confirmed-delivery cost change and latest manual cost_price
    edit, per product_id, across the whole catalog (not just one page) —
    same two sources the Dashboard's per-item history chart uses."""
    latest_purchase = {}
    purchase_rows = (
        db.query(models.PurchaseLine, models.Purchase)
        .join(models.Purchase, models.PurchaseLine.purchase_id == models.Purchase.id)
        .filter(
            models.Purchase.txn_type == "receive",
            models.Purchase.status.in_(("confirmed", "paid")),
            models.Purchase.confirmed_at.isnot(None),
        )
        .order_by(models.Purchase.confirmed_at)
        .all()
    )
    for line, purchase in purchase_rows:
        latest_purchase[line.product_id] = {
            "ts": purchase.confirmed_at,
            "old": Decimal(str(line.old_cost or 0)),
            "new": Decimal(str(line.new_cost or 0)),
            "source": f"Delivery {purchase.ref_no}",
        }

    latest_audit = {}
    audit_rows = (
        db.query(models.AuditLog)
        .filter(models.AuditLog.entity_type == "product", models.AuditLog.action.in_(("create", "update")))
        .order_by(models.AuditLog.created_at)
        .all()
    )
    for row in audit_rows:
        if not row.changes:
            continue
        try:
            changes = json.loads(row.changes)
        except ValueError:
            continue
        if "cost_price" not in changes:
            continue
        try:
            old, new = changes["cost_price"]
        except (TypeError, ValueError):
            continue
        latest_audit[row.entity_id] = {
            "ts": row.created_at,
            "old": Decimal(str(old)) if old not in (None, "") else Decimal("0"),
            "new": Decimal(str(new)) if new not in (None, "") else Decimal("0"),
            "source": "Manual edit",
        }
    return latest_purchase, latest_audit


def _last_change_for(product_id, latest_purchase, latest_audit):
    candidates = [c for c in (latest_purchase.get(product_id), latest_audit.get(product_id)) if c]
    return max(candidates, key=lambda c: c["ts"]) if candidates else None


def _cost_rows(db: Session, q: str = "", page: int = 1, page_size: int = INV_COST_PAGE_SIZE):
    """Per-product current cost plus its most recent cost change, one page
    at a time. Returns (rows, total, pages, page, changed_count) — changed_count
    is the count across the WHOLE filtered set, not just the current page."""
    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        query = query.filter(multi_word_ilike(models.Product.name, q))

    total = query.count()
    pages = max((total + page_size - 1) // page_size, 1)
    page = min(max(page, 1), pages)

    products = (
        query.order_by(models.Product.name)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    latest_purchase, latest_audit = _cost_change_lookup(db)

    rows = []
    for p in products:
        last_change = _last_change_for(p.id, latest_purchase, latest_audit)
        rows.append({
            "product": p,
            "category": p.category.name if p.category else "Uncategorized",
            "unit_name": p.unit_type.name if p.unit_type else "unit",
            "last_change": last_change,
        })

    filtered_ids = [pid for (pid,) in query.with_entities(models.Product.id).all()]
    changed_count = sum(
        1 for pid in filtered_ids
        if (lc := _last_change_for(pid, latest_purchase, latest_audit)) and lc["new"] != lc["old"]
    )

    return rows, total, pages, page, changed_count


def _sales_by_product(db: Session, period_start: date, period_end: date):
    """Per-product sales in the window: units sold, revenue and gross profit.
    Uses 'sale' lines only (same basis as the Dashboard's top-sellers), so a
    product's movement here reads as gross demand, not net-of-returns."""
    cogs_expr = models.SaleLine.qty * models.SaleLine.unit_factor * models.SaleLine.unit_cost
    rows = (
        db.query(
            models.SaleLine.product_name,
            func.coalesce(func.sum(models.SaleLine.qty), 0).label("qty"),
            func.coalesce(func.sum(models.SaleLine.line_total), 0).label("revenue"),
            func.coalesce(func.sum(models.SaleLine.line_total - cogs_expr), 0).label("profit"),
        )
        .join(models.Sale, models.SaleLine.sale_id == models.Sale.id)
        .filter(
            models.Sale.txn_type == "sale",
            models.Sale.is_voided.is_(False),
            _local_date(models.Sale.created_at).between(period_start, period_end),
        )
        .group_by(models.SaleLine.product_name)
        .all()
    )
    out = [
        {
            "name": r.product_name,
            "qty": Decimal(str(r.qty or 0)),
            "revenue": Decimal(str(r.revenue or 0)),
            "profit": Decimal(str(r.profit or 0)),
        }
        for r in rows
    ]
    out.sort(key=lambda r: r["revenue"], reverse=True)
    return out


@router.get("/reports/sales-by-product", response_class=HTMLResponse)
def sales_by_product(
    request: Request,
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    rows = _sales_by_product(db, period_start, period_end)
    totals = {
        "qty": sum((r["qty"] for r in rows), ZERO),
        "revenue": sum((r["revenue"] for r in rows), ZERO),
        "profit": sum((r["profit"] for r in rows), ZERO),
    }
    return templates.TemplateResponse(
        "reports/sales_by_product.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "rows": rows, "totals": totals,
        },
    )


@router.get("/reports/sales-by-product/export")
def export_sales_by_product(
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    rows = _sales_by_product(db, period_start, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales by Product"
    headers = ["Product", "Units Sold", "Revenue", "Gross Profit"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        ws.append([r["name"], float(r["qty"]), float(r["revenue"]), float(r["profit"])])
    widths = [32, 14, 16, 16]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"sales_by_product_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _price_override_rows(db: Session, period_start: date, period_end: date):
    """Sale lines charged at a different price than what the product is
    CURRENTLY listed at for that same price tier (fixed/markup/margin) —
    either a cashier typed a lower number to give a customer a break, or a
    higher one (a special/rush order, a small item priced up to round the
    total, etc). Neither shows up anywhere else: the receipt just shows
    whatever price was typed, no flag either way.

    Compared against today's set price, not a historical snapshot (none is
    kept per line) — so a genuine price change since the sale can make an
    old, perfectly correct sale look flagged here. Reading from the most
    recent sale downward keeps that mostly a non-issue in practice."""
    rows = (
        db.query(models.SaleLine, models.Sale, models.Product)
        .join(models.Sale, models.SaleLine.sale_id == models.Sale.id)
        .join(models.Product, models.SaleLine.product_id == models.Product.id)
        .filter(
            models.Sale.txn_type == "sale",
            models.Sale.is_voided.is_(False),
            models.SaleLine.qty > 0,
            _local_date(models.Sale.created_at).between(period_start, period_end),
        )
        .order_by(models.Sale.created_at.desc())
        .all()
    )
    out = []
    for line, sale, product in rows:
        tier = line.price_tier or "fixed"
        if tier == "markup":
            benchmark = Decimal(str(product.markup_price or 0))
        elif tier == "margin":
            benchmark = Decimal(str(product.margin_price or 0))
        else:
            benchmark = Decimal(str(product.selling_price or 0))
        if benchmark <= 0:
            continue  # nothing set for this tier to compare against
        unit_price = Decimal(str(line.unit_price or 0))
        diff = unit_price - benchmark  # >0 = charged more than list, <0 = charged less
        if abs(diff) <= Decimal("0.01"):  # a one-centavo gap is rounding, not an override
            continue
        qty = Decimal(str(line.qty or 0))
        out.append({
            "sale": sale, "product": product, "tier": tier,
            "benchmark": benchmark, "unit_price": unit_price, "qty": qty,
            "direction": "over" if diff > 0 else "under",
            "diff_per_unit": abs(diff), "diff_total": abs(diff) * qty,
        })
    out.sort(key=lambda r: r["diff_total"], reverse=True)
    return out


@router.get("/reports/price-overrides", response_class=HTMLResponse)
def price_overrides(
    request: Request,
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    direction: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    all_rows = _price_override_rows(db, period_start, period_end)
    direction = direction if direction in ("under", "over") else ""
    rows = [r for r in all_rows if not direction or r["direction"] == direction]
    total_under = sum((r["diff_total"] for r in all_rows if r["direction"] == "under"), ZERO)
    total_over = sum((r["diff_total"] for r in all_rows if r["direction"] == "over"), ZERO)
    return templates.TemplateResponse(
        "reports/price_overrides.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "direction": direction, "rows": rows,
            "under_count": sum(1 for r in all_rows if r["direction"] == "under"),
            "over_count": sum(1 for r in all_rows if r["direction"] == "over"),
            "total_under": total_under, "total_over": total_over,
        },
    )


def _discount_rows(db: Session, period_start: date, period_end: date) -> list:
    """Every non-voided sale in the period that gave a discount — on an item
    line (SaleLine.discount) or on the whole sale (Sale.discount_total) —
    newest first. A freebie is not a discount (its price is ₱0, no discount
    typed), so it doesn't show here."""
    line_disc = (
        db.query(models.SaleLine.sale_id)
        .filter(models.SaleLine.discount != 0)
    )
    sales = (
        db.query(models.Sale)
        .filter(models.Sale.is_voided.is_(False),
                _local_date(models.Sale.created_at).between(period_start, period_end),
                (models.Sale.discount_total != 0) | models.Sale.id.in_(line_disc))
        .order_by(models.Sale.created_at.desc(), models.Sale.id.desc())
        .all()
    )
    rows = []
    for s in sales:
        items = [ln for ln in s.lines if (ln.discount or 0) != 0]
        line_total = sum((Decimal(str(ln.discount)) for ln in items), ZERO)
        sale_disc = Decimal(str(s.discount_total or 0))
        rows.append({
            "sale": s, "disc_lines": items, "line_disc": line_total, "sale_disc": sale_disc,
            "total": line_total + sale_disc,
            "customer": (s.customer.name if s.customer else None) or s.customer_name or "Walk-in",
        })
    return rows


def _discount_by_customer(rows: list) -> list:
    out = {}
    for r in rows:
        g = out.setdefault(r["customer"], {"customer": r["customer"], "count": 0, "total": ZERO})
        g["count"] += 1
        g["total"] += r["total"]
    return sorted(out.values(), key=lambda g: g["total"], reverse=True)


ITEMS_SOLD_MAX_DAYS = 366


def _items_sold_filters(day: str, to: str, shelf_id: str, category_id: str, sub_id: str, q: str, sort: str):
    """Normalise the Items Sold page's query: `day` is the first date (bad/
    blank → today, Manila) and `to` the last (blank → same day, so one day);
    swapped if backwards, capped at a year. "" / "none" / an id for shelf,
    category and sub category; sort item|shelf|qty|amount."""
    try:
        d1 = date.fromisoformat((day or "").strip())
    except ValueError:
        d1 = datetime.now(MANILA).date()
    try:
        d2 = date.fromisoformat((to or "").strip())
    except ValueError:
        d2 = d1
    if d2 < d1:
        d1, d2 = d2, d1
    if (d2 - d1).days >= ITEMS_SOLD_MAX_DAYS:
        d2 = d1 + timedelta(days=ITEMS_SOLD_MAX_DAYS - 1)
    def _pick(v):
        v = (v or "").strip()
        return v if v == "none" or v.isdigit() else ""
    return (d1, d2, _pick(shelf_id), _pick(category_id), _pick(sub_id), (q or "").strip(),
            sort if sort in ("item", "shelf", "qty", "amount") else "item")


def _items_sold_label(d1: date, d2: date) -> str:
    if d1 == d2:
        return d1.strftime("%b %d, %Y")
    if d1.year == d2.year:
        return f"{d1.strftime('%b %d')} – {d2.strftime('%b %d, %Y')}"
    return f"{d1.strftime('%b %d, %Y')} – {d2.strftime('%b %d, %Y')}"


def _items_sold_rows(db: Session, d1: date, d2: date, shelf_id: str = "", category_id: str = "", sub_id: str = "",
                     q: str = "", sort: str = "item") -> list:
    """Items sold from `d1` to `d2` (Manila date of the sale), one row per item and
    unit sold in, with the total qty and the invoices behind it — sales and
    exchanges, not voided. An SI issued on DRs (txn_type "si") is left out:
    its items already show under their DRs. Exchange lines that came back
    have a negative qty and count against the total, so it's what left the
    shelf."""
    groups = {}
    for r in _items_sold_lines(db, d1, d2, shelf_id, category_id, sub_id, q):
        key = (r["line"].product_id or r["item"].lower(), (r["unit"] or "").lower())
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"item": r["item"], "unit": r["unit"], "shelf": r["shelf"], "category": r["category"],
                               "subcategory": r["subcategory"], "qty": ZERO, "amount": ZERO, "lines": []}
        g["qty"] += r["qty"]
        g["amount"] += r["amount"]
        g["lines"].append(r)
    rows = list(groups.values())
    for g in rows:
        g["lines"].sort(key=lambda r: (r["time"] or datetime.min.replace(tzinfo=MANILA), r["sale"].id))
        g["receipts"] = len({r["sale"].id for r in g["lines"]})
    keyfn = {
        "item": lambda g: (g["item"].lower(), g["unit"].lower()),
        "shelf": lambda g: (g["shelf"] == "", g["shelf"].lower(), g["item"].lower()),
        "qty": lambda g: (-g["qty"], g["item"].lower()),
        "amount": lambda g: (-g["amount"], g["item"].lower()),
    }[sort]
    return sorted(rows, key=keyfn)


def _items_sold_lines(db: Session, d1: date, d2: date, shelf_id: str = "", category_id: str = "", sub_id: str = "",
                      q: str = "") -> list:
    """The sale lines behind _items_sold_rows."""
    query = (
        db.query(models.SaleLine, models.Sale, models.Product)
        .join(models.Sale, models.Sale.id == models.SaleLine.sale_id)
        .outerjoin(models.Product, models.Product.id == models.SaleLine.product_id)
        .filter(models.Sale.is_voided.is_(False),
                models.Sale.txn_type.in_(("sale", "exchange")),
                _local_date(models.Sale.created_at).between(d1, d2))
    )
    if shelf_id == "none":
        query = query.filter(models.Product.shelf_id.is_(None))
    elif shelf_id:
        query = query.filter(models.Product.shelf_id == int(shelf_id))
    if category_id == "none":
        query = query.filter(models.Product.category_id.is_(None))
    elif category_id:
        query = query.filter(models.Product.category_id == int(category_id))
    if sub_id == "none":
        query = query.filter(models.Product.subcategory_id.is_(None))
    elif sub_id:
        query = query.filter(models.Product.subcategory_id == int(sub_id))
    if q:
        query = query.filter(multi_word_ilike(models.SaleLine.product_name, q))
    rows = []
    for ln, s, p in query.all():
        rows.append({
            "sale": s, "line": ln,
            "receipt": f"{s.receipt_type or ''} {s.invoice_no or ''}".strip(),
            "item": ln.product_name or (p.name if p else ""),
            "qty": Decimal(str(ln.qty or 0)),
            "unit": ln.unit_name or (p.unit_type.name if p and p.unit_type else ""),
            "shelf": p.shelf.name if p and p.shelf else "",
            "category": p.category.name if p and p.category else "",
            "subcategory": p.subcategory.name if p and p.subcategory else "",
            "amount": Decimal(str(ln.line_total or 0)),
            "time": s.created_at.astimezone(MANILA) if s.created_at else None,
        })
    return rows


@router.get("/reports/items-sold", response_class=HTMLResponse)
def items_sold_report(
    request: Request, day: str = "", to: str = "", shelf: str = "", category: str = "", sub: str = "", q: str = "",
    sort: str = "item", db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    d1, d2, shelf, category, sub, q, sort = _items_sold_filters(day, to, shelf, category, sub, q, sort)
    rows = _items_sold_rows(db, d1, d2, shelf, category, sub, q, sort)
    subs = db.query(models.SubCategory).order_by(models.SubCategory.name)
    if category.isdigit():  # only the chosen category's sub categories
        subs = subs.filter(models.SubCategory.category_id == int(category))
    sale_ids = {ln["sale"].id for g in rows for ln in g["lines"]}
    span = timedelta(days=(d2 - d1).days + 1)  # ◀ ▶ move the whole range by its own length
    today = datetime.now(MANILA).date()
    return templates.TemplateResponse(
        "reports/items_sold.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "day": d1, "to": d2, "days": span.days, "label": _items_sold_label(d1, d2),
            "prev_range": (d1 - span, d2 - span), "next_range": (d1 + span, d2 + span),
            "today": today,
            "quick": [
                ("Today", today, today),
                ("Last 3 days", today - timedelta(days=2), today),
                ("Last 7 days", today - timedelta(days=6), today),
                ("This month", today.replace(day=1), today),
            ],
            "shelf": shelf, "category": category, "sub": sub, "q": q, "sort": sort,
            "shelves": db.query(models.Shelf).order_by(models.Shelf.name).all(),
            "categories": db.query(models.Category).order_by(models.Category.name).all(),
            "subcategories": subs.all(),
            "rows": rows,
            "receipts": len(sale_ids),
            "amount_total": sum((g["amount"] for g in rows), ZERO),
        },
    )


@router.get("/reports/items-sold/export")
def export_items_sold(
    day: str = "", to: str = "", shelf: str = "", category: str = "", sub: str = "", q: str = "", sort: str = "item",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    d1, d2, shelf, category, sub, q, sort = _items_sold_filters(day, to, shelf, category, sub, q, sort)
    rows = _items_sold_rows(db, d1, d2, shelf, category, sub, q, sort)
    label = _items_sold_label(d1, d2)
    multi = d1 != d2

    wb = openpyxl.Workbook()
    header_fill = PatternFill("solid", fgColor="1F6FEB")

    def _sheet(ws, title, headers):
        ws.append([title])
        ws[1][0].font = Font(bold=True, size=13)
        ws.append(headers)
        for cell in ws[2]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
        ws.freeze_panes = "A3"

    # Sheet 1: one row per item — the total qty sold in the range.
    ws = wb.active
    ws.title = "Items Sold"
    _sheet(ws, f"Items sold {'from' if multi else 'on'} {label}",
           ["Item description", "Total qty", "Unit", "Shelf", "Category", "Sub category", "Receipts", "Amount"])
    for g in rows:
        ws.append([g["item"], float(g["qty"]), g["unit"], g["shelf"], g["category"], g["subcategory"],
                   g["receipts"], float(g["amount"])])
        ws.cell(row=ws.max_row, column=8).number_format = "#,##0.00"
    ws.append([])
    ws.append([f"{len(rows)} item(s)", "", "", "", "", "", "TOTAL", float(sum((g["amount"] for g in rows), ZERO))])
    ws.cell(row=ws.max_row, column=8).number_format = "#,##0.00"
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for i, width in enumerate([44, 11, 10, 20, 18, 18, 10, 14], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # Sheet 2: the invoices behind each item, in the same item order.
    ws2 = wb.create_sheet("Invoices per item")
    _sheet(ws2, f"Invoices per item — {label}",
           ["Item description", "Invoice #", "Date & time" if multi else "Time", "Customer", "Qty", "Unit", "Amount"])
    for g in rows:
        for r in g["lines"]:
            s = r["sale"]
            ws2.append([g["item"], r["receipt"], r["time"].strftime("%b %d %I:%M %p" if multi else "%I:%M %p") if r["time"] else "",
                        (s.customer.name if s.customer else None) or s.customer_name or "Walk-in",
                        float(r["qty"]), r["unit"], float(r["amount"])])
            ws2.cell(row=ws2.max_row, column=7).number_format = "#,##0.00"
    for i, width in enumerate([44, 16, 18 if multi else 10, 30, 9, 10, 14], start=1):
        ws2.column_dimensions[get_column_letter(i)].width = width

    buf = io.BytesIO()
    wb.save(buf)
    fname = f"items_sold_{d1.isoformat()}" + (f"_to_{d2.isoformat()}" if multi else "")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}.xlsx"'},
    )


@router.get("/reports/discounts", response_class=HTMLResponse)
def discounts_report(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    rows = _discount_rows(db, period_start, period_end)
    return templates.TemplateResponse(
        "reports/discounts.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "rows": rows, "by_customer": _discount_by_customer(rows),
            "line_total": sum((r["line_disc"] for r in rows), ZERO),
            "sale_total": sum((r["sale_disc"] for r in rows), ZERO),
            "grand_total": sum((r["total"] for r in rows), ZERO),
        },
    )


@router.get("/reports/discounts/export")
def export_discounts(
    days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    rows = _discount_rows(db, period_start, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Discounts"
    ws.append(["Date", "Receipt", "Customer", "Cashier", "Discounted items",
               "Item discounts", "Whole-sale discount", "Total discount", "Sale total"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        s = r["sale"]
        ws.append([
            s.created_at.strftime("%Y-%m-%d") if s.created_at else "",
            f"{s.receipt_type or ''} {s.invoice_no}".strip(),
            r["customer"],
            (s.cashier.full_name or s.cashier.username) if s.cashier else "",
            "; ".join(f"{ln.product_name} (-{float(ln.discount):,.2f})" for ln in r["disc_lines"]),
            float(r["line_disc"]), float(r["sale_disc"]), float(r["total"]), float(s.total or 0),
        ])
    ws.append([])
    ws.append(["", "", "", "", "TOTAL",
               float(sum((r["line_disc"] for r in rows), ZERO)),
               float(sum((r["sale_disc"] for r in rows), ZERO)),
               float(sum((r["total"] for r in rows), ZERO)), ""])
    ws[ws.max_row][4].font = Font(bold=True)
    for i, width in enumerate([12, 16, 28, 16, 50, 14, 18, 14, 14], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    filename = f"discounts_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


POS_PRICE_SUMMARY = "% from POS:%"   # pos.pos_set_price writes "... from POS: ₱old → ₱new per unit"


def _price_key_label(key: str, base_unit: str):
    """Audit-log change key → (label, kind). kind is "selling" for the price
    charged per unit (Fixed price, a unit's own price) or "tier" for the
    Markup/Margin prices; None for keys that aren't a selling price."""
    if key == "selling_price":
        return f"Fixed price per {base_unit}", "selling"
    if key == "markup_price":
        return "Markup price", "tier"
    if key == "margin_price":
        return "Margin price", "tier"
    if key.startswith("unit_price:"):
        return f"{key.split(':', 1)[1]} price", "selling"
    if key.startswith("unit_price[") and key.endswith("]"):
        return f"{key[11:-1]} price", "selling"
    if key == "unit_price":
        return "Unit price", "selling"
    if key.startswith("unit[") and "]." in key:
        unit, field = key[5:].split("].", 1)
        if field in ("markup_price", "margin_price"):
            return f"{unit} {field.split('_')[0]} price", "tier"
    return None, None


def _price_change_rows(db: Session, period_start: date, period_end: date, q: str = "") -> list:
    """Every change to an item's selling price, from any screen (Products
    edit, POS ★ Set as new price, bulk update), newest first — read from the
    Activity Log, one row per price that changed. Cost changes aren't here."""
    query = (
        db.query(models.AuditLog)
        .filter(models.AuditLog.entity_type == "product",
                models.AuditLog.changes.like("%price%"),
                _local_date(models.AuditLog.created_at).between(period_start, period_end))
        .order_by(models.AuditLog.created_at.desc(), models.AuditLog.id.desc())
    )
    entries = query.all()
    ids = {e.entity_id for e in entries if e.entity_id}
    products = {p.id: p for p in db.query(models.Product).filter(models.Product.id.in_(ids)).all()} if ids else {}
    users = {u.id: u for u in db.query(models.User).all()}
    words = [w for w in (q or "").lower().split() if w]
    rows = []
    for e in entries:
        try:
            changes = json.loads(e.changes or "{}")
        except ValueError:
            continue
        product = products.get(e.entity_id)
        name = product.name if product else (e.summary or "")
        if words and not all(w in name.lower() for w in words):
            continue
        base_unit = product.unit_type.name if product and product.unit_type else "unit"
        summary = e.summary or ""
        source = "POS ★" if " from POS:" in summary else ("Bulk update" if summary.startswith("Bulk price") else "Products")
        who = users.get(e.user_id)
        for key, val in changes.items():
            label, kind = _price_key_label(key, base_unit)
            if not label or not isinstance(val, list) or len(val) != 2:
                continue
            try:
                old, new = Decimal(str(val[0] or 0)), Decimal(str(val[1] or 0))
            except Exception:
                continue
            if old == new:
                continue
            rows.append({
                "entry": e, "at": e.created_at.astimezone(MANILA) if e.created_at else None,
                "product": product, "name": name, "label": label, "kind": kind,
                "old": old, "new": new, "diff": new - old,
                "pct": ((new - old) / old * 100) if old else None,
                "source": source, "user": (who.full_name or who.username) if who else "—",
            })
    return rows


def _price_change_context(db, days, date_from, date_to, kind, q):
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    all_rows = _price_change_rows(db, period_start, period_end, q)
    kind = kind if kind in ("selling", "tier", "all") else "selling"
    rows = all_rows if kind == "all" else [r for r in all_rows if r["kind"] == kind]
    return period_start, period_end, custom, kind, all_rows, rows


@router.get("/reports/price-changes", response_class=HTMLResponse)
def price_changes_report(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    kind: str = "selling", q: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom, kind, all_rows, rows = _price_change_context(db, days, date_from, date_to, kind, q)
    return templates.TemplateResponse(
        "reports/price_changes.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "kind": kind, "q": q, "rows": rows,
            "selling_count": sum(1 for r in all_rows if r["kind"] == "selling"),
            "tier_count": sum(1 for r in all_rows if r["kind"] == "tier"),
            "up_count": sum(1 for r in rows if r["diff"] > 0),
            "down_count": sum(1 for r in rows if r["diff"] < 0),
            "item_count": len({r["name"] for r in rows}),
        },
    )


@router.get("/reports/price-changes/export")
def export_price_changes(
    days: int = 30, date_from: str = "", date_to: str = "", kind: str = "selling", q: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, _, _, _, rows = _price_change_context(db, days, date_from, date_to, kind, q)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Price Changes"
    ws.append(["Date", "Time", "Item", "Price", "Old price", "New price", "Change", "Change %", "Changed from", "By"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        at = r["at"]
        ws.append([
            at.strftime("%Y-%m-%d") if at else "", at.strftime("%I:%M %p") if at else "",
            r["name"], r["label"], float(r["old"]), float(r["new"]), float(r["diff"]),
            round(float(r["pct"]), 1) if r["pct"] is not None else "", r["source"], r["user"],
        ])
    for i, width in enumerate([12, 10, 40, 22, 12, 12, 12, 10, 14, 16], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    filename = f"price_changes_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _pos_price_change_rows(db: Session, period_start: date, period_end: date) -> list:
    """Every "★ Set as new price" saved from a POS cart, newest first, with
    who did it, the price now, and whether it was already undone. Read from
    the Activity Log, so changes made before this page existed show too."""
    entries = (
        db.query(models.AuditLog)
        .filter(models.AuditLog.entity_type == "product", models.AuditLog.action == "update",
                models.AuditLog.summary.like(POS_PRICE_SUMMARY),
                _local_date(models.AuditLog.created_at).between(period_start, period_end))
        .order_by(models.AuditLog.created_at.desc())
        .all()
    )
    undone = {}
    for u in db.query(models.AuditLog).filter(models.AuditLog.summary.like("Undid POS price change #%")).all():
        try:
            undone[int(json.loads(u.changes or "{}").get("undo_of"))] = u
        except (TypeError, ValueError):
            pass
    users = {u.id: u for u in db.query(models.User).all()}
    rows = []
    for e in entries:
        try:
            changes = json.loads(e.changes or "{}")
        except ValueError:
            continue
        key = next((k for k in changes if k == "selling_price" or k.startswith("unit_price:")), None)
        if not key:
            continue
        old, new = (Decimal(str(v)) for v in changes[key])
        product = db.get(models.Product, e.entity_id)
        unit_name = key.split(":", 1)[1] if key.startswith("unit_price:") else (
            product.unit_type.name if product and product.unit_type else "unit")
        unit = next((u for u in product.units if u.name == unit_name), None) if product and key != "selling_price" else None
        current = (Decimal(str(unit.price)) if unit else Decimal(str(product.selling_price or 0))) if product else None
        factor = Decimal(str(unit.factor_to_base)) if unit else Decimal("1")
        cost = Decimal(str(product.cost_price or 0)) * factor if product else ZERO
        who = users.get(e.user_id)
        rows.append({
            "entry": e, "product": product, "unit": unit_name, "old": old, "new": new, "current": current, "cost": cost,
            "below_cost": bool(cost > 0 and new <= cost), "user": who,
            "undone_by": undone.get(e.id),
            "can_undo": bool(product and current == new and e.id not in undone),
        })
    return rows


@router.get("/reports/pos-price-changes", response_class=HTMLResponse)
def pos_price_changes(request: Request, days: int = 30, date_from: str = "", date_to: str = "", msg: str = "",
                      db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    rows = _pos_price_change_rows(db, period_start, period_end)
    return templates.TemplateResponse(
        "reports/pos_price_changes.html",
        {"request": request, "app_name": request.app.title, "user": user, "rows": rows, "msg": msg,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom,
         "can_undo": is_admin(user)},
    )


@router.post("/reports/pos-price-changes/{entry_id:int}/undo")
def pos_price_change_undo(entry_id: int, request: Request, back: str = Form(""),
                          db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Put back the price a POS "Set as new price" replaced — admin only, and
    only while the price is still the one the POS set (a later change on the
    Selling Price tab isn't silently thrown away)."""
    from . import audit
    # Back to the report as it was (period/filters), with the notice on it.
    back = safe_back_url(back, "/reports/pos-price-changes")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse(url_with(back, msg="Only an admin can undo a price change."), status_code=302)
    e = db.get(models.AuditLog, entry_id)
    if not e or not (e.summary or "").count("from POS:"):
        return RedirectResponse(url_with(back, msg="That price change was not found."), status_code=302)
    rows = [r for r in _pos_price_change_rows(db, date(2000, 1, 1), _today()) if r["entry"].id == entry_id]
    if not rows or not rows[0]["can_undo"]:
        return RedirectResponse(url_with(back, msg="The price has changed since (or it was already undone) — edit it on the Selling Price tab instead."), status_code=302)
    r = rows[0]
    product = db.get(models.Product, r["product"].id)
    unit = next((u for u in product.units if u.name == r["unit"]), None)
    if unit is not None:
        unit.price = r["old"]
    else:
        product.selling_price = r["old"]
        pricing.apply_to(product, product.cost_price, product.markup_pct, product.margin_pct)
    who = (r["user"].full_name or r["user"].username) if r["user"] else (e.username or "someone")
    audit.record(
        db, user=user, request=request, action="update", entity_type="product", entity_id=product.id, entity_label=product.name,
        changes={"undo_of": e.id, ("selling_price" if unit is None else f"unit_price:{unit.name}"): [str(r["new"]), str(r["old"])]},
        summary=f"Undid POS price change #{e.id} on “{product.name}”: ₱{r['new']:,.2f} → ₱{r['old']:,.2f} per {r['unit']} (set by {who})",
    )
    db.commit()
    done = f"{product.name}: price back to ₱{r['old']:,.2f} per {r['unit']}."
    return RedirectResponse(url_with(back, msg=done), status_code=302)


@router.get("/reports/price-overrides/export")
def export_price_overrides(
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    direction: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    direction = direction if direction in ("under", "over") else ""
    rows = _price_override_rows(db, period_start, period_end)
    if direction:
        rows = [r for r in rows if r["direction"] == direction]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Price Overrides"
    headers = ["Invoice #", "Date", "Cashier", "Product", "Direction", "Qty", "List Price", "Sold At", "Diff/Unit", "Total Diff"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        sale = r["sale"]
        ws.append([
            sale.invoice_no,
            sale.created_at.strftime("%Y-%m-%d %H:%M") if sale.created_at else "",
            (sale.cashier.full_name or sale.cashier.username) if sale.cashier else "",
            r["product"].name, "Charged more" if r["direction"] == "over" else "Charged less",
            float(r["qty"]), float(r["benchmark"]), float(r["unit_price"]),
            float(r["diff_per_unit"]), float(r["diff_total"]),
        ])
    widths = [14, 16, 16, 32, 14, 10, 12, 12, 12, 14]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"price_overrides_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _sales_by_unit(db: Session, period_start: date, period_end: date):
    """Which selling unit actually moves for each product — e.g. is GRAVEL
    going out as whole FORWARD loads or mostly as Elf 1/4?

    Grouped by product + unit name. `base_qty` restates every unit in the
    product's base unit so volumes are comparable across rows (2 FORWARD and
    12 Elf are not the same amount of gravel); `share` is that row's cut of
    its own product's revenue, which is what makes one unit "the best seller".
    Sale lines only, same gross-demand basis as _sales_by_product.
    """
    rows = (
        db.query(
            models.SaleLine.product_name,
            models.SaleLine.unit_name,
            func.coalesce(func.sum(models.SaleLine.qty), 0).label("qty"),
            func.coalesce(func.sum(models.SaleLine.qty * models.SaleLine.unit_factor), 0).label("base_qty"),
            func.coalesce(func.sum(models.SaleLine.line_total), 0).label("revenue"),
            func.count(models.SaleLine.id).label("times"),
        )
        .join(models.Sale, models.SaleLine.sale_id == models.Sale.id)
        .filter(
            models.Sale.txn_type == "sale",
            models.Sale.is_voided.is_(False),
            models.SaleLine.qty > 0,
            _local_date(models.Sale.created_at).between(period_start, period_end),
        )
        .group_by(models.SaleLine.product_name, models.SaleLine.unit_name)
        .all()
    )

    by_product = {}
    for r in rows:
        by_product.setdefault(r.product_name, []).append({
            "unit": r.unit_name or "—",
            "qty": Decimal(str(r.qty or 0)),
            "base_qty": Decimal(str(r.base_qty or 0)),
            "revenue": Decimal(str(r.revenue or 0)),
            "times": int(r.times or 0),
        })

    groups = []
    for name, units in by_product.items():
        total_rev = sum((u["revenue"] for u in units), ZERO)
        for u in units:
            u["share"] = float(u["revenue"] / total_rev * 100) if total_rev > 0 else 0.0
        units.sort(key=lambda u: u["revenue"], reverse=True)
        for i, u in enumerate(units):
            u["is_top"] = i == 0 and u["revenue"] > 0
        groups.append({
            "name": name,
            "units": units,
            "revenue": total_rev,
            "base_qty": sum((u["base_qty"] for u in units), ZERO),
            "times": sum(u["times"] for u in units),
        })
    groups.sort(key=lambda g: g["revenue"], reverse=True)
    return groups


@router.get("/reports/sales-by-unit", response_class=HTMLResponse)
def sales_by_unit(
    request: Request,
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    groups = _sales_by_unit(db, period_start, period_end)
    today = _today()
    return templates.TemplateResponse(
        "reports/sales_by_unit.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "groups": groups,
            "today": today,
            "month_start": today.replace(day=1),
            "this_month": custom and date_from == today.replace(day=1).isoformat() and date_to == today.isoformat(),
        },
    )


@router.get("/reports/sales-by-unit/export")
def export_sales_by_unit(
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    groups = _sales_by_unit(db, period_start, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales by Unit"
    ws.append(["Product", "Sold As", "Qty Sold", "In Base Units", "Times Sold", "Revenue", "% of Product", "Best Seller"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for g in groups:
        for u in g["units"]:
            ws.append([
                g["name"], u["unit"], float(u["qty"]), float(u["base_qty"]),
                u["times"], float(u["revenue"]), round(u["share"], 1),
                "Yes" if u["is_top"] else "",
            ])
    widths = [28, 16, 12, 16, 12, 16, 14, 12]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"sales_by_unit_{period_start.isoformat()}_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _low_margin_rows(db: Session, threshold: float):
    """Same rule as the 'thin margin' Notification: profitable products
    (selling above cost) whose true margin still falls under the shop's
    target. Products at/below cost are a harder problem — they're already
    surfaced separately — so they're excluded here."""
    products = (
        db.query(models.Product)
        .filter(
            models.Product.is_active.is_(True),
            models.Product.cost_price > 0,
            models.Product.selling_price > models.Product.cost_price,
        )
        .order_by(models.Product.name)
        .all()
    )
    rows = []
    for p in products:
        price = Decimal(str(p.selling_price or 0))
        cost = Decimal(str(p.cost_price or 0))
        margin_pct = float((price - cost) / price * 100) if price > 0 else 0.0
        if margin_pct < threshold:
            rows.append({
                "product": p,
                "cost": cost,
                "price": price,
                "margin_pct": margin_pct,
                "gap_pct": threshold - margin_pct,
            })
    rows.sort(key=lambda r: r["margin_pct"])
    return rows


NEGATIVE_CAUSES = [
    # (key, label, what to do)
    ("open_a_pack", "Open item — its sealed item still has packs",
     "Open a pack into it (Move between items, or the next loose sale auto-opens one)."),
    ("after_count", "Went negative after its last stock count",
     "More was sold than was counted plus delivered since — a delivery after the count is probably not encoded, or the count was off."),
    ("missing_delivery", "Sold more than delivered",
     "A later delivery is probably not encoded yet — encode it with its real date."),
    ("no_delivery", "No delivery on record",
     "Stock from before the system started, or a delivery never encoded. If it was on hand before Jul 30, an opening-balance correction fixes it."),
]
NEGATIVE_CAUSE_LABELS = {k: (label, todo) for k, label, todo in NEGATIVE_CAUSES}


def _negative_stock_rows(db: Session):
    """Every active item below zero, with when it went negative (from its
    own Stock Card history), its deliveries and last count, and the likely
    reason — so missing deliveries get encoded before anything is written
    off as opening stock."""
    products = (db.query(models.Product)
                .filter(models.Product.is_active.is_(True),
                        (models.Product.beginning_stock + models.Product.stock_qty) < 0)
                .all())
    if not products:
        return []
    ids = [p.id for p in products]
    moves = {}
    for m in (db.query(models.StockMovement.product_id, models.StockMovement.qty_base, models.StockMovement.created_at)
              .filter(models.StockMovement.product_id.in_(ids))
              .order_by(models.StockMovement.created_at, models.StockMovement.id)):
        moves.setdefault(m.product_id, []).append(m)
    deliveries = {}
    for pid, n, last in (db.query(models.PurchaseLine.product_id, func.count(models.PurchaseLine.id), func.max(models.Purchase.created_at))
                         .join(models.Purchase)
                         .filter(models.PurchaseLine.product_id.in_(ids), models.Purchase.status != "cancelled",
                                 models.Purchase.txn_type == "receive")
                         .group_by(models.PurchaseLine.product_id)):
        deliveries[pid] = (n, last.astimezone(MANILA).date() if last else None)
    counts = dict(db.query(models.StockCountLine.product_id, func.max(models.StockCount.count_date))
                  .join(models.StockCount)
                  .filter(models.StockCountLine.product_id.in_(ids), models.StockCount.status == "completed")
                  .group_by(models.StockCountLine.product_id).all())

    rows = []
    for p in products:
        on_hand = Decimal(str(p.total_qty or 0))
        mv = moves.get(p.id, [])
        running = on_hand - sum((Decimal(str(m.qty_base or 0)) for m in mv), Decimal("0"))   # implied opening
        negative_since = "before its first movement" if running < 0 else None
        for m in mv:
            was = running
            running += Decimal(str(m.qty_base or 0))
            if was >= 0 and running < 0:
                negative_since = m.created_at.astimezone(MANILA).date()
            elif running >= 0:
                negative_since = None
        n_del, last_del = deliveries.get(p.id, (0, None))
        last_count = counts.get(p.id)
        src = db.get(models.Product, p.replenish_from_id) if p.replenish_from_id else None
        src_packs = Decimal(str(src.total_qty or 0)) if src else Decimal("0")
        since_date = negative_since if isinstance(negative_since, date) else None
        if src is not None and src.is_active and src_packs >= 1:
            cause = "open_a_pack"
        elif last_count and since_date and since_date > last_count:
            cause = "after_count"
        elif n_del:
            cause = "missing_delivery"
        else:
            cause = "no_delivery"
        rows.append({
            "product": p, "unit": p.unit_type.name if p.unit_type else "unit",
            "on_hand": on_hand, "value": on_hand * Decimal(str(p.cost_price or 0)),
            "negative_since": negative_since, "deliveries": n_del, "last_delivery": last_del,
            "last_count": last_count, "cause": cause, "cause_label": NEGATIVE_CAUSE_LABELS[cause][0],
            "source": src, "source_packs": src_packs,
        })
    rows.sort(key=lambda r: (r["value"], r["on_hand"]))
    return rows


@router.get("/reports/negative-stock", response_class=HTMLResponse)
def negative_stock_report(request: Request, cause: str = "", q: str = "",
                          db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    all_rows = _negative_stock_rows(db)
    by_cause = {k: [r for r in all_rows if r["cause"] == k] for k, _, _ in NEGATIVE_CAUSES}
    rows = by_cause[cause] if cause in by_cause else all_rows
    q = (q or "").strip()
    if q:
        words = q.lower().split()
        rows = [r for r in rows if all(w in r["product"].name.lower() for w in words)]
    return templates.TemplateResponse("reports/negative_stock.html", {
        "request": request, "app_name": request.app.title, "user": user,
        "rows": rows, "total": len(all_rows), "total_value": sum((r["value"] for r in all_rows), Decimal("0")),
        "causes": [(k, label, todo, len(by_cause[k]), sum((r["value"] for r in by_cause[k]), Decimal("0")))
                   for k, label, todo in NEGATIVE_CAUSES],
        "cause": cause if cause in by_cause else "", "q": q,
    })


@router.get("/reports/negative-stock/export")
def export_negative_stock(db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    rows = _negative_stock_rows(db)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Negative Stock"
    ws.append([f"Items below zero — {len(rows)} as of {_today():%b %d, %Y}"])
    ws.append([])
    ws.append(["Product", "On hand", "Unit", "Value (cost)", "Negative since", "Deliveries", "Last delivery",
               "Last count", "Likely cause", "What to do"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        since = r["negative_since"]
        ws.append([r["product"].name, float(r["on_hand"]), r["unit"], float(round(r["value"], 2)),
                   since.isoformat() if isinstance(since, date) else (since or ""), r["deliveries"],
                   r["last_delivery"].isoformat() if r["last_delivery"] else "",
                   r["last_count"].isoformat() if r["last_count"] else "",
                   r["cause_label"], NEGATIVE_CAUSE_LABELS[r["cause"]][1]])
    for i, w in enumerate([44, 11, 9, 14, 18, 11, 14, 12, 44, 70], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return Response(content=buf.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="negative_stock_{_today().isoformat()}.xlsx"'})


@router.get("/reports/low-margin", response_class=HTMLResponse)
def low_margin_report(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    threshold = settings_store.min_margin_pct()
    rows = _low_margin_rows(db, threshold) if threshold is not None else []

    return templates.TemplateResponse(
        "reports/low_margin.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": rows, "threshold": threshold,
        },
    )


@router.get("/reports/low-margin/export")
def export_low_margin(db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    threshold = settings_store.min_margin_pct()
    rows = _low_margin_rows(db, threshold) if threshold is not None else []

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Low Margin"
    ws.append([f"Products below {threshold:g}% margin target" if threshold is not None else "No margin target set"])
    ws.append([])
    headers = ["Product", "Cost", "Selling Price", "Margin %", "Gap to Target %"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        ws.append([r["product"].name, float(r["cost"]), float(r["price"]), round(r["margin_pct"], 1), round(r["gap_pct"], 1)])
    widths = [30, 14, 14, 12, 16]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A4"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="low_margin_{_today().isoformat()}.xlsx"'},
    )


@router.get("/reports/inventory-valuation", response_class=HTMLResponse)
def inventory_valuation(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    rows = _valuation_rows(db)
    total_cost = sum((r["cost_value"] for r in rows), ZERO)
    total_retail = sum((r["retail_value"] for r in rows), ZERO)

    by_cat = {}
    for r in rows:
        c = by_cat.setdefault(r["category"], {"category": r["category"], "cost_value": ZERO, "retail_value": ZERO, "count": 0})
        c["cost_value"] += r["cost_value"]
        c["retail_value"] += r["retail_value"]
        c["count"] += 1
    by_category = sorted(by_cat.values(), key=lambda r: r["cost_value"], reverse=True)

    return templates.TemplateResponse(
        "reports/inventory_valuation.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": rows, "by_category": by_category,
            "total_cost": total_cost, "total_retail": total_retail,
            "today": _today(),
        },
    )


@router.get("/reports/inventory-valuation/export")
def export_inventory_valuation(db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    rows = _valuation_rows(db)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventory Valuation"
    headers = ["Product", "Category", "Qty on Hand", "Cost Price", "Cost Value", "Selling Price", "Retail Value"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill

    for r in rows:
        p = r["product"]
        ws.append([
            p.name, r["category"], float(r["qty"]),
            float(p.cost_price or 0), float(r["cost_value"]),
            float(p.selling_price or 0), float(r["retail_value"]),
        ])

    widths = [28, 18, 14, 14, 14, 14, 14]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="inventory_valuation_{_today().isoformat()}.xlsx"'},
    )


@router.get("/reports/inventory-costs", response_class=HTMLResponse)
def inventory_costs(
    request: Request, q: str = "", page: int = 1,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    rows, total, pages, page, changed_count = _cost_rows(db, q, page)

    return templates.TemplateResponse(
        "reports/inventory_costs.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": rows, "changed_count": changed_count, "q": q,
            "page": page, "pages": pages, "total": total,
        },
    )


INV_PRICING_PAGE_SIZE = 50


def _pricing_rows_for(p: models.Product) -> dict:
    """One product's base pricing plus a row per unit in its conversion
    ladder — each unit carries its own cost (base cost x factor_to_base),
    Fixed price, markup %, margin % and a "true margin" sanity check (the
    Selling Price tab's own math, see pricing.true_margin), since a unit's
    price can be hand-typed and drift from what its stored markup/margin %
    would actually produce."""
    cost = Decimal(str(p.cost_price or 0))
    selling = Decimal(str(p.selling_price or 0))
    units = []
    for u in p.units:
        factor = Decimal(str(u.factor_to_base or 0))
        unit_cost = cost * factor
        unit_price = Decimal(str(u.price or 0))
        units.append({
            "name": u.name,
            "factor": factor,
            "cost": unit_cost,
            "price": unit_price,
            "markup_pct": Decimal(str(u.markup_pct or 0)),
            "margin_pct": Decimal(str(u.margin_pct or 0)),
            "true_margin": pricing.true_margin(unit_price, unit_cost),
        })
    return {
        "product": p,
        "category": p.category.name if p.category else "Uncategorized",
        "base_unit_name": p.unit_type.name if p.unit_type else "unit",
        "cost": cost,
        "price": selling,
        "markup_pct": Decimal(str(p.markup_pct or 0)),
        "margin_pct": Decimal(str(p.margin_pct or 0)),
        "true_margin": pricing.true_margin(selling, cost),
        "units": units,
    }


def _pricing_query(db: Session, q: str = "", category_id: int = 0, shelf_id: int = 0):
    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        query = query.filter(multi_word_ilike(models.Product.name, q))
    if category_id:
        query = query.filter(models.Product.category_id == category_id)
    if shelf_id:
        query = query.filter(models.Product.shelf_id == shelf_id)
    return query


def _pricing_rows(
    db: Session, q: str = "", category_id: int = 0, shelf_id: int = 0,
    page: int = 1, page_size: int = INV_PRICING_PAGE_SIZE,
):
    query = _pricing_query(db, q, category_id, shelf_id)

    total = query.count()
    pages = max((total + page_size - 1) // page_size, 1)
    page = min(max(page, 1), pages)

    products = (
        query.order_by(models.Product.name)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    rows = [_pricing_rows_for(p) for p in products]
    return rows, total, pages, page


@router.get("/reports/inventory-pricing", response_class=HTMLResponse)
def inventory_pricing(
    request: Request, q: str = "", category_id: int = 0, shelf_id: int = 0, page: int = 1,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    rows, total, pages, page = _pricing_rows(db, q, category_id, shelf_id, page)

    # Quick-filter pills: only categories/shelves actually in use, with a live
    # count each against the current search (not the pill's own filter), so
    # switching pills reflects what's really there — same idea as Inventory's.
    base_for_counts = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        base_for_counts = base_for_counts.filter(multi_word_ilike(models.Product.name, q))
    cat_counts = dict(
        base_for_counts.filter(models.Product.category_id.isnot(None))
        .with_entities(models.Product.category_id, func.count(models.Product.id))
        .group_by(models.Product.category_id)
        .all()
    )
    categories = (
        db.query(models.Category).filter(models.Category.id.in_(cat_counts.keys())).order_by(models.Category.name).all()
    ) if cat_counts else []
    shelf_counts = dict(
        base_for_counts.filter(models.Product.shelf_id.isnot(None))
        .with_entities(models.Product.shelf_id, func.count(models.Product.id))
        .group_by(models.Product.shelf_id)
        .all()
    )
    shelves = (
        db.query(models.Shelf).filter(models.Shelf.id.in_(shelf_counts.keys())).order_by(models.Shelf.name).all()
    ) if shelf_counts else []

    return templates.TemplateResponse(
        "reports/inventory_pricing.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": rows, "q": q, "page": page, "pages": pages, "total": total,
            "category_id": category_id, "categories": categories, "cat_counts": cat_counts,
            "shelf_id": shelf_id, "shelves": shelves, "shelf_counts": shelf_counts,
        },
    )


@router.get("/reports/inventory-pricing/export")
def export_inventory_pricing(
    q: str = "", category_id: int = 0, shelf_id: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    products = _pricing_query(db, q, category_id, shelf_id).order_by(models.Product.name).all()
    rows = [_pricing_rows_for(p) for p in products]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventory Pricing"
    headers = ["Product", "Category", "Unit", "Cost", "Selling Price", "Markup %", "Margin %", "True Margin %"]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill

    for r in rows:
        p = r["product"]
        ws.append([
            p.name, r["category"], r["base_unit_name"] + " (base)",
            float(r["cost"]), float(r["price"]), float(r["markup_pct"]), float(r["margin_pct"]), float(r["true_margin"]),
        ])
        for u in r["units"]:
            ws.append([
                p.name, r["category"], u["name"],
                float(u["cost"]), float(u["price"]), float(u["markup_pct"]), float(u["margin_pct"]), float(u["true_margin"]),
            ])

    widths = [28, 18, 16, 12, 14, 12, 12, 14]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="inventory_pricing_{_today().isoformat()}.xlsx"'},
    )


# Only these hit the operational P&L as shrinkage/gain. An Inventory
# Adjustment with a correction reason ("adjustment-correction") or a cost
# correction ("revaluation") posts to equity instead, and is listed on the
# Inventory Adjustments report separately — see app/inventory_adjustments.py.
PNL_ADJUSTMENT_REASONS = ("adjustment", "stock_count")
CORRECTION_REASONS = ("adjustment-correction", "revaluation")
# A Stock Count completed with one of these reasons books to Inventory
# Corrections (equity) — its movements carry the reason's label as their note.
EQUITY_COUNT_NOTES = ("Encoding / opening-balance correction", "Initial balance correction")


def _pnl_adjustment_filter():
    return and_(
        models.StockMovement.reason.in_(PNL_ADJUSTMENT_REASONS),
        not_(and_(models.StockMovement.reason == "stock_count",
                  models.StockMovement.note.in_(EQUITY_COUNT_NOTES))),
    )


def _inventory_adjustment_rows(db: Session, period_start: date, period_end: date):
    """Every stock/cost adjustment or completed stock count in the window,
    valued at the product's cost at the time — negative value = shrinkage
    (loss), positive = a find (gain). `books` says whether it counts on the
    P&L or is a correction booked to equity."""
    rows = (
        db.query(models.StockMovement, models.Product)
        .join(models.Product, models.StockMovement.product_id == models.Product.id)
        .filter(
            models.StockMovement.reason.in_(PNL_ADJUSTMENT_REASONS + CORRECTION_REASONS),
            _local_date(models.StockMovement.created_at).between(period_start, period_end),
        )
        .order_by(models.StockMovement.created_at.desc())
        .all()
    )
    out = []
    for mv, product in rows:
        out.append({
            "created_at": mv.created_at,
            "product_name": product.name,
            "reason": {"stock_count": "Stock count", "revaluation": "Cost correction",
                       "adjustment-correction": "Correction"}.get(
                mv.reason, "Adjustment" if mv.inventory_adjustment_id else "Manual edit"),
            "books": "equity" if (mv.reason in CORRECTION_REASONS
                                  or (mv.reason == "stock_count" and mv.note in EQUITY_COUNT_NOTES)) else "pnl",
            "adjustment_id": mv.inventory_adjustment_id,
            "note": mv.note or "—",
            "ref": mv.ref or "—",
            "qty_base": Decimal(str(mv.qty_base or 0)),
            "unit_cost": Decimal(str(mv.unit_cost or 0)),
            "value": Decimal(str(mv.value or 0)),
        })
    return out


INV_ADJ_PAGE_SIZE = 30


@router.get("/reports/inventory-adjustments", response_class=HTMLResponse)
def inventory_adjustments(
    request: Request,
    days: int = 30,
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    all_rows = _inventory_adjustment_rows(db, period_start, period_end)
    loss_total = sum((r["value"] for r in all_rows if r["books"] == "pnl" and r["value"] < 0), ZERO)
    gain_total = sum((r["value"] for r in all_rows if r["books"] == "pnl" and r["value"] > 0), ZERO)
    net_total = loss_total + gain_total
    correction_total = sum((r["value"] for r in all_rows if r["books"] == "equity"), ZERO)

    total = len(all_rows)
    pages = max((total + INV_ADJ_PAGE_SIZE - 1) // INV_ADJ_PAGE_SIZE, 1)
    page = min(max(page, 1), pages)
    rows = all_rows[(page - 1) * INV_ADJ_PAGE_SIZE: page * INV_ADJ_PAGE_SIZE]

    today = _today()
    month_start = today.replace(day=1)
    this_month = custom and period_start == month_start and period_end == today

    return templates.TemplateResponse(
        "reports/inventory_adjustments.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "days": days, "date_from": date_from, "date_to": date_to,
            "period_start": period_start, "period_end": period_end, "custom": custom,
            "month_start": month_start, "today": today, "this_month": this_month,
            "rows": rows, "total": total, "page": page, "pages": pages,
            "loss_total": loss_total, "gain_total": gain_total, "net_total": net_total,
            "correction_total": correction_total,
        },
    )


@router.get("/reports/month-end-rollover", response_class=HTMLResponse)
def month_end_rollover_history(
    request: Request,
    q: str = "",
    period: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """History of month-end rollover: for each product, exactly how much
    Stocks Qty got folded into Actual Beginning, and when — so "what number
    got added to this item's beginning stock in September" has a real
    answer instead of just one summary line in the Activity Log."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    q = (q or "").strip()
    periods = [
        p[0] for p in db.query(models.MonthEndRolloverLine.period)
        .distinct().order_by(models.MonthEndRolloverLine.period.desc()).all()
    ]

    query = db.query(models.MonthEndRolloverLine)
    if q:
        query = query.filter(models.MonthEndRolloverLine.product_name.ilike(f"%{q}%"))
    if period:
        query = query.filter(models.MonthEndRolloverLine.period == period)
    rows = query.order_by(
        models.MonthEndRolloverLine.period.desc(),
        models.MonthEndRolloverLine.product_name,
    ).all()

    return templates.TemplateResponse(
        "reports/month_end_rollover.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "q": q, "period": period, "periods": periods, "rows": rows,
        },
    )


BACKDATED_CONFLICTS_PAGE_SIZE = 25


@router.get("/reports/backdated-conflicts", response_class=HTMLResponse)
def backdated_conflicts(
    request: Request, page: int = 1, db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Every backdated sale POS flagged as possibly double-counted: the
    product(s) on it were already physically counted in a Stock Count that
    completed AFTER the sale's date, so that count's number may already
    reflect them being gone — deducting the sale on top may have double-
    subtracted. POS logs this automatically (see pos._finalize_sale) with
    the real clock, not the sale's backdated date, so this list is reliable
    even though the sale record itself can't be trusted to say when it was
    actually entered. Purely informational — nothing here auto-corrects
    anything; each row is a candidate for a human to look at and decide
    whether a follow-up stock adjustment is actually warranted."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    page = max(page, 1)
    query = db.query(models.AuditLog).filter(models.AuditLog.action == "stock_conflict")
    total = query.count()
    pages = max((total + BACKDATED_CONFLICTS_PAGE_SIZE - 1) // BACKDATED_CONFLICTS_PAGE_SIZE, 1)
    page = min(page, pages)
    entries = (
        query.order_by(models.AuditLog.created_at.desc())
        .offset((page - 1) * BACKDATED_CONFLICTS_PAGE_SIZE)
        .limit(BACKDATED_CONFLICTS_PAGE_SIZE)
        .all()
    )
    rows = []
    for e in entries:
        try:
            parsed = json.loads(e.changes) if e.changes else {}
        except (ValueError, TypeError):
            parsed = {}
        rows.append({
            "created_at": e.created_at, "username": e.username, "sale_id": e.entity_id,
            "invoice_no": e.entity_label, "conflicts": parsed.get("conflicts", []),
            # A backdated delivery/return logs the same way (purchases.create_purchase).
            "is_purchase": e.entity_type == "purchase",
            # Older rows (logged before the skip-by-default behavior existed)
            # have no stock_effect at all — they're all from when everything
            # still deducted regardless, so "deducted" is the accurate label.
            "stock_effect": parsed.get("stock_effect", "deducted"),
        })

    return templates.TemplateResponse(
        "reports/backdated_conflicts.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": rows, "total": total, "page": page, "pages": pages,
        },
    )


def _week_bounds(today: date) -> tuple[date, date]:
    """Monday..Sunday of the week containing `today`."""
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


def _weekly_summary_data(db: Session, period_start: date, period_end: date):
    """Everything for one page: the same P&L numbers as the Dashboard, plus
    purchasing, credit collections and a low-stock snapshot — the batch of
    numbers an owner who only checks in once a week actually wants together."""
    pl = _pl_data(db, period_start, period_end)

    sales_count = (
        db.query(func.count(models.Sale.id))
        .filter(
            models.Sale.txn_type == "sale",
            models.Sale.is_voided.is_(False),
            _local_date(models.Sale.created_at).between(period_start, period_end),
        )
        .scalar()
    ) or 0
    refunds_total = (
        db.query(func.coalesce(func.sum(-models.Sale.total), 0))
        .filter(models.Sale.txn_type == "refund", _local_date(models.Sale.created_at).between(period_start, period_end))
        .scalar()
    )
    refunds_total = Decimal(str(refunds_total or 0))

    purchases_total = (
        db.query(func.coalesce(func.sum(models.Purchase.total), 0))
        .filter(
            models.Purchase.txn_type == "receive", models.Purchase.status != "cancelled",
            _local_date(models.Purchase.confirmed_at).between(period_start, period_end),
        )
        .scalar()
    )
    purchases_total = Decimal(str(purchases_total or 0))
    purchases_count = (
        db.query(func.count(models.Purchase.id))
        .filter(
            models.Purchase.txn_type == "receive", models.Purchase.status != "cancelled",
            _local_date(models.Purchase.confirmed_at).between(period_start, period_end),
        )
        .scalar()
    ) or 0

    credits_collected = (
        db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
        .filter(_local_date(models.ReceivableSettlement.created_at).between(period_start, period_end))
        .scalar()
    )
    credits_collected = Decimal(str(credits_collected or 0))

    expenses_paid = (
        db.query(func.coalesce(func.sum(models.Expense.amount), 0))
        .filter(models.Expense.is_voided.is_(False), models.Expense.expense_date.between(period_start, period_end))
        .scalar()
    )
    expenses_paid = pl["total_expenses"]   # from the books, same as the P&L above

    top_products = _sales_by_product(db, period_start, period_end)[:8]

    low_stock = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True), low_stock_expr(settings_store.default_low_stock_pct()))
        .order_by(models.Product.name)
        .all()
    )

    return {
        **pl,
        "sales_count": sales_count,
        "refunds_total": refunds_total,
        "purchases_total": purchases_total,
        "purchases_count": purchases_count,
        "credits_collected": credits_collected,
        "expenses_paid": expenses_paid,
        "top_products": top_products,
        "low_stock": low_stock,
    }


@router.get("/reports/weekly-summary", response_class=HTMLResponse)
def weekly_summary(
    request: Request,
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    today = _today()
    df, dt = _parse_date(date_from), _parse_date(date_to)
    if df and dt:
        if dt > today:
            dt = today
        if df > dt:
            df, dt = dt, df
        period_start, period_end = df, dt
    else:
        period_start, period_end = _week_bounds(today)

    data = _weekly_summary_data(db, period_start, period_end)

    return templates.TemplateResponse(
        "reports/weekly_summary.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "period_start": period_start, "period_end": period_end,
            "date_from": date_from, "date_to": date_to,
            "today": today, **data,
        },
    )


# --- Supplier Costs: what each supplier charged for each item, side by side,
# so the cheaper source stands out. Compared per base unit (a box line is
# divided by its pack size) and net of VAT — the shop claims input VAT back,
# so a VAT supplier's ₱112 costs the same as a non-VAT supplier's ₱100.
SUPPLIER_COST_PAGE_SIZE = 40


def _supplier_cost_groups(db: Session, q: str = "", supplier_id: int = 0, multi_only: bool = True):
    P, PL = models.Purchase, models.PurchaseLine
    query = (
        db.query(PL, P)
        .join(P, P.id == PL.purchase_id)
        .filter(P.txn_type == "receive", P.status != "cancelled", PL.product_id.isnot(None),
                PL.unit_cost > 0, PL.unit_factor > 0)
    )
    if q:
        query = query.filter(multi_word_ilike(PL.product_name, q))
    lines = query.all()

    by_product = {}
    for line, pur in lines:
        base_cost = Decimal(str(line.unit_cost)) / Decimal(str(line.unit_factor))
        total = Decimal(str(pur.total or 0))
        vat = Decimal(str(pur.vat_amount or 0))
        net_cost = base_cost * (Decimal(str(pur.net_amount)) / total) if vat > 0 and total > 0 else base_cost
        when = _parse_date((pur.delivery_date or "")[:10]) or (pur.created_at.astimezone(MANILA).date() if pur.created_at else None)
        sup = by_product.setdefault(line.product_id, {}).setdefault(pur.supplier_id, {
            "supplier_id": pur.supplier_id, "buys": 0, "lowest": None, "last": None,
        })
        sup["buys"] += 1
        sup["lowest"] = net_cost if sup["lowest"] is None else min(sup["lowest"], net_cost)
        entry = {"date": when, "net": net_cost, "invoiced": base_cost, "vat": vat > 0, "ref": pur.ref_no,
                 "purchase_id": pur.id, "unit_name": line.unit_name, "unit_factor": Decimal(str(line.unit_factor))}
        if sup["last"] is None or (when or date.min, pur.id) > (sup["last"]["date"] or date.min, sup["last"]["purchase_id"]):
            sup["last"] = entry

    product_ids = [pid for pid, sups in by_product.items()
                   if (not multi_only or len(sups) > 1) and (not supplier_id or supplier_id in sups)]
    products = {p.id: p for p in db.query(models.Product).filter(models.Product.id.in_(product_ids or [0])).all()}
    supplier_ids = {sid for pid in product_ids for sid in by_product[pid]}
    suppliers = {s.id: s for s in db.query(models.Supplier).filter(models.Supplier.id.in_(supplier_ids or {0})).all()}

    groups = []
    for pid in product_ids:
        p = products.get(pid)
        if not p:
            continue
        rows = sorted(by_product[pid].values(), key=lambda s: s["last"]["net"])
        cheapest = rows[0]["last"]["net"]
        for s in rows:
            s["name"] = suppliers[s["supplier_id"]].name if s["supplier_id"] in suppliers else "—"
            s["diff"] = s["last"]["net"] - cheapest
            s["diff_pct"] = (s["diff"] / cheapest * 100) if cheapest > 0 else ZERO
            s["cheapest"] = s["diff"] == 0
        groups.append({
            "product": p, "unit": p.unit_type.name if p.unit_type else "unit", "suppliers": rows,
            "spread": rows[-1]["last"]["net"] - cheapest,
        })
    # Biggest price gap between suppliers first — that's where switching saves most.
    groups.sort(key=lambda g: (-g["spread"], g["product"].name.lower()))
    return groups


@router.get("/reports/supplier-costs", response_class=HTMLResponse)
def supplier_costs(
    request: Request, q: str = "", supplier_id: int = 0, multi: int = 1, page: int = 1,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    groups = _supplier_cost_groups(db, q, supplier_id, bool(multi))
    total = len(groups)
    pages = max((total + SUPPLIER_COST_PAGE_SIZE - 1) // SUPPLIER_COST_PAGE_SIZE, 1)
    page = min(max(page, 1), pages)
    shown = groups[(page - 1) * SUPPLIER_COST_PAGE_SIZE: page * SUPPLIER_COST_PAGE_SIZE]
    return templates.TemplateResponse(
        "reports/supplier_costs.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "groups": shown, "total": total, "page": page, "pages": pages,
         "q": q, "supplier_id": supplier_id, "multi": multi,
         "suppliers": db.query(models.Supplier).order_by(models.Supplier.name).all()},
    )


@router.get("/reports/supplier-costs/export")
def export_supplier_costs(
    q: str = "", supplier_id: int = 0, multi: int = 1,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    groups = _supplier_cost_groups(db, q, supplier_id, bool(multi))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Supplier Costs"
    ws.append(["Product", "Unit", "Supplier", "Last cost (net of VAT)", "Invoiced cost", "VAT?", "Last bought",
               "Last ref", "Lowest ever", "Times bought", "Above cheapest ₱", "Above cheapest %", "Cheapest"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for g in groups:
        for s in g["suppliers"]:
            last = s["last"]
            ws.append([
                g["product"].name, g["unit"], s["name"], round(float(last["net"]), 2), round(float(last["invoiced"]), 2),
                "VAT" if last["vat"] else "", last["date"].isoformat() if last["date"] else "", last["ref"] or "",
                round(float(s["lowest"]), 2), s["buys"], round(float(s["diff"]), 2), round(float(s["diff_pct"]), 1),
                "✓" if s["cheapest"] else "",
            ])
    for i, width in enumerate([34, 10, 28, 20, 14, 7, 13, 14, 13, 13, 16, 16, 10], start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="supplier_costs_{_today().isoformat()}.xlsx"'},
    )
