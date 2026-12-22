"""Inventory / Products module: encode products with beginning stock.

Columns the client asked for: Product Name, Category, Unit Type, Cost of Sales,
Selling Price, Actual Beginning Stocks, Stocks Qty, Total Qty.
"""
import base64
import csv
import io
import json
import re
from urllib.parse import quote
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

import barcode as barcode_lib
import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from . import audit, models, pricing, settings_store
from .database import SessionLocal, get_db
from .deps import get_current_user, is_admin, is_staff, safe_back_url, url_with
from .double_deductions import find_all_double_deduction_candidates, find_double_deduction_candidates
from .search_utils import multi_word_ilike
from .templating import qty, templates

router = APIRouter()

PAGE_SIZE = 15
MANILA = ZoneInfo("Asia/Manila")
MONTH_END_SETTING_KEY = "last_month_end_period"
CENTS = Decimal("0.01")

BULK_MODES = ("pct", "amount", "cost_pct", "markup", "margin", "cost_from_price", "cost_amount")

# Fields whose before/after we log on a product edit. Stock and price changes
# are the theft/accountability-sensitive ones the owner most wants visible.
AUDIT_FIELDS = ["name", "barcode", "cost_price", "selling_price", "beginning_stock", "stock_qty",
                "reorder_level", "is_vat", "markup_pct", "markup_price", "margin_pct", "margin_price"]

# Why a manual stock quantity changed — required whenever an edit moves
# Beginning Stock or Stock Qty, so the eventual peso value (qty * cost) has
# an accountable reason attached, not just a silent number change.
# Same keys as inventory_adjustments.REASONS (which also says where each one
# posts in the books) — kept as a plain list here because that module
# imports this one.
ADJUSTMENT_REASONS = [
    ("encoding_correction", "Encoding / opening-balance correction"),
    ("initial_balance", "Initial balance correction"),
    ("count_correction", "Count correction"),
    ("damage", "Damage / breakage"),
    ("theft", "Theft / loss"),
    ("expired", "Expired / spoiled"),
    ("found", "Found / extra stock"),
    ("other", "Other"),
]
ADJUSTMENT_REASON_LABELS = dict(ADJUSTMENT_REASONS)

# Throttles the month-end rollover check to at most once per real day per
# process — see maybe_run_month_end_rollover(). Not persisted; a restart just
# means the next request re-checks, which is harmless (the actual guard
# against double-rolling the same month lives in app_settings, not here).
_last_rollover_check_day = None


def _run_month_end_rollover(db: Session, period: str) -> int:
    """Fold every active product's Stocks Qty into Actual Beginning and reset
    Stocks Qty to 0 — the shop's own month-end close: whatever's left on the
    shelf becomes next month's opening balance, and Stocks Qty starts fresh
    for the new month's purchases. total_qty (and therefore stock valuation)
    is unchanged, so this is a reclassification, not a StockMovement/adjustment.

    Only a POSITIVE Stocks Qty gets folded in. A negative Stocks Qty (an
    oversold backlog that hasn't been reconciled by a Stock Count yet) is
    left exactly where it is instead of being carried into Actual Beginning
    — Beginning is meant to be a clean opening balance, and once a negative
    amount lands there it used to be permanent (a Stock Count only ever
    corrected Stocks Qty, never Beginning — see _apply_stock_count_correction
    for the fix on that side). Leaving it in Stocks Qty keeps it exactly as
    reachable for reconciliation as it always was.

    One MonthEndRolloverLine per product is recorded so the exact amount
    that moved is traceable later (see /reports/month-end-rollover), plus
    one audit summary row for the Activity Log."""
    products = db.query(models.Product).filter(models.Product.is_active.is_(True)).all()
    rolled = 0
    for p in products:
        old_beginning = Decimal(str(p.beginning_stock or 0))
        old_stock = Decimal(str(p.stock_qty or 0))
        qty_moved = max(old_stock, Decimal("0"))
        new_beginning = old_beginning + qty_moved
        new_stock = old_stock - qty_moved
        if new_beginning != old_beginning or new_stock != old_stock:
            p.beginning_stock = new_beginning
            p.stock_qty = new_stock
            rolled += 1
            db.add(models.MonthEndRolloverLine(
                product_id=p.id, product_name=p.name, period=period,
                qty_moved=qty_moved, old_beginning=old_beginning, new_beginning=new_beginning,
            ))
    if rolled:
        audit.record(
            db, action="update", entity_type="product", entity_label="Month-end rollover",
            summary=f"Month-end rollover into {period}: {rolled} product(s) — Stocks Qty folded into Actual Beginning",
        )
    return rolled


def maybe_run_month_end_rollover() -> None:
    """Auto-fires the month-end rollover on the first page load of a new
    calendar month (Asia/Manila). This app has no scheduler process, so — like
    notifications._maybe_sweep — it piggybacks on normal page loads instead:
    cheap in-memory guard skips the DB check after the first hit each day,
    and the real once-per-month guard lives in app_settings so it can never
    double-roll even across restarts or multiple app instances.
    """
    global _last_rollover_check_day
    today = datetime.now(MANILA).date()
    if _last_rollover_check_day == today:
        return
    _last_rollover_check_day = today
    current_period = today.strftime("%Y-%m")
    db = SessionLocal()
    try:
        last_period = settings_store.get_setting(db, MONTH_END_SETTING_KEY, "")
        if last_period == current_period:
            return
        if last_period:  # not the very first run ever — actually roll
            _run_month_end_rollover(db, current_period)
        # First run ever: just establish a baseline, don't roll over
        # retroactively for however many months of history already exist.
        settings_store.set_setting(db, MONTH_END_SETTING_KEY, current_period)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _product_snapshot(p: models.Product) -> dict:
    d = audit.snapshot(p, AUDIT_FIELDS)
    d["category"] = p.category.name if p.category else None
    d["subcategory"] = p.subcategory.name if p.subcategory else None
    d["unit_type"] = p.unit_type.name if p.unit_type else None
    return d

# Columns used for the import template and the upload parser. Order here is
# just what the downloaded template looks like — the parser reads columns by
# header name (see HEADER_MAP), so this can be reordered freely without
# touching how uploads are read, and doesn't affect the Inventory page's own
# column order either.
TEMPLATE_HEADERS = [
    "Barcode",
    "Product Name",
    "Category",
    "Sub Category",
    "Unit Type",
    "Shelf",
    "Cost of Sales",
    "Selling Price",
    "Actual Beginning Stocks",
    "Stocks Qty",
]

# Maps (normalized) spreadsheet headers -> internal field names, so columns can
# be in any order and tolerate small naming differences.
HEADER_MAP = {
    "product name": "name", "name": "name", "product": "name",
    "barcode": "barcode", "bar code": "barcode", "upc": "barcode", "ean": "barcode",
    "category": "category",
    "sub category": "subcategory", "subcategory": "subcategory", "sub-category": "subcategory",
    "unit type": "unit_type", "unit": "unit_type", "unit of measure": "unit_type", "uom": "unit_type",
    "shelf": "shelf", "shelf location": "shelf", "shelf #": "shelf", "shelf no": "shelf",
    "cost of sales": "cost", "cost": "cost", "cost price": "cost",
    "selling price": "selling", "price": "selling", "srp": "selling",
    "actual beginning stocks": "beginning", "beginning stock": "beginning",
    "beginning stocks": "beginning", "beginning": "beginning",
    "stocks qty": "stocks", "stock qty": "stocks", "stocks": "stocks", "stock": "stocks",
    "vat": "vat", "vat-able": "vat", "vatable": "vat",
}
FIELDS = ["name", "barcode", "category", "subcategory", "unit_type", "shelf", "cost", "selling", "beginning", "stocks", "vat"]

# --- Units & Conversions import (separate flow for products that sell in
# more than one unit, e.g. Sack/Elf Load/Kg) — see routes near the bottom of
# this file. Each row adds one unit to a product's ladder; several rows with
# the same Product Name build up that product's full ladder together.
TEMPLATE_HEADERS_UNITS = [
    "Product Name",
    "Unit Name",
    "Equivalent Qty",
    "Of Unit (blank = base unit)",
    "Fixed Price",
    "Markup %",
    "Margin %",
]
HEADER_MAP_UNITS = {
    "product name": "product", "product": "product",
    "unit name": "unit_name", "unit": "unit_name", "sell as": "unit_name",
    "equivalent qty": "factor", "equivalent": "factor", "factor": "factor",
    "qty": "factor", "1 unit =": "factor",
    "of unit (blank = base unit)": "relative_to", "of unit": "relative_to",
    "of": "relative_to", "relative to": "relative_to",
    "fixed price": "price", "price": "price",
    "markup %": "markup_pct", "markup": "markup_pct",
    "margin %": "margin_pct", "margin": "margin_pct",
}
FIELDS_UNITS = ["product", "unit_name", "factor", "relative_to", "price", "markup_pct", "margin_pct"]


def _to_decimal(value: str, default: str = "0") -> Decimal:
    value = (value or "").strip().replace(",", "")
    if value == "":
        value = default
    try:
        return Decimal(value)
    except InvalidOperation:
        return Decimal(default)


def _get_or_create_category(db: Session, name: str):
    # Categories and sub categories are kept in CAPITALS (owner's choice, 2026-12-19).
    name = (name or "").strip().upper()
    if not name:
        return None
    existing = db.query(models.Category).filter(func.lower(models.Category.name) == name.lower()).first()
    if existing:
        return existing
    cat = models.Category(name=name)
    db.add(cat)
    db.flush()
    return cat


def _get_or_create_subcategory(db: Session, name: str, category: models.Category = None):
    name = (name or "").strip().upper()
    if not name:
        return None
    existing = db.query(models.SubCategory).filter(func.lower(models.SubCategory.name) == name.lower()).first()
    if existing:
        # Backfill the parent link if this sub category was created before a
        # Category was ever paired with it.
        if existing.category_id is None and category is not None:
            existing.category_id = category.id
        return existing
    sub = models.SubCategory(name=name, category_id=category.id if category else None)
    db.add(sub)
    db.flush()
    return sub


MAX_OPEN_LEVELS = 2  # same as pos.MAX_OPEN_LEVELS: box → kg → piece


def _open_levels_above(db: Session, product: models.Product) -> int:
    """How many items this one opens from, up the chain (0 for a whole item)."""
    n, node, seen = 0, product, {product.id}
    while node and node.replenish_from_id and node.replenish_from_id not in seen:
        seen.add(node.replenish_from_id)
        node = db.get(models.Product, node.replenish_from_id)
        n += 1
    return n


def _open_levels_below(db: Session, product_id: int, _seen=None) -> int:
    """How many levels of Open/Retail items open from this one, down the chain."""
    seen = _seen or {product_id}
    kids = [pid for (pid,) in db.query(models.Product.id).filter(models.Product.replenish_from_id == product_id).all()
            if pid not in seen]
    return 1 + max((_open_levels_below(db, k, seen | {k}) for k in kids), default=0) if kids else 0


def _is_loose_kg(p: models.Product) -> bool:
    """An Open/Retail item sold by the kilo — shown in quarter kilos (6 3/4)."""
    return bool(p.replenish_from_id and p.unit_type and p.unit_type.name.strip().lower() == "kg")


def _get_or_create_unit_type(db: Session, name: str):
    name = (name or "").strip()
    if not name:
        return None
    existing = db.query(models.UnitType).filter(func.lower(models.UnitType.name) == name.lower()).first()
    if existing:
        return existing
    unit = models.UnitType(name=name)
    db.add(unit)
    db.flush()
    return unit


def _get_or_create_shelf(db: Session, name: str):
    name = (name or "").strip()
    if not name:
        return None
    existing = db.query(models.Shelf).filter(func.lower(models.Shelf.name) == name.lower()).first()
    if existing:
        return existing
    shelf = models.Shelf(name=name)
    db.add(shelf)
    db.flush()
    return shelf


_needs_review_expr = pricing.needs_review_expr


def low_stock_expr(default_pct):
    """SQL expression: true when a product is at or under its low-stock
    threshold. Uses the product's own "Low Stock Alert At" (reorder_level)
    if it's set (>0); otherwise, if the shop has a default_pct configured
    (Settings), falls back to that % of the product's Actual Beginning
    Stocks. No fallback fires for a product whose beginning_stock is also
    0/blank — there's nothing to take a percentage of. Separately, when
    Settings has "low_stock_days", an item that would sell out within that
    many days at its recent rate is low too (_selling_out_expr), whatever
    its own level says. The single source of
    truth for this, imported wherever a low-stock condition is checked, so
    the nav badge, Dashboard and Notifications can never drift apart."""
    from sqlalchemy import and_, or_

    qty = models.Product.beginning_stock + models.Product.stock_qty
    own_threshold = and_(
        models.Product.reorder_level > 0,
        qty > 0,
        qty <= models.Product.reorder_level,
    )
    rules = [own_threshold]
    if default_pct is not None:
        rules.append(and_(
            models.Product.reorder_level <= 0,
            models.Product.beginning_stock > 0,
            qty > 0,
            qty <= models.Product.beginning_stock * (Decimal(str(default_pct)) / Decimal("100")),
        ))
    days = settings_store.low_stock_days()
    if days:
        rules.append(_selling_out_expr(days))
    # A "Don't restock / order on request" item is expected to run out.
    return and_(models.Product.no_restock.is_(False), models.Product.is_service.is_(False), or_(*rules))


# Sales-based low stock looks at this many days of selling. Movement reasons
# that are the item leaving the shelf through selling — a sale and its later
# edits/voids/exchanges net against each other, and repack-out is a whole
# pack opened to sell loose, so a pack only sold by the piece still shows
# a rate.
LOW_STOCK_LOOKBACK_DAYS = 30
SELLING_REASONS = ("sale", "exchange-sale", "exchange-return", "sale-edit-reverse", "void", "unvoid", "repack-out")


def _selling_cutoff():
    return datetime.now(MANILA) - timedelta(days=LOW_STOCK_LOOKBACK_DAYS)


def recent_sold(db, product_ids):
    """{product_id: base qty sold in the last LOW_STOCK_LOOKBACK_DAYS days}.
    Dated by the movement's own date (the sale date, backdated sales
    included), not when it was encoded."""
    if not product_ids:
        return {}
    M = models.StockMovement
    rows = (
        db.query(M.product_id, func.coalesce(-func.sum(M.qty_base), 0))
        .filter(M.product_id.in_(list(product_ids)), M.reason.in_(SELLING_REASONS), M.created_at >= _selling_cutoff())
        .group_by(M.product_id)
        .all()
    )
    return {pid: Decimal(str(sold)) for pid, sold in rows if sold and sold > 0}


def days_of_stock_left(on_hand, sold):
    """How many days on_hand lasts at the rate `sold` per lookback window,
    or None when nothing sold (no rate to go by)."""
    if not sold or sold <= 0:
        return None
    return float(Decimal(str(on_hand or 0)) * LOW_STOCK_LOOKBACK_DAYS / sold)


def _selling_out_expr(days):
    """True for a product still in stock that would run out within `days`
    at its selling rate over the last LOW_STOCK_LOOKBACK_DAYS days. One
    grouped pass over recent movements (an IN list), not a per-product
    subquery, so the nav badge stays cheap."""
    from sqlalchemy import and_, select
    from sqlalchemy.orm import aliased

    M = models.StockMovement
    P2 = aliased(models.Product)
    qty = P2.beginning_stock + P2.stock_qty
    sold = -func.sum(M.qty_base)
    selling_out = (
        select(M.product_id)
        .join(P2, P2.id == M.product_id)
        # An Open/Retail item refills itself from its whole pack when it runs
        # low, so its own level says nothing about reordering — the pack's
        # repack-out movements carry that rate instead.
        .where(M.reason.in_(SELLING_REASONS), M.created_at >= _selling_cutoff(), P2.replenish_from_id.is_(None))
        .group_by(M.product_id, P2.beginning_stock, P2.stock_qty)
        .having(and_(qty > 0, sold > 0, qty * LOW_STOCK_LOOKBACK_DAYS < sold * Decimal(str(days))))
    )
    return models.Product.id.in_(selling_out)


# Mover classes: on how many different days an item sold in the last
# LOW_STOCK_LOOKBACK_DAYS days. That's how often customers ask for it, which
# a quantity can't tell — one contractor's 2,000 of sand in a single order
# reads as a huge rate. Low Stock / No Stock put the frequent ones first so
# an out-of-stock fast mover isn't buried under items nobody asks for.
FAST_SALE_DAYS = 8
REGULAR_SALE_DAYS = 4
MOVER_CHOICES = {  # ?mover= value -> label
    "fr": "Fast & Regular", "fast": "Fast", "regular": "Regular", "slow": "Slow", "none": "Not moving",
}


def sale_days_subquery():
    """(product_id, days): how many Manila days in the lookback window the
    product had a net sale on. Only products that sold at all have a row."""
    from sqlalchemy import select

    M = models.StockMovement
    day = func.date(func.timezone("Asia/Manila", M.created_at))
    per_day = (
        select(M.product_id.label("product_id"), day.label("d"))
        .where(M.reason.in_(SELLING_REASONS), M.created_at >= _selling_cutoff())
        .group_by(M.product_id, day)
        .having(func.sum(M.qty_base) < 0)
        .subquery()
    )
    return (
        select(per_day.c.product_id, func.count().label("days"))
        .group_by(per_day.c.product_id)
        .subquery()
    )


def sale_days_map(db, product_ids):
    """{product_id: sale days} for these products (missing = 0)."""
    if not product_ids:
        return {}
    sd = sale_days_subquery()
    return dict(db.query(sd.c.product_id, sd.c.days).filter(sd.c.product_id.in_(list(product_ids))).all())


def mover_of(days):
    days = days or 0
    if days >= FAST_SALE_DAYS:
        return "fast"
    if days >= REGULAR_SALE_DAYS:
        return "regular"
    return "slow" if days > 0 else "none"


def _mover_case(days_col):
    from sqlalchemy import case

    return case(
        (days_col >= FAST_SALE_DAYS, "fast"),
        (days_col >= REGULAR_SALE_DAYS, "regular"),
        (days_col > 0, "slow"),
        else_="none",
    )


def apply_mover(query, mover):
    """Join a Product query to its sale days. Returns (the query, filtered to
    `mover` when one is picked; the sale-days column for ordering; counts per
    mover class before that filter)."""
    sd = sale_days_subquery()
    query = query.outerjoin(sd, sd.c.product_id == models.Product.id)
    days_col = func.coalesce(sd.c.days, 0)
    cls = _mover_case(days_col)
    counts = dict(query.with_entities(cls, func.count(models.Product.id)).group_by(cls).all())
    counts["fr"] = counts.get("fast", 0) + counts.get("regular", 0)
    if mover == "fr":
        query = query.filter(days_col >= REGULAR_SALE_DAYS)
    elif mover in MOVER_CHOICES:
        query = query.filter(cls == mover)
    return query, days_col, counts


SORTABLE_COLUMNS = {
    "beginning_stock": models.Product.beginning_stock,
    "stock_qty": models.Product.stock_qty,
    "total_qty": models.Product.beginning_stock + models.Product.stock_qty,
}


def _no_stock_filter():
    """Active products with nothing on hand (zero or negative) — the same
    rule the dashboard's "Out of stock" count uses. A "Don't restock /
    order on request" item is left off: running out of it is expected."""
    return (models.Product.beginning_stock + models.Product.stock_qty <= 0,
            models.Product.no_restock.is_(False),
            models.Product.is_service.is_(False))   # a service (rental) never has stock


def _no_cost_filter():
    """Stock on the shelf that has no cost against it.

    Cost drives two things that then quietly go wrong together: a product
    with no cost contributes nothing to inventory value, so it is invisible
    on the valuation however much of it is sitting there, and its COGS is
    qty * factor * 0, so every sale of it reports as pure profit. The
    existing "selling below cost" alert can't surface these — it requires
    cost_price > 0 to have something to compare against — so without this
    they are the one problem the Inventory page cannot show you.

    Restricted to products actually holding stock: a dormant item with no
    cost is worth fixing before it is next bought, not tonight."""
    return (
        models.Product.cost_price <= 0,
        (models.Product.beginning_stock + models.Product.stock_qty) != 0,
        models.Product.is_service.is_(False),
    )


def _find_conversion_issue_ids(db: Session) -> set:
    """Product ids whose unit-breakdown display (Sealed packs / Open
    container — see Product.unit_breakdown) shows a negative quantity on
    any tier. That's physically impossible (you can't have -2 packs on a
    shelf), so it's a reliable sign the item's total is oversold and needs
    a physical recount — not a guess, just reading the same numbers already
    shown on the row, gathered up instead of left to be spotted by eye.
    Computed in Python since unit_breakdown is derived from total_qty + the
    unit ladder, not a queryable column, so this only ever looks at active
    products that actually have a units ladder to begin with."""
    candidates = (
        db.query(models.Product)
        .options(selectinload(models.Product.units))
        .filter(models.Product.is_active.is_(True), models.Product.units.any())
        .all()
    )
    ids = set()
    for p in candidates:
        breakdown = p.unit_breakdown
        if breakdown and any(tier["qty"] < 0 for tier in breakdown):
            ids.add(p.id)
    return ids


MANUAL_ADJUSTMENT_WINDOW_DAYS = 7


def _find_recent_manual_adjustment_ids(db: Session) -> set:
    """Product ids with a manual stock adjustment (Product Edit's Beginning/
    Stocks Qty change, reason="adjustment" — either direction, dagdag or
    bawas) in the last MANUAL_ADJUSTMENT_WINDOW_DAYS days. A plain rolling
    review window, not a correctness check — an item ages off this list on
    its own once its most recent adjustment is more than a week old, no
    manual cleanup needed."""
    cutoff = datetime.now(MANILA) - timedelta(days=MANUAL_ADJUSTMENT_WINDOW_DAYS)
    rows = (
        db.query(models.StockMovement.product_id.distinct())
        .filter(models.StockMovement.reason.in_(("adjustment", "adjustment-correction")),
                models.StockMovement.created_at >= cutoff)
        .all()
    )
    return {row[0] for row in rows}


@router.get("/products", response_class=HTMLResponse)
def list_products(
    request: Request,
    q: str = "",
    page: int = 1,
    alert: int = 0,
    category_id: int = 0,
    subcategory_id: int = 0,
    shelf_id: int = 0,
    sort: str = "",
    sort_dir: str = "asc",
    bulk_msg: str = "",
    deleted: int = 0,
    delete_blocked: int = 0,
    delete_blocked_name: str = "",
    merged: str = "",
    merge_error: str = "",
    flag: str = "",
    mover: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)

    q = (q or "").strip()
    page = max(page, 1)
    mover_tab = flag in ("lowstock", "nostock")
    mover = mover if mover_tab and mover in MOVER_CHOICES else ""
    sort_dir = "desc" if sort_dir == "desc" else "asc"

    # Every product with an open double-deduction candidate, store-wide —
    # computed once per request and reused for the Void tab's filter, its
    # badge count, and the existing per-row ⚠ flags below, instead of
    # scanning for candidates three separate times.
    void_map = find_all_double_deduction_candidates(db) if is_staff(user) else {}
    void_ids = set(void_map.keys())

    # Every product whose Sealed/Open Container breakdown shows a negative
    # number (see _find_conversion_issue_ids) — same "compute once, reuse
    # for the tab's filter + badge" idea as void_ids above.
    conversion_ids = _find_conversion_issue_ids(db) if is_staff(user) else set()

    # Every product with a manual stock adjustment in the last week — see
    # _find_recent_manual_adjustment_ids.
    adjustment_ids = _find_recent_manual_adjustment_ids(db) if is_staff(user) else set()

    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        query = query.filter(
            multi_word_ilike(models.Product.name, q) | (models.Product.barcode == q)
        )
    if alert:
        # Only products whose selling price no longer covers cost.
        query = query.filter(
            models.Product.cost_price > 0,
            models.Product.selling_price <= models.Product.cost_price,
        )
    if category_id == -1:  # sentinel for "No category" — a real Category.id is never negative
        query = query.filter(models.Product.category_id.is_(None))
    elif category_id:
        query = query.filter(models.Product.category_id == category_id)
    if subcategory_id == -1:  # sentinel for "No sub category"
        query = query.filter(models.Product.subcategory_id.is_(None))
    elif subcategory_id:
        query = query.filter(models.Product.subcategory_id == subcategory_id)
    if shelf_id == -1:  # sentinel for "No shelf" — a real Shelf.id is never negative
        query = query.filter(models.Product.shelf_id.is_(None))
    elif shelf_id:
        query = query.filter(models.Product.shelf_id == shelf_id)
    if flag == "void":
        query = query.filter(models.Product.id.in_(void_ids or {-1}))
    elif flag == "conversion":
        query = query.filter(models.Product.id.in_(conversion_ids or {-1}))
    elif flag == "adjustments":
        query = query.filter(models.Product.id.in_(adjustment_ids or {-1}))
    elif flag == "nocost":
        query = query.filter(*_no_cost_filter())
    elif flag == "nostock":
        query = query.filter(*_no_stock_filter())
    elif flag == "lowstock":
        query = query.filter(low_stock_expr(settings_store.default_low_stock_pct()))
    elif flag == "norestock":
        query = query.filter(models.Product.no_restock.is_(True))
    days_col, mover_counts = None, {}
    if mover_tab:
        query, days_col, mover_counts = apply_mover(query, mover)

    total = query.count()
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)

    qty_expr = models.Product.beginning_stock + models.Product.stock_qty
    total_cost_value, total_retail_value = query.with_entities(
        func.coalesce(func.sum(qty_expr * models.Product.cost_price), 0),
        func.coalesce(func.sum(qty_expr * models.Product.selling_price), 0),
    ).one()
    total_cost_value = Decimal(str(total_cost_value or 0))
    total_retail_value = Decimal(str(total_retail_value or 0))

    sort_col = SORTABLE_COLUMNS.get(sort)
    if sort_col is not None:
        # Name as a tiebreaker keeps ties (e.g. a bunch of zero-stock
        # products) in a stable, predictable order instead of shuffling on
        # every page load.
        order = (sort_col.desc() if sort_dir == "desc" else sort_col.asc(), models.Product.name)
        if days_col is not None:
            order = (order[0], days_col.desc(), models.Product.name)
    elif days_col is not None:
        # Low Stock / No Stock: the items customers ask for most often first.
        order = (days_col.desc(), qty_expr.asc(), models.Product.name)
    else:
        order = (models.Product.name,)
    products = (
        query.order_by(*order)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )

    sold_map = recent_sold(db, [p.id for p in products]) if flag in ("lowstock", "nostock") else {}

    # Which of these products (only this page's worth) have a past sale that
    # likely double-deducted stock already reflected in a completed Stock
    # Count — reused from void_map above rather than recomputed.
    page_ids = {p.id for p in products}
    dd_flags = {
        pid: {
            "count": len(rows),
            "min_date": min(r["sale_date"] for r in rows).date().isoformat(),
            "max_date": max(r["sale_date"] for r in rows).date().isoformat(),
        }
        for pid, rows in void_map.items() if pid in page_ids
    }

    # Quick-filter pills: only categories actually in use, with a live count
    # each, computed against the current search/alert filter (not the
    # category filter itself) so switching pills reflects what's really there.
    base_for_counts = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        base_for_counts = base_for_counts.filter(
            multi_word_ilike(models.Product.name, q) | (models.Product.barcode == q)
        )
    if alert:
        base_for_counts = base_for_counts.filter(
            models.Product.cost_price > 0,
            models.Product.selling_price <= models.Product.cost_price,
        )
    if flag == "void":
        base_for_counts = base_for_counts.filter(models.Product.id.in_(void_ids or {-1}))
    elif flag == "conversion":
        base_for_counts = base_for_counts.filter(models.Product.id.in_(conversion_ids or {-1}))
    elif flag == "adjustments":
        base_for_counts = base_for_counts.filter(models.Product.id.in_(adjustment_ids or {-1}))
    elif flag == "nocost":
        base_for_counts = base_for_counts.filter(*_no_cost_filter())
    elif flag == "nostock":
        base_for_counts = base_for_counts.filter(*_no_stock_filter())
    elif flag == "lowstock":
        base_for_counts = base_for_counts.filter(low_stock_expr(settings_store.default_low_stock_pct()))
    elif flag == "norestock":
        base_for_counts = base_for_counts.filter(models.Product.no_restock.is_(True))
    if mover:
        base_for_counts, _, _ = apply_mover(base_for_counts, mover)
    cat_counts = dict(
        base_for_counts.filter(models.Product.category_id.isnot(None))
        .with_entities(models.Product.category_id, func.count(models.Product.id))
        .group_by(models.Product.category_id)
        .all()
    )
    categories = (
        db.query(models.Category)
        .filter(models.Category.id.in_(cat_counts.keys()))
        .order_by(models.Category.name)
        .all()
    ) if cat_counts else []
    no_category_count = base_for_counts.filter(models.Product.category_id.is_(None)).count()

    # Sub Category pills: scoped to the selected Category (if any) — same
    # live-count-against-everything-but-itself idea as the Category pills.
    base_for_subcounts = base_for_counts
    if category_id:
        base_for_subcounts = base_for_subcounts.filter(models.Product.category_id == category_id)
    subcat_counts = dict(
        base_for_subcounts.filter(models.Product.subcategory_id.isnot(None))
        .with_entities(models.Product.subcategory_id, func.count(models.Product.id))
        .group_by(models.Product.subcategory_id)
        .all()
    )
    subcategories = (
        db.query(models.SubCategory)
        .filter(models.SubCategory.id.in_(subcat_counts.keys()))
        .order_by(models.SubCategory.name)
        .all()
    ) if subcat_counts else []
    no_subcategory_count = base_for_subcounts.filter(models.Product.subcategory_id.is_(None)).count()

    # Shelf pills: same live-count idea, independent of Category/Sub Category
    # (a shelf can hold products from any category).
    shelf_counts = dict(
        base_for_counts.filter(models.Product.shelf_id.isnot(None))
        .with_entities(models.Product.shelf_id, func.count(models.Product.id))
        .group_by(models.Product.shelf_id)
        .all()
    )
    shelves = (
        db.query(models.Shelf)
        .filter(models.Shelf.id.in_(shelf_counts.keys()))
        .order_by(models.Shelf.name)
        .all()
    ) if shelf_counts else []
    no_shelf_count = base_for_counts.filter(models.Product.shelf_id.is_(None)).count()

    # Full, unfiltered lists (not just the pills above, which only show
    # categories currently in use) — for the inline "set category" editor's
    # autocomplete, same "type or pick" datalist the Add/Edit form uses.
    all_categories = db.query(models.Category).order_by(models.Category.name).all()
    all_subcategories = db.query(models.SubCategory).order_by(models.SubCategory.name).all()
    all_unit_types = db.query(models.UnitType).order_by(models.UnitType.name).all()

    return templates.TemplateResponse(
        "products/list.html",
        {
            "request": request,
            "app_name": request.app.title,
            "user": user,
            "products": products,
            "q": q,
            "page": page,
            "pages": pages,
            "total": total,
            "total_cost_value": total_cost_value,
            "total_retail_value": total_retail_value,
            "alert": alert,
            "bulk_msg": bulk_msg,
            "deleted": deleted,
            "delete_blocked": delete_blocked,
            "delete_blocked_name": delete_blocked_name,
            "merged": merged,
            "merge_error": merge_error,
            "category_id": category_id,
            "categories": categories,
            "cat_counts": cat_counts,
            "no_category_count": no_category_count,
            "all_categories": all_categories,
            "all_subcategories": all_subcategories,
            "all_unit_types": all_unit_types,
            "subcategory_id": subcategory_id,
            "subcategories": subcategories,
            "subcat_counts": subcat_counts,
            "no_subcategory_count": no_subcategory_count,
            "shelf_id": shelf_id,
            "shelves": shelves,
            "shelf_counts": shelf_counts,
            "no_shelf_count": no_shelf_count,
            "sort": sort,
            "sort_dir": sort_dir,
            "dd_flags": dd_flags,
            "days_left": (
                {pid: days_of_stock_left(p.total_qty, sold)
                 for p in products for pid, sold in [(p.id, sold_map.get(p.id))] if sold}
                if flag == "lowstock" else {}
            ),
            "sold_30": sold_map if flag in ("lowstock", "nostock") else {},
            "mover": mover,
            "mover_tab": mover_tab,
            "mover_counts": mover_counts,
            "mover_choices": MOVER_CHOICES,
            "sale_days": sale_days_map(db, page_ids) if mover_tab else {},
            "mover_of": mover_of,
            "lookback_days_sold": LOW_STOCK_LOOKBACK_DAYS,
            "norestock_count": (
                db.query(func.count(models.Product.id))
                .filter(models.Product.is_active.is_(True), models.Product.no_restock.is_(True))
                .scalar()
            ),
            "lookback_days": LOW_STOCK_LOOKBACK_DAYS,
            "flag": flag,
            "void_count": len(void_ids),
            "conversion_count": len(conversion_ids),
            "adjustment_count": len(adjustment_ids),
            # Same "below zero" test as Reports → Negative Stock, which the tab opens.
            "negative_count": (
                db.query(func.count(models.Product.id))
                .filter(models.Product.is_active.is_(True),
                        (models.Product.beginning_stock + models.Product.stock_qty) < 0)
                .scalar() if is_staff(user) else 0
            ),
            "nocost_count": (
                db.query(func.count(models.Product.id))
                .filter(models.Product.is_active.is_(True), *_no_cost_filter())
                .scalar() if is_staff(user) else 0
            ),
            "lowstock_count": (
                db.query(func.count(models.Product.id))
                .filter(models.Product.is_active.is_(True), low_stock_expr(settings_store.default_low_stock_pct()))
                .scalar()
            ),
            "nostock_count": (
                db.query(func.count(models.Product.id))
                .filter(models.Product.is_active.is_(True), *_no_stock_filter())
                .scalar()
            ),
            "last_rollover_period": settings_store.get_setting(db, MONTH_END_SETTING_KEY, ""),
        },
    )


@router.get("/products/export.xlsx")
def export_products_excel(
    q: str = "",
    alert: int = 0,
    category_id: int = 0,
    subcategory_id: int = 0,
    shelf_id: int = 0,
    flag: str = "",
    mover: str = "",
    sort: str = "",
    sort_dir: str = "asc",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Excel export of Inventory — respects whatever filter/search/category
    pill is active on screen, same as the list page itself.

    `flag` and `sort` are carried too, so a tab that narrows the list down to
    something worth working through (the no-cost items, say, biggest quantity
    first) exports exactly what is on screen rather than the whole catalogue
    in default order."""
    if not user:
        return RedirectResponse("/login", status_code=302)

    q = (q or "").strip()
    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        query = query.filter(multi_word_ilike(models.Product.name, q) | (models.Product.barcode == q))
    if alert:
        query = query.filter(models.Product.cost_price > 0, models.Product.selling_price <= models.Product.cost_price)
    if category_id == -1:  # sentinel for "No category" — a real Category.id is never negative
        query = query.filter(models.Product.category_id.is_(None))
    elif category_id:
        query = query.filter(models.Product.category_id == category_id)
    if subcategory_id == -1:  # sentinel for "No sub category"
        query = query.filter(models.Product.subcategory_id.is_(None))
    elif subcategory_id:
        query = query.filter(models.Product.subcategory_id == subcategory_id)
    if shelf_id == -1:  # sentinel for "No shelf" — a real Shelf.id is never negative
        query = query.filter(models.Product.shelf_id.is_(None))
    elif shelf_id:
        query = query.filter(models.Product.shelf_id == shelf_id)

    is_admin_user = is_staff(user)
    # Same tab filters the list page applies — the two expensive ones are
    # recomputed here rather than passed in, so a stale link can never export
    # a set that no longer matches what the tab would show.
    if flag == "nostock":
        query = query.filter(*_no_stock_filter())
    elif flag == "lowstock":
        query = query.filter(low_stock_expr(settings_store.default_low_stock_pct()))
    elif flag == "norestock":
        query = query.filter(models.Product.no_restock.is_(True))
    days_col = None
    if flag in ("lowstock", "nostock"):
        query, days_col, _ = apply_mover(query, mover if mover in MOVER_CHOICES else "")
    if is_admin_user and flag:
        if flag == "void":
            query = query.filter(models.Product.id.in_(set(find_all_double_deduction_candidates(db)) or {-1}))
        elif flag == "conversion":
            query = query.filter(models.Product.id.in_(_find_conversion_issue_ids(db) or {-1}))
        elif flag == "adjustments":
            query = query.filter(models.Product.id.in_(_find_recent_manual_adjustment_ids(db) or {-1}))
        elif flag == "nocost":
            query = query.filter(*_no_cost_filter())

    sort_col = SORTABLE_COLUMNS.get(sort)
    if sort_col is not None:
        order = (sort_col.desc() if sort_dir == "desc" else sort_col.asc(), models.Product.name)
    elif days_col is not None:
        order = (days_col.desc(), (models.Product.beginning_stock + models.Product.stock_qty).asc(), models.Product.name)
    else:
        order = (models.Product.name,)
    products = query.order_by(*order).all()
    headers = ["Product Name", "Barcode", "Category", "Sub Category", "Unit Type", "Shelf", "Cost of Sales"]
    if is_admin_user:
        headers.append("Selling Price")
    headers += ["Actual Beginning", "Stocks Qty", "Total Qty"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventory"
    ws.append(headers)
    fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill

    for p in products:
        row = [
            p.name, p.barcode or "", p.category.name if p.category else "",
            p.subcategory.name if p.subcategory else "", p.unit_type.name if p.unit_type else "",
            p.shelf.name if p.shelf else "",
            float(p.cost_price or 0),
        ]
        if is_admin_user:
            row.append(float(p.selling_price or 0))
        row += [float(p.beginning_stock or 0), float(p.stock_qty or 0), float(p.total_qty or 0)]
        ws.append(row)

    widths = [28, 16, 16, 16, 14, 14, 14, 14, 14, 14, 14]
    for i, w in enumerate(widths[: len(headers)], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="inventory.xlsx"'},
    )


PRICE_LIST_PAGE_SIZE = 50


def _price_list_query(db: Session, category_id: int, sub_id: int = 0):
    """The exact row set for the price list — Category / Product / Unit /
    Selling Price — shared by the HTML preview and the Excel export so the
    two can never drift apart (same idea as pricing.needs_review_expr).
    -1 for category/sub category = items that have none."""
    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if category_id == -1:
        query = query.filter(models.Product.category_id.is_(None))
    elif category_id:
        query = query.filter(models.Product.category_id == category_id)
    if sub_id == -1:
        query = query.filter(models.Product.subcategory_id.is_(None))
    elif sub_id:
        query = query.filter(models.Product.subcategory_id == sub_id)
    return (query.outerjoin(models.Category, models.Product.category_id == models.Category.id)
            .outerjoin(models.SubCategory, models.Product.subcategory_id == models.SubCategory.id))


# Category, then Sub category (items with none last in their category), then name.
def _price_list_order():
    return (models.Category.name, models.SubCategory.name.is_(None), models.SubCategory.name, models.Product.name)


@router.get("/products/price-list", response_class=HTMLResponse)
def price_list_preview(request: Request, category_id: int = 0, sub_id: int = 0, q: str = "", page: int = 1,
                       back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """HTML preview of the price list before downloading — same rows, same
    order, as export_price_list_excel below, a page at a time. The search
    narrows only the preview; the download is always the whole category."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    q = (q or "").strip()
    query = _price_list_query(db, category_id, sub_id)
    if q:
        query = query.filter(
            multi_word_ilike(models.Product.name, q) | models.Category.name.ilike(f"%{q}%")
            | models.SubCategory.name.ilike(f"%{q}%")
        )
    total = query.count()
    pages = max((total + PRICE_LIST_PAGE_SIZE - 1) // PRICE_LIST_PAGE_SIZE, 1)
    page = min(max(page, 1), pages)
    products = (
        query.order_by(*_price_list_order())
        .offset((page - 1) * PRICE_LIST_PAGE_SIZE)
        .limit(PRICE_LIST_PAGE_SIZE)
        .all()
    )
    categories = db.query(models.Category).order_by(models.Category.name).all()
    subs = db.query(models.SubCategory).order_by(models.SubCategory.name)
    if category_id > 0:  # only the chosen category's sub categories
        subs = subs.filter(models.SubCategory.category_id == category_id)
    return templates.TemplateResponse(
        "products/price_list.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "products": products, "categories": categories, "category_id": category_id,
         "subcategories": subs.all(), "sub_id": sub_id,
         "q": q, "page": page, "pages": pages, "total": total,
         # the (filtered) Inventory list it was opened from
         "back": safe_back_url(back, "/products")},
    )


@router.get("/products/price-list.xlsx")
def export_price_list_excel(
    category_id: int = 0,
    sub_id: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """A customer-facing price list — Category / Product / Unit / Selling
    Price only. Deliberately excludes Cost of Sales, margin, and stock
    quantities (see /products/export.xlsx for the internal Inventory dump
    that has those) since this is meant to be handed to a customer or
    printed, not kept in-house. Filterable by category only — unlike the
    Inventory export, it doesn't inherit the list page's search/subcategory/
    shelf filters, since "give me category X's price list" is the actual
    use case, not whatever else happened to be filtered on-screen."""
    if not user:
        return RedirectResponse("/login", status_code=302)

    products = _price_list_query(db, category_id, sub_id).order_by(*_price_list_order()).all()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Price List"
    ws.append(["Category", "Sub Category", "Product Name", "Unit", "Selling Price (₱)"])
    fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill

    for p in products:
        ws.append([
            p.category.name if p.category else "Uncategorized",
            p.subcategory.name if p.subcategory else "",
            p.name,
            p.unit_type.name if p.unit_type else "",
            float(p.selling_price or 0),
        ])
        ws.cell(row=ws.max_row, column=5).number_format = '#,##0.00'

    widths = [20, 20, 34, 12, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="price_list.xlsx"'},
    )


def _render_form(request, db, user, product=None, error=None, back=""):
    categories = db.query(models.Category).order_by(models.Category.name).all()
    subcategories = db.query(models.SubCategory).order_by(models.SubCategory.name).all()
    unit_types = db.query(models.UnitType).order_by(models.UnitType.name).all()
    shelves = db.query(models.Shelf).order_by(models.Shelf.name).all()
    return templates.TemplateResponse(
        "products/form.html",
        {
            "request": request,
            "app_name": request.app.title,
            "user": user,
            "product": product,
            "categories": categories,
            "subcategories": subcategories,
            "unit_types": unit_types,
            "shelves": shelves,
            "adjustment_reasons": ADJUSTMENT_REASONS,
            # Where a service's income can go (Other income first: 4500–4899).
            "income_accounts": db.query(models.Account).filter(
                models.Account.account_type == "revenue", models.Account.is_active.is_(True),
                models.Account.code.notin_(("4900", "4100"))).order_by(models.Account.code.desc()).all(),
            # The parts a set is made up from, for the "Made up of" box.
            "components_json": json.dumps([
                {"id": c.component_id,
                 "name": c.component.name if c.component else "",
                 "unit": (c.component.unit_type.name if c.component and c.component.unit_type else ""),
                 "qty": float(c.qty or 0)}
                for c in (product.components if product else [])
            ]),
            # Room for another Open/Retail level under this one (box → kg → piece)?
            "can_add_open_level": bool(is_admin(user) and product and product.id and _open_levels_above(db, product) < MAX_OPEN_LEVELS),
            "error": error,
            # Where Back/Cancel/after-save should land — the filtered list the
            # user came from, so a search isn't lost just because they edited
            # one row. Falls back to a plain /products when absent.
            "back": safe_back_url(back, "/products"),
        },
    )


@router.get("/products/new", response_class=HTMLResponse)
def new_product(request: Request, back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    # Adding an item to the catalogue is the owner's call — admin only.
    # Managers can still edit existing products; they just can't add new ones.
    if not is_admin(user):
        return RedirectResponse("/products", status_code=302)
    return _render_form(request, db, product=None, user=user, back=back)


@router.get("/products/{product_id:int}/edit", response_class=HTMLResponse)
def edit_product(product_id: int, request: Request, back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    product = db.get(models.Product, product_id)
    if not product:
        return RedirectResponse("/products", status_code=302)
    return _render_form(request, db, user, product=product, back=back)


@router.post("/products/{product_id:int}/rename")
def rename_product(product_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Quick rename straight from the Inventory list/search — a typo or a
    naming-convention fix (e.g. "PILL BOX 10 X 10" spacing) shouldn't need
    the full find -> Edit page -> Save -> search-again round trip."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to rename products."}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)

    new_name = (data.get("name") or "").strip()
    if not new_name:
        return JSONResponse({"ok": False, "error": "Name can't be empty."}, status_code=400)

    old_name = product.name
    if new_name != old_name:
        product.name = new_name
        audit.record(
            db, user=user, request=request, action="update", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Renamed “{old_name}” → “{new_name}”",
            changes={"name": [old_name, new_name]},
        )
        db.commit()
    return {"ok": True, "name": product.name}


@router.post("/products/{product_id:int}/set-category")
def set_product_category(product_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Set a product's Category/Sub Category straight from the Inventory
    list — same "type or pick" fields as the Edit form, just without the
    full find -> Edit page -> Save round trip. Meant for the common case of
    quickly filling in a product that has no category at all yet."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to do this."}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)

    old_category = product.category.name if product.category else None
    old_subcategory = product.subcategory.name if product.subcategory else None
    product.category = _get_or_create_category(db, data.get("category"))
    product.subcategory = _get_or_create_subcategory(db, data.get("subcategory"), product.category)
    new_category = product.category.name if product.category else None
    new_subcategory = product.subcategory.name if product.subcategory else None
    if new_category != old_category or new_subcategory != old_subcategory:
        audit.record(
            db, user=user, request=request, action="update", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Set category for “{product.name}”: {old_category or '—'} / {old_subcategory or '—'} → {new_category or '—'} / {new_subcategory or '—'}",
            changes={"category": [old_category, new_category], "subcategory": [old_subcategory, new_subcategory]},
        )
        db.commit()
    return JSONResponse({"ok": True, "category": new_category or "", "subcategory": new_subcategory or ""})


@router.post("/products/{product_id:int}/set-unit-type")
def set_product_unit_type(product_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Set a product's Unit Type straight from the Inventory list — same
    "type or pick" field as the Edit form, just without the full find ->
    Edit page -> Save round trip."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to do this."}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)

    old_unit_type = product.unit_type.name if product.unit_type else None
    new_unit_type_obj = _get_or_create_unit_type(db, data.get("unit_type"))
    new_unit_type_id = new_unit_type_obj.id if new_unit_type_obj else None

    # A replenish link (either direction — this product IS a counterpart, or
    # something else counts on THIS product as its sealed source) only makes
    # sense while both sides share a base unit; _save_from_form enforces that
    # at link time, but this quick editor bypasses that form entirely, so it
    # has to re-check the same invariant itself.
    # A link with a "1 bag opens into N Kg" conversion (replenish_factor) is
    # meant to span two different units, so it's exempt.
    if product.replenish_from_id and not product.replenish_factor:
        source = db.get(models.Product, product.replenish_from_id)
        if source and source.unit_type_id != new_unit_type_id:
            return JSONResponse({"ok": False, "error": "This product replenishes from another product with a different base unit — change that link first."}, status_code=400)
    counterpart = db.query(models.Product).filter(models.Product.replenish_from_id == product.id).first()
    if counterpart and not counterpart.replenish_factor and counterpart.unit_type_id != new_unit_type_id:
        return JSONResponse({"ok": False, "error": f"“{counterpart.name}” replenishes from this product and needs the same base unit — change that link first."}, status_code=400)

    product.unit_type = new_unit_type_obj
    new_unit_type = product.unit_type.name if product.unit_type else None
    if new_unit_type != old_unit_type:
        audit.record(
            db, user=user, request=request, action="update", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Set unit type for “{product.name}”: {old_unit_type or '—'} → {new_unit_type or '—'}",
            changes={"unit_type": [old_unit_type, new_unit_type]},
        )
        db.commit()
    return JSONResponse({"ok": True, "unit_type": new_unit_type or ""})


@router.get("/products/{product_id:int}/double-deductions")
def product_double_deductions(product_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Candidate list for the ⚠ flag on the Inventory row — the actual sales
    behind that product's flag, for the review modal to show and pre-fill a
    From/To range from."""
    if not user or not is_staff(user):
        return JSONResponse({"candidates": []}, status_code=403)
    rows = find_double_deduction_candidates(db, [product_id]).get(product_id, [])
    return JSONResponse({
        "candidates": [
            {
                "movement_id": r["movement_id"],
                "qty_base": r["qty_base"],
                "invoice_no": r["invoice_no"],
                "sale_date": r["sale_date"].date().isoformat(),
                "count_ref": r["count_ref"],
                "count_date": r["count_date"].isoformat(),
            }
            for r in rows
        ],
    })


@router.post("/products/{product_id:int}/void-deductions")
def void_double_deductions(product_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Reverses the stock effect of past sale(s) that likely double-deducted
    this product's counted stock (see app/double_deductions.py) — adds the
    exact quantity back, healing a negative Actual Beginning first the same
    way a Stock Count correction does. Recomputes the candidate list itself
    rather than trusting whatever the client sends, filtered to the chosen
    date range — so this can only ever touch real, still-open evidence, never
    something already corrected or no longer valid by the time it's clicked."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to do this."}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)

    try:
        from_date = date.fromisoformat((data.get("from_date") or "").strip())
        to_date = date.fromisoformat((data.get("to_date") or "").strip())
    except ValueError:
        return JSONResponse({"ok": False, "error": "Pick a valid date range."}, status_code=400)
    if from_date > to_date:
        return JSONResponse({"ok": False, "error": "From date must be on or before To date."}, status_code=400)

    candidates = [
        r for r in find_double_deduction_candidates(db, [product_id]).get(product_id, [])
        if from_date <= r["sale_date"].date() <= to_date
    ]
    if not candidates:
        return JSONResponse({"ok": False, "error": "No matching sale(s) found in that date range."}, status_code=400)

    from .pos import _apply_stock_count_correction
    total_qty = Decimal("0")
    for c in candidates:
        qty = Decimal(str(abs(c["qty_base"])))
        _apply_stock_count_correction(product, qty)
        db.add(models.StockMovement(
            product_id=product.id,
            qty_base=qty,
            reason="correction",
            ref=c["invoice_no"],
            note=f"Double-deduction void — {c['invoice_no']} ({c['sale_date'].date().isoformat()}), already reflected in {c['count_ref']}",
            corrects_movement_id=c["movement_id"],
        ))
        total_qty += qty

    audit.record(
        db, user=user, request=request, action="void_double_deduction", entity_type="product",
        entity_id=product.id, entity_label=product.name,
        summary=f"Voided {len(candidates)} double-deducted sale(s) dated {from_date}–{to_date}, restored {total_qty} unit(s)",
        changes={"corrected": [
            {"movement_id": c["movement_id"], "invoice_no": c["invoice_no"], "qty": c["qty_base"], "count_ref": c["count_ref"]}
            for c in candidates
        ]},
    )
    db.commit()
    return JSONResponse({"ok": True, "corrected": len(candidates), "qty_restored": float(total_qty)})


@router.get("/products/void-invoice")
def void_invoice_search(invoice: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Every still-open double-deduction candidate line whose invoice
    matches (case-insensitive) — for the Void tab's invoice-search tool, so
    one invoice can be found and corrected across every product on it at
    once, instead of only from a single product's own Inventory row."""
    if not user or not is_staff(user):
        return JSONResponse({"items": []}, status_code=403)
    needle = (invoice or "").strip().lower()
    if not needle:
        return JSONResponse({"items": []})

    void_map = find_all_double_deduction_candidates(db)
    matches = [
        (pid, r) for pid, rows in void_map.items() for r in rows
        if needle in r["invoice_no"].lower()
    ]
    product_ids = {pid for pid, _ in matches}
    names = dict(
        db.query(models.Product.id, models.Product.name)
        .filter(models.Product.id.in_(product_ids))
        .all()
    ) if product_ids else {}
    return JSONResponse({
        "items": [
            {
                "product_id": pid,
                "product_name": names.get(pid, ""),
                "movement_id": r["movement_id"],
                "qty_base": r["qty_base"],
                "sale_date": r["sale_date"].date().isoformat(),
                "count_ref": r["count_ref"],
                "count_date": r["count_date"].isoformat(),
            }
            for pid, r in matches
        ],
    })


@router.post("/products/void-by-movements")
def void_by_movements(data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Voids a specific set of double-deduction candidate movements, picked
    from the Void tab's invoice search (which can span several products at
    once) — same rule as /products/{id}/void-deductions, just addressed by
    movement id instead of a per-product date range. Recomputes candidates
    itself and only ever touches whichever of the requested ids are still
    real, open evidence at the moment this runs — never trusts the client's
    list beyond which ids it's asking to act on."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to do this."}, status_code=403)

    requested_ids = set()
    for mid in (data.get("movement_ids") or []):
        try:
            requested_ids.add(int(mid))
        except (TypeError, ValueError):
            continue
    if not requested_ids:
        return JSONResponse({"ok": False, "error": "Nothing selected."}, status_code=400)

    void_map = find_all_double_deduction_candidates(db)
    candidates = [
        (pid, r) for pid, rows in void_map.items() for r in rows
        if r["movement_id"] in requested_ids
    ]
    if not candidates:
        return JSONResponse({"ok": False, "error": "Nothing matched — it may already be corrected."}, status_code=400)

    from .pos import _apply_stock_count_correction
    product_ids = {pid for pid, _ in candidates}
    products = {
        p.id: p for p in db.query(models.Product).filter(models.Product.id.in_(product_ids)).all()
    }
    total_qty = Decimal("0")
    invoices = set()
    changes = []
    for pid, c in candidates:
        product = products.get(pid)
        if not product:
            continue
        qty = Decimal(str(abs(c["qty_base"])))
        _apply_stock_count_correction(product, qty)
        db.add(models.StockMovement(
            product_id=product.id,
            qty_base=qty,
            reason="correction",
            ref=c["invoice_no"],
            note=f"Double-deduction void — {c['invoice_no']} ({c['sale_date'].date().isoformat()}), already reflected in {c['count_ref']}",
            corrects_movement_id=c["movement_id"],
        ))
        total_qty += qty
        invoices.add(c["invoice_no"])
        changes.append({
            "product_id": pid, "movement_id": c["movement_id"], "invoice_no": c["invoice_no"],
            "qty": c["qty_base"], "count_ref": c["count_ref"],
        })

    audit.record(
        db, user=user, request=request, action="void_double_deduction", entity_type="product",
        entity_id=None, entity_label=", ".join(sorted(invoices)),
        summary=f"Voided {len(changes)} double-deducted line(s) across invoice(s) {', '.join(sorted(invoices))}, restored {total_qty} unit(s)",
        changes={"corrected": changes},
    )
    db.commit()
    return JSONResponse({"ok": True, "corrected": len(changes), "qty_restored": float(total_qty)})


def _save_from_form(product: models.Product, db: Session, form):
    product.name = (form.get("name") or "").strip()
    product.barcode = (form.get("barcode") or "").strip() or None
    product.category = _get_or_create_category(db, form.get("category"))
    product.subcategory = _get_or_create_subcategory(db, form.get("subcategory"), product.category)
    product.unit_type = _get_or_create_unit_type(db, form.get("unit_type"))
    product.shelf = _get_or_create_shelf(db, form.get("shelf"))
    product.cost_price = _to_decimal(form.get("cost_price"))
    # Selling prices are set on the Add-product form and from then on only
    # through the dedicated Selling Price tab (see /products/pricing) — the
    # edit form here doesn't carry these fields, so leave the fixed price and
    # both percentages untouched. Markup/margin prices still get refreshed
    # against whatever the cost is now, so they don't go stale if it changed.
    markup_pct = form.get("markup_pct") if "markup_pct" in form else product.markup_pct
    margin_pct = form.get("margin_pct") if "margin_pct" in form else product.margin_pct
    if "selling_price" in form:
        product.selling_price = _to_decimal(form.get("selling_price"))   # the fixed price
    pricing.apply_to(product, product.cost_price, markup_pct, margin_pct)
    product.beginning_stock = _to_decimal(form.get("beginning_stock"))
    product.stock_qty = _to_decimal(form.get("stock_qty"))
    product.reorder_level = _to_decimal(form.get("reorder_level"))
    product.no_restock = bool(form.get("no_restock"))
    product.is_vat = bool(form.get("is_vat"))
    # A service (mixer rental): sold at the POS but never stocked or costed;
    # its income posts to the chosen income account instead of Sales.
    product.is_service = bool(form.get("is_service"))
    raw_income = (form.get("income_account_id") or "").strip()
    product.income_account_id = int(raw_income) if product.is_service and raw_income.isdigit() else None
    if product.is_service:
        if (product.beginning_stock or 0) or (product.stock_qty or 0):
            raise ValueError("A service can't hold stock — set Actual Beginning Stocks and Stocks Qty to 0 first.")
        product.cost_price = Decimal("0")

    # Open/retail counterpart link — see Product.replenish_from_id. Kept a
    # flat 2-tier relationship (a linked source can't itself be a linked
    # counterpart) so replenishing never has to chase a chain.
    replenish_from_raw = (form.get("replenish_from_id") or "").strip()
    if replenish_from_raw:
        try:
            replenish_from_id = int(replenish_from_raw)
        except ValueError:
            raise ValueError("That's not a valid product to replenish from.")
        source = db.get(models.Product, replenish_from_id)
        if not source or not source.is_active:
            raise ValueError("The product picked to replenish from wasn't found.")
        if product.id and source.id == product.id:
            raise ValueError("A product can't replenish from itself.")
        # Compare against the just-assigned unit_type via the relationship,
        # not the raw unit_type_id column — that FK attribute isn't synced
        # until the next flush, so reading it here would still see the OLD
        # unit type on a form submission that changes both the unit type
        # and this link at once.
        product_unit_type_id = product.unit_type.id if product.unit_type else None
        replenish_factor = _to_decimal(form.get("replenish_factor"))
        if source.unit_type_id != product_unit_type_id:
            # Sealed in one unit, sold loose in another (bag → Kg): opening
            # one needs to know how many of this product's units it yields.
            if replenish_factor <= 0:
                source_unit = source.unit_type.name if source.unit_type else "sealed unit"
                my_unit = product.unit_type.name if product.unit_type else "units"
                raise ValueError(
                    f"“{source.name}” is counted by the {source_unit} and this product by the {my_unit} — "
                    f"fill in how many {my_unit} 1 {source_unit} opens into."
                )
            product.replenish_factor = replenish_factor
        else:
            product.replenish_factor = None  # same unit: pack size comes from the source's units ladder
        # Up to 3 levels (box → kg → rods, pos.MAX_OPEN_LEVELS openings):
        # count the levels above the source and below this product.
        up, node, seen = 1, source, {source.id}
        while node.replenish_from_id:
            if node.replenish_from_id == product.id or node.replenish_from_id in seen:
                raise ValueError("That link would loop back to this product.")
            seen.add(node.replenish_from_id)
            node = db.get(models.Product, node.replenish_from_id)
            up += 1
        down = _open_levels_below(db, product.id) if product.id else 0
        if up + 1 + down > MAX_OPEN_LEVELS + 1:
            raise ValueError(
                f"That would chain {up + 1 + down} items deep — at most {MAX_OPEN_LEVELS + 1} "
                f"(e.g. box → kg → piece)."
            )
        product.replenish_from_id = source.id
    else:
        product.replenish_from_id = None
        product.replenish_factor = None

    # "Made up of" — the parts this product is assembled from when sold as a
    # set (see models.ProductComponent). Replaced wholesale on each save, the
    # same way the units ladder below is.
    raw_components = (form.get("components_json") or "").strip()
    if raw_components:
        try:
            rows = json.loads(raw_components)
        except ValueError:
            raise ValueError("Couldn't read the parts list — remove the parts and add them again.")
        product.components = []
        seen = set()
        for order, row in enumerate(rows if isinstance(rows, list) else []):
            try:
                comp_id = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            qty = _to_decimal(str(row.get("qty") or "0"))
            if comp_id in seen or qty <= 0:
                continue
            part = db.get(models.Product, comp_id)
            if not part:
                continue
            if product.id and comp_id == product.id:
                raise ValueError("A product can't be made up of itself.")
            # Flat one level, like the Open/Retail link: a part that is itself
            # a set would make assembling chase a chain (and could loop).
            if part.components:
                raise ValueError(f"“{part.name}” is itself made up of other parts — pick its parts directly instead.")
            seen.add(comp_id)
            product.components.append(models.ProductComponent(component_id=comp_id, qty=qty, sort_order=order))
    elif product.id:
        product.components = []

    # Units ladder (extra sellable units). Parallel arrays from the form.
    # Each row's factor can be typed relative to another unit already on the
    # ladder (e.g. "1 Elf Load = 6 Sack") instead of only relative to base —
    # see _resolve_unit_chain for how that gets flattened into factor_to_base.
    names = form.getlist("unit_name")
    factors = form.getlist("unit_factor")
    prices = form.getlist("unit_price")
    relative_tos = form.getlist("unit_relative_to")
    unit_markup_pcts = form.getlist("unit_markup_pct")
    unit_margin_pcts = form.getlist("unit_margin_pct")

    rows = []
    for i, nm in enumerate(names):
        nm = (nm or "").strip()
        if not nm:
            continue
        fac = _to_decimal(factors[i] if i < len(factors) else "1", "1")
        if fac <= 0:
            fac = Decimal("1")
        pr = _to_decimal(prices[i] if i < len(prices) else "0")
        rel_to = (relative_tos[i] if i < len(relative_tos) else "").strip() or None
        u_markup_pct = _to_decimal(unit_markup_pcts[i] if i < len(unit_markup_pcts) else "0")
        u_margin_pct = _to_decimal(unit_margin_pcts[i] if i < len(unit_margin_pcts) else "0")
        rows.append({
            "name": nm, "relative_factor": fac, "price": pr, "relative_to": rel_to,
            "markup_pct": u_markup_pct, "margin_pct": u_margin_pct,
        })

    _apply_unit_rows(product, db, rows)


def _apply_unit_rows(product: models.Product, db: Session, rows: list):
    """Replace product's entire unit ladder with the given rows
    ({name, relative_factor, price, relative_to, markup_pct, margin_pct}),
    resolving any "relative to another unit" chain into factor_to_base.
    Shared by the product edit form and the Units & Conversions bulk import."""
    # Break any self-referential link among the OLD units (e.g. Sack ->
    # Elf Load) before they get deleted below — with the link still in
    # place, SQLAlchemy can't decide which ProductUnit row to delete first
    # and raises CircularDependencyError. Nulling it out first removes the
    # cycle so the deletes can proceed in any order.
    for existing in product.units:
        existing.relative_to_unit_id = None
    db.flush()
    product.units.clear()

    base_name = product.unit_type.name if product.unit_type else None
    filtered = []
    for r in rows:
        # A ladder row named the same as the base unit is meaningless (the
        # base already exists as its own row-less entry) and produces a
        # confusing duplicate in every unit picker — drop it rather than
        # save it.
        if base_name and r["name"].lower() == base_name.lower():
            continue
        rel_to = r["relative_to"]
        if rel_to and base_name and rel_to.lower() == base_name.lower():
            rel_to = None  # typing the base unit's own name just means "relative to base"
        filtered.append({**r, "relative_to": rel_to})

    resolved = _resolve_unit_chain(filtered)

    order = 0
    name_to_unit = {}
    for r in filtered:
        unit_factor = resolved[r["name"]]
        unit_cost = (product.cost_price or Decimal("0")) * unit_factor
        pu = models.ProductUnit(
            name=r["name"], price=r["price"], sort_order=order,
            factor_to_base=unit_factor, relative_factor=r["relative_factor"],
            markup_pct=r["markup_pct"], markup_price=pricing.markup_price(unit_cost, r["markup_pct"]),
            margin_pct=r["margin_pct"], margin_price=pricing.margin_price(unit_cost, r["margin_pct"]),
        )
        product.units.append(pu)
        name_to_unit[r["name"]] = pu
        order += 1
    db.flush()  # assign ids so relative_to_unit_id below can point at them
    for r in filtered:
        if r["relative_to"] and r["relative_to"] in name_to_unit:
            name_to_unit[r["name"]].relative_to_unit_id = name_to_unit[r["relative_to"]].id


def _resolve_unit_chain(rows: list) -> dict:
    """rows: [{name, relative_factor, relative_to}]. Returns {name: factor_to_base},
    flattening any chain (A relative to B relative to base) into a single
    base-relative number via memoized recursion. Falls back to treating a row
    as base-relative if its parent is missing or a cycle is detected, so a
    typo in "relative to" never breaks saving."""
    by_name = {r["name"]: r for r in rows}
    resolved = {}

    def resolve(name, visiting):
        if name in resolved:
            return resolved[name]
        row = by_name.get(name)
        if not row:
            return Decimal("1")
        rel_to = row["relative_to"]
        if not rel_to or rel_to == name or rel_to in visiting:
            value = row["relative_factor"]
        else:
            value = row["relative_factor"] * resolve(rel_to, visiting | {name})
        resolved[name] = value
        return value

    for r in rows:
        resolve(r["name"], set())
    return resolved


@router.post("/products")
async def create_product(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):  # creating a product is admin only (see new_product)
        return RedirectResponse("/products", status_code=302)
    form = await request.form()
    back = (form.get("back") or "").strip()

    # The DB work below is synchronous SQLAlchemy — running it directly in
    # this async function would block the whole app for every other user
    # for as long as it takes. run_in_threadpool moves it off the event
    # loop, same as any plain `def` route gets for free; only the form
    # parsing above (which genuinely needs await) stays on the loop.
    def _do():
        if not (form.get("name") or "").strip():
            return _render_form(request, db, user, product=None, error="Product name is required.", back=back)
        barcode = (form.get("barcode") or "").strip()
        if barcode and db.query(models.Product).filter(models.Product.barcode == barcode).first():
            return _render_form(request, db, user, product=None, error=f"Barcode “{barcode}” is already assigned to another product.", back=back)
        product = models.Product()
        db.add(product)  # add before _save_from_form so its internal flush (for the units-ladder chain) can assign ids
        try:
            _save_from_form(product, db, form)
        except ValueError as e:
            db.rollback()  # discard the new product and any category/unit-type rows flushed before the failure
            return _render_form(request, db, user, product=None, error=str(e), back=back)
        db.flush()  # assign product.id so the audit row can reference it
        audit.record(
            db, user=user, request=request, action="create", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Created product “{product.name}”",
        )
        db.commit()
        return RedirectResponse(safe_back_url(back, "/products"), status_code=status.HTTP_302_FOUND)

    return await run_in_threadpool(_do)


@router.post("/products/{product_id:int}/create-open-counterpart")
def create_open_counterpart(product_id: int, request: Request, name: str = Form(""), back: str = Form(""),
                            db: Session = Depends(get_db), user=Depends(get_current_user)):
    """One-click "+ Create Open/Retail counterpart": spins up a brand new
    product that starts empty (0 stock, 0 selling price — the user sets that
    part) but shares this one's category/subcategory/unit type and cost, and
    is immediately linked via replenish_from_id so it auto-opens a pack from
    this product the moment it's ever sold short. Redirects straight to the
    new product's own edit page to finish setting it up (selling price,
    barcode, etc.) — everything a normal Add Product would ask for."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):  # it creates a new product — admin only
        return RedirectResponse("/products", status_code=302)
    source = db.get(models.Product, product_id)
    if not source:
        return RedirectResponse("/products", status_code=302)
    # `back` is the source product's own back; the new product's Back
    # returns to the source product, which still returns there.
    source_url = url_with(f"/products/{product_id}/edit", back=safe_back_url(back, ""))
    if _open_levels_above(db, source) >= MAX_OPEN_LEVELS:
        # Already the bottom of a box → kg → piece chain — the "+ Create"
        # button is hidden in this case, so reaching here at all means the
        # request was forged or stale; just bounce back quietly.
        return RedirectResponse(source_url, status_code=status.HTTP_302_FOUND)

    new_name = (name or "").strip() or f"{source.name} (Open/Retail)"
    counterpart = models.Product(
        name=new_name,
        category=source.category,
        subcategory=source.subcategory,
        unit_type=source.unit_type,
        cost_price=source.cost_price,
        is_active=True,
    )
    db.add(counterpart)
    db.flush()
    counterpart.replenish_from_id = source.id
    audit.record(
        db, user=user, request=request, action="create", entity_type="product",
        entity_id=counterpart.id, entity_label=counterpart.name,
        summary=f"Created “{counterpart.name}” as an open/retail counterpart of “{source.name}”",
    )
    db.commit()
    return RedirectResponse(url_with(f"/products/{counterpart.id}/edit", back=source_url), status_code=status.HTTP_302_FOUND)


@router.get("/products/{product_id:int}")
def product_address(product_id: int):
    """/products/<id> is only the edit form's save address. A save that's
    refused re-shows the form without changing the address, so a refresh or
    Back later asks for it as a page — send that to the edit form instead of
    a bare "Method Not Allowed"."""
    return RedirectResponse(f"/products/{product_id}/edit", status_code=302)


@router.post("/products/{product_id:int}")
async def update_product(product_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    form = await request.form()

    # See create_product just above — same reason for the threadpool hop.
    def _do():
        product = db.get(models.Product, product_id)
        if not product:
            return RedirectResponse("/products", status_code=302)
        back = form.get("back") or ""
        if not (form.get("name") or "").strip():
            return _render_form(request, db, user, product=product, error="Product name is required.", back=back)
        barcode = (form.get("barcode") or "").strip()
        if barcode and db.query(models.Product).filter(models.Product.barcode == barcode, models.Product.id != product.id).first():
            return _render_form(request, db, user, product=product, error=f"Barcode “{barcode}” is already assigned to another product.", back=back)
        # Relabelling the unit of an item that already has stock or history
        # leaves every quantity in the old unit (63.5 kg becomes "63.5 Box").
        # That goes through Change base unit, which converts them together.
        old_unit = (product.unit_type.name if product.unit_type else "").strip()
        new_unit = (form.get("unit_type") or "").strip()
        if old_unit and new_unit.lower() != old_unit.lower() and (
            (product.total_qty or 0) != 0
            or db.query(models.StockMovement.id).filter(models.StockMovement.product_id == product.id).first()
        ):
            return _render_form(request, db, user, product=product, back=back, error=(
                f"“{product.name}” already has stock or history counted in {old_unit}. Changing the unit here "
                f"would leave those quantities in {old_unit}. Use “Change base unit” (link under Unit Type) instead, "
                f"which converts them too."))
        old_total = Decimal(str(product.total_qty or 0))
        old_cost = Decimal(str(product.cost_price or 0))
        new_total_preview = _to_decimal(form.get("beginning_stock")) + _to_decimal(form.get("stock_qty"))
        adjustment_reason = (form.get("adjustment_reason") or "").strip()
        if new_total_preview != old_total and not adjustment_reason:
            return _render_form(request, db, user, product=product, back=back,
                                 error="Select a reason for the stock quantity change before saving.")

        # The form asks first (see cost_check); this only catches a save
        # that skipped the question, e.g. a page loaded before it existed.
        if not form.get("confirm_cost_jump"):
            warning = _cost_jump_warning(product, old_cost, _to_decimal(form.get("cost_price")))
            if warning:
                return _render_form(request, db, user, product=product, back=back, error=warning.replace(
                    "\n\nSave this cost anyway?", " Nothing was saved — re-enter it and confirm if it's right."))

        before = _product_snapshot(product)
        try:
            _save_from_form(product, db, form)
        except ValueError as e:
            db.rollback()  # discard the partial edit (and any category/unit-type rows flushed before the failure)
            return _render_form(request, db, user, product=product, error=str(e), back=back)
        db.flush()
        after = _product_snapshot(product)
        changes = audit.diff(before, after)
        if changes:
            # Flag a stock correction distinctly — it's the theft-sensitive edit.
            stock_touched = "stock_qty" in changes or "beginning_stock" in changes
            audit.record(
                db, user=user, request=request,
                action="adjust_stock" if stock_touched else "update",
                entity_type="product", entity_id=product.id, entity_label=product.name,
                summary=(f"Adjusted stock for “{product.name}”" if stock_touched else f"Edited “{product.name}”"),
                changes=changes,
            )
        # A stock or cost change becomes a posted Inventory Adjustment, so
        # it lands on the Stock Card and in the books together — see
        # app/inventory_adjustments.py for where each reason posts.
        from .inventory_adjustments import record_product_edit
        record_product_edit(
            db, product, old_total=old_total, old_cost=old_cost, reason=adjustment_reason,
            note=(form.get("adjustment_note") or "").strip() or None, user=user, request=request,
        )
        db.commit()
        return RedirectResponse(safe_back_url(back, "/products"), status_code=status.HTTP_302_FOUND)

    return await run_in_threadpool(_do)


@router.get("/products/pricing", response_class=HTMLResponse)
def pricing_tool(request: Request, review: int = 0, product_id: int = 0, back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """The single unified costing + pricing workflow: search or browse on
    the left (with a 'Price Review Needed' filter folded in as a toggle,
    not a separate tab), edit cost + the 3-row pricing matrix on the right.

    `product_id`, when given (e.g. from a product's own edit page's "Selling
    price is set from the Selling Price tab" link), jumps straight to that
    product pre-selected — no re-searching for the item you were just on."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    min_margin = settings_store.min_margin_pct()
    review_count = db.query(func.count(models.Product.id)).filter(
        models.Product.is_active.is_(True), _needs_review_expr(min_margin)
    ).scalar() or 0
    return templates.TemplateResponse(
        "products/pricing.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "review_count": review_count,
            "initial_review": bool(review),
            "initial_product_id": product_id or None,
            # Opened from somewhere (a product, the dashboard, a report) —
            # a "← Back" there. Blank when opened from the sidebar.
            "back": safe_back_url(back, ""),
        },
    )


@router.get("/products/price-search")
def price_search(
    q: str = "",
    review: int = 0,
    product_id: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    q = (q or "").strip()
    min_margin = settings_store.min_margin_pct()

    review_count = db.query(func.count(models.Product.id)).filter(
        models.Product.is_active.is_(True), _needs_review_expr(min_margin)
    ).scalar() or 0

    # A specific product to jump straight to (see pricing_tool's product_id)
    # — an exact id lookup, bypassing name search entirely so it can never
    # be missed by a partial-name match or hidden behind the review filter.
    if product_id:
        exact = db.query(models.Product).filter(models.Product.id == product_id, models.Product.is_active.is_(True)).first()
        products = [exact] if exact else []
        flagged_rows = []
        for p in products:
            flagged, reason = pricing.needs_review(p.selling_price, p.cost_price, min_margin, p.total_qty)
            flagged_rows.append({
                "id": p.id, "name": p.name, "barcode": p.barcode,
                "cost_price": float(p.cost_price or 0),
                "selling_price": float(p.selling_price or 0),
                "markup_pct": float(p.markup_pct or 0),
                "margin_pct": float(p.margin_pct or 0),
                "needs_review": flagged, "review_reason": reason,
                "on_hand": float((p.beginning_stock or 0) + (p.stock_qty or 0)),
                **_pricing_packs(db, p),
            })
        return {"products": flagged_rows, "review_count": review_count}

    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if review:
        query = query.filter(_needs_review_expr(min_margin))
    if q:
        barcode_hit = query.filter(models.Product.barcode == q).first()
        products = [barcode_hit] if barcode_hit else (
            query.filter(multi_word_ilike(models.Product.name, q)).order_by(models.Product.name).limit(100).all()
        )
    else:
        products = query.order_by(models.Product.name).limit(200 if review else 60).all()

    rows = []
    for p in products:
        flagged, reason = pricing.needs_review(p.selling_price, p.cost_price, min_margin, p.total_qty)
        rows.append({
            "id": p.id, "name": p.name, "barcode": p.barcode,
            "cost_price": float(p.cost_price or 0),
            "selling_price": float(p.selling_price or 0),
            "markup_pct": float(p.markup_pct or 0),
            "margin_pct": float(p.margin_pct or 0),
            "needs_review": flagged, "review_reason": reason,
            "on_hand": float((p.beginning_stock or 0) + (p.stock_qty or 0)),
            **_pricing_packs(db, p),
        })
    return {"products": rows, "review_count": review_count}


def _pricing_packs(db: Session, p: models.Product) -> dict:
    """What the cost box is per, and the packs it adds up to — so the Selling
    Price tab can show "₱12.00 per Piece = ₱960.00 per Box" as it's typed. A
    per-box cost typed into a per-piece box is otherwise easy to miss (TOX 6,
    2026-09-23). An Open/Retail item also shows the sealed pack it opens from."""
    base = p.unit_type.name if p.unit_type else "unit"
    packs = [{"name": u.name, "factor": float(u.factor_to_base)}
             for u in sorted(p.units, key=lambda u: u.factor_to_base or 0) if (u.factor_to_base or 0) > 1]
    if p.replenish_from_id:
        src = db.get(models.Product, p.replenish_from_id)
        if src:
            if src.unit_type_id != p.unit_type_id and p.replenish_factor:
                factor, pack = float(p.replenish_factor), (src.unit_type.name if src.unit_type else "pack")
            else:
                big = max(src.units, key=lambda u: u.factor_to_base or 0, default=None)
                factor, pack = (float(big.factor_to_base), big.name) if big else (0, None)
            if factor > 1 and pack and not any(x["name"] == pack and x["factor"] == factor for x in packs):
                packs.append({"name": pack, "factor": factor, "source": src.name})
    return {"base_unit": base, "packs": packs}


COST_JUMP_RATIO = Decimal("10")


def _cost_jump_warning(product: models.Product, old_cost: Decimal, new_cost: Decimal):
    """A message to confirm before saving, or None. A cost 10x up or down
    from what's on file is almost always a pack price typed into the
    per-base-unit box — six rivet items took a box cost as their per-piece
    cost (2026-09-25) and re-valued stock by ~₱5.8M. Also names the
    per-base cost for each pack, in case that's what was meant."""
    if old_cost <= 0 or new_cost <= 0:
        return None
    ratio = new_cost / old_cost
    if COST_JUMP_RATIO > ratio > 1 / COST_JUMP_RATIO:
        return None
    base = product.unit_type.name if product.unit_type else "unit"
    on_hand = Decimal(str(product.total_qty or 0))
    times = f"{ratio:,.0f}× higher" if ratio > 1 else f"{1 / ratio:,.0f}× lower"
    change = on_hand * (new_cost - old_cost)
    msg = (f"Cost goes from ₱{old_cost:,.2f} to ₱{new_cost:,.2f} per {base} ({times}). "
           f"That re-values {qty(on_hand)} {base} on hand by {'−' if change < 0 else '+'}₱{abs(change):,.2f}.")
    packs = sorted((u for u in product.units if (u.factor_to_base or 0) > 1), key=lambda u: u.factor_to_base)
    if ratio > 1 and packs:
        msg += "\n\nIf ₱{:,.2f} is a pack price, the per-{} cost is: ".format(new_cost, base) + ", ".join(
            f"₱{new_cost / Decimal(str(u.factor_to_base)):,.2f} (1 {u.name} = {qty(u.factor_to_base)} {base})" for u in packs)
    return msg + "\n\nSave this cost anyway?"


@router.get("/products/{product_id:int}/cost-check")
def cost_check(product_id: int, cost: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Product Edit asks this before submitting, so the warning is worded in
    one place and a declined save keeps everything typed on the form."""
    if not user or not is_staff(user):
        return JSONResponse({"warning": None}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return {"warning": None}
    return {"warning": _cost_jump_warning(product, Decimal(str(product.cost_price or 0)), _to_decimal(cost))}


@router.post("/products/{product_id:int}/pricing")
def update_pricing(product_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)
    new_selling_price = _to_decimal(data.get("selling_price"))
    if new_selling_price <= 0:
        return JSONResponse(
            {"ok": False, "error": "Selling price can't be ₱0 — enter the Fixed price this item actually sells for."},
            status_code=400,
        )
    before = _product_snapshot(product)
    old_cost = Decimal(str(product.cost_price or 0))
    if "cost_price" in data and not data.get("confirm_cost_jump"):
        warning = _cost_jump_warning(product, old_cost, _to_decimal(data.get("cost_price")))
        if warning:
            return JSONResponse({"ok": False, "needs_confirm": True, "warning": warning}, status_code=409)
    if "cost_price" in data:
        product.cost_price = _to_decimal(data.get("cost_price"))
    product.selling_price = new_selling_price
    pricing.apply_to(product, product.cost_price, data.get("markup_pct"), data.get("margin_pct"))
    db.flush()
    after = _product_snapshot(product)
    changes = audit.diff(before, after)
    if changes:
        audit.record(
            db, user=user, request=request, action="update",
            entity_type="product", entity_id=product.id, entity_label=product.name,
            summary=f"Updated selling price for “{product.name}”",
            changes=changes,
        )
    from .inventory_adjustments import record_product_edit
    record_product_edit(
        db, product, old_total=Decimal(str(product.total_qty or 0)), old_cost=old_cost,
        reason="cost_correction", source="pricing", user=user, request=request,
    )
    db.commit()
    min_margin = settings_store.min_margin_pct()
    flagged, reason = pricing.needs_review(product.selling_price, product.cost_price, min_margin, product.total_qty)
    return {
        "ok": True,
        "cost_price": float(product.cost_price or 0),
        "selling_price": float(product.selling_price or 0),
        "markup_pct": float(product.markup_pct or 0),
        "margin_pct": float(product.margin_pct or 0),
        "needs_review": flagged, "review_reason": reason,
    }


@router.post("/products/{product_id:int}/archive")
def archive_product(product_id: int, request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    product = db.get(models.Product, product_id)
    if product:
        product.is_active = False
        audit.record(
            db, user=user, request=request, action="archive", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Archived “{product.name}”",
        )
        db.commit()
    return RedirectResponse(url_with(safe_back_url(back, "/products"), delete_blocked=None, delete_blocked_name=None),
                            status_code=status.HTTP_302_FOUND)


def _product_has_history(db: Session, product_id: int) -> bool:
    """True if this product is referenced anywhere real activity would be
    lost from — a sale, purchase, quotation, stock movement, stock count, or
    month-end rollover. Those foreign keys aren't ON DELETE CASCADE (on
    purpose — the whole point is that a sale/adjustment from three months ago
    must never silently disappear), so a hard DELETE on a product with any of
    these would either fail outright or, worse, quietly erase history. Only a
    product nobody has ever transacted against is safe to truly delete."""
    checks = [
        (models.SaleLine, models.SaleLine.product_id),
        (models.QuotationLine, models.QuotationLine.product_id),
        (models.PurchaseLine, models.PurchaseLine.product_id),
        (models.StockMovement, models.StockMovement.product_id),
        (models.StockCountLine, models.StockCountLine.product_id),
        (models.MonthEndRolloverLine, models.MonthEndRolloverLine.product_id),
    ]
    for model, col in checks:
        if db.query(model.id).filter(col == product_id).first():
            return True
    # Not "history" in the transactional sense, but the FK isn't ON DELETE
    # CASCADE here either (see Product.replenish_from_id) — another product
    # still counting on this one as its sealed source would otherwise hit a
    # raw IntegrityError instead of the friendly "use Archive" redirect below.
    if db.query(models.Product.id).filter(models.Product.replenish_from_id == product_id).first():
        return True
    return False


@router.post("/products/{product_id:int}/delete")
def delete_product(product_id: int, request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Permanently remove a product — only allowed when it has never been
    transacted against (see _product_has_history). Anything with real
    activity has to go through Archive instead, which is reversible and
    doesn't touch its history."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    # Back to the list exactly as it was (search, filters, page).
    back = safe_back_url(back, "/products")
    product = db.get(models.Product, product_id)
    if not product:
        return RedirectResponse(back, status_code=status.HTTP_302_FOUND)

    if _product_has_history(db, product.id):
        return RedirectResponse(
            url_with(back, delete_blocked=product.id, delete_blocked_name=product.name, deleted=None),
            status_code=status.HTTP_302_FOUND,
        )

    name = product.name
    audit.record(
        db, user=user, request=request, action="delete", entity_type="product",
        entity_id=product.id, entity_label=name,
        summary=f"Deleted “{name}” (never had any activity)",
    )
    db.delete(product)
    db.commit()
    return RedirectResponse(url_with(back, deleted=1, delete_blocked=None, delete_blocked_name=None),
                            status_code=status.HTTP_302_FOUND)


_DUP_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_DUP_WS_RE = re.compile(r"\s+")
DUPLICATE_SIMILARITY_THRESHOLD = 0.92


def _normalize_dup_name(name: str) -> str:
    """Lowercased, punctuation stripped to spaces, whitespace collapsed —
    "Coke 1.5L" and "coke 1.5 l" normalize to the same string, so a straight
    equality check catches spacing/punctuation/case variants of the same
    typed name without any similarity math needed."""
    s = (name or "").lower()
    s = _DUP_PUNCT_RE.sub(" ", s)
    s = _DUP_WS_RE.sub(" ", s).strip()
    return s


def _find_duplicate_groups(products: list):
    """Groups active products that look like the same item entered more than
    once. Two passes, cheapest first:

    1. Exact match on the normalized name — spacing/punctuation/case is the
       only difference, so these are near-certain duplicates.
    2. Everything left over is bucketed by its first normalized word (a
       cheap, near-free grouping step), and only products sharing that first
       word are ever compared to each other with difflib — comparing every
       product against every other product would be ~2,000,000 comparisons
       at 1,000 products; bucketing first keeps each comparison set small.

    Returns a list of {"kind": "exact"|"near", "score": float, "products": [...]}
    dicts, one per group of 2+ products — singletons (nothing looks like a
    duplicate) are never included."""
    by_norm: dict[str, list] = {}
    for p in products:
        by_norm.setdefault(_normalize_dup_name(p.name), []).append(p)

    groups = []
    used_ids = set()
    for norm, members in by_norm.items():
        if len(members) > 1 and norm:
            groups.append({"kind": "exact", "score": 1.0, "products": members})
            used_ids.update(p.id for p in members)

    buckets: dict[str, list] = {}
    for p in products:
        if p.id in used_ids:
            continue
        norm = _normalize_dup_name(p.name)
        if not norm:
            continue
        first_word = norm.split(" ", 1)[0]
        buckets.setdefault(first_word, []).append((p, norm))

    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        n = len(bucket)
        parent = list(range(n))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i, j):
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj

        pair_scores = {}
        for i in range(n):
            for j in range(i + 1, n):
                ratio = SequenceMatcher(None, bucket[i][1], bucket[j][1]).ratio()
                if ratio >= DUPLICATE_SIMILARITY_THRESHOLD:
                    union(i, j)
                    pair_scores[(i, j)] = ratio

        clusters: dict[int, list] = {}
        for i in range(n):
            clusters.setdefault(find(i), []).append(i)

        for idxs in clusters.values():
            if len(idxs) < 2:
                continue
            idx_set = set(idxs)
            scores = [s for (i, j), s in pair_scores.items() if i in idx_set and j in idx_set]
            groups.append({
                "kind": "near",
                "score": min(scores) if scores else DUPLICATE_SIMILARITY_THRESHOLD,
                "products": [bucket[i][0] for i in idxs],
            })

    groups.sort(key=lambda g: (-len(g["products"]), -g["score"]))
    return groups


@router.get("/products/duplicates", response_class=HTMLResponse)
def find_duplicates(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Scans every active product for likely duplicates (same item typed in
    more than once under a slightly different name/spacing) so reviewing a
    ~1,000-product catalogue for dupes is a short candidate list instead of a
    name-by-name manual search. Purely a report — nothing merges until the
    admin picks a keeper and confirms, via the same /products/merge endpoint
    Merge Duplicates already uses."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    products = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    groups = [
        {
            "kind": g["kind"],
            "score": g["score"],
            "products": [
                {
                    "id": p.id, "name": p.name, "barcode": p.barcode or "",
                    "category": p.category.name if p.category else "Uncategorized",
                    "qty": float(p.total_qty or 0),
                    "cost_price": float(p.cost_price or 0),
                }
                for p in g["products"]
            ],
        }
        for g in _find_duplicate_groups(products)
    ]
    return templates.TemplateResponse(
        "products/duplicates.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "groups": groups, "scanned": len(products),
        },
    )


@router.get("/products/merge/search")
def merge_search(q: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Product picker for the Merge Duplicates modal — same fuzzy name match
    as the Inventory list search, just a small JSON payload for a dropdown."""
    if not user or not is_staff(user):
        return JSONResponse({"products": []}, status_code=401)
    q = (q or "").strip()
    if not q:
        return {"products": []}
    products = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True), multi_word_ilike(models.Product.name, q))
        .order_by(models.Product.name)
        .limit(20)
        .all()
    )
    return {
        "products": [
            {
                "id": p.id, "name": p.name,
                "category": p.category.name if p.category else "Uncategorized",
                "unit_name": p.unit_type.name if p.unit_type else "unit",
                "cost_price": float(p.cost_price or 0),
                "selling_price": float(p.selling_price or 0),  # shown in Inventory's Barcode mode
                "total_qty": float(p.total_qty or 0),
                "barcode": p.barcode or "",
            }
            for p in products
        ]
    }


# Every historical table a merge needs to re-point from the duplicate onto
# the surviving product, so past sales/purchases/adjustments keep reading
# correctly under the product that's left. Same set _product_has_history
# checks, since those are exactly the tables where losing the link would
# erase real activity.
_MERGE_HISTORY_TABLES = [
    models.SaleLine, models.QuotationLine, models.PurchaseLine,
    models.StockMovement, models.StockCountLine, models.MonthEndRolloverLine,
]


@router.post("/products/merge")
def merge_products(
    request: Request, keep_id: int = Form(...), merge_id: int = Form(...), back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    back = safe_back_url(back, "/products")
    if keep_id == merge_id:
        return RedirectResponse(url_with(back, merge_error="Pick two different products", merged=None),
                                status_code=status.HTTP_302_FOUND)

    keep = db.get(models.Product, keep_id)
    dup = db.get(models.Product, merge_id)
    if not keep or not dup or not keep.is_active or not dup.is_active:
        return RedirectResponse(url_with(back, merge_error="Product not found", merged=None),
                                status_code=status.HTTP_302_FOUND)

    # Everything the Unmerge button on the Activity Log needs to put the
    # duplicate back exactly: which history rows were its own, what stock
    # and barcode it brought over, and the unit ladder that gets deleted.
    units = db.query(models.ProductUnit).filter(models.ProductUnit.product_id == merge_id).all()
    undo = {
        "keep_id": keep.id, "dup_id": dup.id,
        "beginning_stock": audit._plain(dup.beginning_stock or Decimal("0")),
        "stock_qty": audit._plain(dup.stock_qty or Decimal("0")),
        "barcode": dup.barcode if (not keep.barcode and dup.barcode) else None,
        "rows": {
            model.__tablename__: [
                r[0] for r in db.query(model.id).filter(model.product_id == merge_id).order_by(model.id)
            ]
            for model in _MERGE_HISTORY_TABLES
        },
        "units": [{c.name: audit._plain(getattr(u, c.name)) for c in u.__table__.columns} for u in units],
        "open_items": [
            r[0] for r in db.query(models.Product.id).filter(models.Product.replenish_from_id == merge_id)
        ],
    }

    value_before = _shelf_value(keep) + _shelf_value(dup)
    keep.beginning_stock = (keep.beginning_stock or 0) + (dup.beginning_stock or 0)
    keep.stock_qty = (keep.stock_qty or 0) + (dup.stock_qty or 0)
    # The stock now lives on `keep` — leaving it on the archived duplicate
    # too counts it twice (archived items still hold value on the books).
    dup.beginning_stock = 0
    dup.stock_qty = 0

    if not keep.barcode and dup.barcode:
        # Clear it off the duplicate first — barcodes are unique, so both
        # holding it for a moment makes the save fail.
        code, dup.barcode = dup.barcode, None
        db.flush()
        keep.barcode = code

    for model in _MERGE_HISTORY_TABLES:
        db.query(model).filter(model.product_id == merge_id).update(
            {model.product_id: keep_id}, synchronize_session=False
        )
    db.query(models.ProductUnit).filter(models.ProductUnit.product_id == merge_id).delete(synchronize_session=False)
    # An Open/Retail item that opened packs of the duplicate now opens packs
    # of the item kept — left on the archived duplicate, it can't auto-open
    # anything and goes negative while the kept item still has boxes.
    if undo["open_items"]:
        db.query(models.Product).filter(models.Product.id.in_(undo["open_items"])).update(
            {models.Product.replenish_from_id: keep_id}, synchronize_session=False
        )

    dup.is_active = False
    _book_merge_value_shift(db, keep, dup, value_before, ref=f"MERGE #{dup.id}",
                            note=f"Merged “{dup.name}” in — its stock now counts at this item's cost",
                            entered_by_id=user.id)
    audit.record(
        db, user=user, request=request, action="merge", entity_type="product",
        entity_id=keep.id, entity_label=keep.name,
        summary=f"Merged “{dup.name}” (#{dup.id}) into “{keep.name}” (#{keep.id}) — stock, sales, purchase and stock-count history moved over; “{dup.name}” archived",
        changes={"_unmerge": undo},
    )
    db.commit()
    return RedirectResponse(url_with(back, merged=keep.name, merge_error=None), status_code=status.HTTP_302_FOUND)


def _shelf_value(p: models.Product) -> Decimal:
    return Decimal(str(p.total_qty or 0)) * Decimal(str(p.cost_price or 0))


def _book_merge_value_shift(db: Session, keep: models.Product, dup: models.Product, value_before: Decimal,
                            *, ref: str, note: str, entered_by_id=None) -> None:
    """A merge moves the duplicate's stock onto the kept item at the KEPT
    item's cost (an unmerge moves it back at the duplicate's own), so the
    pair's shelf value changes without any goods moving. Book that change
    like a cost re-average — a Stock Card row on the kept item plus
    Inventory vs cost variance — so the ledger keeps following the shelf.
    Without this, merges left the books off by the cost difference (found
    2026-10-02 tracing the inventory gap)."""
    from . import stock_books
    db.flush()
    stock_books.book_cost_variance(
        db, keep, value_before=value_before, value_added=-_shelf_value(dup),
        ref=ref, note=note, entered_by_id=entered_by_id,
    )


def unmerge_product(db: Session, log: models.AuditLog, undo: dict, *, user, request=None) -> str:
    """Reverse a product merge from its Activity Log entry (the Unmerge
    button — route lives in audit.py): the duplicate's own sales/purchase/
    stock/count rows go back to it, the stock and barcode it brought come
    back off the kept product, its unit ladder is recreated and it's
    un-archived. Anything done to the kept product after the merge (new
    sales, adjustments) stays on the kept product. Raises ValueError with a
    message for the user when it can't; returns the success message."""
    keep = db.get(models.Product, undo["keep_id"], with_for_update=True)
    dup = db.get(models.Product, undo["dup_id"], with_for_update=True)
    if not keep or not dup:
        raise ValueError("One of the merged products no longer exists.")
    if dup.is_active:
        raise ValueError(f"“{dup.name}” is already active again — it looks like it was restored by hand.")

    tables = {m.__tablename__: m for m in _MERGE_HISTORY_TABLES}
    moved = 0
    for tname, ids in (undo.get("rows") or {}).items():
        model = tables.get(tname)
        if model is None or not ids:
            continue
        moved += db.query(model).filter(model.id.in_(ids), model.product_id == keep.id).update(
            {model.product_id: dup.id}, synchronize_session=False
        )

    beg = Decimal(str(undo.get("beginning_stock") or 0))
    stk = Decimal(str(undo.get("stock_qty") or 0))
    value_before = _shelf_value(keep) + _shelf_value(dup)
    keep.beginning_stock = (keep.beginning_stock or Decimal("0")) - beg
    keep.stock_qty = (keep.stock_qty or Decimal("0")) - stk
    dup.beginning_stock = beg
    dup.stock_qty = stk

    code = undo.get("barcode")
    if code and keep.barcode == code:
        keep.barcode = None
        db.flush()
        dup.barcode = code

    # Recreate the unit ladder with fresh ids, re-pointing chain links
    # (relative_to_unit_id) at the new copies.
    new_ids = {}
    pending_links = []
    for u in undo.get("units") or []:
        data = {k: v for k, v in u.items() if k not in ("id", "product_id", "relative_to_unit_id")}
        row = models.ProductUnit(product_id=dup.id, **data)
        db.add(row)
        db.flush()
        new_ids[u.get("id")] = row.id
        if u.get("relative_to_unit_id"):
            pending_links.append((row, u["relative_to_unit_id"]))
    for row, old in pending_links:
        row.relative_to_unit_id = new_ids.get(old)
    for pid in undo.get("open_items") or []:
        item = db.get(models.Product, pid)
        if item and item.replenish_from_id == keep.id:
            item.replenish_from_id = dup.id

    dup.is_active = True
    _book_merge_value_shift(db, keep, dup, value_before, ref=f"UNMERGE #{dup.id}",
                            note=f"Unmerged “{dup.name}” — its stock is back at its own cost",
                            entered_by_id=user.id if user else None)
    audit.record(
        db, user=user, request=request, action="unmerge", entity_type="product",
        entity_id=dup.id, entity_label=dup.name,
        summary=f"Unmerged “{dup.name}” (#{dup.id}) from “{keep.name}” (#{keep.id}) — {moved} history row(s), "
                f"stock and units moved back; “{dup.name}” restored to active",
        changes={"_reverses": log.id},
    )
    return f"Unmerged “{dup.name}” from “{keep.name}”. Both are separate products again."


@router.get("/products/archived", response_class=HTMLResponse)
def list_archived_products(
    request: Request, q: str = "", back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    q = (q or "").strip()
    query = db.query(models.Product).filter(models.Product.is_active.is_(False))
    if q:
        query = query.filter(
            multi_word_ilike(models.Product.name, q) | (models.Product.barcode == q)
        )
    products = query.order_by(models.Product.name).all()
    return templates.TemplateResponse(
        "products/archived.html",
        {"request": request, "app_name": request.app.title, "user": user, "products": products, "q": q,
         "back": safe_back_url(back, "/products")},
    )


@router.post("/products/{product_id:int}/restore")
def restore_product(product_id: int, request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    product = db.get(models.Product, product_id)
    if product:
        product.is_active = True
        audit.record(
            db, user=user, request=request, action="restore", entity_type="product",
            entity_id=product.id, entity_label=product.name,
            summary=f"Restored “{product.name}” from archive",
        )
        db.commit()
    # the Archived list as it was (its search)
    return RedirectResponse(safe_back_url(back, "/products/archived"), status_code=status.HTTP_302_FOUND)


def _bulk_mode_label(mode: str, value: Decimal) -> str:
    sign = "+" if value >= 0 else ""
    if mode == "pct":
        return f"Bulk price update: {sign}{value:g}% on Fixed Price"
    if mode == "amount":
        return f"Bulk price update: {sign}{value:g} on Fixed Price"
    if mode == "cost_pct":
        return f"Bulk price update: Fixed Price set to Cost {sign}{value:g}%"
    if mode == "markup":
        return f"Bulk price update: Markup set to {value:g}%"
    if mode == "cost_from_price":
        return f"Bulk cost update: Cost set to Fixed Price less {value:g}%"
    if mode == "cost_amount":
        return "Bulk cost update: Cost typed in" + (f" (₱{value:,.2f} each unless typed per item)" if value > 0 else "")
    return f"Bulk price update: Margin set to {value:g}%"


def _bulk_set_cost_from_price(db: Session, request: Request, user, products, form, value: Decimal,
                              mode: str = "cost_from_price") -> str:
    """Bulk cost for stock that never got a cost (old/opening stock with no
    delivery on file): "cost_from_price" = Fixed Price less X%, or
    "cost_amount" = the cost typed in (₱ for every row, or per row). Only
    items with no cost are changed unless "replace costs already set" was
    ticked. A row's own typed cost always wins.

    Goes through ONE Inventory Adjustment ("Cost correction", dated today)
    so every changed item gets a revaluation line on its Stock Card and the
    books get one entry: Inventory vs Inventory Corrections (equity). Then
    each item's (and unit's) markup/margin prices are refreshed from the
    new cost. Later deliveries still average into this cost as usual."""
    from . import inventory_adjustments as ia
    overwrite = form.get("overwrite_cost") == "1"
    changes = []   # (product, new_cost)
    kept = no_price = no_cost_given = 0
    for p in products:
        old_cost = Decimal(str(p.cost_price or 0))
        if old_cost > 0 and not overwrite:
            kept += 1
            continue
        raw = (form.get(f"new_cost_{p.id}") or "").strip().replace(",", "")
        try:
            new_cost = Decimal(raw).quantize(CENTS, rounding=ROUND_HALF_UP) if raw else None
        except InvalidOperation:
            new_cost = None
        if new_cost is None:
            if value <= 0:
                # No %/amount and nothing typed on the row: leave it — 0% off
                # would just copy the selling price into the cost.
                no_cost_given += 1
                continue
            if mode == "cost_amount":
                new_cost = value.quantize(CENTS, rounding=ROUND_HALF_UP)
            else:
                new_cost = (Decimal(str(p.selling_price or 0)) * (1 - value / 100)).quantize(CENTS, rounding=ROUND_HALF_UP)
        if new_cost <= 0:
            no_price += 1
            continue
        if new_cost != old_cost:
            changes.append((p, new_cost))

    adj = None
    if changes:
        adj = ia._new_adjustment(db, adj_date=ia._today(), reason="cost_correction", source="bulk_cost",
                                 notes=_bulk_mode_label(mode, value), user=user)
        for p, new_cost in changes:
            adj.lines.append(models.InventoryAdjustmentLine(
                adjustment_id=adj.id, product_id=p.id, product_name=p.name,
                unit_name=p.unit_type.name if p.unit_type else None, unit_factor=Decimal("1"),
                mode="delta", qty_input=None, new_cost=new_cost,
            ))
        try:
            ia.post_adjustment(db, adj, user=user, request=request, books_required=False)
        except ia.AdjustmentError as e:
            db.rollback()
            return f"Nothing was changed — {e}"
        for p, new_cost in changes:
            pricing.apply_to(p, new_cost, p.markup_pct, p.margin_pct)
            for u in p.units:
                unit_cost = new_cost * Decimal(str(u.factor_to_base or 1))
                u.markup_price = pricing.markup_price(unit_cost, u.markup_pct or 0)
                u.margin_price = pricing.margin_price(unit_cost, u.margin_pct or 0)
    db.commit()

    n = len(changes)
    msg = f"Set the cost of {n} product{'s' if n != 1 else ''}"
    if adj:
        msg += f" ({adj.ref_no})"
    notes = []
    if kept:
        notes.append(f"{kept} that already have a cost")
    if no_price:
        notes.append(f"{no_price} with no Fixed Price")
    if no_cost_given:
        notes.append(f"{no_cost_given} with no % or cost entered")
    if notes:
        msg += ", skipped " + " and ".join(notes)
    return msg


@router.post("/products/bulk-price", response_class=HTMLResponse)
def bulk_price_start(request: Request, ids: list[str] = Form([]), back: str = Form(""),
                     db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Step 1: show the selected products with a live client-side preview.
    Nothing is saved here — Apply (below) recomputes and saves for real.
    `back` is the Inventory list (search, filters, page) it was started
    from; Back and Apply return there."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    back = safe_back_url(back, "/products")
    ids = sorted({int(i) for i in ids if i.isdigit()})
    if not ids:
        return RedirectResponse(back, status_code=302)
    products = (
        db.query(models.Product)
        .filter(models.Product.id.in_(ids), models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    return templates.TemplateResponse(
        "products/bulk_price.html",
        {"request": request, "app_name": request.app.title, "user": user, "products": products, "back": back},
    )


@router.post("/products/bulk-price/apply")
async def bulk_price_apply(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Step 2: the server recomputes every price from scratch (never trusts
    numbers the browser sent) and saves, logging one audit row per product
    that actually changed — so this shows up on that product's normal price
    history exactly like a one-off edit would."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    form = await request.form()

    # Field names are dynamic (new_price_<id> per row), so this can't be
    # declared as fixed Form(...) params — instead the DB work (the actual
    # blocking part) runs off the event loop via run_in_threadpool, same
    # effect as converting to a plain `def` route.
    back = safe_back_url(form.get("back") or "", "/products")

    def _do():
        ids = sorted({int(i) for i in form.getlist("ids") if i.isdigit()})
        mode = (form.get("mode") or "").strip()
        if mode not in BULK_MODES:
            mode = "pct"
        try:
            value = Decimal(str(form.get("value") or "0").strip().replace(",", ""))
        except InvalidOperation:
            value = Decimal("0")

        if not ids:
            return RedirectResponse(back, status_code=302)

        products = (
            db.query(models.Product)
            .filter(models.Product.id.in_(ids), models.Product.is_active.is_(True))
            .all()
        )
        if mode == "cost_from_price":
            if not (Decimal("0") <= value < Decimal("100")):
                return RedirectResponse(url_with(back, bulk_msg="Enter a % off between 0 and 99."), status_code=status.HTTP_302_FOUND)
            msg = _bulk_set_cost_from_price(db, request, user, products, form, value)
            return RedirectResponse(url_with(back, bulk_msg=msg), status_code=status.HTTP_302_FOUND)
        if mode == "cost_amount":
            msg = _bulk_set_cost_from_price(db, request, user, products, form, max(value, Decimal("0")), mode="cost_amount")
            return RedirectResponse(url_with(back, bulk_msg=msg), status_code=status.HTTP_302_FOUND)
        label = _bulk_mode_label(mode, value)
        updated = 0
        skipped = 0
        zeroed = 0
        for p in products:
            if mode in ("markup", "margin", "cost_pct") and (not p.cost_price or p.cost_price <= 0):
                skipped += 1
                continue

            # For the three Fixed-Price modes, the row's own editable field wins
            # when present — same trust level as a normal single-product price
            # edit (an admin explicitly typed this number), so it overrides the
            # uniform mode/value calculation for that one product only.
            override = None
            if mode in ("pct", "amount", "cost_pct"):
                raw_override = (form.get(f"new_price_{p.id}") or "").strip()
                if raw_override:
                    try:
                        override = max(Decimal(raw_override), Decimal("0")).quantize(CENTS, rounding=ROUND_HALF_UP)
                    except InvalidOperation:
                        override = None

            if mode == "pct":
                new_price = override if override is not None else (
                    Decimal(str(p.selling_price or 0)) * (1 + value / 100)
                ).quantize(CENTS, rounding=ROUND_HALF_UP)
            elif mode == "amount":
                new_price = override if override is not None else (
                    Decimal(str(p.selling_price or 0)) + value
                ).quantize(CENTS, rounding=ROUND_HALF_UP)
            elif mode == "cost_pct":
                # Same math as Markup, but writes straight into Fixed Price —
                # for the common case of seeding a never-set Fixed Price in bulk.
                new_price = override if override is not None else pricing.markup_price(p.cost_price, value)
            else:
                new_price = None  # markup/margin modes below never touch Fixed price

            # A Fixed price of ₱0 (or a negative result, e.g. a big Reduce By
            # Amount) is never saved — same rule as the single-product editor.
            # Skipped here instead of erroring the whole batch out.
            if new_price is not None and new_price <= 0:
                zeroed += 1
                continue

            before = _product_snapshot(p)
            if mode in ("pct", "amount", "cost_pct"):
                p.selling_price = new_price
            elif mode == "markup":
                p.markup_pct = value
                p.markup_price = pricing.markup_price(p.cost_price, value)
            else:  # margin
                p.margin_pct = value
                p.margin_price = pricing.margin_price(p.cost_price, value)
            after = _product_snapshot(p)
            changes = audit.diff(before, after)
            if changes:
                audit.record(
                    db, user=user, request=request, action="update", entity_type="product",
                    entity_id=p.id, entity_label=p.name, summary=label, changes=changes,
                )
                updated += 1
        db.commit()
        msg = f"Updated {updated} product{'s' if updated != 1 else ''}"
        skip_notes = []
        if skipped:
            skip_notes.append(f"{skipped} with no cost on file")
        if zeroed:
            skip_notes.append(f"{zeroed} that would've priced at ₱0 or less")
        if skip_notes:
            msg += ", skipped " + " and ".join(skip_notes)
        return RedirectResponse(url_with(back, bulk_msg=msg), status_code=status.HTTP_302_FOUND)

    return await run_in_threadpool(_do)


def _generate_internal_barcode(product_id: int) -> str:
    """For products with no manufacturer barcode (locally-sourced, repackaged
    goods) — a locally-unique code we invent and print ourselves. No need to
    mimic a real EAN-13/UPC checksum scheme; Code128 (used to render it)
    reads any digit/letter string fine."""
    return f"LC{product_id:08d}"


def _barcode_data_uri(code: str) -> str:
    """Render `code` as a Code128 barcode (works for any barcode we already
    have on file — manufacturer EAN-13 digits included, Code128 just encodes
    them as text) and return it as an inline data: URI, ready for an <img>."""
    # Draw the bars ourselves on a 1-unit-per-module viewBox with
    # preserveAspectRatio="none", so the label CSS can stretch the barcode to
    # fill any sticker size and every bar stays crisp (thicker = easier scan).
    modules = barcode_lib.get("code128", code).build()[0]
    quiet = 4  # small blank edge each side (the label padding adds the rest of the quiet zone)
    rects, x, n = [], quiet, len(modules)
    i = 0
    while i < n:
        if modules[i] == "1":
            j = i
            while j < n and modules[j] == "1":
                j += 1
            rects.append(f'<rect x="{x + i}" y="0" width="{j - i}" height="1"/>')
            i = j
        else:
            i += 1
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n + 2 * quiet} 1" '
        f'preserveAspectRatio="none" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#fff"/><g fill="#000">{"".join(rects)}</g></svg>'
    )
    b64 = base64.b64encode(svg.encode("ascii")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


@router.post("/products/labels", response_class=HTMLResponse)
def print_labels(request: Request, ids: list[str] = Form([]), back: str = Form(""),
                 db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    back = safe_back_url(back, "/products")  # the Inventory list it was started from
    products = _label_products(db, ids)
    if not products:
        return RedirectResponse(back, status_code=302)
    labels = [{"product": p, "barcode_uri": _barcode_data_uri(p.barcode)} for p in products]
    return templates.TemplateResponse(
        "products/labels.html",
        {"request": request, "app_name": request.app.title, "user": user, "labels": labels, "back": back},
    )


def _label_products(db: Session, ids: list[str]) -> list:
    """Active products for labels / the price list, by name; items with no
    barcode get an internal one (LC…) so every label can be scanned."""
    ids = sorted({int(i) for i in ids if str(i).isdigit()})
    if not ids:
        return []
    products = (
        db.query(models.Product)
        .filter(models.Product.id.in_(ids), models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    assigned = False
    for p in products:
        if not p.barcode:
            p.barcode = _generate_internal_barcode(p.id)
            assigned = True
    if assigned:
        db.commit()
    return products


@router.get("/products/pricelist", response_class=HTMLResponse)
def pricelist_empty(request: Request, h: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """The A4 price list with no items yet — add them with "＋ Add item".
    ?h=<id> reopens a sheet from the print history, items in the same order
    (today's prices; items deleted or made inactive since are left out)."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    saved = db.get(models.PricelistPrint, h) if h else None
    if not saved:
        return _render_pricelist(request, db, user, [], "/labels")
    # ids, and {"s": title} for section headings ({"s": title, "l": 2} = a sub-title)
    entries = json.loads(saved.product_ids or "[]")
    ids = [x for x in entries if isinstance(x, int)]
    by_id = {p.id: p for p in _label_products(db, [str(i) for i in ids])}
    rows = [by_id[x] if isinstance(x, int) else {"sec": True, "title": x.get("s", ""), "lvl": 2 if x.get("l") == 2 else 1}
            for x in entries if not isinstance(x, int) or x in by_id]
    preset = {"title": saved.title or "", "layout": saved.layout, "text_size": saved.text_size,
              "show_shop": saved.show_shop, "missing": len(ids) - len(by_id)}
    return _render_pricelist(request, db, user, rows, "/labels", preset=preset)


@router.post("/products/pricelist", response_class=HTMLResponse)
def print_pricelist(request: Request, ids: list[str] = Form([]), back: str = Form(""),
                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A4 price list for a binder: a grid of boxes (name, price / unit,
    barcode) with a heading you type, e.g. "PLUMBING SUPPLIES"."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    back = safe_back_url(back, "/products")
    return _render_pricelist(request, db, user, _label_products(db, ids), back)


def _render_pricelist(request, db, user, products, back, preset=None):
    """The A4 price list page. `preset` = a saved print reopened from history
    (its title / layout / text size / shop name), else the page's last-used ones."""
    items = [p if isinstance(p, dict) else {  # a dict = a section heading from History
        "id": p.id,
        "name": p.name,
        "price": float(p.selling_price or 0),
        "unit": p.unit_type.name if p.unit_type else "",
        "barcode": p.barcode,
        "barcode_uri": _barcode_data_uri(p.barcode),
    } for p in products]
    history = (db.query(models.PricelistPrint)
               .order_by(models.PricelistPrint.created_at.desc(), models.PricelistPrint.id.desc())
               .limit(50).all())
    return templates.TemplateResponse(
        "products/pricelist.html",
        {"request": request, "app_name": request.app.title, "user": user, "items": items, "back": back,
         "preset": preset, "history": history},
    )


@router.post("/products/pricelist/history")
async def pricelist_save_history(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Called by "Print A4": remember this sheet. Printing the same sheet
    again (same title, layout, items) just moves it to the top."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    try:
        d = await request.json()
        # product ids, plus section titles as {"s": "SHAFTING"} (a sub-title
        # under the one above adds "l": 2), in paper order
        ids = []
        for x in d.get("ids", [])[:600]:
            if isinstance(x, dict):
                sec = {"s": str(x.get("s") or "").strip()[:80]}
                if x.get("l") == 2:
                    sec["l"] = 2
                ids.append(sec)
            else:
                ids.append(int(x))
        n_items = sum(1 for x in ids if isinstance(x, int))
        layout = str(d.get("layout", ""))[:10]
        c, r = (int(x) for x in layout.split("x"))
        assert n_items and 1 <= c <= 6 and 1 <= r <= 14
    except Exception:
        return JSONResponse({"ok": False, "error": "Nothing to save."}, status_code=400)
    title = (str(d.get("title") or "").strip()[:120]) or None
    text_size = str(d.get("text_size") or "1")[:10]
    show_shop = bool(d.get("show_shop", True))
    ids_json = json.dumps(ids)
    last = (db.query(models.PricelistPrint)
            .order_by(models.PricelistPrint.created_at.desc(), models.PricelistPrint.id.desc()).first())
    if last and last.title == title and last.layout == layout and last.product_ids == ids_json:
        last.created_at = func.now()
        last.text_size, last.show_shop = text_size, show_shop
        row = last
    else:
        row = models.PricelistPrint(title=title, layout=layout, text_size=text_size, show_shop=show_shop,
                                    product_ids=ids_json, item_count=n_items, created_by=user.id)
        db.add(row)
    db.commit()
    return {"ok": True, "id": row.id}


@router.post("/products/pricelist/history/{print_id}/delete")
def pricelist_delete_history(print_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    row = db.get(models.PricelistPrint, print_id)
    if row:
        db.delete(row)
        db.commit()
    return {"ok": True}


@router.get("/labels/custom", response_class=HTMLResponse)
def custom_labels(request: Request, user=Depends(get_current_user)):
    """The Print labels page with no products — for custom labels where you
    type the name, price and barcode yourself (nothing is saved)."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    return templates.TemplateResponse(
        "products/labels.html",
        {"request": request, "app_name": request.app.title, "user": user, "labels": [],
         "back": "/products", "start_custom": True},
    )


@router.get("/labels", response_class=HTMLResponse)
def labels_page(request: Request, user=Depends(get_current_user)):
    """Print labels with nothing picked yet — opened from Inventory's
    "▦ Barcode" button. Barcode mode is open: scan, find the item, set it,
    and its label is added to the page."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    return templates.TemplateResponse(
        "products/labels.html",
        {"request": request, "app_name": request.app.title, "user": user, "labels": [],
         "back": "/products", "start_bcmode": True},
    )


@router.get("/labels/barcode-image")
def label_barcode_image(code: str = "", user=Depends(get_current_user)):
    """Barcode picture for a custom label (same drawing as product labels)."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    code = (code or "").strip()
    if not code or len(code) > 64:
        return JSONResponse({"ok": False, "error": "Enter a barcode (64 characters max)."})
    try:
        return JSONResponse({"ok": True, "barcode_uri": _barcode_data_uri(code)})
    except Exception:
        return JSONResponse({"ok": False, "error": "Can't make a barcode from that — use letters and numbers only."})


@router.get("/labels/item")
def label_item(id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """One item's label (for "＋ Add item" on Print labels). Like Print labels
    from Inventory, an item with no barcode gets an internal one (LC…)."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    products = _label_products(db, [str(id)])
    if not products:
        return {"ok": False, "error": "Item not found (or inactive)."}
    p = products[0]
    return {"ok": True, "product": {
        "id": p.id, "name": p.name, "active": True,
        "selling_price": float(p.selling_price or 0),
        "unit_name": p.unit_type.name if p.unit_type else "",
        "barcode": p.barcode, "barcode_uri": _barcode_data_uri(p.barcode),
    }}


def _label_set_row(s):
    return {"id": s.id, "name": s.name, "items": s.item_count,
            "when": s.updated_at.astimezone(MANILA).strftime("%b %d, %Y %I:%M %p") if s.updated_at else "",
            "by": s.creator.username if s.creator else ""}


@router.get("/labels/sets")
def label_sets_list(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Saved Print labels lists, newest first."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    rows = db.query(models.LabelSet).order_by(models.LabelSet.updated_at.desc(), models.LabelSet.id.desc()).limit(100).all()
    return {"ok": True, "sets": [_label_set_row(s) for s in rows]}


@router.post("/labels/sets")
async def label_sets_save(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """"💾 Save" on Print labels: keep the page's labels under a name. Saving
    again under the same name replaces that list."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    try:
        d = await request.json()
        name = str(d.get("name") or "").strip()[:120]
        entries = []
        for x in (d.get("entries") or [])[:600]:
            if x.get("custom"):
                entries.append({"custom": 1, **{k: str(x.get(k) or "")[:120] for k in ("name", "price", "unit", "code", "copies")},
                                "on": x.get("on") is not False})
            else:
                entries.append({"id": int(x["id"]), "on": x.get("on") is not False})
        assert name and entries
    except Exception:
        return JSONResponse({"ok": False, "error": "Give it a name, and add at least one label."}, status_code=400)
    row = db.query(models.LabelSet).filter(func.lower(models.LabelSet.name) == name.lower()).first()
    if row:
        row.name, row.payload, row.item_count = name, json.dumps(entries), len(entries)
        row.updated_at = func.now()
    else:
        row = models.LabelSet(name=name, payload=json.dumps(entries), item_count=len(entries), created_by=user.id)
        db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "set": _label_set_row(row)}


@router.get("/labels/sets/{set_id}")
def label_sets_get(set_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    row = db.get(models.LabelSet, set_id)
    if not row:
        return {"ok": False, "error": "That saved list is gone."}
    return {"ok": True, "name": row.name, "entries": json.loads(row.payload or "[]")}


@router.post("/labels/sets/{set_id}/delete")
def label_sets_delete(set_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    row = db.get(models.LabelSet, set_id)
    if row:
        db.delete(row)
        db.commit()
    return {"ok": True}


@router.get("/labels/items")
def label_items(ids: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Several items' label data in the order given (ids=3,1,2) — the A4
    price list uses it to bring back your list after a page refresh, with
    today's prices. Inactive / deleted items are left out."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    order = [int(i) for i in ids.split(",") if i.strip().isdigit()][:500]
    by_id = {p.id: p for p in _label_products(db, [str(i) for i in order])}
    return {"ok": True, "products": [{
        "id": p.id, "name": p.name,
        "selling_price": float(p.selling_price or 0),
        "unit_name": p.unit_type.name if p.unit_type else "",
        "barcode": p.barcode, "barcode_uri": _barcode_data_uri(p.barcode),
    } for p in (by_id[i] for i in order if i in by_id)]}


@router.get("/labels/barcode-owner")
def label_barcode_owner(code: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Barcode mode on Print labels: after a scan, is this barcode already on
    an item? If so its label is added straight away (no hunting for it)."""
    if not user or not is_staff(user):
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    code = (code or "").strip()
    if not code:
        return {"ok": True, "product": None}
    p = db.query(models.Product).filter(models.Product.barcode == code).first()
    if not p:
        return {"ok": True, "product": None}
    return {"ok": True, "product": {
        "id": p.id, "name": p.name, "active": bool(p.is_active),
        "selling_price": float(p.selling_price or 0),
        "unit_name": p.unit_type.name if p.unit_type else "",
        "barcode": p.barcode, "barcode_uri": _barcode_data_uri(p.barcode),
    }}


@router.post("/products/{product_id}/barcode")
def save_label_barcode(product_id: int, request: Request, barcode: str = Form(""),
                       db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Change a product's barcode straight from the Print labels page, without
    opening Edit product. Same unique check and audit trail as Edit product;
    returns the new barcode picture so the label updates in place."""
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "You don't have permission to change barcodes."}, status_code=403)
    product = db.get(models.Product, product_id)
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)
    code = (barcode or "").strip()
    if not code:
        return JSONResponse({"ok": False, "error": "Enter a barcode."})
    if len(code) > 64:
        return JSONResponse({"ok": False, "error": "Barcode is too long (64 characters max)."})
    if code == product.barcode:
        return JSONResponse({"ok": True, "barcode": code, "barcode_uri": _barcode_data_uri(code)})
    other = db.query(models.Product).filter(models.Product.barcode == code, models.Product.id != product.id).first()
    if other:
        return JSONResponse({"ok": False, "error": f"Barcode “{code}” is already assigned to “{other.name}”."})
    try:
        uri = _barcode_data_uri(code)
    except Exception:
        return JSONResponse({"ok": False, "error": f"“{code}” can't be printed as a barcode — use letters and numbers only."})
    before = _product_snapshot(product)
    product.barcode = code
    db.flush()
    changes = audit.diff(before, _product_snapshot(product))
    if changes:
        audit.record(
            db, user=user, request=request, action="update",
            entity_type="product", entity_id=product.id, entity_label=product.name,
            summary=f"Changed barcode of “{product.name}” (Print labels)", changes=changes,
        )
    db.commit()
    return JSONResponse({"ok": True, "barcode": code, "barcode_uri": uri})


def _order_slip_rows(db, products):
    """One row per product for the Order Slip: stock on hand plus what was
    last bought — supplier, unit, cost, qty — so the unit and supplier
    default to how the item is normally ordered."""
    ids = [p.id for p in products]
    last = {}
    if ids:
        lines = (
            db.query(models.PurchaseLine, models.Purchase)
            .join(models.Purchase, models.PurchaseLine.purchase_id == models.Purchase.id)
            .filter(
                models.PurchaseLine.product_id.in_(ids),
                models.Purchase.txn_type == "receive",
                models.Purchase.status != "cancelled",
            )
            .order_by(models.Purchase.delivery_date.desc().nullslast(), models.Purchase.id.desc())
            .all()
        )
        for line, purchase in lines:
            last.setdefault(line.product_id, (line, purchase))
    sold = recent_sold(db, ids)
    rows = []
    for p in products:
        line, purchase = last.get(p.id, (None, None))
        base_unit = p.unit_type.name if p.unit_type else "unit"
        rows.append({
            "id": p.id,
            "name": p.name,
            "on_hand": f"{qty(p.total_qty)} {base_unit}",
            "unit": (line.unit_name if line and line.unit_name else base_unit),
            "last_qty": qty(line.qty) if line else "",
            "last_cost": f"{Decimal(str(line.unit_cost)):,.2f}" if line else "",
            "last_supplier": (purchase.supplier.name if purchase and purchase.supplier else ""),
            "last_date": (purchase.delivery_date or (purchase.created_at.date().isoformat() if purchase.created_at else "")) if purchase else "",
            "sold_30": f"{qty(sold[p.id])} {base_unit}" if p.id in sold else "",
            "days_left": round(days_of_stock_left(p.total_qty, sold[p.id]), 1) if p.id in sold and p.total_qty > 0 else None,
        })
    return rows


def _order_slip_page(request, db, user, products):
    suppliers = (
        db.query(models.Supplier.name)
        .filter(models.Supplier.is_active.is_(True))
        .order_by(models.Supplier.name)
        .all()
    )
    return templates.TemplateResponse(
        "products/order_slip.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "rows": _order_slip_rows(db, products),
            "suppliers": [s.name for s in suppliers],
            "today": datetime.now(MANILA).date().isoformat(),
        },
    )


@router.post("/products/order-slip", response_class=HTMLResponse)
def order_slip(request: Request, ids: list[str] = Form([]), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Printable order slip for the products ticked in Inventory. The page
    keeps a draft in the browser, so ticking more items on another page and
    clicking Order Slip again adds to the same slip instead of replacing it."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    ids = sorted({int(i) for i in ids if i.isdigit()})
    products = (
        db.query(models.Product)
        .filter(models.Product.id.in_(ids or [-1]), models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    return _order_slip_page(request, db, user, products)


@router.get("/products/order-slip", response_class=HTMLResponse)
def order_slip_view(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    return _order_slip_page(request, db, user, [])


@router.post("/products/order-slip/pdf")
async def order_slip_pdf(request: Request, user=Depends(get_current_user)):
    """The Order Slip as a downloadable PDF, built from what is on screen —
    the slip itself only lives in the browser (see order_slip), so the page
    posts its current draft here rather than the server rebuilding it."""
    if not user or not is_staff(user):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)

    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from .pdf_utils import letterhead

    def text(v, limit=200):
        return escape(str(v or "").strip()[:limit])

    cols = data.get("cols") or {}
    show_onhand, show_cost, show_supplier = bool(cols.get("onhand")), bool(cols.get("cost", True)), bool(cols.get("supplier"))
    show_sold = bool(cols.get("sold"))
    supplier = text(data.get("supplier"), 150)
    slip_date = text(data.get("date"), 20)

    db = SessionLocal()
    try:
        biz = settings_store.get_all(db)
    finally:
        db.close()

    styles = getSampleStyleSheet()
    cell = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=9, leading=11)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm, leftMargin=16 * mm, rightMargin=16 * mm,
                            title="Order Slip")
    elements = letterhead(biz, "Order Slip", [f"Date: {slip_date}"] if slip_date else [], "Supplier", [supplier] if supplier else [])

    header = ["#", "Item", "Qty", "Unit"]
    widths = [22, None, 50, 55]
    if show_onhand:
        header.append("On hand"); widths.append(60)
    if show_sold:
        header.append("Sold 30 days"); widths.append(70)
    if show_cost:
        header.append("Last cost"); widths.append(62)
    if show_supplier:
        header.append("Last supplier"); widths.append(95)
    item_width = doc.width - sum(w for w in widths if w)
    widths[1] = item_width

    table_data = [header]
    for i, r in enumerate((data.get("rows") or [])[:500], start=1):
        if not isinstance(r, dict):
            continue
        row = [str(i), Paragraph(text(r.get("name")), cell), text(r.get("order_qty"), 20), Paragraph(text(r.get("unit"), 40), cell)]
        if show_onhand:
            row.append(text(r.get("on_hand"), 40))
        if show_sold:
            row.append(text(r.get("sold_30"), 40) or "-")
        if show_cost:
            row.append(text(r.get("last_cost"), 20) or "-")
        if show_supplier:
            row.append(Paragraph(text(r.get("last_supplier"), 150) or "-", cell))
        table_data.append(row)
    if len(table_data) == 1:
        table_data.append(["", "No items", ""] + [""] * (len(header) - 3))

    table = Table(table_data, colWidths=widths, repeatRows=1)
    right_cols = [2] + [header.index(h) for h, on in (("On hand", show_onhand), ("Sold 30 days", show_sold), ("Last cost", show_cost)) if on]
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F6FEB")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cccccc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    style += [("ALIGN", (c, 0), (c, -1), "RIGHT") for c in right_cols]
    table.setStyle(TableStyle(style))
    elements.append(table)

    notes = text(data.get("notes"), 1000)
    if notes:
        elements.append(Spacer(1, 12))
        elements.append(Paragraph("<b>Notes:</b> " + notes.replace("\n", "<br/>"), styles["Normal"]))

    elements.append(Spacer(1, 40))
    sign = Table([["Prepared by", "Approved by", "Received by (supplier)"]], colWidths=[doc.width / 3] * 3)
    sign.setStyle(TableStyle([
        ("LINEABOVE", (0, 0), (0, 0), 0.8, colors.black),
        ("LINEABOVE", (1, 0), (1, 0), 0.8, colors.black),
        ("LINEABOVE", (2, 0), (2, 0), 0.8, colors.black),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
    ]))
    elements.append(sign)

    doc.build(elements)
    name_part = re.sub(r"[^A-Za-z0-9 _-]+", "", str(data.get("supplier") or "")).strip()[:40]
    filename = "Order Slip" + (f" - {name_part}" if name_part else "") + (f" {slip_date}" if slip_date else "") + ".pdf"
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=\"{filename}\""},
    )


@router.get("/products/order-slip/search")
def order_slip_search(q: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user or not is_staff(user):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    q = (q or "").strip()
    if not q:
        return {"rows": []}
    products = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True), multi_word_ilike(models.Product.name, q) | (models.Product.barcode == q))
        .order_by(models.Product.name)
        .limit(20)
        .all()
    )
    return {"rows": _order_slip_rows(db, products)}


@router.post("/products/bulk-edit", response_class=HTMLResponse)
def bulk_edit_start(request: Request, ids: list[str] = Form([]), back: str = Form(""),
                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Step 1: pick which fields to change (shelf, unit type, category, sub
    category, restocking) for the products ticked in Inventory — same two-step shape as
    Bulk Price Update. Fields left unticked are not touched. `back` is the
    Inventory list it was started from; Back and Apply return there."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    back = safe_back_url(back, "/products")
    ids = sorted({int(i) for i in ids if i.isdigit()})
    if not ids:
        return RedirectResponse(back, status_code=302)
    products = (
        db.query(models.Product)
        .filter(models.Product.id.in_(ids), models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    return templates.TemplateResponse(
        "products/bulk_edit.html",
        {"request": request, "app_name": request.app.title, "user": user, "products": products,
         "shelves": db.query(models.Shelf).order_by(models.Shelf.name).all(),
         "categories": db.query(models.Category).order_by(models.Category.name).all(),
         "subcategories": db.query(models.SubCategory).order_by(models.SubCategory.name).all(),
         "unit_types": db.query(models.UnitType).order_by(models.UnitType.name).all(),
         "back": back},
    )


def _unit_link_problem(db: Session, p: models.Product, new_unit_type_id) -> str:
    """Same replenish-link check the one-by-one unit editor makes: a pack and
    its Open/Retail item with no per-pack factor must share a base unit."""
    if p.replenish_from_id and not p.replenish_factor:
        source = db.get(models.Product, p.replenish_from_id)
        if source and source.unit_type_id != new_unit_type_id:
            return f"opens from “{source.name}”, which is in a different unit"
    counterpart = db.query(models.Product).filter(models.Product.replenish_from_id == p.id).first()
    if counterpart and not counterpart.replenish_factor and counterpart.unit_type_id != new_unit_type_id:
        return f"“{counterpart.name}” opens from it and needs the same unit"
    return ""


@router.post("/products/bulk-edit/apply")
def bulk_edit_apply(
    request: Request, ids: list[str] = Form([]),
    set_shelf: str = Form(""), shelf_id: str = Form("0"),
    set_unit: str = Form(""), unit_type: str = Form(""),
    set_category: str = Form(""), category: str = Form(""),
    set_subcategory: str = Form(""), subcategory: str = Form(""),
    set_restock: str = Form(""), restock: str = Form(""), back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Step 2: apply each ticked field to every selected product. Shelf
    replaces whatever shelf a product had. Unit type is a relabel only (3 Box
    stays 3, now Piece) — converting quantities is the product's Change unit
    page. A blank Category / Sub Category clears it."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    back = safe_back_url(back, "/products")
    ids = sorted({int(i) for i in ids if i.isdigit()})
    if not ids:
        return RedirectResponse(back, status_code=302)
    if not (set_shelf or set_unit or set_category or set_subcategory or set_restock):
        return RedirectResponse(url_with(back, bulk_msg="Nothing was ticked to change."), status_code=status.HTTP_302_FOUND)

    shelf = None
    if set_shelf:
        try:
            shelf = db.get(models.Shelf, int(shelf_id or 0))
        except ValueError:
            shelf = None
        if not shelf:
            return RedirectResponse(url_with(back, bulk_msg="Pick a shelf first."), status_code=status.HTTP_302_FOUND)
    new_unit = _get_or_create_unit_type(db, unit_type) if set_unit else None
    if set_unit and not new_unit:
        return RedirectResponse(url_with(back, bulk_msg="Enter a unit type first."), status_code=status.HTTP_302_FOUND)
    new_category = _get_or_create_category(db, category) if set_category else None

    products = (
        db.query(models.Product)
        .filter(models.Product.id.in_(ids), models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    changed, skipped = 0, []
    for p in products:
        changes = {}
        if set_unit and p.unit_type_id != new_unit.id:
            problem = _unit_link_problem(db, p, new_unit.id)
            if problem:
                skipped.append(f"{p.name} (unit not changed: {problem})")
            else:
                changes["unit_type"] = [p.unit_type.name if p.unit_type else None, new_unit.name]
                p.unit_type = new_unit
        if set_shelf and p.shelf_id != shelf.id:
            changes["shelf"] = [p.shelf.name if p.shelf else None, shelf.name]
            p.shelf = shelf
        if set_category and p.category_id != (new_category.id if new_category else None):
            changes["category"] = [p.category.name if p.category else None, new_category.name if new_category else None]
            p.category = new_category
        if set_subcategory:
            new_sub = _get_or_create_subcategory(db, subcategory, p.category)
            if p.subcategory_id != (new_sub.id if new_sub else None):
                changes["subcategory"] = [p.subcategory.name if p.subcategory else None, new_sub.name if new_sub else None]
                p.subcategory = new_sub
        if set_restock and p.no_restock != (restock == "no"):
            changes["restock"] = ["no" if p.no_restock else "yes", restock]
            p.no_restock = restock == "no"
        if changes:
            audit.record(
                db, user=user, request=request, action="update", entity_type="product",
                entity_id=p.id, entity_label=p.name,
                summary=f"Bulk edit “{p.name}”: " + "; ".join(
                    f"{k.replace('_', ' ')} {v[0] or '—'} → {v[1] or '—'}" for k, v in changes.items()),
                changes=changes,
            )
            changed += 1
    db.commit()
    msg = f"Updated {changed} of {len(products)} product{'s' if len(products) != 1 else ''}"
    if skipped:
        msg += ". Skipped: " + "; ".join(skipped[:5]) + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "")
    return RedirectResponse(url_with(back, bulk_msg=msg), status_code=status.HTTP_302_FOUND)


# Human labels + in/out direction for the stock-movement reasons written across
# POS (sale/refund/exchange), Purchasing (purchase/return) and manual edits.
MOVEMENT_LABELS = {
    "sale": "Sale", "refund": "Refund (returned)",
    "exchange-return": "Exchange — returned in", "exchange-sale": "Exchange — sold out",
    "purchase": "Purchase received", "purchase-return": "Purchase return",
    "adjustment": "Adjustment", "void": "Sale voided",
    "adjustment-correction": "Adjustment — correction", "revaluation": "Cost correction",
    "sale-edit-reverse": "Item correction (reversed)",
    "correction": "Double-deduction void",
    "unvoid": "Sale restored",
    "repack-in": "Opened from bulk", "repack-out": "Opened to retail",
}

# Which side of the ledger a reason ALWAYS belongs to, regardless of the
# actual qty moved — used only to still show "0" in that column for a
# zero-effect movement (e.g. a backdated sale skipped because it's already
# reflected in a Stock Count, or a cancelled purchase that net to nothing),
# so the Stock Card row still reads as "a sale happened here, it just moved
# nothing" instead of looking like an unrelated no-op. A reason genuinely
# bidirectional by nature (adjustment, stock_count, purchase-cancelled) is
# deliberately left out — there's no single side to default a zero to.
OUT_INTENT_REASONS = {"sale", "exchange-sale", "purchase-return", "purchase-edit-reverse", "unvoid", "repack-out"}
IN_INTENT_REASONS = {"refund", "exchange-return", "purchase", "void", "sale-edit-reverse", "correction", "repack-in"}


def _box_breakdown(base_amount: Decimal, factor: Decimal, unit_name: str, base_unit_name: str) -> str:
    """Format a base-unit quantity for Stock Card's converted-unit view.

    A plain division (e.g. 92 base pcs / 80 = "1.15") reads as noise once the
    product is tracked in bigger units — nobody counts stock in fractions of
    a box. Broken into whole units plus a base-unit remainder ("1 BOX 12
    Piece") it matches the "Sealed: X bags · Open container: Y Kg" pattern
    already used elsewhere for partial-unit stock.
    """
    if factor == 1:
        return qty(base_amount)
    sign = "-" if base_amount < 0 else ""
    amount = abs(base_amount)
    whole_units = int(amount // factor)
    remainder = amount - (whole_units * factor)
    parts = []
    if whole_units:
        parts.append(f"{whole_units} {unit_name}")
    if remainder or not whole_units:
        parts.append(f"{qty(remainder)} {base_unit_name}")
    return sign + " ".join(parts)


@router.get("/products/{product_id:int}/stock-card", response_class=HTMLResponse)
def stock_card(
    product_id: int, request: Request, back: str = "", unit: int = 0, base: int = 0,
    date_from: str = "", date_to: str = "", view: str = "qty",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Per-product stock ledger: every in/out movement with a running balance.

    The balance is anchored to the product's *current* on-hand total and worked
    backwards through the movements, so the newest row always shows the true
    current stock even if older movements pre-date movement tracking (e.g. a
    bulk import). The implied opening balance is shown for reconciliation.

    `unit`, when given, is one of this product's ProductUnit ids — everything
    stock-related (In/Out/Balance, the stat tiles) is shown converted into
    that unit instead of base (dividing by its factor_to_base, same math as
    ProductUnit.stock_as_this_unit), for a product sold in a bigger unit than
    it's tracked in. This never changes what's actually stored — base units
    remain the only thing written anywhere — purely a different lens on the
    same movements.
    """
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    product = db.get(models.Product, product_id)
    if not product:
        return RedirectResponse("/products", status_code=302)

    view_mode = "value" if view == "value" else "qty"

    # A product tracked in a small unit but bought and sold in a big one
    # (cement: counted in Kg, moved by the bag) reads as nonsense in base —
    # "-29,793 Kg" is a number nobody on the floor thinks in. So when no lens
    # is asked for, open in the largest unit on its ladder: the pack the shop
    # actually counts. `base=1` is how the base pill asks for base explicitly,
    # since "no unit given" no longer means base.
    # A whole item whose Open/Retail item shares its base unit (rivets: Piece
    # on both, the box is the pack) is only ever counted by the pack — loose
    # pieces live on the Open/Retail item — so it has no base lens at all:
    # the pill is hidden and base=1 ignored. When the base units differ (J38
    # counted in Box, sold loose by the Kg), the base already IS the pack.
    container_counterpart = (
        db.query(models.Product)
        .filter(models.Product.replenish_from_id == product.id, models.Product.is_active.is_(True))
        .first()
    )
    pack_only = bool(container_counterpart and product.units
                     and container_counterpart.unit_type_id == product.unit_type_id)
    base_is_pack = bool(container_counterpart and not pack_only)
    if pack_only:
        base = 0
    if not unit and not base and product.units and not base_is_pack:
        default_unit = max(product.units, key=lambda u: Decimal(str(u.factor_to_base or 0)))
        if Decimal(str(default_unit.factor_to_base or 0)) > 1:
            unit = default_unit.id
    view_unit = next((u for u in product.units if u.id == unit), None) if unit else None
    view_factor = Decimal(str(view_unit.factor_to_base)) if view_unit and view_unit.factor_to_base else Decimal("1")
    view_unit_name = view_unit.name if view_unit else (product.unit_type.name if product.unit_type else "base unit")
    base_unit_name = product.unit_type.name if product.unit_type else "unit"

    def _parse_range_date(s):
        try:
            return date.fromisoformat((s or "").strip()) if s else None
        except ValueError:
            return None
    range_from = _parse_range_date(date_from)
    range_to = _parse_range_date(date_to)

    # This exact Stock Card view — unit, date range, and wherever it was
    # itself opened from — so a sale opened from here (or the "back" link
    # from a linked record) returns to this same filtered view instead of
    # dumping the range back to "all time".
    self_url = f"/products/{product_id}/stock-card"
    self_qs = []
    if unit:
        self_qs.append(f"unit={unit}")
    elif base:
        self_qs.append("base=1")
    if view_mode == "value":
        self_qs.append("view=value")
    if range_from:
        self_qs.append(f"date_from={range_from.isoformat()}")
    if range_to:
        self_qs.append(f"date_to={range_to.isoformat()}")
    if back:
        self_qs.append(f"back={quote(back)}")
    if self_qs:
        self_url += "?" + "&".join(self_qs)

    movements = (
        db.query(models.StockMovement)
        .filter(models.StockMovement.product_id == product_id)
        .order_by(models.StockMovement.created_at.asc(), models.StockMovement.id.asc())
        .all()
    )

    current_total = Decimal(str(product.total_qty or 0))
    total_delta = sum((Decimal(str(m.qty_base or 0)) for m in movements), Decimal("0"))
    opening = current_total - total_delta

    # If some OTHER product is set up as this one's open/retail counterpart
    # (its replenish_from_id points back here — see _replenish_from_source),
    # a leftover that isn't a whole pack (e.g. 5 boxes + 29 loose pcs) can be
    # moved over there with the "Move to open container" action below, so
    # this product's own on-hand always reads as a clean pack count — the
    # number the user actually checks before reordering.
    container_pack_factor = (
        max((Decimal(str(u.factor_to_base or 0)) for u in product.units), default=Decimal("0"))
        if container_counterpart else Decimal("0")
    )
    container_remainder = (
        current_total - (current_total // container_pack_factor) * container_pack_factor
        if container_pack_factor > 0 else Decimal("0")
    )

    # Same anchor-and-work-backwards idea as the qty balance above, but in
    # pesos: each movement's own `value` is its valuation at the time (COGS
    # for a sale, cost received for a purchase, etc.), already computed
    # wherever the movement was created — so it's summed as-is rather than
    # recomputed here. A handful of old "correction" movements (double-
    # deduction voids) never carried a cost and count as ₱0, a known,
    # accepted gap same as the qty side's implied-opening approximation.
    current_value = current_total * Decimal(str(product.cost_price or 0))
    total_value_delta = sum((Decimal(str(m.value)) if m.value is not None else Decimal("0") for m in movements), Decimal("0"))
    opening_value = current_value - total_value_delta

    # What each sale-driven movement actually sold for. A StockMovement only
    # ever carries cost, never price — the price lives on the sale's own line,
    # so it's looked up here by the invoice # the movement already carries in
    # `ref`. Read from the sale rather than the product's current
    # selling_price on purpose: a row then shows what was really charged that
    # day, even after the item is re-priced later. Movements written before
    # `ref` was populated have nothing to match on and simply show no price.
    priced_by_ref = {}
    sale_id_by_ref = {}
    for line, sale in (
        db.query(models.SaleLine, models.Sale)
        .join(models.Sale, models.SaleLine.sale_id == models.Sale.id)
        .filter(models.SaleLine.product_id == product_id)
        .all()
    ):
        key = f"{sale.receipt_type}{sale.invoice_no}" if sale.receipt_type else sale.invoice_no
        priced_by_ref.setdefault(key, []).append(line)
        sale_id_by_ref[key] = sale.id

    # Invoice/PO # is clickable when it resolves to a real record — a sale
    # (any sale-driven reason shares the same ref/display-invoice, already
    # collected above), a purchase, or a stock count. Scoped to just the
    # refs these movements actually carry, not a store-wide scan.
    purchase_reasons = {"purchase", "purchase-return", "purchase-cancelled", "purchase-edit-reverse"}
    purchase_refs = {m.ref for m in movements if m.ref and m.reason in purchase_reasons}
    purchase_id_by_ref = dict(
        db.query(models.Purchase.ref_no, models.Purchase.id)
        .filter(models.Purchase.ref_no.in_(purchase_refs))
        .all()
    ) if purchase_refs else {}
    count_refs = {m.ref for m in movements if m.ref and m.reason == "stock_count"}
    count_id_by_ref = dict(
        db.query(models.StockCount.ref_no, models.StockCount.id)
        .filter(models.StockCount.ref_no.in_(count_refs))
        .all()
    ) if count_refs else {}

    def _sold_line(movement, delta):
        """The sale line behind this movement, or None. An exchange can put
        the sold and the returned side of the same product on one invoice, so
        where there's more than one candidate, pick the side whose direction
        matches this movement (out = the sold line, in = the returned one)."""
        lines = priced_by_ref.get(movement.ref or "")
        if not lines:
            return None
        if len(lines) > 1:
            want_sold = delta < 0
            match = next(
                (ln for ln in lines if (Decimal(str(ln.qty or 0)) > 0) == want_sold), None
            )
            if match:
                return match
        return lines[0]

    running = opening
    running_value = opening_value
    total_in = total_out = Decimal("0")
    total_value_in = total_value_out = Decimal("0")
    rows = []
    for m in movements:
        delta = Decimal(str(m.qty_base or 0))
        running += delta
        if delta >= 0:
            total_in += delta
        else:
            total_out += -delta
        value_delta = Decimal(str(m.value)) if m.value is not None else Decimal("0")
        running_value += value_delta
        if value_delta >= 0:
            total_value_in += value_delta
        else:
            total_value_out += -value_delta
        sold = _sold_line(m, delta)
        factor = Decimal(str(sold.unit_factor or 1)) if sold else Decimal("1")

        # Cost and price have to be read in the SAME unit or the row lies.
        # A movement's own unit_cost is always per base unit (e.g. per Kg),
        # so on a sale rung up per bag it would sit beside a per-bag selling
        # price and imply a huge margin when the real per-bag cost is 20x
        # what's shown. Scale the cost by the sold unit's factor so both
        # columns read per bag. SaleLine.unit_cost is the cost frozen at the
        # moment of sale — the same figure COGS uses — so it wins over the
        # movement's when present.
        movement_cost = Decimal(str(m.unit_cost)) if m.unit_cost is not None else None
        if sold:
            base_cost = Decimal(str(sold.unit_cost or 0))
            if base_cost <= 0 and movement_cost is not None:
                base_cost = movement_cost
            unit_cost_shown = base_cost * factor if base_cost > 0 else None
        else:
            unit_cost_shown = movement_cost

        if m.reason in purchase_reasons:
            ref_link = f"/purchases/{purchase_id_by_ref[m.ref]}?back={quote(self_url)}" if m.ref in purchase_id_by_ref else None
        elif m.reason == "stock_count":
            ref_link = f"/stock-count/{count_id_by_ref[m.ref]}?back={quote(self_url)}" if m.ref in count_id_by_ref else None
        elif m.inventory_adjustment_id:
            ref_link = f"/inventory-adjustments/{m.inventory_adjustment_id}?back={quote(self_url)}"
        elif m.ref in sale_id_by_ref:
            ref_link = f"/pos/receipt/{sale_id_by_ref[m.ref]}?from=stock_card&back={quote(self_url)}"
        else:
            ref_link = None

        if delta > 0:
            in_qty_raw, out_qty_raw = delta, None
        elif delta < 0:
            in_qty_raw, out_qty_raw = None, -delta
        elif m.reason in OUT_INTENT_REASONS:
            in_qty_raw, out_qty_raw = None, Decimal("0")
        elif m.reason in IN_INTENT_REASONS:
            in_qty_raw, out_qty_raw = Decimal("0"), None
        else:
            in_qty_raw, out_qty_raw = None, None
        in_qty = in_qty_raw / view_factor if in_qty_raw is not None else None
        out_qty = out_qty_raw / view_factor if out_qty_raw is not None else None
        in_qty_disp = _box_breakdown(in_qty_raw, view_factor, view_unit_name, base_unit_name) if in_qty_raw is not None else None
        out_qty_disp = _box_breakdown(out_qty_raw, view_factor, view_unit_name, base_unit_name) if out_qty_raw is not None else None

        if value_delta > 0:
            value_in, value_out = value_delta, None
        elif value_delta < 0:
            value_in, value_out = None, -value_delta
        elif m.reason in OUT_INTENT_REASONS:
            value_in, value_out = None, Decimal("0")
        elif m.reason in IN_INTENT_REASONS:
            value_in, value_out = Decimal("0"), None
        else:
            value_in, value_out = None, None

        rows.append({
            "movement": m,
            "label": MOVEMENT_LABELS.get(m.reason, (m.reason or "").replace("-", " ").title()),
            "in_qty": in_qty,
            "out_qty": out_qty,
            "in_qty_raw": in_qty_raw,
            "out_qty_raw": out_qty_raw,
            "in_qty_disp": in_qty_disp,
            "out_qty_disp": out_qty_disp,
            "balance": running / view_factor,
            "balance_raw": running,
            "balance_disp": _box_breakdown(running, view_factor, view_unit_name, base_unit_name),
            "value_in": value_in,
            "value_out": value_out,
            "balance_value": running_value,
            "unit_cost": unit_cost_shown,
            "sold_price": Decimal(str(sold.unit_price or 0)) if sold else None,
            # Labels both money columns. Only worth showing when it isn't the
            # base unit the qty columns are counted in — otherwise
            # "₱260.00 / Unit" is just noise.
            "sold_unit": (
                sold.unit_name if sold and sold.unit_name and factor != 1 else None
            ),
            "ref_link": ref_link,
        })
    # Date range is a display filter, not a recompute: `rows` above already
    # carries the true running balance worked out from the full history, so
    # narrowing to a range only ever hides rows — it never has to touch the
    # balance math. The range's own "opening" is just whatever balance sat
    # right before its first visible row (the true opening if the range
    # reaches back to the very first movement).
    range_opening_raw = opening
    range_value_opening = opening_value
    range_in = range_out = Decimal("0")
    range_in_raw = range_out_raw = Decimal("0")
    range_value_in = range_value_out = Decimal("0")
    if range_from or range_to:
        visible = []
        for r in rows:  # still oldest-first here, before the display reverse
            d = r["movement"].created_at.date() if r["movement"].created_at else None
            in_range = d is not None and (range_from is None or d >= range_from) and (range_to is None or d <= range_to)
            if in_range:
                visible.append(r)
                if r["in_qty"]:
                    range_in += r["in_qty"]
                    range_in_raw += r["in_qty_raw"]
                if r["out_qty"]:
                    range_out += r["out_qty"]
                    range_out_raw += r["out_qty_raw"]
                if r["value_in"]:
                    range_value_in += r["value_in"]
                if r["value_out"]:
                    range_value_out += r["value_out"]
            elif not visible:
                range_opening_raw = r["balance_raw"]
                range_value_opening = r["balance_value"]
        rows = visible
    else:
        range_in, range_out = total_in / view_factor, total_out / view_factor
        range_in_raw, range_out_raw = total_in, total_out
        range_value_in, range_value_out = total_value_in, total_value_out
    range_opening = range_opening_raw / view_factor

    rows.reverse()  # newest first for display

    return templates.TemplateResponse(
        "products/stock_card.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "product": product, "rows": rows, "opening": opening / view_factor,
            "current_total": current_total / view_factor,
            "total_in": total_in / view_factor, "total_out": total_out / view_factor,
            "range_opening": range_opening, "range_in": range_in, "range_out": range_out,
            "current_total_disp": _box_breakdown(current_total, view_factor, view_unit_name, base_unit_name),
            "range_opening_disp": _box_breakdown(range_opening_raw, view_factor, view_unit_name, base_unit_name),
            "range_in_disp": _box_breakdown(range_in_raw, view_factor, view_unit_name, base_unit_name),
            "range_out_disp": _box_breakdown(range_out_raw, view_factor, view_unit_name, base_unit_name),
            "current_value": current_value,
            "opening_value": opening_value, "range_value_opening": range_value_opening,
            "range_value_in": range_value_in, "range_value_out": range_value_out,
            "count": len(movements), "range_count": len(rows),
            "date_from": range_from.isoformat() if range_from else "",
            "date_to": range_to.isoformat() if range_to else "",
            "back": safe_back_url(back, "/products"),
            "view_unit_id": unit, "view_unit_name": view_unit_name, "pack_only": pack_only,
            "loose_kg": _is_loose_kg(product),
            # Whole item opened into another unit: part-packs read "3 forward 4 ELF".
            "open_split": product.open_split,
            "view_mode": view_mode,
            "self_url": self_url,
            "base_unit_name": base_unit_name,
            "container_counterpart": container_counterpart,
            "container_remainder": container_remainder,
        },
    )


@router.post("/products/{product_id:int}/move-to-open-container")
def move_to_open_container(
    product_id: int, request: Request, back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Move a sealed product's leftover, less-than-a-whole-pack stock over to
    its linked open/retail counterpart (the product whose replenish_from_id
    points back here — see pos._replenish_from_source, which already does
    this same repack in the opposite direction to auto-open a pack when the
    retail item runs low). Purely an inventory reclassification — the same
    "repack-out"/"repack-in" reasons already used there never post to the
    ledger (accounting.py only ever keys journal entries off sale, purchase,
    expense, bank_transaction, reversal and settlement source types), so this
    has no effect on COGS, VAT, or any other accounting figure. It only makes
    the sealed product's on-hand read as a clean pack count."""
    from .pos import _add_stock, _deduct_stock

    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    product = db.get(models.Product, product_id)
    if not product:
        return RedirectResponse("/products", status_code=302)

    redirect_to = safe_back_url(back, f"/products/{product_id}/stock-card")
    counterpart = (
        db.query(models.Product)
        .filter(models.Product.replenish_from_id == product.id, models.Product.is_active.is_(True))
        .first()
    )
    pack_factor = max((Decimal(str(u.factor_to_base or 0)) for u in product.units), default=Decimal("0"))
    if not counterpart or pack_factor <= 0:
        return RedirectResponse(redirect_to, status_code=status.HTTP_302_FOUND)

    total = Decimal(str(product.total_qty or 0))
    remainder = total - (total // pack_factor) * pack_factor
    if remainder <= 0:
        return RedirectResponse(redirect_to, status_code=status.HTTP_302_FOUND)

    counterpart_value_before = Decimal(str(counterpart.total_qty or 0)) * Decimal(str(counterpart.cost_price or 0))
    _deduct_stock(product, remainder)
    _add_stock(counterpart, remainder)
    cost = Decimal(str(product.cost_price or 0))
    db.add(models.StockMovement(
        product_id=product.id, qty_base=-remainder, reason="repack-out",
        unit_cost=cost, value=-remainder * cost,
        note=f"Moved loose stock to {counterpart.name}",
    ))
    db.add(models.StockMovement(
        product_id=counterpart.id, qty_base=remainder, reason="repack-in",
        unit_cost=cost, value=remainder * cost,
        note=f"Received loose stock from {product.name}",
    ))
    counterpart.cost_price = product.cost_price  # keep the open item's cost in step with its source
    from . import stock_books
    stock_books.book_cost_variance(
        db, counterpart, value_before=counterpart_value_before, value_added=remainder * cost,
        ref=None, note=f"Cost reset by loose stock from {product.name}"[:255], entered_by_id=user.id,
    )
    audit.record(
        db, user=user, request=request, action="adjust_stock", entity_type="product", entity_id=product.id,
        entity_label=product.name,
        summary=f"Moved {qty(remainder)} loose {product.unit_type.name if product.unit_type else 'unit'} from “{product.name}” to “{counterpart.name}”",
        changes={"moved_to_open_container": [str(counterpart.name), str(remainder)]},
    )
    db.commit()
    return RedirectResponse(redirect_to, status_code=status.HTTP_302_FOUND)


@router.get("/products/{product_id:int}/history")
def product_history(product_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Cost and selling-price over time, for the Dashboard's per-item tracking
    chart. Built from two real sources, not a dedicated price-log table:

      cost  — PurchaseLine.new_cost at each confirmed delivery (the actual
              moment a product's cost changes), plus any manual cost_price
              edit found in the Activity Log (a cost can also be corrected by
              hand, not only by receiving stock).
      price — the Activity Log's before/after on selling_price, since a price
              only ever changes through an admin edit — there's no separate
              event source for it the way purchases are for cost.

    Both series end with today's live value as the last point, so the line
    always reaches "now" even if the last recorded change was a while ago.
    The Activity Log only goes back to when it was built, so a product's
    history here effectively starts from then for anything not tied to a
    purchase.
    """
    if not user:
        return {"found": False}
    if not is_staff(user):
        return {"found": False}
    product = db.get(models.Product, product_id)
    if not product or not product.is_active:
        return {"found": False}

    today = date.today()
    now = datetime.now()
    # points[key] = {date, ts, value, label, old}. Keyed by a unique event id
    # (not by date) so multiple changes on the same day each keep their own
    # point instead of the later one overwriting the earlier one. `ts` (full
    # timestamp) drives ordering and the chart's x-position so same-day points
    # don't collapse onto each other; `date` is just the display label.
    # `old` (when known — a purchase line's old_cost, or an audit diff's
    # before-value) is what carried this series before this specific point,
    # so a single recorded change can still be seeded with an earlier
    # baseline instead of showing as a lone dot.
    cost_points = {}
    price_points = {}

    # ---- cost: confirmed purchases -----------------------------------------
    purchase_rows = (
        db.query(models.PurchaseLine, models.Purchase)
        .join(models.Purchase, models.PurchaseLine.purchase_id == models.Purchase.id)
        .filter(
            models.PurchaseLine.product_id == product_id,
            models.Purchase.txn_type == "receive",
            models.Purchase.status.in_(("confirmed", "paid")),
            models.Purchase.confirmed_at.isnot(None),
        )
        .order_by(models.Purchase.confirmed_at)
        .all()
    )
    for line, purchase in purchase_rows:
        cost_points[f"purchase-{line.id}"] = {
            "date": purchase.confirmed_at.date().isoformat(), "ts": purchase.confirmed_at.isoformat(),
            "value": float(line.new_cost or 0), "label": f"Received via {purchase.ref_no}",
            "old": float(line.old_cost or 0),
        }

    # ---- cost + price: manual edits, from the Activity Log ----------------
    audit_rows = (
        db.query(models.AuditLog)
        .filter(models.AuditLog.entity_type == "product", models.AuditLog.entity_id == product_id,
                models.AuditLog.action.in_(("create", "update")))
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
        d = row.created_at.date().isoformat()
        ts = row.created_at.isoformat()
        if "cost_price" in changes:
            try:
                old, new = changes["cost_price"]
                cost_points[f"audit-{row.id}-cost"] = {"date": d, "ts": ts, "value": float(new), "label": "Manual cost edit",
                                                         "old": float(old) if old not in (None, "") else None}
            except (TypeError, ValueError):
                pass
        if "selling_price" in changes:
            try:
                old, new = changes["selling_price"]
                price_points[f"audit-{row.id}-price"] = {"date": d, "ts": ts, "value": float(new), "label": "Manual price edit",
                                                           "old": float(old) if old not in (None, "") else None}
            except (TypeError, ValueError):
                pass

    def _finalize(points: dict, current_value: float, current_label: str) -> list:
        series = sorted(points.values(), key=lambda p: p["ts"])
        # A single change is still real movement — seed a baseline at the
        # product's creation date using that change's "before" value, so it
        # draws as a slope ("was X since added, changed to Y on this date")
        # instead of one disconnected dot. Only when that's actually earlier
        # than anything already in the series.
        if series and series[0].get("old") is not None and product.created_at:
            if product.created_at < datetime.fromisoformat(series[0]["ts"]):
                series.insert(0, {
                    "date": product.created_at.date().isoformat(), "ts": product.created_at.isoformat(),
                    "value": series[0]["old"], "label": "Since product was added",
                })
        today_iso = today.isoformat()
        if not series or series[-1]["date"] != today_iso:
            series.append({"date": today_iso, "ts": now.isoformat(), "value": current_value, "label": current_label})
        return [{"date": p["date"], "ts": p["ts"], "value": p["value"], "label": p["label"]} for p in series]

    cost_series = _finalize(cost_points, float(product.cost_price or 0), "Current cost")
    price_series = _finalize(price_points, float(product.selling_price or 0), "Current price")

    return {
        "found": True,
        "product": {"id": product.id, "name": product.name, "cost_price": float(product.cost_price or 0),
                     "selling_price": float(product.selling_price or 0)},
        "cost_series": cost_series,
        "price_series": price_series,
    }


# --------------------------------------------------------------------------- #
# Bulk import (Excel / CSV)
# --------------------------------------------------------------------------- #
def _parse_bool(value: str) -> bool:
    return str(value or "").strip().lower() in {"1", "y", "yes", "true", "vat", "x", "✓", "oui"}


def _parse_upload(filename: str, contents: bytes, header_map=None, fields=None,
                   required_field="name", required_label="Product Name",
                   keep_extra_columns=False):
    """Return (rows, error). rows is a list of dicts keyed by `fields`
    (defaults to the products FIELDS list; the Units & Conversions import
    passes HEADER_MAP_UNITS/FIELDS_UNITS instead).

    keep_extra_columns=True additionally puts every column the header_map
    doesn't recognise into record["_extra"] as {header label: value}. The
    stock-count sheet needs this: its per-unit columns are named after each
    product's own units (Sack, Elf Load, ...), so they can't be known ahead
    of time the way a fixed header map requires."""
    header_map = header_map if header_map is not None else HEADER_MAP
    fields = fields if fields is not None else FIELDS
    name = (filename or "").lower()
    try:
        if name.endswith(".csv"):
            text = contents.decode("utf-8-sig", errors="replace")
            table = list(csv.reader(io.StringIO(text)))
        elif name.endswith(".xlsx") or name.endswith(".xlsm"):
            wb = openpyxl.load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
            ws = wb.active
            table = [list(row) for row in ws.iter_rows(values_only=True)]
        else:
            return None, "Unsupported file type. Please upload a .xlsx or .csv file."
    except Exception as exc:  # noqa: BLE001
        return None, f"Could not read the file: {exc}"

    if not table:
        return None, "The file appears to be empty."

    header = table[0]
    idx = {}
    extra_idx = {}
    for i, cell in enumerate(header):
        label = str(cell or "").strip()
        key = label.lower()
        if key in header_map:
            idx[header_map[key]] = i
        elif keep_extra_columns and label:
            extra_idx[label] = i
    if required_field not in idx:
        return None, (
            f"Missing a '{required_label}' column. Download the template to see the "
            "expected format."
        )

    def cell(raw, field):
        i = idx.get(field)
        if i is None or i >= len(raw):
            return ""
        val = raw[i]
        return "" if val is None else str(val).strip()

    rows = []
    for raw in table[1:]:
        if not raw:
            continue
        record = {f: cell(raw, f) for f in fields}
        extra = {}
        if keep_extra_columns:
            for label, i in extra_idx.items():
                val = raw[i] if i < len(raw) else None
                extra[label] = "" if val is None else str(val).strip()
        if not any(record[f] for f in fields) and not any(extra.values()):  # skip blank rows
            continue
        if keep_extra_columns:
            record["_extra"] = extra
        # Shelf is the one column where "not in the file at all" has to stay
        # distinguishable from "in the file but blank": a re-import of an
        # updated price/stock list has no reason to mention shelves, and must
        # not silently wipe every shelf assignment the shop already made.
        # None = column absent (leave the product's shelf alone);
        # ""   = column present but blank for this row (clear it, on purpose).
        if "shelf" in fields and "shelf" not in idx:
            record["shelf"] = None
        rows.append(record)
    return rows, None


def _classify_import_rows(db: Session, numbered_rows, allow_create: bool = True):
    """Read-only pass over (line_no, record) pairs: figure out whether each
    row would create a new product, update an existing one (matched by
    name), or hit a barcode already used by a different product — without
    writing anything to the database. This is what the duplicate-review
    screen is built from, and it's re-run at confirm time against the
    then-current data in case anything changed in between.

    allow_create=False (a manager importing) turns every would-be new
    product into a 'conflict' row: only an admin can add products, so a
    manager's import can update existing ones but never adds new ones."""
    classified = []
    for line_no, record in numbered_rows:
        name = (record["name"] or "").strip()
        if not name:
            classified.append({"line_no": line_no, "name": name, "record": record, "action": "blank"})
            continue
        existing = (
            db.query(models.Product)
            .filter(func.lower(models.Product.name) == name.lower())
            .filter(models.Product.is_active.is_(True))
            .first()
        )
        barcode = (record["barcode"] or "").strip()
        conflict = (
            db.query(models.Product)
            .filter(models.Product.barcode == barcode)
            .filter(models.Product.id != (existing.id if existing else 0))
            .first()
        ) if barcode else None
        if conflict:
            classified.append({
                "line_no": line_no, "name": name, "record": record, "action": "conflict",
                "message": f"Barcode “{barcode}” is already assigned to “{conflict.name}”.",
            })
        elif existing:
            classified.append({"line_no": line_no, "name": name, "record": record, "action": "update", "existing": existing})
        elif not allow_create:
            classified.append({
                "line_no": line_no, "name": name, "record": record, "action": "conflict",
                "message": "Not in Inventory — only an admin can add new products.",
            })
        else:
            classified.append({"line_no": line_no, "name": name, "record": record, "action": "create"})
    return classified


def _apply_import_row(db: Session, file_label: str, record: dict, existing):
    """Create or update one product from a parsed import row. Returns
    ('created' | 'updated', None) on success, or (None, error_message) on
    failure. Caller wraps this in its own SAVEPOINT."""
    name = record["name"].strip()
    product = existing or models.Product()
    barcode = (record["barcode"] or "").strip()
    if barcode:
        conflict = (
            db.query(models.Product)
            .filter(models.Product.barcode == barcode)
            .filter(models.Product.id != (product.id or 0))
            .first()
        )
        if conflict:
            return None, f"Barcode “{barcode}” is already assigned to “{conflict.name}”."
    old_total = Decimal(str(product.total_qty or 0)) if existing else Decimal("0")
    product.name = name
    product.barcode = barcode or None
    product.category = _get_or_create_category(db, record["category"])
    product.subcategory = _get_or_create_subcategory(db, record["subcategory"], product.category)
    product.unit_type = _get_or_create_unit_type(db, record["unit_type"])
    # None means the uploaded file had no Shelf column at all, so it isn't
    # saying anything about shelves — keep whatever this product already has.
    if record.get("shelf") is not None:
        product.shelf = _get_or_create_shelf(db, record["shelf"])
    product.cost_price = _to_decimal(record["cost"])
    product.selling_price = _to_decimal(record["selling"])
    product.beginning_stock = _to_decimal(record["beginning"])
    product.stock_qty = _to_decimal(record["stocks"])
    product.is_vat = _parse_bool(record["vat"])
    if existing:
        # A re-import can silently move an existing product's stock with no
        # trace otherwise — record it the same way a manual edit would, so
        # it still shows up on the Stock Card and in Inventory Adjustments/P&L.
        delta = Decimal(str(product.total_qty or 0)) - old_total
        if delta != 0:
            unit_cost = Decimal(str(product.cost_price or 0))
            # A data load, not a shrinkage/gain: kept off the P&L and booked
            # to Inventory Corrections by Reconcile Sales' catch-up.
            db.add(models.StockMovement(
                product_id=product.id, qty_base=delta, reason="adjustment-correction",
                ref="bulk import", unit_cost=unit_cost, value=(delta * unit_cost).quantize(Decimal("0.01")),
                note=f"Bulk import: {file_label}",
            ))
        return "updated", None
    db.add(product)
    return "created", None


def _run_import(db: Session, user, request, filename: str, classified, skip_line_nos=frozenset()):
    """Apply a classified row set. 'blank' rows are counted as skipped,
    'conflict' rows always become errors, and any row whose line_no is in
    skip_line_nos (an unchecked duplicate on the review screen) is skipped
    without being touched."""
    created = updated = skipped = 0
    errors = []
    for item in classified:
        line_no, name, action = item["line_no"], item["name"], item["action"]
        if action == "blank":
            skipped += 1
            continue
        if action == "conflict":
            errors.append({"row": line_no, "name": name, "message": item["message"]})
            continue
        if line_no in skip_line_nos:
            skipped += 1
            continue
        savepoint = db.begin_nested()
        try:
            status, err = _apply_import_row(db, filename, item["record"], item.get("existing"))
            if err:
                errors.append({"row": line_no, "name": name, "message": err})
                savepoint.rollback()
                continue
            if status == "created":
                created += 1
            else:
                updated += 1
            savepoint.commit()
        except Exception as exc:  # noqa: BLE001
            savepoint.rollback()
            errors.append({"row": line_no, "name": name, "message": str(exc)})
    if created or updated:
        audit.record(
            db, user=user, request=request, action="update", entity_type="product",
            entity_label=filename,
            summary=f"Bulk import from “{filename}”: {created} created, {updated} updated, {skipped} skipped",
        )
        # Book the import's stock changes (Inventory Corrections). Never
        # blocks the import — Reconcile Sales offers a catch-up if it fails.
        from . import accounting
        from .inventory_adjustments import book_unbooked_stock_movements
        db.flush()
        try:
            with db.begin_nested():
                book_unbooked_stock_movements(db, entered_by_id=user.id if user else None)
        except accounting.PostingError:
            pass
    db.commit()
    return {
        "created": created, "updated": updated, "skipped": skipped,
        "errors": errors, "total": len(classified), "filename": filename,
    }


@router.get("/products/import", response_class=HTMLResponse)
def import_form(request: Request, user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    return templates.TemplateResponse(
        "products/import.html",
        {"request": request, "app_name": request.app.title, "user": user, "result": None},
    )


@router.post("/products/import", response_class=HTMLResponse)
def import_upload(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    contents = file.file.read()
    rows, error = _parse_upload(file.filename, contents)

    if error:
        return templates.TemplateResponse(
            "products/import.html",
            {"request": request, "app_name": request.app.title, "user": user, "result": {"error": error}},
        )

    classified = _classify_import_rows(db, list(enumerate(rows, start=2)), allow_create=is_admin(user))  # row 2 = first data row
    # Anything that would add a new product or overwrite an existing one is
    # shown first and applied only on Apply Import — new products get a
    # last "are you sure" there, never created straight off the upload.
    needs_review = any(r["action"] in ("update", "create") for r in classified)

    if not needs_review:
        # Nothing to create or update (blank/conflict rows only) — just report it.
        result = _run_import(db, user, request, file.filename, classified)
        return templates.TemplateResponse(
            "products/import.html",
            {"request": request, "app_name": request.app.title, "user": user, "result": result},
        )

    # New products to confirm and/or rows matching an existing product by
    # name — stop and let the admin check them first. Nothing has been
    # written to the database yet; the parsed rows ride along as hidden JSON
    # so Confirm doesn't need the file re-uploaded.
    payload = [{"line_no": r["line_no"], "record": r["record"]} for r in classified if r["action"] in ("create", "update")]
    return templates.TemplateResponse(
        "products/import_preview.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "filename": file.filename,
            "rows_json": json.dumps(payload),
            "new_rows": [r for r in classified if r["action"] == "create"],
            "update_rows": [r for r in classified if r["action"] == "update"],
            "conflict_rows": [r for r in classified if r["action"] == "conflict"],
            "blank_count": sum(1 for r in classified if r["action"] == "blank"),
        },
    )


@router.post("/products/import/confirm", response_class=HTMLResponse)
async def import_confirm(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    form = await request.form()

    # Which rows to apply is keyed by dynamic apply_<line_no> field names, so
    # this can't be fixed Form(...) params — the actual row-by-row import
    # (the blocking part, and the slowest route in the app for a big file)
    # runs off the event loop via run_in_threadpool instead.
    def _do():
        filename = form.get("filename") or "import"
        try:
            payload = json.loads(form.get("rows_json") or "[]")
        except ValueError:
            payload = []

        numbered_rows = [(int(item["line_no"]), item["record"]) for item in payload]
        # Re-classify against the *current* data rather than trusting the preview
        # snapshot — something could have changed (or another admin could have
        # imported) in the time between rendering the review screen and this submit.
        classified = _classify_import_rows(db, numbered_rows, allow_create=is_admin(user))

        skip_line_nos = {
            item["line_no"] for item in classified
            if item["action"] == "update" and form.get(f"apply_{item['line_no']}") is None
        }
        result = _run_import(db, user, request, filename, classified, skip_line_nos=skip_line_nos)
        return templates.TemplateResponse(
            "products/import.html",
            {"request": request, "app_name": request.app.title, "user": user, "result": result},
        )

    return await run_in_threadpool(_do)


@router.get("/products/import/template")
def download_template(user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Products"
    ws.append(TEMPLATE_HEADERS)

    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill

    # Example rows (delete these before importing your real data).
    # The second row deliberately leaves "Cost of Sales" and "Barcode" blank:
    # cost is optional and gets filled in automatically when you receive stock
    # in Purchasing, and barcode is optional too — scan it in with a barcode
    # scanner (it types like a keyboard) or leave it blank if the item has none.
    ws.append(["4800000000017", "Portland Cement 40kg", "Cement", "Bag Cement", "Bag", "Shelf 1", 220, 260, 10, 5])
    ws.append([None, "Common Wire Nail #4", "Fasteners", "Nails", "Kg", "Shelf 2", None, 95, 25.5, 0])

    widths = [18, 26, 16, 16, 12, 14, 14, 14, 24, 12]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="product_import_template.xlsx"'},
    )


# --------------------------------------------------------------------------- #
# Bulk import (Excel / CSV) — Units & Conversions
# --------------------------------------------------------------------------- #
def _classify_unit_import_rows(db: Session, numbered_rows):
    """Group parsed rows by Product Name (case-insensitive) and look each one
    up now, so the confirm screen can show which products weren't found
    without touching the database."""
    groups = {}
    order = []
    for line_no, record in numbered_rows:
        pname = (record["product"] or "").strip()
        uname = (record["unit_name"] or "").strip()
        if not pname or not uname:
            continue
        key = pname.lower()
        if key not in groups:
            product = (
                db.query(models.Product)
                .filter(func.lower(models.Product.name) == key)
                .filter(models.Product.is_active.is_(True))
                .first()
            )
            groups[key] = {"name": pname, "product": product, "rows": [], "line_nos": []}
            order.append(key)
        fac = _to_decimal(record["factor"], "1")
        if fac <= 0:
            fac = Decimal("1")
        groups[key]["rows"].append({
            "name": uname,
            "relative_factor": fac,
            "price": _to_decimal(record["price"]),
            "relative_to": (record["relative_to"] or "").strip() or None,
            "markup_pct": _to_decimal(record["markup_pct"]),
            "margin_pct": _to_decimal(record["margin_pct"]),
        })
        groups[key]["line_nos"].append(line_no)
    return [groups[k] for k in order]


def _run_unit_import(db: Session, user, request, filename: str, groups):
    """Apply each product's full ladder in its own SAVEPOINT — a bad row for
    one product shouldn't block the rest of the file."""
    updated = 0
    errors = []
    for g in groups:
        if not g["product"]:
            errors.append({
                "row": g["line_nos"][0], "name": g["name"],
                "message": f"No active product named “{g['name']}” — add it first via the Products import or the Add Product form.",
            })
            continue
        savepoint = db.begin_nested()
        try:
            _apply_unit_rows(g["product"], db, g["rows"])
            savepoint.commit()
            updated += 1
        except Exception as exc:  # noqa: BLE001
            savepoint.rollback()
            errors.append({"row": g["line_nos"][0], "name": g["name"], "message": str(exc)})
    if updated:
        audit.record(
            db, user=user, request=request, action="update", entity_type="product",
            entity_label=filename,
            summary=f"Bulk unit-conversion import from “{filename}”: {updated} product(s) updated, {len(errors)} skipped",
        )
    db.commit()
    return {
        "created": 0, "updated": updated, "skipped": 0,
        "errors": errors, "total": len(groups), "filename": filename,
    }


@router.get("/products/import/units", response_class=HTMLResponse)
def import_units_form(request: Request, user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)
    return templates.TemplateResponse(
        "products/import_units.html",
        {"request": request, "app_name": request.app.title, "user": user, "result": None},
    )


@router.post("/products/import/units", response_class=HTMLResponse)
def import_units_upload(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    contents = file.file.read()
    rows, error = _parse_upload(
        file.filename, contents,
        header_map=HEADER_MAP_UNITS, fields=FIELDS_UNITS,
        required_field="product", required_label="Product Name",
    )
    if error:
        return templates.TemplateResponse(
            "products/import_units.html",
            {"request": request, "app_name": request.app.title, "user": user, "result": {"error": error}},
        )

    groups = _classify_unit_import_rows(db, list(enumerate(rows, start=2)))
    result = _run_unit_import(db, user, request, file.filename, groups)
    return templates.TemplateResponse(
        "products/import_units.html",
        {"request": request, "app_name": request.app.title, "user": user, "result": result},
    )


@router.get("/products/import/units/template")
def download_units_template(user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/products", status_code=302)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Units"
    ws.append(TEMPLATE_HEADERS_UNITS)

    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill

    # Example: a product whose base unit is "Kg" also sells by the Sack (25kg)
    # and by the Elf Load, which is defined relative to Sack rather than base.
    ws.append(["GRAVEL", "Sack", 25, "", 500, None, None])
    ws.append(["GRAVEL", "Elf Load", 6, "Sack", 30000, None, None])

    widths = [22, 16, 14, 22, 12, 10, 10]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="unit_conversion_import_template.xlsx"'},
    )
