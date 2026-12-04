"""Point of Sale.

POS v1: search products, sell by any unit from the ladder, per-line and overall
discount, VAT (12% inclusive) computation, single payment + change, inventory
deduction in base units, printable receipt.

Deferred: customers/receivable, split payments, open-container display, returns.
"""
import json
import re
from urllib.parse import parse_qsl, urlencode
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from . import accounting, audit, customer_credit, doc_import, models, photo_reader, settings_store, stock_books, stock_dates
from .customers import get_or_create_customer
from .database import get_db
from .deps import get_current_user, is_admin, is_floor_staff, is_staff, safe_back_url, url_with
from .products import _get_or_create_category, _get_or_create_subcategory, _get_or_create_unit_type
from .templating import templates

router = APIRouter()

METHOD_LABELS = {
    "cash": "Cash",
    "gcash": "GCash",
    "maya": "Maya",
    "other_ewallet": "Other E-Wallet",
    "card": "Card",
    "bank_transfer": "Bank Transfer",
    "cheque": "Cheque",
    "receivable": "Receivable",
}
# Payment methods a completed sale's method can be *corrected* to. Cheque and
# Receivable are deliberately excluded — switching TO either would need to
# open a PDC / start a credit balance from scratch, which isn't a same-day
# correction anymore; void and re-ring the sale instead for those.
EDIT_PAYMENT_METHODS = ["cash", "gcash", "maya", "other_ewallet", "card", "bank_transfer"]

# VAT is INCLUSIVE: the selling price already contains it.
#   net of VAT = total / 1.12        VAT = total - net of VAT
VAT_RATE = Decimal("0.12")
VAT_DIVISOR = Decimal("1.12")
CENTS = Decimal("0.01")
MANILA = ZoneInfo("Asia/Manila")


def _resolve_txn_datetime(txn_date):
    """Turn an optional 'YYYY-MM-DD' transaction date into a timezone-aware
    Manila timestamp for a backdated entry. Blank/invalid -> None, which
    lets the DB stamp the live 'now' as before. The chosen date is combined
    with the current wall-clock time so several entries backdated to the
    same day still keep their encoding order, and so it converts cleanly to
    that same calendar date in every date-based report (which read in
    Asia/Manila). A future date is rejected — you can't record a sale that
    hasn't happened."""
    raw = (txn_date or "").strip()
    if not raw:
        return None, None
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return None, "Enter a valid transaction date."
    now = datetime.now(MANILA)
    if d > now.date():
        return None, "Transaction date can't be in the future."
    return now.replace(year=d.year, month=d.month, day=d.day), None


def _vat_of(gross: Decimal) -> Decimal:
    """The VAT portion contained in a VAT-inclusive amount."""
    return _money(gross * VAT_RATE / VAT_DIVISOR)


def _dec(value, default="0") -> Decimal:
    try:
        return Decimal(str(value).strip().replace(",", "") or default)
    except (InvalidOperation, AttributeError, ValueError):
        return Decimal(default)


def _money(value) -> Decimal:
    return _dec(value).quantize(CENTS, rounding=ROUND_HALF_UP)


def _resolve_unit_factor(product, unit_name, claimed) -> Decimal:
    """The conversion factor for `unit_name`, taken from the product's own
    units ladder rather than from whatever the browser sent.

    A line carries the unit as two independent fields — the name the cashier
    picked and the factor to multiply by — and only the name is ever shown
    back to anyone. When they disagree the damage is silent and doubled:
    stock deducts qty * factor and COGS is qty * factor * unit_cost, so a
    "bag" line that arrives with factor 1 takes 1 Kg off the shelf and costs
    it as 1 Kg, while every screen still says bag. That has happened here
    both ways round — 100 bags deducted as 100 Kg, and 8 Kg costed as 8 bags.

    The name is the reliable half: it is what was chosen, what prints, and
    what the ladder is keyed by. So the factor is derived from it here and
    the client's number is only a fallback for a name that matches nothing
    (a legacy "Unit", or a product with no ladder at all), never an override.
    """
    name = (unit_name or "").strip().lower()
    if name:
        for u in product.units:
            factor = Decimal(str(u.factor_to_base or 0))
            if factor > 0 and (u.name or "").strip().lower() == name:
                return factor
        base = product.unit_type.name if product.unit_type else ""
        if (base or "").strip().lower() == name:
            return Decimal("1")
    return claimed


# Units that are measured, so a fraction is a real quantity (2.5 kg, 0.25
# ELF, 1.5 m). Anything else is counted — a piece, box, pack, roll, bag —
# and has to be a whole number: 29.994 pieces is a typo, and it leaves a
# .006 on the Stock Card forever.
MEASURED_UNITS = {"kg", "kgs", "kilo", "kilos", "g", "gram", "grams", "meter", "meters", "mtr", "mtrs", "m", "cm",
                  "ft", "feet", "foot", "in", "inch", "elf", "liter", "liters", "ltr", "l", "ml", "gal", "gallon",
                  "cu.m", "cubic meter", "sq.m", "sq.ft"}


def _whole_qty_error(db: Session, lines, *, qty_key: str = "qty"):
    """A message for the first line selling a counted unit in a fraction,
    or None. Checked before anything is saved."""
    for ln in lines or []:
        qty = _dec(ln.get(qty_key))
        if qty == qty.to_integral_value():
            continue
        product = db.get(models.Product, int(ln["product_id"])) if ln.get("product_id") else None
        if not product:
            continue
        unit = (ln.get("unit_name") or (product.unit_type.name if product.unit_type else "")).strip()
        if unit.lower() in MEASURED_UNITS:
            continue
        return (f"“{product.name}” is sold by the {unit or 'piece'} — the quantity has to be a whole number "
                f"(got {qty.normalize():f}).")
    return None


def _stock_taken_by_sale(db: Session, sale: models.Sale) -> dict:
    """{product_id: base qty this sale actually took off the shelf} — its
    own sale / item-correction / re-date movements, not what the lines say.
    A line dated inside a Stock Count took nothing (the count already had
    it gone), so undoing the sale must not hand that stock back. A product
    whose movements predate invoice refs falls back to the lines' qty."""
    ref = _display_invoice(sale)
    taken, by_lines = {}, {}
    service_ids = {pid for (pid,) in db.query(models.Product.id).filter(
        models.Product.id.in_([ln.product_id for ln in sale.lines if ln.product_id] or [0]),
        models.Product.is_service.is_(True))}
    for ln in sale.lines:
        if ln.product_id and ln.product_id not in service_ids:   # a service never took stock
            by_lines[ln.product_id] = by_lines.get(ln.product_id, Decimal("0")) + (
                Decimal(str(ln.qty or 0)) * Decimal(str(ln.unit_factor or 1)))
    db.flush()
    for m in (db.query(models.StockMovement)
              .filter(models.StockMovement.ref == ref, models.StockMovement.product_id.in_(by_lines or {0}),
                      models.StockMovement.reason.in_(("sale", "sale-edit-reverse", "correction"))).all()):
        taken[m.product_id] = taken.get(m.product_id, Decimal("0")) - Decimal(str(m.qty_base or 0))
    return {pid: taken.get(pid, qty) for pid, qty in by_lines.items()}


def _sale_correction_entries(db: Session, sale: models.Sale):
    """Journal entries booked for this sale's re-date corrections (see
    stock_books.book_correction) — they go with the sale on a void."""
    ids = [m.journal_entry_id for m in db.query(models.StockMovement)
           .filter(models.StockMovement.ref == _display_invoice(sale), models.StockMovement.reason == "correction",
                   models.StockMovement.journal_entry_id.isnot(None)).all()]
    return db.query(models.JournalEntry).filter(models.JournalEntry.id.in_(ids or [0])).all()


def _display_invoice(sale: models.Sale) -> str:
    """Receipt-type-prefixed invoice # (e.g. "DRB51380", not "51380") — same
    format shown on the printed receipt, used as the Stock Card's reference
    for every sale-driven StockMovement so it reads like the paperwork."""
    return f"{sale.receipt_type}{sale.invoice_no}" if sale.receipt_type else sale.invoice_no


def _deduct_stock(product: models.Product, base_qty: Decimal):
    """Reduce on-hand by base_qty, taking from Actual Beginning Stock first,
    then Stocks Qty. If beginning stock is already at or below 0 (e.g. from
    a past oversell), nothing more can come from it — the full amount comes
    from Stocks Qty instead."""
    available_beginning = max(product.beginning_stock or Decimal("0"), Decimal("0"))
    take = min(base_qty, available_beginning)
    product.beginning_stock = (product.beginning_stock or Decimal("0")) - take
    remainder = base_qty - take
    if remainder > 0:
        product.stock_qty = (product.stock_qty or Decimal("0")) - remainder


def _add_stock(product: models.Product, base_qty: Decimal):
    """Add base_qty back to on-hand (used by refunds and exchange returns)."""
    product.stock_qty = (product.stock_qty or Decimal("0")) + base_qty


# Whole → Open/Retail → its own Open/Retail (box → kg → rods) at most.
MAX_OPEN_LEVELS = 2


def _make_available(db: Session, product: models.Product, needed_base_qty: Decimal, *, ref: str, note: str, created_at=None):
    """Bring in stock for `product` from wherever it can legitimately come
    before it is sold: assembled from its own parts, or opened from the
    sealed pack it is a counterpart of. Both are value-neutral moves."""
    _build_from_components(db, product, needed_base_qty, ref=ref, note=note, created_at=created_at)
    _replenish_from_source(db, product, needed_base_qty, ref=ref, note=note, created_at=created_at)


def _build_from_components(db: Session, product: models.Product, needed_base_qty: Decimal, *, ref, note, created_at=None, _depth=0):
    """A product sold as a made-up set (ProductComponent rows — e.g. an
    expansion bolt "w/ shield" = 1 bolt + 1 shield) is assembled on the way
    out: the parts come off their own stock and the set goes on, one
    movement each, so the shop only ever really holds stock in the parts it
    buys. Nothing happens if enough sets are already made up on the shelf.

    Parts are themselves made available first (a part can be an Open/Retail
    item, or a set of its own), and the set's cost becomes its parts' cost
    added up. A part that runs dry is allowed to go negative, like any other
    oversell here — see _deduct_stock."""
    if not product.components or _depth >= MAX_OPEN_LEVELS:
        return
    available = (product.beginning_stock or Decimal("0")) + (product.stock_qty or Decimal("0"))
    if available >= needed_base_qty:
        return
    short = needed_base_qty - available
    build = short.to_integral_value(rounding=ROUND_CEILING)   # sets are counted, never a fraction
    if build <= 0:
        return

    extra = {"created_at": created_at} if created_at is not None else {}
    value_before = available * Decimal(str(product.cost_price or 0))
    set_cost = Decimal("0")
    parts = []
    for comp in product.components:
        part = db.get(models.Product, comp.component_id, with_for_update=True)
        if not part:
            return                       # a missing part — leave the set alone rather than half-build it
        per_set = Decimal(str(comp.qty or 0))
        if per_set <= 0:
            continue
        take = per_set * build
        _make_available(db, part, take, ref=ref, note=note, created_at=created_at)
        set_cost += per_set * Decimal(str(part.cost_price or 0))
        parts.append((part, take))
    if not parts:
        return

    for part, take in parts:
        part_value = take * Decimal(str(part.cost_price or 0))
        _deduct_stock(part, take)
        db.add(models.StockMovement(
            product_id=part.id, qty_base=-take, reason="repack-out",
            unit_cost=part.cost_price, value=-part_value,
            ref=ref, note=f"Used in “{product.name}”"[:255], **extra,
        ))
    unit_cost = set_cost.quantize(Decimal("0.01"))
    _add_stock(product, build)
    db.add(models.StockMovement(
        product_id=product.id, qty_base=build, reason="repack-in",
        unit_cost=unit_cost, value=(unit_cost * build),
        ref=ref, note="Assembled from its parts"[:255], **extra,
    ))
    product.cost_price = unit_cost       # the set is worth exactly what its parts cost
    stock_books.book_cost_variance(
        db, product, value_before=value_before, value_added=unit_cost * build,
        ref=ref, note="Cost reset by assembling from parts", stamp=created_at,
    )


def _replenish_from_source(db: Session, product: models.Product, needed_base_qty: Decimal, *, ref: str, note: str, created_at=None):
    """If `product` is an open/retail counterpart (replenish_from_id set) and
    its own stock can't cover needed_base_qty, pull whole packs from its
    linked sealed source — one StockMovement pair per pack opened — until
    there's enough. Never fires for the sealed product itself (only a
    product with replenish_from_id set is ever a target), and never touches
    the source if the open product already has enough on hand. Left to go
    negative on the source if it runs dry itself, same as any other oversell
    in this app — see _deduct_stock's own note on that.

    `created_at`, when given, backdates the repack movements to match the
    triggering sale's own date (e.g. `movement_stamp` in _finalize_sale, or
    `sale.created_at` in edit_sale_items) — otherwise a backdated sale's
    "sale" movement would carry the right date while its repack-in/repack-out
    pair silently landed on today via the column's own server default.

    The source can itself be an Open/Retail item (6013 Nihon: box → kg →
    rods). Then it's topped up from ITS source first, one level up, before
    each pack is taken from it — so a rod sale opens a kilo, and a kilo that
    isn't there opens a box. `_depth` stops a mislinked loop."""
    return _replenish_chain(db, product, needed_base_qty, ref=ref, note=note, created_at=created_at, _depth=0)


def _replenish_chain(db: Session, product: models.Product, needed_base_qty: Decimal, *, ref, note, created_at, _depth):
    if not product.replenish_from_id or _depth >= MAX_OPEN_LEVELS:
        return
    available = (product.beginning_stock or Decimal("0")) + (product.stock_qty or Decimal("0"))
    if available >= needed_base_qty:
        return
    source = db.get(models.Product, product.replenish_from_id, with_for_update=True)
    if not source or not source.is_active:
        return
    if source.unit_type_id != product.unit_type_id:
        # Sealed in a different unit than it's sold loose in (e.g. SKIMCOAT
        # by the bag, its Open/Retail by the Kg): one of the source's own
        # base units opens into product.replenish_factor of this product's.
        take = Decimal("1")
        give = Decimal(str(product.replenish_factor or 0))
    else:
        # Same base unit on both sides: a pack is the source's biggest ladder
        # unit (e.g. box = 25 Kg), moved over as that many base units.
        take = give = max((Decimal(str(u.factor_to_base or 0)) for u in source.units), default=Decimal("0"))
    if give <= 0:
        return
    extra = {"created_at": created_at} if created_at is not None else {}
    value_before = available * Decimal(str(product.cost_price or 0))
    value_added = Decimal("0")
    guard = 0
    while available < needed_base_qty and guard < 10000:
        # Source short too, and itself opened from something? Open that first.
        # Its cost can reset when it does, so the pack is priced after.
        _replenish_chain(db, source, take, ref=ref, note=note, created_at=created_at, _depth=_depth + 1)
        pack_cost = take * Decimal(str(source.cost_price or 0))
        per_unit_cost = (pack_cost / give).quantize(Decimal("0.01"))
        _deduct_stock(source, take)
        _add_stock(product, give)
        db.add(models.StockMovement(
            product_id=source.id, qty_base=-take, reason="repack-out",
            unit_cost=source.cost_price, value=-pack_cost,
            ref=ref, note=note, **extra,
        ))
        db.add(models.StockMovement(
            product_id=product.id, qty_base=give, reason="repack-in",
            unit_cost=per_unit_cost, value=pack_cost,
            ref=ref, note=note, **extra,
        ))
        product.cost_price = per_unit_cost  # keep the open item's cost in step with its source
        available += give
        value_added += pack_cost
        guard += 1
    if guard:
        # Taking on the pack's cost re-values whatever loose stock (or
        # oversold negative stock) was already there — see stock_books.
        stock_books.book_cost_variance(
            db, product, value_before=value_before, value_added=value_added,
            ref=ref, note="Cost reset by opening a pack", stamp=created_at,
        )


def _apply_stock_count_correction(product: models.Product, variance: Decimal):
    """Apply a Stock Count's counted-vs-system variance to on-hand, using the
    same "Actual Beginning first" rule sales already follow via _deduct_stock
    — a shortfall (counted < system) drains Beginning first, floored at 0; a
    surplus (counted > system) heals a negative Beginning back toward 0
    first, before the remainder goes to Stocks Qty.

    Without this, a Beginning that had already gone negative (most commonly
    from Month-End Rollover folding a negative Stocks Qty into it — see
    _run_month_end_rollover) could never be corrected: a count used to only
    ever touch Stocks Qty, so a negative Beginning just sat there permanently
    once created, no matter how many counts happened afterward."""
    if variance < 0:
        _deduct_stock(product, -variance)
    elif variance > 0:
        beginning = product.beginning_stock or Decimal("0")
        deficit = max(-beginning, Decimal("0"))
        heal = min(variance, deficit)
        product.beginning_stock = beginning + heal
        remainder = variance - heal
        if remainder > 0:
            product.stock_qty = (product.stock_qty or Decimal("0")) + remainder


# Stamped on the zero-qty StockMovement a backdated sale writes when a
# completed Stock Count already covers its date (see _finalize_sale). It is
# the only durable record that the line was booked stock-neutral *on purpose*
# — _find_backdated_stock_conflicts can't be re-run after the fact to work it
# out again (see its docstring) — so edit_sale_items reads it back to know
# that there is nothing to reverse. Kept as one constant so the write and the
# read can never drift apart.
COUNT_SUPPRESSED_NOTE = "No stock effect — already reflected in a stock count covering this sale's date."


def _find_backdated_stock_conflicts(db: Session, backdated, product_ids: list):
    """For a backdated transaction, which of these products were already
    physically counted in a Stock Count whose count_date (the date the
    physical count actually happened, not whenever it got marked done in
    the system — see that column's comment on the model) is on or after the
    backdated date — meaning that count's number may already reflect this
    item's absence, and deducting it again here would double it.

    This can't be reconstructed reliably after the fact (backdating
    overwrites the only timestamp a Sale has, so there's no way to later
    tell "entered before/after that count" apart from "dated before/after
    it" — see the Activity Log entry _finalize_sale adds when this fires,
    which IS reliable since it's written with the real clock at the moment
    of entry). This helper is only ever meant to be called right at entry
    time, either to warn the person entering it (POS's pre-checkout check)
    or to log what was true at that moment (_finalize_sale) — never as a
    retroactive scan over old data."""
    if not backdated or not product_ids:
        return []
    backdated_date = backdated.date() if hasattr(backdated, "date") else backdated
    rows = (
        db.query(models.Product.id, models.Product.name, models.StockCount.ref_no, models.StockCount.count_date)
        .join(models.StockCountLine, models.StockCountLine.product_id == models.Product.id)
        .join(models.StockCount, models.StockCount.id == models.StockCountLine.stock_count_id)
        .filter(
            models.Product.id.in_(product_ids),
            models.StockCount.status == "completed",
            models.StockCount.count_date.isnot(None),
            models.StockCount.count_date >= backdated_date,
        )
        .order_by(models.StockCount.count_date.desc())
        .all()
    )
    seen = {}
    for pid, name, ref_no, count_date in rows:
        if pid not in seen:  # most recent count per product only (query is already sorted desc)
            seen[pid] = {"product_id": pid, "name": name, "count_ref": ref_no, "count_date": count_date}
    return list(seen.values())


def _can_void_sale(user) -> bool:
    """Admin/Manager can always void; a cashier only if the owner has
    explicitly turned that on in Settings (off by default)."""
    if is_staff(user):
        return True
    return (user.role or "").lower() == "cashier" and settings_store.cashier_can_void()


def _sale_outstanding(db: Session, sale) -> Decimal:
    """How much of a sale's receivable is still unpaid."""
    settled = (
        db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
        .filter(models.ReceivableSettlement.sale_id == sale.id)
        .scalar()
    )
    return (sale.receivable_amount or Decimal("0")) - Decimal(str(settled or 0))


def _linked_ref(db: Session, prefix: str, orig) -> str | None:
    """Build a reference that points at the original sale, e.g. REF-45.

    Partial refunds of the same invoice would collide, so a counter is added
    (REF-45-2, REF-45-3...). The result is kept within the 20-char column.
    """
    if not orig or not orig.invoice_no:
        return None
    base = f"{prefix}-{orig.invoice_no}"[:20]
    candidate, n = base, 1
    while db.query(models.Sale).filter(models.Sale.invoice_no == candidate).first():
        n += 1
        suffix = f"-{n}"
        candidate = f"{base[:20 - len(suffix)]}{suffix}"
    return candidate


# A cashier who parks sale after sale without ever finishing them would grow
# this list forever; a cap keeps the picker usable and is far more than the
# handful genuinely in flight at once.
MAX_SALE_DRAFTS = 30

# How far past a cashier's last number to look for a free one before giving up
# and letting them type it themselves. Generous enough to step over a long run
# another till already used, small enough not to scan a whole booklet.
NEXT_INVOICE_SCAN_LIMIT = 500


def _draft_row(d: models.SaleDraft) -> dict:
    return {
        "id": d.id,
        "label": d.label or "Untitled",
        "item_count": d.item_count or 0,
        "total": float(d.total or 0),
        "saved_at": d.updated_at.isoformat() if d.updated_at else None,
    }


@router.get("/pos/drafts")
def list_sale_drafts(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """This cashier's parked sales. Scoped to the person who saved them —
    two cashiers sharing one till shouldn't be picking through each other's
    half-typed carts."""
    if not user:
        return JSONResponse({"drafts": []}, status_code=401)
    drafts = (
        db.query(models.SaleDraft)
        .filter(models.SaleDraft.created_by == user.id)
        .order_by(models.SaleDraft.updated_at.desc())
        .all()
    )
    return {"drafts": [_draft_row(d) for d in drafts]}


@router.post("/pos/drafts")
def save_sale_draft(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Park the POS screen's current state so the till can be freed up.

    Nothing is validated the way a real checkout is — that's the point: a
    draft exists precisely because something isn't resolved yet (an unknown
    price, an item not on file). It gets checked properly when it's resumed
    and completed as a normal sale.
    """
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    payload = data.get("payload")
    if not isinstance(payload, dict) or not (payload.get("cart") or []):
        return JSONResponse({"ok": False, "error": "Nothing to save — add at least one item first."}, status_code=400)

    draft_id = data.get("draft_id")
    draft = None
    if draft_id:
        draft = (
            db.query(models.SaleDraft)
            .filter(models.SaleDraft.id == int(draft_id), models.SaleDraft.created_by == user.id)
            .first()
        )
    if draft is None:
        existing = (
            db.query(models.SaleDraft).filter(models.SaleDraft.created_by == user.id).count()
        )
        if existing >= MAX_SALE_DRAFTS:
            return JSONResponse(
                {"ok": False, "error": f"You already have {MAX_SALE_DRAFTS} saved drafts. Finish or delete one first."},
                status_code=400,
            )
        draft = models.SaleDraft(created_by=user.id)
        db.add(draft)

    draft.label = (data.get("label") or "").strip()[:120] or None
    draft.payload = json.dumps(payload)
    draft.item_count = len(payload.get("cart") or [])
    try:
        draft.total = Decimal(str(data.get("total") or 0))
    except (InvalidOperation, TypeError, ValueError):
        draft.total = Decimal("0")
    db.commit()
    return {"ok": True, "draft": _draft_row(draft)}


@router.get("/pos/drafts/{draft_id:int}")
def get_sale_draft(draft_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"found": False}, status_code=401)
    draft = (
        db.query(models.SaleDraft)
        .filter(models.SaleDraft.id == draft_id, models.SaleDraft.created_by == user.id)
        .first()
    )
    if not draft:
        return {"found": False}
    try:
        payload = json.loads(draft.payload)
    except ValueError:
        return {"found": False}
    return {"found": True, "id": draft.id, "label": draft.label, "payload": payload}


@router.post("/pos/drafts/{draft_id:int}/delete")
def delete_sale_draft(draft_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    draft = (
        db.query(models.SaleDraft)
        .filter(models.SaleDraft.id == draft_id, models.SaleDraft.created_by == user.id)
        .first()
    )
    if draft:
        db.delete(draft)
        db.commit()
    return {"ok": True}


def _price_term(term: str):
    """A search word read as a peso amount, or None when it isn't one.

    Customers quote the price far more often than the exact product name
    ("yung one-thirty na pintura"), so a number typed into POS search should
    be able to find what costs that much. Anything that isn't cleanly a
    positive number — "1/4", "60ML", "BS1400" — comes back None and is left
    to match names only.
    """
    try:
        value = Decimal(term.replace(",", ""))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    return value if value > 0 else None


def _invoice_taken(db: Session, invoice_no: str, receipt_type, exclude_sale_id: int = None) -> bool:
    """Is this invoice # already used IN THIS BOOKLET?

    Each booklet (DRS/DRB/SI/...) is its own physical pad with its own
    numbering, so DRS 255 and DRB 255 are two different receipts and both
    have to be enterable — only a repeat within the same booklet is a real
    collision. The database enforces the same pairing (see migration 0057),
    so two tills saving at once still can't slip a duplicate through; this
    check exists to fail with a readable message instead of an integrity
    error.
    """
    rt = (receipt_type or "").strip() or None
    query = db.query(models.Sale.id).filter(
        models.Sale.invoice_no == invoice_no,
        models.Sale.receipt_type.is_(None) if rt is None else models.Sale.receipt_type == rt,
    )
    if exclude_sale_id:
        query = query.filter(models.Sale.id != exclude_sale_id)
    return query.first() is not None


@router.get("/pos", response_class=HTMLResponse)
def pos_page(request: Request, expense_logged: str = "", expense_logged_id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    categories = db.query(models.Category).order_by(models.Category.name).all()
    subcategories = db.query(models.SubCategory).order_by(models.SubCategory.name).all()
    unit_types = db.query(models.UnitType).order_by(models.UnitType.name).all()
    encoders = db.query(models.Encoder).filter(models.Encoder.is_active.is_(True)).order_by(models.Encoder.name).all()
    return templates.TemplateResponse(
        "pos.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "categories": categories, "subcategories": subcategories, "unit_types": unit_types,
         "encoders": encoders, "expense_logged": expense_logged, "expense_logged_id": expense_logged_id},
    )


def _product_payload_for_pos(db: Session, p: models.Product) -> dict:
    """Shape a product for any POS-style picker (search results, quotation
    editor, …): base unit at each of its three prices, plus its ladder units.

    A product that has its own linked open/retail counterpart (some other
    product whose replenish_from_id points back to `p` — see
    _replenish_from_source) is meant to only ever be sold by the pack from
    here — selling its base unit loose would leave stock split across two
    products with no way to reconcile it automatically. So its base-unit
    entries are left out of the offered units entirely; loose/retail sales
    go through the counterpart product instead, found directly by name/
    barcode like any other product."""
    base_unit = p.unit_type.name if p.unit_type else "Unit"
    has_open_counterpart = (
        db.query(models.Product.id)
        .filter(models.Product.replenish_from_id == p.id, models.Product.is_active.is_(True))
        .first()
        is not None
    )
    # The base unit is offered at each of the product's three prices, so the
    # cashier picks the price from the same dropdown they already use to pick
    # the unit. Markup/margin only appear once they've actually been set, so
    # products priced the old way look exactly as before.
    # `name` stays the plain unit (what's stored on the sale line); `label`
    # is what the dropdown shows; `tier` is recorded against the line.
    # A markup/margin price only counts as "set" once its percentage is. At
    # 0% it's simply the cost (cost x 1.00), and offering that in the
    # dropdown next to the real price let a cashier sell at cost by picking
    # the wrong line.
    def _is_set(price, pct):
        return (price or 0) > 0 and (pct or 0) != 0

    units = []
    if not has_open_counterpart:
        units.append({"name": base_unit, "label": base_unit, "factor": 1.0,
                      "price": float(p.selling_price or 0), "tier": "fixed"})
        if _is_set(p.markup_price, p.markup_pct):
            units.append({"name": base_unit, "label": f"{base_unit} · Markup", "factor": 1.0,
                          "price": float(p.markup_price), "tier": "markup", "pct": float(p.markup_pct)})
        if _is_set(p.margin_price, p.margin_pct):
            units.append({"name": base_unit, "label": f"{base_unit} · Margin", "factor": 1.0,
                          "price": float(p.margin_price), "tier": "margin", "pct": float(p.margin_pct)})
    for u in p.units:
        # Same "one price stays plain, markup/margin only show up once set"
        # rule as the base unit above — an existing product with a flat
        # per-unit price still looks exactly as it did before this existed.
        u_markup = _is_set(u.markup_price, u.markup_pct)
        u_margin = _is_set(u.margin_price, u.margin_pct)
        if (u.price or 0) > 0 or (not u_markup and not u_margin):
            units.append({"name": u.name, "label": u.name, "factor": float(u.factor_to_base or 1),
                          "price": float(u.price or 0), "tier": "fixed"})
        if u_markup:
            units.append({"name": u.name, "label": f"{u.name} · Markup", "factor": float(u.factor_to_base or 1),
                          "price": float(u.markup_price), "tier": "markup", "pct": float(u.markup_pct)})
        if u_margin:
            units.append({"name": u.name, "label": f"{u.name} · Margin", "factor": float(u.factor_to_base or 1),
                          "price": float(u.margin_price), "tier": "margin", "pct": float(u.margin_pct)})
    if not units:
        # No pack unit priced yet on a product whose base unit was left out
        # above — fall back to the base unit rather than leaving it
        # completely unsellable until that's set up.
        units.append({"name": base_unit, "label": base_unit, "factor": 1.0,
                      "price": float(p.selling_price or 0), "tier": "fixed"})
    c = p.container
    container = None if not c else {
        "pack_name": c["pack_name"],
        "loose_name": c["loose_name"],
        "sealed": c["sealed"],
        "open": float(c["open"]),
    }
    return {
        "id": p.id,
        "name": p.name,
        "is_vat": bool(p.is_vat),
        "base_unit": base_unit,
        "on_hand": float((p.beginning_stock or 0) + (p.stock_qty or 0)),
        "is_service": bool(p.is_service),   # no stock: no "on hand" / over-stock warnings
        # Open/Retail sold by the kilo: shown in quarter kilos (6 3/4) on screen.
        "loose_kg": bool(p.replenish_from_id and p.unit_type and p.unit_type.name.strip().lower() == "kg"),
        "units": units,
        "container": container,
        "cost_price": float(p.cost_price or 0),  # per base unit — for the "below cost" check when saving a new price
    }


@router.post("/pos/set-price")
def pos_set_price(data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Save a price typed on a POS cart line as the item's selling price from
    now on — for when a supplier's price went up and the shelf price has to
    follow. Only the Fixed price of the unit on that line changes (the base
    unit's selling price, or that ladder unit's own price); markup/margin
    percentages are left as set. Any counter role (cashier, manager, admin)
    may do it; each one is listed with who did it, and can be undone by an
    admin, on Reports → POS Price Changes."""
    from . import pricing
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    if not is_floor_staff(user):
        return JSONResponse({"ok": False, "error": "Only counter staff can change a selling price."}, status_code=403)
    product = db.get(models.Product, int(data.get("product_id") or 0))
    if not product:
        return JSONResponse({"ok": False, "error": "Product not found."}, status_code=404)
    if (data.get("tier") or "fixed") != "fixed":
        return JSONResponse({"ok": False, "error": "Only the Fixed price can be set from here — markup/margin prices follow their percentage."}, status_code=400)
    price = _money(_dec(data.get("price")))
    if price <= 0:
        return JSONResponse({"ok": False, "error": "The price must be more than ₱0."}, status_code=400)
    unit_name = (data.get("unit_name") or "").strip()
    base_unit = product.unit_type.name if product.unit_type else "Unit"
    unit = None if unit_name in ("", base_unit) else next((u for u in product.units if u.name == unit_name), None)
    if unit_name not in ("", base_unit) and unit is None:
        return JSONResponse({"ok": False, "error": f"“{unit_name}” isn't a unit of {product.name}."}, status_code=400)
    if unit is None:
        old = Decimal(str(product.selling_price or 0))
        product.selling_price = price
        pricing.apply_to(product, product.cost_price, product.markup_pct, product.margin_pct)
        changes = {"selling_price": [str(old), str(price)]}
        per = base_unit
    else:
        old = Decimal(str(unit.price or 0))
        unit.price = price
        changes = {f"unit_price:{unit.name}": [str(old), str(price)]}
        per = unit.name
    factor = Decimal(str(unit.factor_to_base)) if unit is not None else Decimal("1")
    cost = Decimal(str(product.cost_price or 0)) * factor
    audit.record(
        db, user=user, request=request, action="update", entity_type="product", entity_id=product.id,
        entity_label=product.name, changes=changes,
        summary=f"Updated selling price for “{product.name}” from POS: ₱{old:,.2f} → ₱{price:,.2f} per {per}",
    )
    db.commit()
    return {"ok": True, "old": float(old), "price": float(price), "per": per,
            "below_cost": bool(cost > 0 and price <= cost), "cost": float(cost)}


@router.get("/pos/search")
def pos_search(q: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    q = (q or "").strip()
    if q:
        # A scanned barcode is an exact, unique code — if it matches, that's
        # the product, full stop. Only fall back to a fuzzy name search when
        # nothing scans to it, so typing a product name still works as before.
        barcode_hit = (
            db.query(models.Product)
            .filter(models.Product.is_active.is_(True), models.Product.barcode == q)
            .first()
        )
        if barcode_hit:
            return {"products": [_product_payload_for_pos(db, barcode_hit)]}
    query = db.query(models.Product).filter(models.Product.is_active.is_(True))
    if q:
        # Every word has to appear somewhere in the name, in any order —
        # matching the whole phrase as one string means "a/c seinna" finds
        # nothing, because the real name has "1/4 LITER BURNT" sitting
        # between those two words. Cashiers type the bits they remember, not
        # the full name in order.
        for term in q.split():
            name_match = models.Product.name.ilike(f"%{term}%")
            price = _price_term(term)
            if price is None:
                query = query.filter(name_match)
                continue
            # A number could be part of a name ("60ML", "BS1400") or the price
            # the customer was quoted, and there's no telling which from the
            # word alone — so match either. Checked against the unit ladder
            # too: an item bought by the bag is remembered at its bag price,
            # not the per-kilo one the base price holds.
            unit_priced = (
                db.query(models.ProductUnit.id)
                .filter(
                    models.ProductUnit.product_id == models.Product.id,
                    models.ProductUnit.price == price,
                )
                .exists()
            )
            query = query.filter(or_(name_match, models.Product.selling_price == price, unit_priced))
    products = query.order_by(models.Product.name).limit(30).all()
    return {"products": [_product_payload_for_pos(db, p) for p in products]}


def _guess_receipt_type(db: Session, invoice_no: str) -> str:
    """The booklet a bare number on a DR/SI photo belongs to — whichever
    booklet holds the nearest number already encoded (DRS 50160-50171 makes
    50172 a DRS too). Blank when nothing near it has been encoded."""
    if not invoice_no.isdigit():
        return ""
    n, width = int(invoice_no), len(invoice_no)
    near = [str(n + d).zfill(width) for d in range(-300, 301) if d and n + d > 0]
    rows = (
        db.query(models.Sale.invoice_no, models.Sale.receipt_type)
        .filter(models.Sale.invoice_no.in_(near), models.Sale.receipt_type.isnot(None))
        .all()
    )
    if not rows:
        return ""
    return min(rows, key=lambda r: abs(int(r[0]) - n))[1] or ""


def _pos_import_result(db: Session, parsed: dict) -> dict:
    """The POS cart from an imported sheet or photo (see doc_import): each
    matched line with the product's POS payload, the unit it was written in
    and the paper's price; lines with no matching item are listed for the
    cashier to add by hand. Saves nothing."""
    warnings = list(parsed["warnings"])
    ids = {i["product_id"] for i in parsed["items"] if i["product_id"]}
    products = {p.id: p for p in db.query(models.Product).filter(models.Product.id.in_(ids))} if ids else {}
    lines, unmatched = [], []
    for item in parsed["items"]:
        product = products.get(item["product_id"])
        qty, price = item["qty"], item["price"]
        if not product:
            unmatched.append({"text": item["text"], "qty": float(qty) if qty is not None else None,
                              "unit": item["unit"], "price": float(price) if price is not None else None})
            continue
        payload = _product_payload_for_pos(db, product)
        unit_index = 0
        if item["unit"]:
            want = doc_import.unit_key(item["unit"])
            found = next((ui for ui, u in enumerate(payload["units"])
                          if doc_import.unit_key(u["name"]) == want and u.get("tier", "fixed") == "fixed"), None)
            if found is None and len(payload["units"]) > 1:
                warnings.append(f"{item['where']}: {product.name} isn't sold by “{item['unit']}” in the system — "
                                f"check the unit and qty.")
            unit_index = found or 0
        if qty is None or qty <= 0:
            warnings.append(f"{item['where']}: no qty could be read — set to 1, please check.")
            qty = Decimal("1")
        system_price = Decimal(str(payload["units"][unit_index]["price"]))
        if price is not None and abs(price - system_price) >= Decimal("0.01"):
            warnings.append(f"{item['where']}: the paper says ₱{price:,.2f}; the system price is ₱{system_price:,.2f}. "
                            f"The paper's price is used.")
        lines.append({"product": payload, "unit_index": unit_index, "qty": float(qty),
                      "price": float(price) if price is not None else None})

    invoice_no = parsed["doc_no"]
    receipt_type = (parsed["receipt_type"] or "").upper()
    for prefix in ("DRS", "DRB", "SI"):
        if not receipt_type and invoice_no.upper().startswith(prefix) and invoice_no[len(prefix):].strip().isdigit():
            receipt_type, invoice_no = prefix, invoice_no[len(prefix):].strip()
    if receipt_type not in ("DRS", "DRB", "SI"):
        receipt_type = _guess_receipt_type(db, invoice_no) if invoice_no else ""
    if invoice_no:
        q = db.query(models.Sale).filter(models.Sale.invoice_no == invoice_no, models.Sale.is_voided.is_(False))
        if receipt_type:
            q = q.filter(models.Sale.receipt_type == receipt_type)
        existing = q.first()
        if existing:
            warnings.append(f"{(existing.receipt_type or '') + existing.invoice_no} is already encoded "
                            f"({existing.created_at:%b %d, %Y}, ₱{existing.total:,.2f}) — check it isn't a duplicate.")

    customer = parsed["party"]
    if customer:
        match = (db.query(models.Customer)
                 .filter(func.lower(func.regexp_replace(models.Customer.name, r"\s+", " ", "g")) == doc_import.key(customer))
                 .first())
        if match:
            customer = match.name
        else:
            warnings.append(f"Customer “{customer}” isn't on file yet — it's added as a new customer when the sale is "
                            f"saved. Change it if it's someone already listed under another spelling.")
    return {"ok": True, "receipt_type": receipt_type, "invoice_no": invoice_no, "date": parsed["date"],
            "customer": customer, "lines": lines, "unmatched": unmatched, "warnings": warnings}


def _pos_import_upload(file: UploadFile, db: Session, user, source: str):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    if not is_floor_staff(user):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    contents = file.file.read(photo_reader.MAX_UPLOAD_BYTES + 1)
    try:
        if source == "photo":
            parsed = doc_import.from_photo(db, contents, "sale")
        else:
            parsed = doc_import.from_excel(db, file.filename, contents)
    except doc_import.ImportProblem as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return _pos_import_result(db, parsed)


@router.post("/pos/import-photo")
def pos_import_photo(file: UploadFile = File(...), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A photo of a DR/SI read into the cart — see photo_reader."""
    return _pos_import_upload(file, db, user, "photo")


@router.post("/pos/import-excel")
def pos_import_excel(file: UploadFile = File(...), db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _pos_import_upload(file, db, user, "excel")


@router.get("/pos/import-template")
def pos_import_template(user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    return Response(
        doc_import.template("sale"),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="pos_import_template.xlsx"'},
    )


@router.get("/pos/product/{product_id:int}")
def pos_product(product_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A single product's current units/prices — used to let an editor (e.g.
    the pending-quotation editor) offer unit/price-tier switching on a line
    that was added before this lookup existed on the page."""
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    p = db.get(models.Product, product_id)
    if not p or not p.is_active:
        return {"found": False}
    return {"found": True, "product": _product_payload_for_pos(db, p)}


@router.post("/pos/quick-product")
def pos_quick_product(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Create a product that isn't in inventory yet, straight from the POS
    screen. Admin only — adding an item to the catalogue is the owner's call.
    It deliberately has no selling-price fields: it's added to the cart at ₱0
    and this sale's price is typed directly on the cart line, same as any
    other manually-priced line."""
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    if not is_admin(user):
        return JSONResponse({"ok": False, "error": "Only an admin can create new products."}, status_code=403)

    name = (data.get("name") or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "Product name is required."}, status_code=400)

    existing = (
        db.query(models.Product)
        .filter(func.lower(models.Product.name) == name.lower())
        .filter(models.Product.is_active.is_(True))
        .first()
    )
    if existing:
        return {"ok": True, "existed": True, "product": _product_payload_for_pos(db, existing)}

    product = models.Product(
        name=name,
        cost_price=_money(data.get("cost_price") or 0),
        selling_price=Decimal("0"),
        beginning_stock=_dec(data.get("beginning_stock")),
        stock_qty=_dec(data.get("stock_qty")),
        reorder_level=_dec(data.get("reorder_level")),
        is_active=True,
    )
    product.category = _get_or_create_category(db, data.get("category"))
    product.subcategory = _get_or_create_subcategory(db, data.get("subcategory"), product.category)
    product.unit_type = _get_or_create_unit_type(db, data.get("unit_type") or "Piece")
    db.add(product)
    db.commit()
    db.refresh(product)
    return {"ok": True, "existed": False, "product": _product_payload_for_pos(db, product)}


def _finalize_sale(db: Session, user, *, invoice_no, customer_name, vat_applied, discount_total, lines, payments, txn_date=None, receipt_type=None, encoded_by_id=None, delivery_address=None, notes=None, force_stock_deduction=False):
    """Create and commit a real Sale from line items + payments.

    Shared by POS checkout and by quotations converting to a paid sale, so the
    stock/cost/VAT/receivable math only lives in one place.
    Returns (True, sale) on success, or (False, error_message) on failure.
    """
    invoice_no = (invoice_no or "").strip()
    if not invoice_no:
        return False, "Invoice number is required."
    qty_err = _whole_qty_error(db, lines)
    if qty_err:
        return False, qty_err
    if _invoice_taken(db, invoice_no, receipt_type):
        booklet = (receipt_type or "").strip()
        return False, (
            f"Invoice number '{invoice_no}' is already used"
            + (f" in the {booklet} booklet." if booklet else ".")
        )

    # Optional backdating: the shop enters past transactions after the fact,
    # so a real transaction date lands the sale on the day it happened in
    # every report; blank keeps the live 'now'.
    backdated, date_err = _resolve_txn_datetime(txn_date)
    if date_err:
        return False, date_err

    # A backdated sale is a past transaction being encoded after the fact —
    # its goods already physically left the shelf, so they're already missing
    # from any count in progress. A stock count line snapshots system_qty when
    # the product is first scanned and Complete applies (counted - snapshot),
    # so encoding one now would deduct the same goods a second time and leave
    # the count short. Live sales during a count are fine (that's what the
    # delta design is for) — only backdated ones have to wait.
    if backdated:
        open_count = db.query(models.StockCount).filter(models.StockCount.status == "open").first()
        if open_count:
            return False, (
                f"Stock count {open_count.ref_no} is open. Finish (or cancel) it before encoding "
                "backdated sales — otherwise those goods get deducted twice and the count comes out short. "
                "A sale dated today still works normally."
            )

    # Which of this sale's products were already physically counted in a
    # completed Stock Count that covers this backdated date — see
    # _find_backdated_stock_conflicts. Their stock effect is skipped below by
    # default (that count's number already reflects them being gone; a sale
    # dated after the count deducts completely normally, same as always).
    # force_stock_deduction is an admin/manager-only escape hatch for the
    # rare case someone genuinely needs it deducted anyway — checked here,
    # not trusted from the caller, since a plain cashier could otherwise pass
    # it straight through the API.
    conflicting_ids = set()
    if backdated:
        conflicts = _find_backdated_stock_conflicts(
            db, backdated, [int(ln["product_id"]) for ln in lines if ln.get("product_id")]
        )
        conflicting_ids = {c["product_id"] for c in conflicts}
    force_stock_deduction = bool(force_stock_deduction) and is_staff(user)

    customer_name = (customer_name or "").strip()
    vat_applied = bool(vat_applied)
    # A Delivery Receipt (DRS/DRB) is never a valid BIR VAT document — only an
    # SI is. VAT on a delivery gets recognized later, at collection, via a
    # separate SI referencing it (see credits.issue_si /
    # accounting.post_si_conversion) — never here, regardless of what the
    # client sent (the UI already disables this, this is the real guard).
    if (receipt_type or "").strip().upper() in ("DRS", "DRB"):
        vat_applied = False
    # The mirror image: an SI is the VAT receipt, so it always carries VAT —
    # 51 SIs had been saved with the box simply left unticked, quietly
    # understating Output VAT. The UI ticks and locks it; this is the guard.
    elif (receipt_type or "").strip().upper() == "SI":
        vat_applied = True
    encoded_by_id = int(encoded_by_id) if encoded_by_id else None
    sale = models.Sale(
        invoice_no=invoice_no, receipt_type=(receipt_type or "").strip() or None,
        customer_name=customer_name or None, cashier_id=user.id,
        encoded_by_id=encoded_by_id,
        delivery_address=(delivery_address or "").strip() or None,
        notes=(notes or "").strip() or None,
    )
    if backdated:
        sale.created_at = backdated
    db.add(sale)

    # Every StockMovement this sale creates below needs the same timestamp as
    # the sale itself — otherwise a backdated sale's movements land on today
    # (their own server_default) instead of the sale's date, throwing off the
    # Stock Card's WHEN column even though the sale record is correctly dated.
    movement_stamp = backdated if backdated else func.now()

    subtotal = Decimal("0")

    for ln in lines:
        # Row-level lock: if two checkouts hit the same product at once, the
        # second one waits here until the first commits, so it always reads
        # the real post-deduction stock instead of a stale snapshot (a "lost
        # update" that could let both sales pass an insufficient-stock check
        # that only one of them should have passed).
        product = db.get(models.Product, int(ln["product_id"]), with_for_update=True) if ln.get("product_id") else None
        if not product:
            continue
        qty = _dec(ln.get("qty"))
        unit_price = _dec(ln.get("unit_price"))
        factor = _resolve_unit_factor(product, ln.get("unit_name"), _dec(ln.get("factor"), "1"))
        discount = _dec(ln.get("discount"))
        if (ln.get("tier") or "") == "freebie":
            # 🎁 Freebie given with the purchase: always ₱0. Its cost goes to
            # Promotions & Freebies, not Cost of Sales (accounting._sale_cost_lines).
            unit_price = discount = Decimal("0")
        is_vat = vat_applied  # VAT is a whole-transaction toggle

        line_total = qty * unit_price - discount
        if line_total < 0:
            line_total = Decimal("0")
        subtotal += line_total

        base_qty = qty * factor
        if product.is_service:
            # A service (mixer rental): nothing leaves the shelf and it costs
            # no goods — no stock movement, zero cost on the line.
            sale_unit_cost = Decimal("0")
        elif product.id in conflicting_ids and not force_stock_deduction:
            # Already physically counted in a completed Stock Count that
            # covers this date — that count's number already reflects this
            # item being gone, so deducting again here would double it.
            # No stock effect; the sale itself is still recorded normally
            # (see the audit entry added below for the full detail).
            sale_unit_cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=Decimal("0"), reason="sale",
                unit_cost=sale_unit_cost, value=Decimal("0"), ref=_display_invoice(sale),
                note=COUNT_SUPPRESSED_NOTE,
                created_at=movement_stamp,
            ))
        else:
            # Deliberately no insufficient-stock guard: the shop encodes a backlog
            # of past sales before its opening stock is ever loaded, so on-hand is
            # routinely 0 (or already negative) for items that genuinely sold. A
            # hard block would make that backlog impossible to enter. Stock is
            # allowed to go negative and the next Stock Count reconciles it to the
            # real shelf count — see _deduct_stock, and the "over stock" badge the
            # POS already shows on these lines.
            #
            # If this is an open/retail counterpart running low, pull a whole
            # pack over from its sealed source first — so both the cost
            # captured just below and the actual deduction reflect the
            # now-replenished stock.
            _make_available(db, product, base_qty, ref=_display_invoice(sale), note="Auto-opened for loose sale", created_at=movement_stamp)
            sale_unit_cost = Decimal(str(product.cost_price or 0))
            _deduct_stock(product, base_qty)
            db.add(models.StockMovement(
                product_id=product.id, qty_base=-base_qty, reason="sale",
                unit_cost=sale_unit_cost, value=-base_qty * sale_unit_cost, ref=_display_invoice(sale),
                created_at=movement_stamp,
            ))

        sale.lines.append(models.SaleLine(
            product_id=product.id,
            product_name=product.name,
            unit_name=ln.get("unit_name"),
            unit_factor=factor,
            qty=qty,
            unit_price=unit_price,
            discount=discount,
            line_total=_money(line_total),
            is_vat=is_vat,
            price_tier=(ln.get("tier") or "fixed"),
            # Freeze today's cost so profit reporting stays accurate later.
            unit_cost=_money(0 if product.is_service else (product.cost_price or 0)),
        ))

    discount_total = _dec(discount_total)
    total = subtotal - discount_total
    if total < 0:
        total = Decimal("0")
    # VAT is already inside the price — extract it, don't add it. The customer
    # pays the same whether VAT is ticked or not; it only splits the receipt.
    vat_amount = _vat_of(total) if vat_applied else Decimal("0")
    net = _money(total) - vat_amount

    # --- Payments (split) ---------------------------------------------------
    # A cheque is post-dated: like Receivable, it isn't cash in hand yet, so it
    # counts toward receivable_amount rather than paid_amount. It stays owed
    # until the cheque actually clears (see /pdc), which is when a
    # ReceivableSettlement finally gets created — the same mechanism a credit
    # sale uses when a customer later pays off their balance by cheque.
    receivable_amount = Decimal("0")
    paid_amount = Decimal("0")
    method_rows = []
    method_ref_nos = []
    cheque_rows = []
    for pay in payments or []:
        method = (pay.get("method") or "").strip().lower()
        amount = _dec(pay.get("amount"))
        if amount <= 0 or method not in METHOD_LABELS:
            continue
        method_rows.append((method, amount))
        method_ref_nos.append((pay.get("ref_no") or "").strip() or None)
        if method in ("receivable", "cheque"):
            receivable_amount += amount
        else:
            paid_amount += amount
        if method == "cheque":
            raw_date = (pay.get("cheque_date") or "").strip()
            try:
                cheque_date = date.fromisoformat(raw_date)
            except ValueError:
                return False, "Enter a valid cheque date (the date printed on the cheque)."
            cheque_rows.append({
                "amount": amount,
                "bank": (pay.get("bank") or "").strip() or None,
                "cheque_no": (pay.get("cheque_no") or "").strip() or None,
                "cheque_date": cheque_date,
            })

    if not method_rows:
        return False, "Add at least one payment."

    if receivable_amount > total:
        receivable_amount = total
    if receivable_amount > 0 and not customer_name:
        return False, "Receivable (credit) or cheque payment requires a customer name."

    amount_due_now = total - receivable_amount
    if paid_amount + Decimal("0.01") < amount_due_now:
        short = amount_due_now - paid_amount
        return False, f"Payment is short by ₱{short:.2f}. Add a payment, cheque, or receivable."
    change = paid_amount - amount_due_now
    if change < 0:
        change = Decimal("0")

    # Attach customer (create by name if needed) when there is credit or a name.
    customer = get_or_create_customer(db, customer_name) if customer_name else None
    if customer:
        sale.customer_id = customer.id
        # Credit (and post-dated cheques) fall due after the customer's agreed
        # terms, counted from the transaction date — so a backdated credit
        # sale is already correctly aged (or overdue) instead of getting a
        # fresh clock from today.
        if receivable_amount > 0:
            days = customer.credit_days if customer.credit_days is not None else 15
            base_date = backdated.date() if backdated else date.today()
            sale.due_date = base_date + timedelta(days=int(days))

    for (method, amount), ref_no in zip(method_rows, method_ref_nos):
        sale.payments.append(models.Payment(method=method, amount=_money(amount), ref_no=ref_no))

    sale.subtotal = _money(subtotal)
    sale.discount_total = _money(discount_total)
    sale.vat_amount = vat_amount
    sale.net_amount = _money(net)
    sale.total = _money(total)
    sale.amount_tendered = _money(paid_amount)
    sale.change_amount = _money(change)
    sale.receivable_amount = _money(receivable_amount)
    sale.payment_method = " + ".join(
        dict.fromkeys(METHOD_LABELS[m] for m, _ in method_rows)  # unique, order-preserving
    )

    db.flush()  # need sale.id / sale.customer_id before creating the cheque records below

    # Logged here (with the real clock, not the sale's possibly-backdated
    # date) so it's a reliable trail for /reports/backdated-conflicts to
    # review later — same conflicts computed above, reused rather than
    # queried again, so this always matches what actually happened to stock.
    if conflicting_ids:
        skipped = not force_stock_deduction
        audit.record(
            db, user=user, action="stock_conflict", entity_type="sale",
            entity_id=sale.id, entity_label=sale.invoice_no,
            summary=(
                f"Backdated sale {sale.invoice_no}: {len(conflicts)} item(s) already counted in a stock "
                f"count covering this date — stock effect was "
                + ("skipped for those item(s) automatically." if skipped
                   else f"force-deducted anyway by {user.username} (admin override).")
            ),
            # Structured, not squeezed into the 300-char summary — the
            # report table reads this directly instead of parsing text.
            changes={
                "conflicts": [
                    {"product_id": c["product_id"], "product": c["name"], "count_ref": c["count_ref"]}
                    for c in conflicts
                ],
                "stock_effect": "forced" if force_stock_deduction else "skipped",
            },
        )

    for row in cheque_rows:
        pdc = models.PostDatedCheque(
            direction="received", amount=_money(row["amount"]),
            bank=row["bank"], cheque_no=row["cheque_no"], cheque_date=row["cheque_date"],
            sale_id=sale.id, customer_id=sale.customer_id,
            created_by=user.id,
        )
        db.add(pdc)
        db.flush()
        db.add(models.PdcApplication(pdc_id=pdc.id, sale_id=sale.id, amount=_money(row["amount"])))

    # Auto-post to the accounting ledger (Phase 1: Sales only — see
    # app/accounting.py). Never blocks the sale itself: a missing/misconfigured
    # account mapping is a bookkeeping gap to fix in Accounting Setup, not a
    # reason to stop a cashier mid-checkout. /accounting/reconcile-sales is
    # exactly the tool for catching a gap like that after the fact.
    try:
        accounting.post_sale(db, sale, method_rows=method_rows, receivable_amount=receivable_amount, entered_by_id=user.id)
    except accounting.PostingError:
        pass

    db.commit()
    return True, sale


@router.get("/pos/backdated-conflicts")
def pos_backdated_conflicts(
    txn_date: str = "", product_ids: str = "", db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Pre-checkout check for the POS "heads up" dialog — see
    _find_backdated_stock_conflicts. product_ids is a comma-separated list
    (from the cart currently on screen)."""
    if not user:
        return JSONResponse({"conflicts": []}, status_code=401)
    backdated, err = _resolve_txn_datetime(txn_date)
    if err or not backdated:
        return {"conflicts": []}
    try:
        ids = [int(x) for x in product_ids.split(",") if x.strip()]
    except ValueError:
        return {"conflicts": []}
    conflicts = _find_backdated_stock_conflicts(db, backdated, ids)
    return {
        "conflicts": [
            {
                "product_id": c["product_id"], "name": c["name"], "count_ref": c["count_ref"],
                "count_date": c["count_date"].strftime("%b %d, %Y") if c["count_date"] else "",
            }
            for c in conflicts
        ]
    }


@router.post("/pos/checkout")
def pos_checkout(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    lines = data.get("lines") or []
    if not lines:
        return JSONResponse({"ok": False, "error": "Cart is empty."}, status_code=400)

    ok, result = _finalize_sale(
        db, user,
        invoice_no=data.get("invoice_no"),
        customer_name=data.get("customer_name"),
        vat_applied=data.get("vat_applied"),
        discount_total=data.get("discount_total"),
        lines=lines,
        payments=data.get("payments") or [],
        txn_date=data.get("txn_date"),
        receipt_type=data.get("receipt_type"),
        encoded_by_id=data.get("encoded_by_id"),
        delivery_address=data.get("delivery_address"),
        notes=data.get("notes"),
        force_stock_deduction=data.get("force_stock_deduction"),
    )
    if not ok:
        return JSONResponse({"ok": False, "error": result}, status_code=400)

    sale = result
    return {"ok": True, "sale_id": sale.id, "invoice_no": sale.invoice_no}


def _last_receipt_number(receipt_type: str, invoice_no: str):
    """(prefix, digits-as-int, width) parsed from an invoice #, or None if it
    doesn't end in digits."""
    if not invoice_no:
        return None
    m = re.match(r"^(.*?)(\d+)$", invoice_no)
    if not m:
        return None
    return m.group(1), int(m.group(2)), len(m.group(2))


# How far from a booklet's own numbers an invoice # can be before the POS asks
# "are you sure?" — same gap the SI Numbers page / VAT report use to tell two
# pads of one booklet apart.
BOOKLET_SERIES_BREAK = 100


@router.get("/pos/check-invoice")
def pos_check_invoice(
    receipt_type: str = "", invoice_no: str = "", sale_id: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Before a sale is saved: is this number in the picked booklet's series?
    Encoding a DRS receipt as DRB (or a DRB as SI) leaves a stray number far
    from the booklet's pads — and every number in between then reads as
    missing — so the POS asks first. Returns {"warning": text} when the
    number is more than BOOKLET_SERIES_BREAK away from every number already
    used in that booklet (sales or cancelled), naming the booklet it does fit
    and any receipt that already has that number in another booklet.
    {"warning": ""} when it looks right, or there's nothing to compare yet."""
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    rt = (receipt_type or "").strip().upper()
    core = _numeric_core((invoice_no or "").strip())
    if not rt or core is None:
        return {"warning": ""}

    # The booklet's CURRENT pads: numbers used in the last 90 days, voided
    # receipts left out (a voided stray number is usually the very mistake
    # this check is for).
    since = datetime.now(MANILA) - timedelta(days=90)

    def used(booklet):
        nums = set()
        for (n,) in db.query(models.Sale.invoice_no).filter(
                models.Sale.receipt_type == booklet, models.Sale.id != sale_id,
                models.Sale.is_voided.is_(False), models.Sale.created_at >= since):
            c = _numeric_core(n)
            if c is not None:
                nums.add(c)
        for (n,) in db.query(models.CancelledReceipt.invoice_no).filter(
                models.CancelledReceipt.receipt_type == booklet, models.CancelledReceipt.cancelled_date >= since.date()):
            c = _numeric_core(n)
            if c is not None:
                nums.add(c)
        return nums

    own = used(rt)
    if not own or any(abs(n - core) <= BOOKLET_SERIES_BREAK for n in own):
        return {"warning": ""}

    lower = max((n for n in own if n < core), default=None)
    higher = min((n for n in own if n > core), default=None)
    near = " and ".join(f"{rt} {n}" for n in (lower, higher) if n is not None)
    parts = [f"{rt} {invoice_no.strip()} isn't in your {rt} booklet's series — the nearest {rt} numbers are {near}."]
    for other in RECEIPT_TYPES:
        if other == rt:
            continue
        other_nums = used(other)
        if any(abs(n - core) <= BOOKLET_SERIES_BREAK for n in other_nums):
            closest = min(other_nums, key=lambda n: abs(n - core))
            parts.append(f"It fits your {other} booklet (next to {other} {closest}) — is this receipt a {other}?")
    for other in RECEIPT_TYPES:
        if other == rt:
            continue
        twin = next((s for s in db.query(models.Sale).filter(models.Sale.receipt_type == other, models.Sale.is_voided.is_(False),
                                                              models.Sale.invoice_no.like(f"%{core}%"))
                     if _numeric_core(s.invoice_no) == core), None)
        if twin:
            when = twin.created_at.strftime("%b %d") if twin.created_at else ""
            parts.append(f"{other} {twin.invoice_no} already exists ({twin.customer_name or 'Walk-in'}, {when}, ₱{twin.total:,.2f}) — "
                         "make sure this isn't the same sale encoded twice.")
    return {"warning": " ".join(parts)}


@router.get("/pos/next-invoice")
def pos_next_invoice(
    receipt_type: str = "", encoded_by_id: int = 0,
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Suggest the next invoice # for a receipt booklet (DRS/DRB/SI/...) by
    incrementing the last one used for that same type by THIS cashier —
    either by a real sale OR logged as cancelled/spoiled (see
    /pos/cancelled-receipts), so a torn-out receipt doesn't get its number
    silently reissued. Scoped per cashier because each cashier physically
    holds their own booklet — two cashiers can both be on a "DRS" booklet
    at completely different number ranges, so suggesting off the single
    most-recent sale system-wide (regardless of who made it) would hand
    cashier A a number from cashier B's booklet.

    A shared login (e.g. one "admin" account several people actually use)
    breaks that — every sale carries the same cashier_id no matter who's
    really at the till, so "my own last invoice" collapses back into
    "whoever on this login sold most recently." The POS's own "Encoded by"
    picker exists for exactly this case, so when it's set, that identity
    wins over the logged-in account for this suggestion.

    Returns "" when there's nothing of that type from this cashier/encoder
    to count from, or its number doesn't end in digits to increment."""
    if not user:
        return JSONResponse({"invoice_no": ""}, status_code=401)
    receipt_type = (receipt_type or "").strip()
    if not receipt_type:
        return {"invoice_no": ""}
    sale_query = db.query(models.Sale).filter(
        models.Sale.receipt_type == receipt_type, models.Sale.txn_type == "sale",
    )
    if encoded_by_id:
        sale_query = sale_query.filter(models.Sale.encoded_by_id == encoded_by_id)
    else:
        sale_query = sale_query.filter(models.Sale.cashier_id == user.id)
    last_sale = sale_query.order_by(models.Sale.id.desc()).first()
    last_cancelled = (
        db.query(models.CancelledReceipt)
        .filter(models.CancelledReceipt.receipt_type == receipt_type, models.CancelledReceipt.recorded_by_id == user.id)
        .order_by(models.CancelledReceipt.id.desc())
        .first()
    )
    # Continue from this cashier's own last SALE. Their last cancelled receipt
    # only stands in when they have no sale in this booklet yet — taking
    # whichever number is HIGHEST (the old behaviour) meant one receipt
    # spoiled far ahead dragged every later suggestion up with it, skipping
    # every good number in between.
    parsed = _last_receipt_number(receipt_type, last_sale.invoice_no if last_sale else None)
    if not parsed:
        parsed = _last_receipt_number(receipt_type, last_cancelled.invoice_no if last_cancelled else None)
    if not parsed:
        return {"invoice_no": ""}
    prefix, number, width = parsed

    # Numbers already spent in this booklet — by ANYONE, and whether they
    # became a sale or were logged as spoiled. Deliberately not scoped to this
    # cashier: a booklet number is physically unique, it can only be written
    # once no matter who was holding the pad, and saving a repeat is refused
    # anyway (see _invoice_taken).
    taken = {n for (n,) in db.query(models.Sale.invoice_no)
             .filter(models.Sale.receipt_type == receipt_type).all() if n}
    taken |= {n for (n,) in db.query(models.CancelledReceipt.invoice_no)
              .filter(models.CancelledReceipt.receipt_type == receipt_type).all() if n}

    # Step forward one at a time to the first free number, so a gap left by
    # someone else's sale is stepped over without abandoning this cashier's
    # own place in the pad. Bounded so an exhausted range can't spin.
    candidate = number + 1
    for _ in range(NEXT_INVOICE_SCAN_LIMIT):
        suggestion = f"{prefix}{str(candidate).zfill(width)}"
        if suggestion not in taken:
            return {"invoice_no": suggestion}
        candidate += 1
    return {"invoice_no": ""}


RECEIPT_TYPES = ["DRS", "DRB", "SI"]

# A booklet handed a genuinely huge range (a typo, or "just show me
# everything") would mean building and scanning that many numbers per
# request — this caps it so the page fails fast with a clear message
# instead of hanging.
INVOICE_GAP_RANGE_LIMIT = 5000


def _numeric_core(invoice_no: str):
    """The first run of digits in an invoice #, as an int — or None.

    A booklet number doesn't always come back as a clean "52259"; a
    correction or a manual entry can leave it as "OS61763P" or "61764P".
    The physical number is what a gap check actually cares about, so this
    reads through whatever prefix/suffix got typed around it rather than
    requiring an exact format match.
    """
    if not invoice_no:
        return None
    m = re.search(r"\d+", invoice_no)
    return int(m.group()) if m else None


def _invoice_gap_check(db: Session, receipt_type: str, lo: int, hi: int, width: int):
    """Numbers in [lo, hi] for one booklet, sorted into three piles: sold
    (a real sale/refund/exchange), cancelled (logged as spoiled — carried
    with its reason/date so that side of the check is actually visible, not
    just trusted), and missing (neither)."""
    sold = set()
    for (n,) in db.query(models.Sale.invoice_no).filter(models.Sale.receipt_type == receipt_type):
        core = _numeric_core(n)
        if core is not None:
            sold.add(core)

    cancelled_detail = {}  # number -> the CancelledReceipt row explaining it
    for row in db.query(models.CancelledReceipt).filter(models.CancelledReceipt.receipt_type == receipt_type):
        core = _numeric_core(row.invoice_no)
        if core is not None:
            cancelled_detail[core] = row

    checked_count = hi - lo + 1
    missing_nums = []
    cancelled_in_range = []
    for n in range(lo, hi + 1):
        if n in sold:
            continue
        if n in cancelled_detail:
            row = cancelled_detail[n]
            cancelled_in_range.append({
                "number": str(n).zfill(width),
                "date": row.cancelled_date.strftime("%b %d, %Y") if row.cancelled_date else "",
                "reason": row.reason or "",
            })
            continue
        missing_nums.append(n)

    return {
        "receipt_type": receipt_type,
        "checked_count": checked_count,
        "accounted_count": checked_count - len(missing_nums),
        "missing_count": len(missing_nums),
        "missing": [str(n).zfill(width) for n in missing_nums],
        "cancelled_in_range": cancelled_in_range,
    }


@router.get("/pos/invoice-gaps", response_class=HTMLResponse)
def invoice_gaps(
    request: Request, receipt_types: list[str] = Query(default=[]), range_from: str = "", range_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Which numbers in a booklet's range are unaccounted for — not a real
    sale/refund/exchange AND not logged as cancelled/spoiled. The BIR-style
    check ("every number issued either sold or explained") run over a range
    instead of one at a time. Runs against each booklet picked, since a
    number range doesn't mean anything shared across booklets — DRS 52260
    and DRB 52260 are two different physical receipts with their own history.
    """
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)

    picked = [rt.strip().upper() for rt in receipt_types if rt.strip()]
    picked = [rt for rt in RECEIPT_TYPES if rt in picked]  # de-dupe, keep RECEIPT_TYPES' order
    range_from = (range_from or "").strip()
    range_to = (range_to or "").strip()
    error = None
    results = []
    total_missing = 0

    if picked and range_from and range_to:
        if not (range_from.isdigit() and range_to.isdigit()):
            error = "From and To must be plain numbers, e.g. 34451."
        else:
            lo, hi = int(range_from), int(range_to)
            if lo > hi:
                lo, hi = hi, lo
            if hi - lo + 1 > INVOICE_GAP_RANGE_LIMIT:
                error = f"That's {hi - lo + 1:,} numbers — narrow it to {INVOICE_GAP_RANGE_LIMIT:,} or fewer at a time."
            else:
                width = max(len(range_from), len(range_to))
                results = [_invoice_gap_check(db, rt, lo, hi, width) for rt in picked]
                total_missing = sum(r["missing_count"] for r in results)

    return templates.TemplateResponse(
        "pos/invoice_gaps.html",
        {
            "request": request, "app_name": request.app.title, "user": user,
            "receipt_types": RECEIPT_TYPES, "picked": picked,
            "range_from": range_from, "range_to": range_to, "error": error,
            "results": results, "total_missing": total_missing,
        },
    )


@router.get("/pos/cancelled-receipts", response_class=HTMLResponse)
def cancelled_receipts_list(
    request: Request, receipt_type: str = "", page: int = 1,
    log_type: str = "", log_no: str = "", back: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """`log_type`/`log_no` pre-fill the "Log a cancelled receipt" form and
    `back` is where logging it returns to — both set by Find Missing
    Numbers' "Log as cancelled", so logging a gap lands back on the gap
    results instead of here."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    page = max(page, 1)
    query = db.query(models.CancelledReceipt)
    if receipt_type:
        query = query.filter(models.CancelledReceipt.receipt_type == receipt_type)
    total = query.count()
    pages = max((total + 14) // 15, 1)
    page = min(page, pages)
    rows = (
        query.order_by(models.CancelledReceipt.cancelled_date.desc(), models.CancelledReceipt.id.desc())
        .offset((page - 1) * 15).limit(15).all()
    )
    return templates.TemplateResponse(
        "pos/cancelled_receipts.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "rows": rows, "receipt_type": receipt_type, "receipt_types": RECEIPT_TYPES,
         "page": page, "pages": pages, "total": total, "today": datetime.now(MANILA).date().isoformat(),
         "log_type": (log_type or "").strip().upper(), "log_no": (log_no or "").strip(),
         "back": safe_back_url(back, "")},
    )


@router.post("/pos/cancelled-receipts")
def cancelled_receipts_create(
    request: Request, receipt_type: str = Form(...), invoice_no: str = Form(...),
    cancelled_date: str = Form(""), reason: str = Form(""), back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    receipt_type = (receipt_type or "").strip().upper()
    invoice_no = (invoice_no or "").strip()
    if not receipt_type or not invoice_no:
        return RedirectResponse(url_with("/pos/cancelled-receipts", error="Receipt type and invoice # are required.",
                                         back=safe_back_url(back, "")), status_code=302)
    try:
        c_date = date.fromisoformat(cancelled_date) if cancelled_date else datetime.now(MANILA).date()
    except ValueError:
        c_date = datetime.now(MANILA).date()

    row = models.CancelledReceipt(
        receipt_type=receipt_type, invoice_no=invoice_no, cancelled_date=c_date,
        reason=(reason or "").strip() or None, recorded_by_id=user.id,
    )
    db.add(row)
    db.flush()
    audit.record(
        db, user=user, request=request, action="create", entity_type="cancelled_receipt",
        entity_id=row.id, entity_label=f"{receipt_type} {invoice_no}",
        summary=f"Logged cancelled/unused receipt {receipt_type} #{invoice_no}" + (f" — {row.reason}" if row.reason else ""),
    )
    db.commit()
    return RedirectResponse(safe_back_url(back, "/pos/cancelled-receipts"), status_code=302)


@router.post("/pos/cancelled-receipts/{row_id:int}/delete")
def cancelled_receipts_delete(row_id: int, request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/pos", status_code=302)
    row = db.get(models.CancelledReceipt, row_id)
    if row:
        audit.record(
            db, user=user, request=request, action="delete", entity_type="cancelled_receipt",
            entity_id=row.id, entity_label=f"{row.receipt_type} {row.invoice_no}",
            summary=f"Removed cancelled-receipt log entry {row.receipt_type} #{row.invoice_no} (data-entry correction)",
        )
        db.delete(row)
        db.commit()
    return RedirectResponse(safe_back_url(back, "/pos/cancelled-receipts"), status_code=302)


@router.get("/pos/lookup")
def pos_lookup(invoice: str = "", receipt_type: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Find an original SALE by invoice number, for refund/exchange.

    Invoice numbers only repeat across booklets (DRS 255 and DRB 255 are
    different receipts), so a bare number can now legitimately match more
    than one sale. Returning whichever came first would refund the wrong
    receipt, so an ambiguous number comes back asking which booklet instead.
    A number typed with its booklet already picked resolves directly.
    """
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    invoice = (invoice or "").strip()
    receipt_type = (receipt_type or "").strip()
    query = db.query(models.Sale).filter(
        models.Sale.invoice_no == invoice,
        models.Sale.txn_type == "sale",
        models.Sale.is_voided.is_(False),
    )
    if receipt_type:
        query = query.filter(models.Sale.receipt_type == receipt_type)
    matches = query.all()
    if len(matches) > 1:
        return {
            "found": False,
            "ambiguous": True,
            "booklets": sorted({m.receipt_type or "(no booklet)" for m in matches}),
        }
    sale = matches[0] if matches else None
    if not sale:
        return {"found": False}
    lines = [{
        "product_id": l.product_id,
        "name": l.product_name,
        "unit_name": l.unit_name,
        "factor": float(l.unit_factor or 1),
        "qty": float(l.qty or 0),
        "unit_price": float(l.unit_price or 0),
        "is_vat": bool(l.is_vat),
    } for l in sale.lines]
    # What's still owed on this sale — lets the delivery screen offer COD only
    # when there is actually a balance for the driver to collect.
    paid = (
        db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
        .filter(models.ReceivableSettlement.sale_id == sale.id)
        .scalar()
    )
    outstanding = Decimal(str(sale.receivable_amount or 0)) - Decimal(str(paid or 0))
    return {
        "found": True,
        "sale_id": sale.id,
        "invoice_no": sale.invoice_no,
        "customer_name": sale.customer_name or "",
        "date": sale.created_at.strftime("%b %d, %Y %I:%M %p") if sale.created_at else "",
        "outstanding": float(outstanding if outstanding > 0 else 0),
        "lines": lines,
    }


@router.post("/pos/refund")
def pos_refund(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    orig = db.get(models.Sale, int(data.get("sale_id") or 0)) if data.get("sale_id") else None
    items = data.get("items") or []
    if not items:
        return JSONResponse({"ok": False, "error": "Select at least one item to refund."}, status_code=400)

    # The cashier's own invoice # (e.g. "45") wins when they typed one; only
    # auto-generate a reference (REF-45, or a sequential fallback) if they left it blank.
    typed_invoice = (data.get("invoice_no") or "").strip()
    typed_receipt_type = (data.get("receipt_type") or "").strip() or None
    if typed_invoice and _invoice_taken(db, typed_invoice, typed_receipt_type):
        return JSONResponse(
            {"ok": False, "error": f"Invoice number '{typed_invoice}' is already used"
                                   + (f" in the {typed_receipt_type} booklet." if typed_receipt_type else ".")},
            status_code=400,
        )

    # Same as a normal sale: a typed customer name gets its own Customer
    # record (created if new), not just free text on the receipt — otherwise
    # it can't show up in the Customers list or their purchase history.
    typed_customer_name = (data.get("customer_name") or "").strip()
    typed_customer = get_or_create_customer(db, typed_customer_name) if (not orig and typed_customer_name) else None

    refund = models.Sale(
        txn_type="refund",
        original_sale_id=orig.id if orig else None,
        customer_name=(orig.customer_name if orig else (typed_customer.name if typed_customer else None)),
        customer_id=(orig.customer_id if orig else (typed_customer.id if typed_customer else None)),
        cashier_id=user.id,
        # No matched invoice means these items — and their prices — came from
        # an inventory search the cashier typed in, not a verified original
        # sale line. Flagged so it surfaces in Notifications for a spot-check.
        no_invoice_return=(orig is None),
        receipt_type=(data.get("receipt_type") or "").strip() or None,
    )
    db.add(refund)

    total = Decimal("0")       # net (VAT-exclusive) value of the refunded items
    vat_base = Decimal("0")    # the part of that which was sold with VAT on top
    return_movements = []      # get the refund's invoice # as ref once it has one
    for it in items:
        qty = _dec(it.get("qty"))
        if qty <= 0:
            continue
        unit_price = _dec(it.get("unit_price"))
        factor = _dec(it.get("factor"), "1")
        is_vat = bool(it.get("is_vat"))
        value = qty * unit_price
        total += value
        if is_vat:
            vat_base += value
        product = db.get(models.Product, int(it["product_id"]), with_for_update=True) if it.get("product_id") else None
        refund_unit_cost = Decimal("0")
        if product and not product.is_service:   # a service never went into stock
            factor = _resolve_unit_factor(product, it.get("unit_name"), factor)
            _add_stock(product, qty * factor)
            refund_unit_cost = Decimal(str(product.cost_price or 0))
            mv = models.StockMovement(
                product_id=product.id, qty_base=qty * factor, reason="refund",
                unit_cost=refund_unit_cost, value=qty * factor * refund_unit_cost,
            )
            db.add(mv)
            return_movements.append(mv)
        refund.lines.append(models.SaleLine(
            product_id=product.id if product else None,
            product_name=it.get("name") or "Item",
            unit_name=it.get("unit_name"),
            unit_factor=factor,
            qty=qty,
            unit_price=unit_price,
            discount=Decimal("0"),
            line_total=_money(-value),
            is_vat=is_vat,
            unit_cost=_money(refund_unit_cost),  # the cost the goods come back in at — see accounting.sale_cogs
        ))

    if total <= 0:
        return JSONResponse({"ok": False, "error": "Nothing to refund."}, status_code=400)

    # Prices already include VAT, so the customer gets back exactly what they
    # paid; the VAT portion is extracted out of that amount for reporting.
    gross = _money(total)
    vat = _vat_of(vat_base)

    # Which channel the money actually went out through — defaults to cash,
    # but the cashier can pick GCash/Bank Transfer/Cheque just as easily.
    # (Credit doesn't apply here — there's nothing new being sold to owe
    # against, so there's no receivable for it to sit on.)
    method = (data.get("payment_method") or "cash").strip().lower()
    if method not in ("cash", "gcash", "maya", "other_ewallet", "bank_transfer", "cheque"):
        method = "cash"

    refund.subtotal = -gross
    refund.net_amount = -(gross - vat)
    refund.vat_amount = -vat
    refund.total = -gross

    # If the original sale is still owed on (bought on credit, not yet paid
    # off), the returned goods were never actually paid for — so the refund
    # reduces that credit balance first, instead of paying cash out for
    # something no cash was ever collected for. Only whatever's left over
    # (if the return is worth more than what's still owed) pays out.
    applied_to_credit = Decimal("0")
    if orig:
        outstanding = _sale_outstanding(db, orig)
        if outstanding > 0:
            applied_to_credit = min(gross, outstanding)
    cash_out = gross - applied_to_credit

    refund.payment_method = (
        ("Applied to credit" if cash_out <= 0 else METHOD_LABELS[method] + " refund + credit applied")
        if applied_to_credit > 0 else METHOD_LABELS[method] + " refund"
    )
    refund.amount_tendered = Decimal("0")
    refund.change_amount = cash_out  # only the leftover, if any, paid out to customer
    db.flush()
    if applied_to_credit > 0:
        db.add(models.ReceivableSettlement(
            sale_id=orig.id, method="credit_note", amount=applied_to_credit,
            source_sale_id=refund.id, cashier_id=user.id,
        ))
    # Point the refund at the invoice it came from (REF-45); fall back to a
    # sequential number for refunds with no original invoice.
    refund.invoice_no = typed_invoice or _linked_ref(db, "REF", orig) or f"REF-{refund.id:06d}"
    for mv in return_movements:
        mv.ref = _display_invoice(refund)
    try:
        accounting.post_return(db, refund, method=method, credit_applied=applied_to_credit, entered_by_id=user.id)
    except accounting.PostingError:
        pass  # never blocks the refund — same rule as sales
    db.commit()
    return {"ok": True, "sale_id": refund.id, "invoice_no": refund.invoice_no}


@router.post("/pos/exchange")
def pos_exchange(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    orig = db.get(models.Sale, int(data.get("sale_id") or 0)) if data.get("sale_id") else None
    returned = data.get("returned_items") or []
    new_lines = data.get("new_lines") or []
    if not returned and not new_lines:
        return JSONResponse({"ok": False, "error": "Nothing to exchange."}, status_code=400)
    qty_err = _whole_qty_error(db, new_lines)
    if qty_err:
        return JSONResponse({"ok": False, "error": qty_err}, status_code=400)

    typed_invoice = (data.get("invoice_no") or "").strip()
    typed_receipt_type = (data.get("receipt_type") or "").strip() or None
    if typed_invoice and _invoice_taken(db, typed_invoice, typed_receipt_type):
        return JSONResponse(
            {"ok": False, "error": f"Invoice number '{typed_invoice}' is already used"
                                   + (f" in the {typed_receipt_type} booklet." if typed_receipt_type else ".")},
            status_code=400,
        )

    # Same as a normal sale: a typed customer name gets its own Customer
    # record (created if new), not just free text on the receipt — otherwise
    # it can't show up in the Customers list or their purchase history.
    typed_customer_name = (data.get("customer_name") or "").strip()
    typed_customer = get_or_create_customer(db, typed_customer_name) if (not orig and typed_customer_name) else None

    ex = models.Sale(
        txn_type="exchange",
        original_sale_id=orig.id if orig else None,
        customer_name=(orig.customer_name if orig else (typed_customer.name if typed_customer else None)),
        customer_id=(orig.customer_id if orig else (typed_customer.id if typed_customer else None)),
        cashier_id=user.id,
        # See pos_refund: no matched invoice means the returned item(s) and
        # their price(s) came from an inventory search, not a verified sale
        # line — flagged for a Notifications spot-check.
        no_invoice_return=(orig is None and bool(returned)),
        receipt_type=(data.get("receipt_type") or "").strip() or None,
    )
    db.add(ex)

    vat_applied = bool(data.get("vat_applied"))   # VAT on the amount actually due, see below
    exchange_movements = []   # get the exchange's invoice # as ref once it has one
    returned_total = Decimal("0")
    new_total = Decimal("0")

    for it in returned:
        qty = _dec(it.get("qty"))
        if qty <= 0:
            continue
        unit_price = _dec(it.get("unit_price"))
        factor = _dec(it.get("factor"), "1")
        value = qty * unit_price
        returned_total += value
        product = db.get(models.Product, int(it["product_id"]), with_for_update=True) if it.get("product_id") else None
        ex_return_cost = Decimal("0")
        if product and not product.is_service:
            factor = _resolve_unit_factor(product, it.get("unit_name"), factor)
            _add_stock(product, qty * factor)
            ex_return_cost = Decimal(str(product.cost_price or 0))
            mv = models.StockMovement(
                product_id=product.id, qty_base=qty * factor, reason="exchange-return",
                unit_cost=ex_return_cost, value=qty * factor * ex_return_cost,
            )
            db.add(mv)
            exchange_movements.append(mv)
        ex.lines.append(models.SaleLine(
            product_id=product.id if product else None, product_name=it.get("name") or "Item",
            unit_name=it.get("unit_name"), unit_factor=factor, qty=-qty, unit_price=unit_price,
            discount=Decimal("0"), line_total=_money(-value), is_vat=bool(it.get("is_vat")),
            unit_cost=_money(ex_return_cost),
        ))

    for ln in new_lines:
        qty = _dec(ln.get("qty"))
        if qty <= 0:
            continue
        unit_price = _dec(ln.get("unit_price"))
        factor = _dec(ln.get("factor"), "1")
        discount = _dec(ln.get("discount"))
        if (ln.get("tier") or "") == "freebie":   # 🎁 always ₱0 — see _finalize_sale
            unit_price = discount = Decimal("0")
        is_vat = vat_applied   # per-line flag for reporting; see below for the actual VAT charged
        lt = qty * unit_price - discount
        if lt < 0:
            lt = Decimal("0")
        new_total += lt
        product = db.get(models.Product, int(ln["product_id"]), with_for_update=True) if ln.get("product_id") else None
        ex_sale_cost = Decimal("0")
        if product and not product.is_service:
            factor = _resolve_unit_factor(product, ln.get("unit_name"), factor)
            base_qty = qty * factor
            _make_available(db, product, base_qty, ref=None, note="Auto-opened for loose exchange item")
            _deduct_stock(product, base_qty)  # oversell allowed — see _finalize_sale
            ex_sale_cost = Decimal(str(product.cost_price or 0))
            mv = models.StockMovement(
                product_id=product.id, qty_base=-base_qty, reason="exchange-sale",
                unit_cost=ex_sale_cost, value=-base_qty * ex_sale_cost,
            )
            db.add(mv)
            exchange_movements.append(mv)
        ex.lines.append(models.SaleLine(
            product_id=product.id if product else None, product_name=ln.get("name") or "Item",
            unit_name=ln.get("unit_name"), unit_factor=factor, qty=qty, unit_price=unit_price,
            discount=discount, line_total=_money(lt), is_vat=is_vat,
            price_tier=(ln.get("tier") or "fixed"), unit_cost=_money(ex_sale_cost),
        ))

    # Both sides are already VAT-inclusive. VAT is extracted from the amount
    # actually changing hands now (the difference) — not from the new items'
    # total on its own — since that's the number on the receipt the customer
    # is being asked to pay (or refunded).
    diff = _money(new_total - returned_total)  # >0 customer pays, <0 cash refund
    if vat_applied:
        vat_amt = _vat_of(abs(diff))
        vat_signed = vat_amt if diff >= 0 else -vat_amt
    else:
        vat_signed = Decimal("0")

    ex.subtotal = _money(new_total)
    ex.vat_amount = vat_signed
    ex.net_amount = diff - vat_signed
    ex.total = diff
    pending_cheque = None   # filled in below if the customer owes and pays by cheque
    pending_credit_note = None   # filled in below if a refund gets applied to an old credit balance
    if diff > 0:
        # Same channels a normal sale accepts, since this is genuinely money
        # the customer still owes: Cash/GCash/Bank Transfer settle now;
        # Cheque and Credit both sit as a receivable until cleared/paid off.
        method = (data.get("payment_method") or "cash").strip().lower()
        if method not in ("cash", "gcash", "maya", "other_ewallet", "bank_transfer", "cheque", "receivable"):
            method = "cash"
        if method in ("cheque", "receivable") and not ex.customer_id:
            return JSONResponse({"ok": False, "error": "Cheque or Credit needs a customer name."}, status_code=400)

        if method == "receivable":
            ex.receivable_amount = diff
            ex.amount_tendered = Decimal("0")
            ex.change_amount = Decimal("0")
            ex.payment_method = METHOD_LABELS[method]
            customer = db.get(models.Customer, ex.customer_id)
            days = customer.credit_days if customer and customer.credit_days is not None else 15
            ex.due_date = date.today() + timedelta(days=int(days))
        elif method == "cheque":
            raw_date = (data.get("cheque_date") or "").strip()
            try:
                cheque_date = date.fromisoformat(raw_date)
            except ValueError:
                return JSONResponse({"ok": False, "error": "Enter a valid cheque date (the date printed on the cheque)."}, status_code=400)
            ex.receivable_amount = diff   # not cash in hand until it clears — see _finalize_sale
            ex.amount_tendered = Decimal("0")
            ex.change_amount = Decimal("0")
            ex.payment_method = METHOD_LABELS[method]
            pending_cheque = {
                "amount": diff, "cheque_date": cheque_date,
                "bank": (data.get("bank") or "").strip() or None,
                "cheque_no": (data.get("cheque_no") or "").strip() or None,
            }
        else:
            # Cash is the only method where "handed over more than owed, give
            # change back" is a real physical thing — GCash/Bank Transfer are
            # exact-amount transfers, so those still just charge the difference.
            if method == "cash":
                # Amount received is optional — just for change. Left blank or
                # under what's owed, assume they were handed exactly the amount due.
                tendered = _dec(data.get("amount_tendered"))
                if tendered < diff:
                    tendered = diff
            else:
                tendered = diff
            change = _money(tendered - diff)
            ref_no = (data.get("ref_no") or "").strip() or None
            ex.payments.append(models.Payment(method=method, amount=_money(tendered), ref_no=ref_no))
            ex.amount_tendered = _money(tendered)
            ex.change_amount = change
            ex.payment_method = METHOD_LABELS[method]
    elif diff < 0:
        # Money going back OUT to the customer — unless the original sale
        # is still owed on (bought on credit, unpaid), in which case the
        # returned goods were never actually paid for, so this reduces that
        # credit balance first instead of paying cash for it. Only whatever's
        # left over (return worth more than what's still owed) pays out.
        method = (data.get("payment_method") or "cash").strip().lower()
        if method not in ("cash", "gcash", "maya", "other_ewallet", "bank_transfer", "cheque"):
            method = "cash"
        gross = -diff
        applied_to_credit = Decimal("0")
        if orig:
            outstanding = _sale_outstanding(db, orig)
            if outstanding > 0:
                applied_to_credit = min(gross, outstanding)
        cash_out = gross - applied_to_credit

        ex.amount_tendered = Decimal("0")
        ex.change_amount = cash_out  # only the leftover, if any, paid out to customer
        ex.payment_method = (
            ("Applied to credit" if cash_out <= 0 else METHOD_LABELS[method] + " refund + credit applied")
            if applied_to_credit > 0 else METHOD_LABELS[method] + " refund"
        )
        if applied_to_credit > 0:
            pending_credit_note = applied_to_credit
    else:
        ex.payment_method = "Even exchange"

    db.flush()
    # Same idea as refunds: point the exchange at the invoice it came from.
    ex.invoice_no = typed_invoice or _linked_ref(db, "EXC", orig) or f"EXC-{ex.id:06d}"
    for mv in exchange_movements:
        mv.ref = _display_invoice(ex)
    if pending_cheque:
        cheque_pdc = models.PostDatedCheque(
            direction="received", amount=_money(pending_cheque["amount"]),
            bank=pending_cheque["bank"], cheque_no=pending_cheque["cheque_no"],
            cheque_date=pending_cheque["cheque_date"],
            sale_id=ex.id, customer_id=ex.customer_id, created_by=user.id,
        )
        db.add(cheque_pdc)
        db.flush()
        db.add(models.PdcApplication(pdc_id=cheque_pdc.id, sale_id=ex.id, amount=_money(pending_cheque["amount"])))
    if pending_credit_note:
        db.add(models.ReceivableSettlement(
            sale_id=orig.id, method="credit_note", amount=pending_credit_note,
            source_sale_id=ex.id, cashier_id=user.id,
        ))
    try:
        accounting.post_return(db, ex, method=(data.get("payment_method") or "cash").strip().lower(),
                               credit_applied=pending_credit_note or Decimal("0"), entered_by_id=user.id)
    except accounting.PostingError:
        pass  # never blocks the exchange — same rule as sales
    db.commit()
    return {"ok": True, "sale_id": ex.id, "invoice_no": ex.invoice_no}


def _receipt_ctx(from_: str = "", back: str = "", cust=0, quote=0, thermal=0) -> str:
    """Where a receipt was opened from — the from/back/cust/quote that pick
    receipt.html's "← Back" button — as a query string. Every action taken
    on the receipt (void, the ✎ edits, Edit items, the linked-receipt links)
    carries it along, so coming back to the receipt still offers the way
    back to where the user started (POS, Sales, a customer's history, ...)
    instead of always falling back to Sales."""
    try:
        cust, quote, thermal = int(cust or 0), int(quote or 0), int(thermal or 0)
    except (TypeError, ValueError):
        cust = quote = thermal = 0
    params = [("from", (from_ or "").strip()), ("back", safe_back_url(back, "")),
              ("cust", cust or ""), ("quote", quote or ""), ("thermal", 1 if thermal else "")]
    return urlencode([(k, v) for k, v in params if v])


def _receipt_ctx_from_form(ctx: str) -> str:
    """The `ctx` hidden field a receipt form posts back, re-validated through
    _receipt_ctx rather than trusted as-is."""
    fields = dict(parse_qsl(ctx or ""))
    return _receipt_ctx(fields.get("from", ""), fields.get("back", ""), fields.get("cust", 0),
                        fields.get("quote", 0), fields.get("thermal", 0))


def _receipt_url(sale_id: int, ctx: str = "", **extra) -> str:
    qs = "&".join(part for part in (ctx, urlencode({k: v for k, v in extra.items() if v})) if part)
    return f"/pos/receipt/{sale_id}" + (f"?{qs}" if qs else "")


@router.get("/pos/receipt/{sale_id:int}", response_class=HTMLResponse)
def pos_receipt(
    sale_id: int,
    request: Request,
    from_: str = Query("", alias="from"),
    back: str = "",
    cust: int = 0,
    quote: int = 0,
    thermal: int = 0,
    void_error: str = "",
    unvoid_error: str = "",
    edit_date_error: str = "",
    edit_items_error: str = "",
    edit_payment_error: str = "",
    edit_invoice_error: str = "",
    edit_customer_error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    # Refunds/exchanges made FROM this invoice (there can be more than one —
    # e.g. two separate partial refunds over time).
    linked = (
        db.query(models.Sale)
        .filter(models.Sale.original_sale_id == sale.id)
        .order_by(models.Sale.id)
        .all()
    )
    # If this receipt IS a refund/exchange, the invoice it came from.
    original = db.get(models.Sale, sale.original_sale_id) if sale.original_sale_id else None

    # DR <-> SI cross-references (see credits.issue_si / accounting.post_si_conversion):
    # if this receipt IS an SI issued to recognize VAT on one or more DRs, which
    # DR(s) it documents; if this receipt IS a DR, the SI (if any) since issued
    # to cover it — a DR can only ever be covered once, so at most one.
    si_covers = []
    si_covered_by = None
    if sale.txn_type == "si":
        si_covers = (
            db.query(models.Sale)
            .join(models.SiApplication, models.SiApplication.dr_sale_id == models.Sale.id)
            .filter(models.SiApplication.si_sale_id == sale.id)
            .order_by(models.Sale.id)
            .all()
        )
    else:
        covering = (
            db.query(models.SiApplication)
            .filter(models.SiApplication.dr_sale_id == sale.id)
            .first()
        )
        si_covered_by = db.get(models.Sale, covering.si_sale_id) if covering else None

    # Live outstanding credit (original minus every payment collected since),
    # instead of the frozen amount recorded at the moment of sale.
    credit_paid = (
        db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
        .filter(models.ReceivableSettlement.sale_id == sale.id)
        .scalar()
    )
    credit_outstanding = (sale.receivable_amount or Decimal("0")) - Decimal(str(credit_paid or 0))

    # Existing names, for the customer-correction field's autocomplete —
    # typing a fresh name silently creates a customer, so offering what's
    # already on file is what stops "J. Santos" and "J Santos" becoming two
    # accounts. Only loaded for the staff who can actually see that field.
    customer_names = (
        [c.name for c in db.query(models.Customer.name).order_by(models.Customer.name).all()]
        if is_staff(user) else []
    )

    return templates.TemplateResponse(
        "receipt.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "sale": sale, "from": from_, "back": safe_back_url(back, ""), "cust": cust, "quote": quote, "thermal": thermal,
         "receipt_ctx": _receipt_ctx(from_, back, cust, quote, thermal),
         # Same origin without the thermal flag — for the full-page/thermal
         # toggle and the Edit items page, which is never thermal.
         "receipt_ctx_full": _receipt_ctx(from_, back, cust, quote),
         "linked": linked, "original": original, "credit_outstanding": credit_outstanding,
         "si_covers": si_covers, "si_covered_by": si_covered_by,
         "can_void": _can_void_sale(user), "void_error": VOID_ERRORS.get(void_error),
         "can_unvoid": is_staff(user), "unvoid_error": UNVOID_ERRORS.get(unvoid_error),
         "can_edit_date": is_staff(user), "edit_date_error": EDIT_DATE_ERRORS.get(edit_date_error),
         "can_edit_invoice": is_staff(user), "edit_invoice_error": EDIT_INVOICE_ERRORS.get(edit_invoice_error),
         "can_edit_customer": is_staff(user), "edit_customer_error": EDIT_CUSTOMER_ERRORS.get(edit_customer_error),
         "customer_names": customer_names,
         "today_iso": datetime.now(MANILA).date().isoformat(),
         "can_edit_items": is_staff(user) and (
             _can_edit_return_items(db, sale) if sale.txn_type in ("refund", "exchange")
             else _can_edit_sale_items(db, sale, allow_paid=True)) is None,
         "edit_items_error": EDIT_ITEMS_ERRORS.get(edit_items_error),
         "can_edit_payment": is_staff(user) and _can_edit_sale_payment(db, sale) is None,
         "edit_payment_error": EDIT_ITEMS_ERRORS.get(edit_payment_error),
         "edit_payment_methods": EDIT_PAYMENT_METHODS, "method_labels": METHOD_LABELS,
         "is_credit_sale": (sale.receivable_amount or 0) > 0},
    )


# Phase 1 of Void a Sale: only a clean, standalone "sale" can be voided —
# nothing collected on its credit, no SI issued for it, no linked
# refund/exchange, and no post-dated cheque already touching it. (An unpaid
# credit sale — the order that didn't push through — is fine.) Those cases involve money that's moved somewhere
# else and need to be unwound by hand first; this covers the actual everyday
# case (a same-day data-entry typo caught before anything else built on it).
VOID_ERRORS = {
    "reason": "Enter a reason for voiding this sale.",
    "voided": "This sale is already voided.",
    "type": "Only a plain sale can be voided here — not a refund or exchange.",
    "credit": "Payments have been collected on this sale's credit — undo them on the customer's Credits page first.",
    "si": "An SI has been issued for this sale — void that SI first.",
    "linked": "This sale has a refund or exchange linked to it — that can't be undone, so it can't be voided.",
    "pdc": "This sale has a post-dated cheque still outstanding against it.",
    "denied": "You don't have permission to void sales.",
}

UNVOID_ERRORS = {
    "denied": "You don't have permission to restore a voided sale.",
    "not_voided": "This sale isn't voided.",
    "type": "Only a plain sale can be restored here — not a refund or exchange.",
    "split": "This sale was paid with more than one method — the exact split can't be reconstructed reliably, so it can't be auto-restored.",
    "linked": "A refund or exchange now points at this sale — it can't be restored as-is.",
}

EDIT_DATE_ERRORS = {
    "denied": "You don't have permission to edit a sale's transaction date.",
    "voided": "This sale is voided — its date can't be edited.",
    "invalid": "Enter a valid date.",
    "future": "Transaction date can't be in the future.",
}

EDIT_INVOICE_ERRORS = {
    "denied": "You don't have permission to edit a sale's invoice #.",
    "voided": "This sale is voided — its invoice # can't be edited.",
    "empty": "Invoice # is required.",
    "used": "That invoice # is already used by another sale in the same booklet.",
    "si_locked": "Switching to or from SI isn't supported here — an SI carries its own VAT posting, which needs the proper Issue SI flow instead. Only DRS ⟷ DRB can be corrected on this form.",
}

EDIT_CUSTOMER_ERRORS = {
    "denied": "You don't have permission to edit a sale's customer.",
    "voided": "This sale is voided — its customer can't be edited.",
    "credit": "This sale has a credit balance, so it needs a named customer — "
              "someone has to owe it. Type the correct customer instead of clearing it.",
}

# Editing a sale's items in place is only offered for the simple, common
# case — a same-day walk-in mistake caught before anything else built on
# it. Anything involving credit, a cheque, a split payment, or a linked
# refund/exchange has to go through Void instead: those cases have money or
# stock already moved somewhere an in-place edit can't safely follow.
EDIT_ITEMS_ERRORS = {
    "denied": "You don't have permission to edit a sale's items.",
    "voided": "This sale is voided.",
    "type": "Only a plain sale can be edited here — not a refund or exchange.",
    "credit": "This sale has a credit or cheque payment — void it instead of editing.",
    "split": "This sale was paid with more than one payment method — void it instead of editing.",
    "linked": "This sale has a refund or exchange linked to it — that can't be undone, so it can't be edited here.",
    "pdc": "This sale has a post-dated cheque still outstanding against it.",
    "empty": "A sale needs at least one item.",
    "invalid": "Not a valid payment method to switch to.",
    "needs_customer": "Type a customer name to put this on their credit account.",
    "partially_paid": "This credit sale already has a payment recorded against it — settle or void it instead of switching methods.",
    "return_paid": "A payment was already collected on this invoice's balance — undo it on the customer's Credits page first.",
    "return_si": "An SI has been issued for this exchange — void that SI first.",
    "return_refund_new": "A refund only takes items back — to also give new items, make it an exchange in the POS.",
}


RETURN_METHOD_BY_LABEL = {label: key for key, label in METHOD_LABELS.items()}


def _can_edit_return_items(db: Session, sale: models.Sale, converting: bool = False):
    """Same idea as _can_edit_sale_items, for a refund or exchange slip — so
    a returned item the cashier forgot can be added afterwards. Blocked only
    where re-doing the slip would leave something else pointing at old
    numbers: a cheque, a payment already collected on an exchange's balance,
    an SI issued for it, or more than one payment.

    `converting` is a plain sale getting returned items added (the cashier
    should have ticked Return at the counter): it becomes the exchange the
    POS would have made, so the same checks apply to it."""
    if sale.is_voided:
        return "voided"
    if sale.txn_type not in (("sale",) if converting else ("refund", "exchange")):
        return "type"
    if len(sale.payments) > 1:
        return "split"
    if (
        db.query(models.PostDatedCheque.id)
        .filter(models.PostDatedCheque.sale_id == sale.id,
                models.PostDatedCheque.status.notin_(["cancelled", "bounced"]))
        .first()
    ):
        return "pdc"
    if db.query(models.ReceivableSettlement.id).filter(models.ReceivableSettlement.sale_id == sale.id).first():
        return "return_paid"
    if (db.query(models.SiApplication.id).join(models.Sale, models.Sale.id == models.SiApplication.si_sale_id)
            .filter(models.SiApplication.dr_sale_id == sale.id, models.Sale.is_voided.is_(False)).first()):
        return "return_si"
    if db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first():
        return "linked"
    return None


def _return_method(sale: models.Sale) -> str:
    """The money channel a refund/exchange slip used, read back from what it
    stored: its one payment row, Receivable, or the "<Method> refund" label."""
    if sale.payments:
        return sale.payments[0].method
    if (sale.receivable_amount or 0) > 0:
        return "receivable"
    label = (sale.payment_method or "").replace(" + credit applied", "").replace(" refund", "").strip()
    return RETURN_METHOD_BY_LABEL.get(label, "cash")


def _can_edit_sale_items(db: Session, sale: models.Sale, allow_paid: bool = False):
    """Returns an EDIT_ITEMS_ERRORS key, or None if this sale is eligible for
    in-place item editing. Same underlying restrictions as void (see
    void_sale) — an edit is really "reverse the old lines, apply new ones to
    the same invoice" under the hood, so anywhere void wouldn't be safe,
    editing isn't either. A credit sale is allowed too, but only if NOTHING
    has been paid against it yet — once the customer's started paying it
    down, correcting the total here would leave a settlement referring to
    an amount that no longer matches (same "partially_paid" idea as
    switching a credit sale's payment method back to direct-tender).
    `allow_paid` lifts that for Edit Items itself: the corrected total just
    becomes what's owed, and anything already paid above it goes to the
    customer's credit balance (see edit_sale_items)."""
    if sale.is_voided:
        return "voided"
    if sale.txn_type != "sale":
        return "type"
    is_credit = (sale.receivable_amount or 0) > 0
    if is_credit and not allow_paid:
        settled = (
            db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
            .filter(models.ReceivableSettlement.sale_id == sale.id)
            .scalar()
        )
        if Decimal(str(settled or 0)) > 0:
            return "partially_paid"
    elif len(sale.payments) != 1:
        return "split"
    # A voided refund/exchange already had its own stock/payment effect
    # undone, so it no longer refers to anything real on this sale — only a
    # still-live one is worth blocking a correction over (same reasoning as
    # the cheque check right below, and purchases.py's equivalent).
    if db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first():
        return "linked"
    # Only a still-live cheque (pending/deposited/cleared) is worth blocking
    # over — one that's cancelled or bounced never left a real financial
    # trace, same reasoning as the purchase side's equivalent check.
    if (
        db.query(models.PostDatedCheque.id)
        .filter(
            models.PostDatedCheque.sale_id == sale.id,
            models.PostDatedCheque.status.notin_(["cancelled", "bounced"]),
        )
        .first()
    ):
        return "pdc"
    return None


def _can_edit_sale_payment(db: Session, sale: models.Sale):
    """Same idea as _can_edit_sale_items but WITHOUT the "credit" rejection
    — a credit sale is exactly one of the two directions edit_sale_payment_
    method supports (switching it back to a direct-tender method), so this
    is the looser check the receipt page uses to decide whether to show the
    "edit payment" control at all. The route itself applies the tighter,
    direction-specific checks (e.g. "partially_paid") at submit time."""
    if sale.is_voided:
        return "voided"
    if sale.txn_type != "sale":
        return "type"
    # A voided refund/exchange no longer refers to anything real — see
    # _can_edit_sale_items's identical check just above.
    if db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first():
        return "linked"
    # Only a still-live cheque (pending/deposited/cleared) is worth blocking
    # over — same reasoning as _can_edit_sale_items/void_sale's equivalent check.
    if (
        db.query(models.PostDatedCheque.id)
        .filter(
            models.PostDatedCheque.sale_id == sale.id,
            models.PostDatedCheque.status.notin_(["cancelled", "bounced"]),
        )
        .first()
    ):
        return "pdc"
    is_credit = (sale.receivable_amount or 0) > 0
    if not is_credit and len(sale.payments) != 1:
        return "split"
    return None


@router.post("/pos/receipt/{sale_id:int}/void")
def void_sale(
    sale_id: int,
    request: Request,
    reason: str = Form(""),
    ctx: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), void_error=err), status_code=302)

    if not _can_void_sale(user):
        return _back("denied")
    if sale.is_voided:
        return _back("voided")
    if sale.txn_type != "sale":
        return _back("type")
    reason = (reason or "").strip()
    if not reason:
        return _back("reason")
    # An unpaid credit sale can be voided (the order didn't push through) —
    # but not once money was collected on it or an SI documents it: those
    # have to be undone first, or they'd point at a sale that never happened.
    if (sale.receivable_amount or 0) > 0:
        if db.query(models.ReceivableSettlement.id).filter(models.ReceivableSettlement.sale_id == sale.id).first():
            return _back("credit")
        if (db.query(models.SiApplication.id)
                .join(models.Sale, models.Sale.id == models.SiApplication.si_sale_id)
                .filter(models.SiApplication.dr_sale_id == sale.id, models.Sale.is_voided.is_(False)).first()):
            return _back("si")
    # A voided refund/exchange already had its own effect undone, so it no
    # longer refers to anything real — only a still-live one blocks voiding.
    linked_exists = db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first()
    if linked_exists:
        return _back("linked")
    # Only a still-live cheque (pending/deposited/cleared) is worth blocking
    # over — one that's cancelled or bounced never left a real financial
    # trace, same reasoning as the purchase side's equivalent check.
    pdc_exists = (
        db.query(models.PostDatedCheque.id)
        .filter(
            models.PostDatedCheque.sale_id == sale.id,
            models.PostDatedCheque.status.notin_(["cancelled", "bounced"]),
        )
        .first()
    )
    if pdc_exists:
        return _back("pdc")

    # Hand back only what the sale actually took — a line dated inside a
    # Stock Count took nothing, so voiding it must not add stock either.
    unit_cost_by_pid = {}
    for line in sale.lines:
        if line.product_id:
            unit_cost_by_pid.setdefault(line.product_id, Decimal(str(line.unit_cost or 0)))
    for pid, base_qty in _stock_taken_by_sale(db, sale).items():
        product = db.get(models.Product, pid, with_for_update=True)
        if not product or not base_qty:
            continue
        value_before = Decimal(str(product.total_qty or 0)) * Decimal(str(product.cost_price or 0))
        _add_stock(product, base_qty)
        unit_cost = unit_cost_by_pid.get(pid, Decimal("0"))
        db.add(models.StockMovement(
            product_id=product.id, qty_base=base_qty, reason="void",
            ref=_display_invoice(sale), unit_cost=unit_cost, value=base_qty * unit_cost,
            note=f"Void: {reason}",
        ))
        # The books take the goods back at the sale's cost; the shelf at
        # today's — book the difference so the two stay in step.
        stock_books.book_cost_variance(db, product, value_before=value_before, value_added=base_qty * unit_cost,
                                       ref=_display_invoice(sale), note="Voided sale: cost changed since the sale",
                                       entered_by_id=user.id)
    # Re-date corrections moved stock with their own journal entries; the
    # void hands that stock back too, so their entries are reversed with it.
    for entry in _sale_correction_entries(db, sale):
        if entry.status == "posted":
            accounting.reverse_journal(db, entry, reason=f"{accounting.VOID_REASON_PREFIX}{reason}", entered_by_id=user.id)

    # No settlements/PDC exist at this point (checked above), so any Payment
    # rows here were plain cash/gcash/card/etc. for this sale alone — remove
    # them so cashier-shift and payment-method totals don't still count money
    # attributed to a sale that no longer counts as having happened.
    db.query(models.Payment).filter(models.Payment.sale_id == sale.id).delete(synchronize_session=False)

    sale.is_voided = True
    sale.void_reason = reason[:255]
    sale.voided_at = datetime.now(MANILA)
    sale.voided_by_id = user.id
    # Nothing is owed on a sale that never happened: clear its credit so
    # Credits, Receivables, the dashboard and reminders drop it. Restoring
    # puts it back (see unvoid_sale).
    sale.receivable_amount = Decimal("0")

    # Reverse whatever was posted to the ledger for this sale. A no-op if
    # this sale predates the accounting module (never had a journal entry).
    accounting.reverse_sale_posting(db, sale, reason=f"{accounting.VOID_REASON_PREFIX}{reason}", entered_by_id=user.id)

    audit.record(
        db, user=user, request=request, action="void", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Voided sale {sale.invoice_no}: {reason}",
    )
    db.commit()
    return _back()


@router.post("/pos/receipt/{sale_id:int}/unvoid")
def unvoid_sale(
    sale_id: int,
    request: Request,
    ctx: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Restores a sale that was voided by mistake — the exact inverse of
    void_sale: deducts the stock back out (mirroring the add-back void did),
    recreates its Payment row (void_sale hard-deletes those; sale.payment_method
    and sale.amount_tendered are untouched by voiding, so they're reliable
    enough to rebuild a single-method payment from), reverses the reversing
    journal entry (see accounting.restore_sale_posting), and clears the
    voided flags.

    Admin/manager only — undoing a void without oversight is exactly the
    kind of accidental-click risk this guards against. Refuses a split
    payment (e.g. "Cash + GCash"): the sale only remembers the combined
    total, not each method's share, so reconstructing it exactly isn't
    reliable enough to do silently — and refuses if a refund/exchange now
    points at this sale, same as void_sale's own "linked" check."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), unvoid_error=err), status_code=302)

    if not is_staff(user):
        return _back("denied")
    if not sale.is_voided:
        return _back("not_voided")
    if sale.txn_type != "sale":
        return _back("type")
    if " + " in (sale.payment_method or ""):
        return _back("split")
    # Same reasoning as void_sale's own check: a voided refund/exchange no
    # longer refers to anything real, so it shouldn't keep blocking restore.
    linked_exists = db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first()
    if linked_exists:
        return _back("linked")

    # Take back out exactly what the void handed back (see void_sale).
    handed_back = {}
    for m in (db.query(models.StockMovement)
              .filter(models.StockMovement.ref == _display_invoice(sale), models.StockMovement.reason.in_(("void", "unvoid")))
              .all()):
        handed_back[m.product_id] = handed_back.get(m.product_id, Decimal("0")) + Decimal(str(m.qty_base or 0))
    unit_cost_by_pid = {}
    for line in sale.lines:
        if line.product_id:
            unit_cost_by_pid.setdefault(line.product_id, Decimal(str(line.unit_cost or 0)))
    for pid in unit_cost_by_pid:
        base_qty = handed_back.get(pid, Decimal("0"))
        product = db.get(models.Product, pid, with_for_update=True)
        if not product or base_qty <= 0:
            continue
        _make_available(db, product, base_qty, ref=_display_invoice(sale), note="Auto-opened restoring an un-voided sale")
        value_before = Decimal(str(product.total_qty or 0)) * Decimal(str(product.cost_price or 0))
        _deduct_stock(product, base_qty)
        unit_cost = unit_cost_by_pid[pid]
        db.add(models.StockMovement(
            product_id=product.id, qty_base=-base_qty, reason="unvoid",
            ref=_display_invoice(sale), unit_cost=unit_cost, value=-base_qty * unit_cost,
            note="Restored (un-voided)",
        ))
        stock_books.book_cost_variance(db, product, value_before=value_before, value_added=-base_qty * unit_cost,
                                       ref=_display_invoice(sale), note="Restored sale: cost changed since the sale",
                                       entered_by_id=user.id)
    # Bring back the re-date corrections' entries the void reversed.
    for entry in _sale_correction_entries(db, sale):
        if entry.status == "reversed":
            reversal = (db.query(models.JournalEntry)
                        .filter(models.JournalEntry.is_reversal_of_id == entry.id, models.JournalEntry.status == "posted")
                        .order_by(models.JournalEntry.id.desc()).first())
            if reversal:
                accounting.reverse_journal(db, reversal, reason="Restored (un-voided)", entered_by_id=user.id)

    method_code = next((code for code, label in METHOD_LABELS.items() if label == sale.payment_method), None)
    if method_code in ("receivable", "cheque"):
        # A credit sale: void cleared its credit — the whole sale is owed again.
        sale.receivable_amount = sale.total
        db.add(models.Payment(sale_id=sale.id, method=method_code, amount=sale.total))
    elif method_code:
        db.add(models.Payment(sale_id=sale.id, method=method_code, amount=sale.amount_tendered))

    sale.is_voided = False
    sale.void_reason = None
    sale.voided_at = None
    sale.voided_by_id = None

    accounting.restore_sale_posting(db, sale, reason="Restored (un-voided)", entered_by_id=user.id)

    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Restored voided sale {sale.invoice_no}",
    )
    db.commit()
    return _back()


@router.post("/pos/receipt/{sale_id:int}/edit-invoice")
def edit_sale_invoice(
    sale_id: int,
    request: Request,
    new_invoice_no: str = Form(""),
    new_receipt_type: str = Form(""),
    ctx: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Correct the invoice # — and/or which booklet it was written on — on
    an already-saved sale. For a typo copying the number off the physical
    booklet, or picking DRS when it should've been DRB (or vice versa).
    Staff only, and the number must not already be used in that booklet
    (each booklet numbers independently — see _invoice_taken).

    Switching to or from SI is deliberately not supported here: an SI
    carries its own Output VAT posting (see accounting.post_si_conversion),
    which only the proper Issue SI flow sets up correctly — relabeling a
    booklet here would leave a VAT document with no VAT entry behind it, or
    vice versa. Only a same-family DRS ⟷ DRB correction is allowed."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), edit_invoice_error=err), status_code=302)

    if not is_staff(user):
        return _back("denied")
    if sale.is_voided:
        return _back("voided")

    new_invoice_no = (new_invoice_no or "").strip()
    new_receipt_type = (new_receipt_type or "").strip().upper() or sale.receipt_type
    old_receipt_type = sale.receipt_type
    dr_booklets = ("DRS", "DRB")
    if new_receipt_type != old_receipt_type:
        if new_receipt_type not in dr_booklets or old_receipt_type not in dr_booklets:
            return _back("si_locked")
    if not new_invoice_no:
        return _back("empty")
    if new_invoice_no == sale.invoice_no and new_receipt_type == old_receipt_type:
        return _back()
    if _invoice_taken(db, new_invoice_no, new_receipt_type, exclude_sale_id=sale.id):
        return _back("used")

    old_invoice_no = sale.invoice_no
    old_ref = _display_invoice(sale)
    old_d = stock_dates.local_date(sale.created_at) if sale.created_at else None
    sale.invoice_no = new_invoice_no
    sale.receipt_type = new_receipt_type
    new_ref = _display_invoice(sale)

    # Its stock movements carry the booklet-prefixed invoice # as their Stock
    # Card reference, baked in at posting time (see _display_invoice) —
    # without this, correcting the number here would leave every movement
    # this sale made pointing at paperwork that no longer exists. Same net
    # edit_sale_date casts: this sale's own products, plus the repack rows an
    # auto-opened pack wrote against its sealed source.
    if new_ref != old_ref:
        pids = {l.product_id for l in sale.lines if l.product_id}
        moves = (
            db.query(models.StockMovement)
            .filter(models.StockMovement.ref == old_ref,
                    or_(models.StockMovement.product_id.in_(pids),
                        models.StockMovement.reason.in_(["repack-in", "repack-out"])))
            .all()
        )
        display = func.concat(func.coalesce(models.Sale.receipt_type, ""), models.Sale.invoice_no)
        if db.query(models.Sale.id).filter(display == old_ref, models.Sale.id != sale.id).first():
            # another sale shares the old invoice # — only take the ones on this sale's date
            moves = [m for m in moves if stock_dates.local_date(m.created_at) == old_d]
        for m in moves:
            m.ref = new_ref
    else:
        moves = []

    # Every journal entry already posted for this sale (its own "Sale
    # {invoice}" entry, and any payment settlements on top of it) baked the
    # old invoice # into its description/reference_no at posting time —
    # without this they'd keep showing the old number forever in the
    # General Ledger / Journal Entries, disagreeing with the sale itself.
    # (The booklet prefix was never part of these — only the bare number —
    # so a receipt_type-only correction needs no journal update here.)
    entries = (
        db.query(models.JournalEntry)
        .filter(
            models.JournalEntry.source_type.in_(("sale", "sale_settlement")),
            models.JournalEntry.source_id == sale.id,
        )
        .all()
    )
    for entry in entries:
        if entry.reference_no == old_invoice_no:
            entry.reference_no = new_invoice_no
        if entry.description == f"Sale {old_invoice_no}":
            entry.description = f"Sale {new_invoice_no}"
        elif entry.description == f"Payment on {old_invoice_no}":
            entry.description = f"Payment on {new_invoice_no}"
    changes = {}
    if new_invoice_no != old_invoice_no:
        changes["invoice_no"] = [old_invoice_no, new_invoice_no]
    if new_receipt_type != old_receipt_type:
        changes["receipt_type"] = [old_receipt_type, new_receipt_type]
    if moves:
        changes["stock_movements_retagged"] = len(moves)
    old_display = f"{old_receipt_type or ''}{old_invoice_no}"
    new_display = f"{new_receipt_type or ''}{new_invoice_no}"
    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Corrected invoice # for sale: {old_display} → {new_display}",
        changes=changes,
    )
    db.commit()
    return _back()


@router.post("/pos/receipt/{sale_id:int}/edit-customer")
def edit_sale_customer(
    sale_id: int,
    request: Request,
    new_customer_name: str = Form(""),
    ctx: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Correct who a sale was rung up to — a misspelled name, or the wrong
    customer picked entirely. Staff only.

    On a credit sale this genuinely moves the debt: the customer's statement
    is built from the sales pointing at them, so re-pointing this one moves
    the invoice AND every payment already collected on it (settlements hang
    off the sale, not the customer) onto the corrected account. That's the
    right behaviour for "I picked the wrong customer" — but it's also why
    clearing the name back to Walk-in is refused while credit is outstanding:
    a receivable with nobody attached is money owed by no one.
    """
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), edit_customer_error=err), status_code=302)

    if not is_staff(user):
        return _back("denied")
    if sale.is_voided:
        return _back("voided")

    new_customer_name = (new_customer_name or "").strip()
    old_customer_name = sale.customer_name or "Walk-in"
    if new_customer_name == (sale.customer_name or ""):
        return _back()

    if not new_customer_name:
        if (sale.receivable_amount or Decimal("0")) > 0:
            return _back("credit")
        sale.customer_id = None
        sale.customer_name = None
    else:
        customer = get_or_create_customer(db, new_customer_name)
        sale.customer_id = customer.id if customer else None
        sale.customer_name = new_customer_name

    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Corrected customer on {sale.invoice_no}: {old_customer_name} → {new_customer_name or 'Walk-in'}",
        changes={"customer_name": [old_customer_name, new_customer_name or "Walk-in"]},
    )
    db.commit()
    return _back()


# The movement reasons that make up a transaction's own stock effect, per
# txn_type — what edit_sale_date nets to know where the stock stands before
# settle_redate applies the stock-count rule to the new date.
REDATE_STOCK_REASONS = {
    "sale": ("sale", "sale-edit-reverse", "correction"),
    "exchange": ("exchange-sale", "exchange-return", "correction"),
    "refund": ("refund", "correction"),
}


@router.post("/pos/receipt/{sale_id:int}/edit-date")
def edit_sale_date(
    sale_id: int,
    request: Request,
    new_date: str = Form(""),
    ctx: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Correct the transaction date recorded on an already-saved sale — for
    fixing backlog encoding mistakes (e.g. today's date got left on a sale
    that actually happened last week). Admin/manager only: this quietly
    moves the sale between reporting periods (Sales list, Reports, Inventory
    Adjustments all key off created_at), so it isn't exposed to cashiers the
    way Void is. Only the date changes — the original time-of-day is kept,
    same as a manual DB fix would, so ordering among that day's other sales
    stays sensible."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), edit_date_error=err), status_code=302)

    if not is_staff(user):
        return _back("denied")
    if sale.is_voided:
        return _back("voided")

    try:
        new_d = date.fromisoformat((new_date or "").strip())
    except ValueError:
        return _back("invalid")
    today = datetime.now(MANILA).date()
    if new_d > today:
        return _back("future")

    old_created_at = sale.created_at
    old_time = old_created_at.timetz() if old_created_at else datetime.now(MANILA).timetz()
    new_created_at = datetime.combine(new_d, old_time)
    if new_created_at == old_created_at:
        return _back()

    sale.created_at = new_created_at

    # Its stock movements follow it — the Stock Card shows the invoice date,
    # not when it was encoded or corrected — and if the move crosses the
    # latest stock count its stock effect follows (see stock_dates).
    old_d = old_created_at.astimezone(MANILA).date() if old_created_at else new_d
    ref = _display_invoice(sale)
    pids = {l.product_id for l in sale.lines if l.product_id}
    # A service never took stock, so re-dating it must not settle any.
    pids -= {pid for (pid,) in db.query(models.Product.id).filter(
        models.Product.id.in_(pids or [0]), models.Product.is_service.is_(True))}
    moves = (
        db.query(models.StockMovement)
        .filter(models.StockMovement.ref == ref,
                or_(models.StockMovement.product_id.in_(pids), models.StockMovement.reason.in_(["repack-in", "repack-out"])))
        .all()
    )
    display = func.concat(func.coalesce(models.Sale.receipt_type, ""), models.Sale.invoice_no)
    if db.query(models.Sale.id).filter(display == ref, models.Sale.id != sale.id).first():
        # another sale shares this invoice # — only take the ones on this sale's date
        moves = [m for m in moves if stock_dates.local_date(m.created_at) == old_d]
    for m in moves:
        m.created_at = stock_dates.on_date(m.created_at, new_d)
    # Refunds and exchanges too. A sale's or exchange's line qty is what left
    # (an exchange's returned items are negative), a refund's is what came
    # back — so the natural stock effect is -qty, or +qty for a refund.
    stock_reasons = REDATE_STOCK_REASONS.get(sale.txn_type)
    if stock_reasons:
        sign = Decimal("1") if sale.txn_type == "refund" else Decimal("-1")
        for pid in pids:
            product = db.get(models.Product, pid, with_for_update=True)
            if not product:
                continue
            natural = sign * sum((Decimal(str(l.qty or 0)) * Decimal(str(l.unit_factor or 1)) for l in sale.lines if l.product_id == pid), Decimal("0"))
            current = sum((Decimal(str(m.qty_base or 0)) for m in moves
                           if m.product_id == pid and m.reason in stock_reasons), Decimal("0"))
            stock_dates.settle_redate(db, product, old_date=old_d, new_date=new_d, current_effect=current,
                                      natural_effect=natural, ref=ref, created_at=new_created_at)

    # The journal entry already posted for this sale (revenue, VAT, tender)
    # has its own txn_date, independent of sale.created_at — without this,
    # correcting a backlog sale's date moves it in Sales History/Reports but
    # leaves its VAT sitting in whatever period it was originally entered
    # in, silently splitting one transaction across two VAT periods.
    # Includes the separate "sale_cogs" entries older sales got their cost
    # through (see accounting.sync_sale_cogs) — they belong to the sale's date too.
    for entry in (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.source_type.in_(("sale", "sale_cogs")), models.JournalEntry.source_id == sale.id,
                models.JournalEntry.status == "posted")
        .all()
    ):
        entry.txn_date = new_d
    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Corrected transaction date for sale {sale.invoice_no}",
        changes={"created_at": [old_created_at.isoformat() if old_created_at else None, new_created_at.isoformat()]},
    )
    db.commit()
    return _back()


@router.post("/pos/receipt/{sale_id:int}/edit-payment")
def edit_sale_payment_method(
    sale_id: int, request: Request,
    new_method: str = Form(""),
    customer_name: str = Form(""),
    ctx: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    """Correct the payment method on an already-finalized sale — e.g. the
    cashier rang it up as Cash by mistake when the customer actually paid
    GCash, or a walk-in cash sale actually needs to go on the customer's
    credit account instead. Two directions, each with its own eligibility:

    Direct-tender <-> direct-tender (e.g. Cash -> GCash): same guard as
    item editing (_can_edit_sale_items) — a single-payment, non-credit,
    non-voided, non-linked plain sale, since this is really "reverse the
    old payment, apply the new one" under the hood.

    Direct-tender -> Credit: same guard, PLUS the sale needs a customer
    (typed in if it was a Walk-in sale) so it has somewhere to become an
    outstanding balance. Sets receivable_amount/due_date exactly like a
    credit sale rung up that way from the start.

    Credit -> direct-tender: only if NOTHING has been paid against it yet
    (zero ReceivableSettlement) — once the customer's started paying it
    down, this needs Credits' own tools, not this shortcut. Everything
    else item editing checks (voided/type/linked/PDC) still applies.

    Every path re-posts the ledger: reverse what was posted, then post
    fresh with the corrected method, so the money moves to the right
    account instead of leaving a stale posting behind."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    def _back(err=None):
        return RedirectResponse(_receipt_url(sale_id, _receipt_ctx_from_form(ctx), edit_payment_error=err), status_code=302)

    if not is_staff(user):
        return _back("denied")

    new_method = (new_method or "").strip().lower()
    is_currently_credit = (sale.receivable_amount or 0) > 0

    if is_currently_credit and new_method != "receivable":
        # Credit -> direct-tender. Same base checks as item editing, minus
        # the "credit" one (that's the whole point here) — done by hand
        # instead of calling _can_edit_sale_items, which would reject a
        # credit sale outright.
        if sale.is_voided:
            return _back("voided")
        if sale.txn_type != "sale":
            return _back("type")
        # A voided refund/exchange no longer refers to anything real — same
        # reasoning as _can_edit_sale_items's identical check.
        if db.query(models.Sale.id).filter(models.Sale.original_sale_id == sale.id, models.Sale.is_voided.is_(False)).first():
            return _back("linked")
        # Only a still-live cheque is worth blocking over — same reasoning
        # as _can_edit_sale_items/void_sale/_can_edit_sale_payment's checks.
        if (
            db.query(models.PostDatedCheque.id)
            .filter(
                models.PostDatedCheque.sale_id == sale.id,
                models.PostDatedCheque.status.notin_(["cancelled", "bounced"]),
            )
            .first()
        ):
            return _back("pdc")
        if new_method not in EDIT_PAYMENT_METHODS:
            return _back("invalid")
        settled = (
            db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
            .filter(models.ReceivableSettlement.sale_id == sale.id)
            .scalar()
        )
        if Decimal(str(settled or 0)) > 0:
            return _back("partially_paid")

        sale.receivable_amount = Decimal("0")
        sale.due_date = None
        sale.amount_tendered = sale.total
        sale.change_amount = Decimal("0")
        sale.payment_method = METHOD_LABELS[new_method]
        # Replace the "receivable" payment row, don't add alongside it — a
        # sale left holding both reads as credit AND cash, and can't be
        # switched back later (the single-payment guard rejects it).
        db.query(models.Payment).filter(models.Payment.sale_id == sale.id).delete(synchronize_session=False)
        db.add(models.Payment(sale_id=sale.id, method=new_method, amount=sale.total))

        accounting.reverse_sale_posting(db, sale, reason=f"Payment method corrected: receivable -> {new_method}", entered_by_id=user.id, same_date=True)
        try:
            accounting.post_sale(db, sale, method_rows=[(new_method, sale.total)], receivable_amount=Decimal("0"), entered_by_id=user.id)
        except accounting.PostingError:
            pass
        audit.record(
            db, user=user, request=request, action="update", entity_type="sale",
            entity_id=sale.id, entity_label=sale.invoice_no,
            summary=f"Corrected payment method for sale {sale.invoice_no}: receivable → {new_method}",
            changes={"payment_method": ["receivable", new_method]},
        )
        db.commit()
        return _back()

    if not is_currently_credit and new_method == "receivable":
        # Direct-tender -> Credit.
        block_reason = _can_edit_sale_items(db, sale)
        if block_reason:
            return _back(block_reason)
        customer_id = sale.customer_id
        if not customer_id:
            typed_name = (customer_name or "").strip()
            if not typed_name:
                return _back("needs_customer")
            customer = get_or_create_customer(db, typed_name)
            customer_id = customer.id
            sale.customer_id = customer_id
            sale.customer_name = customer.name
        customer = db.get(models.Customer, customer_id)
        days = customer.credit_days if customer and customer.credit_days is not None else 15

        old_method = sale.payments[0].method
        db.query(models.Payment).filter(models.Payment.sale_id == sale.id).delete(synchronize_session=False)
        # Same "receivable" payment row a credit sale rung up that way gets,
        # so Dashboard/Cashier Activity count it under Credit.
        db.add(models.Payment(sale_id=sale.id, method="receivable", amount=sale.total))
        sale.receivable_amount = sale.total
        sale.amount_tendered = Decimal("0")
        sale.change_amount = Decimal("0")
        # Terms count from the sale's own date, same as a credit sale rung up
        # that way (backdated ones included) — not from the day it's fixed.
        sale_day = sale.created_at.astimezone(MANILA).date() if sale.created_at else datetime.now(MANILA).date()
        sale.due_date = sale_day + timedelta(days=int(days))
        sale.payment_method = METHOD_LABELS["receivable"]

        accounting.reverse_sale_posting(db, sale, reason=f"Payment method corrected: {old_method} -> receivable", entered_by_id=user.id, same_date=True)
        try:
            accounting.post_sale(db, sale, method_rows=[], receivable_amount=sale.total, entered_by_id=user.id)
        except accounting.PostingError:
            pass
        audit.record(
            db, user=user, request=request, action="update", entity_type="sale",
            entity_id=sale.id, entity_label=sale.invoice_no,
            summary=f"Corrected payment method for sale {sale.invoice_no}: {old_method} → receivable (due {sale.due_date})",
            changes={"payment_method": [old_method, "receivable"]},
        )
        db.commit()
        return _back()

    # Direct-tender -> direct-tender (unchanged from before).
    block_reason = _can_edit_sale_items(db, sale)
    if block_reason:
        return _back(block_reason)
    if new_method not in EDIT_PAYMENT_METHODS:
        return _back("invalid")

    payment = sale.payments[0]
    old_method = payment.method
    if new_method == old_method:
        return _back()

    payment.method = new_method
    sale.payment_method = METHOD_LABELS[new_method]

    accounting.reverse_sale_posting(db, sale, reason=f"Payment method corrected: {old_method} -> {new_method}", entered_by_id=user.id, same_date=True)
    try:
        accounting.post_sale(
            db, sale, method_rows=[(new_method, sale.total)], receivable_amount=Decimal("0"), entered_by_id=user.id,
        )
    except accounting.PostingError:
        pass

    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Corrected payment method for sale {sale.invoice_no}: {old_method} → {new_method}",
        changes={"payment_method": [old_method, new_method]},
    )
    db.commit()
    return _back()


@router.get("/pos/receipt/{sale_id:int}/edit", response_class=HTMLResponse)
def edit_sale_items_form(
    sale_id: int,
    request: Request,
    from_: str = Query("", alias="from"),
    back: str = "",
    cust: int = 0,
    quote: int = 0,
    with_return: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)
    ctx = _receipt_ctx(from_, back, cust, quote)
    if not is_staff(user):
        return RedirectResponse(_receipt_url(sale_id, ctx, edit_items_error="denied"), status_code=302)
    converting = sale.txn_type == "sale" and bool(with_return)
    if sale.txn_type in ("refund", "exchange") or converting:
        block_reason = _can_edit_return_items(db, sale, converting=converting)
        if block_reason:
            return RedirectResponse(_receipt_url(sale_id, ctx, edit_items_error=block_reason), status_code=302)
        return templates.TemplateResponse(
            "edit_return.html",
            {
                "request": request, "app_name": request.app.title, "user": user, "sale": sale,
                "receipt_url": _receipt_url(sale_id, ctx),
                "lines_json": json.dumps([{
                    "product_id": ln.product_id, "name": ln.product_name,
                    "unit_name": ln.unit_name or "Unit", "factor": float(ln.unit_factor or 1),
                    "qty": abs(float(ln.qty or 0)), "side": "ret" if (ln.qty or 0) < 0 else "new",
                    "unit_price": float(ln.unit_price or 0), "discount": float(ln.discount or 0),
                    "tier": ln.price_tier or "fixed",
                } for ln in sale.lines]),
                "vat_applied": any(ln.is_vat for ln in sale.lines),
                "method": _return_method(sale),
                "method_label": METHOD_LABELS.get(_return_method(sale), "Cash"),
                "orig": db.get(models.Sale, sale.original_sale_id) if sale.original_sale_id else None,
                "converting": converting,
                "discount_total": float(sale.discount_total or 0),
                "edit_url": url_with(str(request.url), with_return=None),
            },
        )
    block_reason = _can_edit_sale_items(db, sale, allow_paid=True)
    if block_reason:
        return RedirectResponse(_receipt_url(sale_id, ctx, edit_items_error=block_reason), status_code=302)

    lines_payload = []
    for line in sale.lines:
        lines_payload.append({
            "product_id": line.product_id,
            "name": line.product_name,
            "unit_name": line.unit_name or "Unit",
            "factor": float(line.unit_factor or 1),
            "qty": float(line.qty or 0),
            "unit_price": float(line.unit_price or 0),
            "discount": float(line.discount or 0),
            "tier": line.price_tier or "fixed",
        })
    return templates.TemplateResponse(
        "edit_sale.html",
        {
            "request": request, "app_name": request.app.title, "user": user, "sale": sale,
            "receipt_url": _receipt_url(sale_id, ctx),
            "lines_json": json.dumps(lines_payload),
            "vat_applied": bool(sale.lines and sale.lines[0].is_vat),
            "can_add_return": _can_edit_return_items(db, sale, converting=True) is None,
        },
    )


@router.post("/pos/receipt/{sale_id:int}/edit")
def edit_sale_items(sale_id: int, data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return JSONResponse({"ok": False, "error": "Sale not found."}, status_code=404)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS["denied"]}, status_code=403)
    if sale.txn_type in ("refund", "exchange"):
        return _edit_return_items(db, sale, data, request, user)
    if any(ln.get("side") == "ret" for ln in (data.get("lines") or [])):
        return _edit_return_items(db, sale, data, request, user, converting=True)
    block_reason = _can_edit_sale_items(db, sale, allow_paid=True)
    if block_reason:
        return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS[block_reason]}, status_code=400)

    new_lines = data.get("lines") or []
    if not new_lines:
        return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS["empty"]}, status_code=400)
    qty_err = _whole_qty_error(db, new_lines)
    if qty_err:
        return JSONResponse({"ok": False, "error": qty_err}, status_code=400)
    vat_applied = bool(data.get("vat_applied"))
    booklet = (sale.receipt_type or "").strip().upper()
    if booklet in ("DRS", "DRB"):
        vat_applied = False          # same booklet rule as _finalize_sale
    elif booklet == "SI":
        vat_applied = True
    discount_total = _dec(data.get("discount_total"))

    old_total = sale.total
    old_line_count = len(sale.lines)

    ref = _display_invoice(sale)

    # What this sale has actually done to stock so far, per product — the
    # same "net it off the movements" reading edit_sale_date uses. It is not
    # always the line quantities: a line booked while a completed Stock Count
    # already covered this sale's date is deliberately stock-neutral
    # (COUNT_SUPPRESSED_NOTE), and reversing its nominal qty below would hand
    # back stock that never left the shelf.
    sale_moves = (
        db.query(models.StockMovement)
        .filter(models.StockMovement.ref == ref,
                models.StockMovement.reason.in_(["sale", "sale-edit-reverse", "correction"]))
        .all()
    )
    display = func.concat(func.coalesce(models.Sale.receipt_type, ""), models.Sale.invoice_no)
    if sale_moves and db.query(models.Sale.id).filter(display == ref, models.Sale.id != sale.id).first():
        # another sale shares this invoice # — only take the ones on this
        # sale's date, same guard as edit_sale_date/edit_sale_invoice
        sale_d = stock_dates.local_date(sale.created_at) if sale.created_at else None
        sale_moves = [m for m in sale_moves if stock_dates.local_date(m.created_at) == sale_d]
    effect_qty, effect_value = {}, {}
    for m in sale_moves:
        effect_qty[m.product_id] = effect_qty.get(m.product_id, Decimal("0")) + Decimal(str(m.qty_base or 0))
        effect_value[m.product_id] = effect_value.get(m.product_id, Decimal("0")) + (
            Decimal(str(m.value)) if m.value is not None else Decimal("0"))
    # Products the count suppression applies to. Read from the note rather
    # than from a zero net effect: on a sale already edited under the old
    # behaviour the two come apart, and the suppression is still what should
    # govern the corrected line below.
    suppressed_ids = {m.product_id for m in sale_moves if m.note == COUNT_SUPPRESSED_NOTE}

    # Reverse this sale's stock effect first — same mechanics as Void — but
    # keep the original StockMovement rows as history; only add compensating
    # entries, don't delete them. One entry per product, undoing the net
    # measured above rather than re-deriving it from the line quantities, so
    # a sale that was already corrected once (or was never deducted at all)
    # lands back on exactly zero instead of drifting further each time.
    for pid in dict.fromkeys(l.product_id for l in sale.lines if l.product_id):
        qty_back = -effect_qty.get(pid, Decimal("0"))
        value_back = -effect_value.get(pid, Decimal("0"))
        if not qty_back and not value_back:
            continue  # nothing was ever deducted for it — nothing to hand back
        product = db.get(models.Product, pid, with_for_update=True)
        if not product:
            continue
        value_before = Decimal(str(product.total_qty or 0)) * Decimal(str(product.cost_price or 0))
        _add_stock(product, qty_back)
        # Label the row with the cost the reversal actually works out to,
        # so the Stock Card's cost column can't disagree with its own value.
        unit_cost = (value_back / qty_back).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty_back else None
        db.add(models.StockMovement(
            product_id=product.id, qty_base=qty_back, reason="sale-edit-reverse",
            ref=ref, unit_cost=unit_cost, value=value_back,
            note="Reversed for item correction", created_at=sale.created_at,
        ))
        stock_books.book_cost_variance(db, product, value_before=value_before, value_added=value_back, ref=ref,
                                       note="Item correction: cost changed since the sale", stamp=sale.created_at,
                                       entered_by_id=user.id)
    sale.lines = []  # cascade="all, delete-orphan" removes the old rows

    subtotal = Decimal("0")
    for ln in new_lines:
        product = db.get(models.Product, int(ln["product_id"]), with_for_update=True) if ln.get("product_id") else None
        if not product:
            continue
        qty = _dec(ln.get("qty"))
        unit_price = _dec(ln.get("unit_price"))
        factor = _resolve_unit_factor(product, ln.get("unit_name"), _dec(ln.get("factor"), "1"))
        discount = _dec(ln.get("discount"))

        line_total = qty * unit_price - discount
        if line_total < 0:
            line_total = Decimal("0")
        subtotal += line_total

        base_qty = qty * factor
        if product.is_service:
            unit_cost = Decimal("0")   # a service takes no stock — see _finalize_sale
        elif product.id in suppressed_ids:
            # Stayed stock-neutral at checkout and stays stock-neutral now:
            # the Stock Count that covered this sale's date still covers it,
            # so its shelf number already reflects whatever really went out.
            # Deducting the corrected qty here would double it — exactly the
            # double-count the original suppression existed to prevent. The
            # line itself is still recorded (and re-priced) normally.
            unit_cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=Decimal("0"), reason="sale", ref=ref,
                unit_cost=unit_cost, value=Decimal("0"), note=COUNT_SUPPRESSED_NOTE,
                created_at=sale.created_at,
            ))
        else:
            # Cost is read after the replenish on purpose — an auto-opened
            # pack can restate cost_price, and this row (plus the SaleLine
            # below) must carry the post-replenish figure, same as checkout.
            _make_available(db, product, base_qty, ref=ref, note="Auto-opened for a corrected item", created_at=sale.created_at)
            _deduct_stock(product, base_qty)
            unit_cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=-base_qty, reason="sale", ref=ref,
                unit_cost=unit_cost, value=-base_qty * unit_cost, note="Corrected item",
                created_at=sale.created_at,
            ))
        sale.lines.append(models.SaleLine(
            product_id=product.id, product_name=product.name, unit_name=ln.get("unit_name"),
            unit_factor=factor, qty=qty, unit_price=unit_price, discount=discount,
            line_total=_money(line_total), is_vat=vat_applied,
            price_tier=(ln.get("tier") or "fixed"), unit_cost=_money(0 if product.is_service else (product.cost_price or 0)),
        ))

    if not sale.lines:
        db.rollback()
        return JSONResponse({"ok": False, "error": "None of the items matched a real product."}, status_code=400)

    total = subtotal - discount_total
    if total < 0:
        total = Decimal("0")
    vat_amount = _vat_of(total) if vat_applied else Decimal("0")
    net = _money(total) - vat_amount

    sale.subtotal = _money(subtotal)
    sale.discount_total = _money(discount_total)
    sale.vat_amount = vat_amount
    sale.net_amount = _money(net)
    sale.total = _money(total)

    # _can_edit_sale_items guarantees either exactly one non-credit payment,
    # or an unsettled credit sale — auto-adjust whichever one applies to
    # match the corrected total exactly (per shop's own choice: this is a
    # same-day correction, not a new sale).
    if (sale.receivable_amount or 0) > 0:
        sale.receivable_amount = _money(total)
        # _finalize_sale records a Payment row even for a receivable/cheque
        # "method" (see its `for method, amount in method_rows` loop) — keep
        # it in sync too, or it's left showing the pre-edit amount forever.
        for payment in sale.payments:
            if payment.method in ("receivable", "cheque"):
                payment.amount = _money(total)
    else:
        payment = sale.payments[0]
        payment.amount = _money(total)
        sale.amount_tendered = _money(total)
        sale.change_amount = Decimal("0")

    # The original posting (see accounting.post_sale) reflected the
    # pre-correction revenue/VAT/tender split — without re-posting here, the
    # ledger (and anything reading from it, like the VAT Report) keeps
    # showing the old numbers forever, disagreeing with the sale itself.
    # same_date=True keeps the reversal + replacement in the entry's own
    # original period rather than today's, so the mistake and its fix
    # always net to zero within that period.
    accounting.reverse_sale_posting(db, sale, reason=f"Items corrected on sale {sale.invoice_no}", entered_by_id=user.id, same_date=True)
    try:
        accounting.post_sale(
            db, sale, method_rows=[(p.method, p.amount) for p in sale.payments],
            receivable_amount=sale.receivable_amount or Decimal("0"), entered_by_id=user.id,
        )
    except accounting.PostingError:
        pass

    # A credit invoice already paid (part or all) and now corrected below
    # what was paid: the excess is the customer's money — move it off the
    # invoice (a negative "to_credit" settlement, so it reads fully paid)
    # into their credit balance (Dr AR / Cr Customer Deposits). Corrected
    # upward instead, the difference simply shows as owed again.
    moved_to_credit = Decimal("0")
    if (sale.receivable_amount or 0) > 0 and sale.customer:
        paid = Decimal(str(
            db.query(func.coalesce(func.sum(models.ReceivableSettlement.amount), 0))
            .filter(models.ReceivableSettlement.sale_id == sale.id).scalar() or 0
        ))
        if paid > sale.receivable_amount:
            moved_to_credit = paid - sale.receivable_amount
            st = models.ReceivableSettlement(sale_id=sale.id, method="to_credit", amount=-moved_to_credit,
                                             ref_no="to credit balance", cashier_id=user.id)
            db.add(st)
            db.flush()
            row = customer_credit.record(db, kind="invoice_reduced", amount=moved_to_credit, customer=sale.customer,
                                         user=user, sale=sale, settlement=st,
                                         note=f"Total corrected {old_total:,.2f} → {sale.total:,.2f}")
            st.journal_entry_id = row.journal_entry_id

    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=f"Corrected items on sale {sale.invoice_no}: {old_line_count} line(s) → {len(sale.lines)}, total {old_total:g} → {sale.total:g}"
                + (f"; {moved_to_credit:,.2f} already paid moved to the customer's credit balance" if moved_to_credit else ""),
        changes={"total": [str(old_total), str(sale.total)]},
    )
    db.commit()
    return {"ok": True, "sale_id": sale.id}


def _edit_return_items(db: Session, sale: models.Sale, data: dict, request: Request, user, converting: bool = False):
    """Edit items on a refund/exchange slip — mainly to add a returned item
    the cashier forgot. Same "undo, then redo" as edit_sale_items: the slip's
    whole stock effect is reversed (keeping the old movements as history),
    its lines are rebuilt from the edited list, and the money side is worked
    out again the way pos_refund/pos_exchange do it, through the same
    channel the slip used (cash, GCash, credit...). The journal entry is
    reversed and re-posted on the slip's own date.

    `converting`: a plain sale that also had items returned with it (Return
    wasn't ticked at the counter) — it becomes the Sale × Return exchange the
    POS would have recorded, on the same invoice # and date."""
    block_reason = _can_edit_return_items(db, sale, converting=converting)
    if block_reason:
        return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS[block_reason]}, status_code=400)
    lines_in = [ln for ln in (data.get("lines") or []) if _dec(ln.get("qty")) > 0 and ln.get("product_id")]
    if not lines_in:
        return JSONResponse({"ok": False, "error": "Add at least one item."}, status_code=400)
    returned_in = [ln for ln in lines_in if ln.get("side") == "ret"]
    new_in = [ln for ln in lines_in if ln.get("side") != "ret"]
    is_refund = sale.txn_type == "refund"
    if is_refund and new_in:
        return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS["return_refund_new"]}, status_code=400)
    if not returned_in:
        return JSONResponse({"ok": False, "error": "A return or exchange needs at least one returned item."}, status_code=400)
    qty_err = _whole_qty_error(db, new_in)
    if qty_err:
        return JSONResponse({"ok": False, "error": qty_err}, status_code=400)

    vat_applied = bool(data.get("vat_applied"))
    booklet = (sale.receipt_type or "").strip().upper()
    if booklet in ("DRS", "DRB"):
        vat_applied = False
    elif booklet == "SI":
        vat_applied = True

    method = _return_method(sale)          # read before the money fields are reset below
    old_total, old_line_count = sale.total, len(sale.lines)
    ref = _display_invoice(sale)
    orig = db.get(models.Sale, sale.original_sale_id) if sale.original_sale_id else None

    # 1. Undo the slip's stock effect, netted off its own movements.
    moves = (
        db.query(models.StockMovement)
        .filter(models.StockMovement.ref == ref,
                models.StockMovement.reason.in_(["refund", "exchange-return", "exchange-sale",
                                                 "return-edit-reverse", "correction"]
                                                + (["sale", "sale-edit-reverse"] if converting else [])))
        .all()
    )
    display = func.concat(func.coalesce(models.Sale.receipt_type, ""), models.Sale.invoice_no)
    if moves and db.query(models.Sale.id).filter(display == ref, models.Sale.id != sale.id).first():
        sale_d = stock_dates.local_date(sale.created_at) if sale.created_at else None
        moves = [m for m in moves if stock_dates.local_date(m.created_at) == sale_d]
    effect_qty, effect_value = {}, {}
    for m in moves:
        effect_qty[m.product_id] = effect_qty.get(m.product_id, Decimal("0")) + Decimal(str(m.qty_base or 0))
        effect_value[m.product_id] = effect_value.get(m.product_id, Decimal("0")) + (
            Decimal(str(m.value)) if m.value is not None else Decimal("0"))
    # A sale line booked while a Stock Count already covered its date never
    # touched stock (see edit_sale_items) — it stays that way below.
    suppressed_ids = {m.product_id for m in moves if m.note == COUNT_SUPPRESSED_NOTE}
    for pid in effect_qty:
        qty_back, value_back = -effect_qty[pid], -effect_value.get(pid, Decimal("0"))
        if not qty_back and not value_back:
            continue
        product = db.get(models.Product, pid, with_for_update=True)
        if not product:
            continue
        value_before = Decimal(str(product.total_qty or 0)) * Decimal(str(product.cost_price or 0))
        _add_stock(product, qty_back)
        unit_cost = (value_back / qty_back).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if qty_back else None
        db.add(models.StockMovement(
            product_id=product.id, qty_base=qty_back, reason="return-edit-reverse", ref=ref,
            unit_cost=unit_cost, value=value_back, note="Reversed for item correction", created_at=sale.created_at,
        ))
        stock_books.book_cost_variance(db, product, value_before=value_before, value_added=value_back, ref=ref,
                                       note="Item correction: cost changed since the return", stamp=sale.created_at,
                                       entered_by_id=user.id)

    # 2. Undo the money side: payment row, receivable, and any amount this
    #    slip took off the original invoice's balance (redone in step 4).
    old_notes = (db.query(models.ReceivableSettlement)
                 .filter(models.ReceivableSettlement.source_sale_id == sale.id,
                         models.ReceivableSettlement.method == "credit_note").all())
    note_stamp = old_notes[0].created_at if old_notes else sale.created_at
    for st in old_notes:
        db.delete(st)
    sale.payments = []
    sale.receivable_amount = Decimal("0")
    sale.lines = []
    db.flush()

    # 3. Rebuild the lines — returned items back into stock, new ones out.
    returned_total = new_total = Decimal("0")
    for ln in returned_in:
        product = db.get(models.Product, int(ln["product_id"]), with_for_update=True)
        if not product:
            continue
        qty, unit_price = _dec(ln.get("qty")), _dec(ln.get("unit_price"))
        factor = _resolve_unit_factor(product, ln.get("unit_name"), _dec(ln.get("factor"), "1"))
        value = qty * unit_price
        returned_total += value
        cost = Decimal("0")
        if not product.is_service:
            _add_stock(product, qty * factor)
            cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=qty * factor, reason="refund" if is_refund else "exchange-return",
                ref=ref, unit_cost=cost, value=qty * factor * cost, note="Corrected item", created_at=sale.created_at,
            ))
        sale.lines.append(models.SaleLine(
            product_id=product.id, product_name=product.name, unit_name=ln.get("unit_name"), unit_factor=factor,
            qty=-qty, unit_price=unit_price, discount=Decimal("0"), line_total=_money(-value),
            is_vat=vat_applied, unit_cost=_money(cost),
        ))
    for ln in new_in:
        product = db.get(models.Product, int(ln["product_id"]), with_for_update=True)
        if not product:
            continue
        qty, unit_price, discount = _dec(ln.get("qty")), _dec(ln.get("unit_price")), _dec(ln.get("discount"))
        factor = _resolve_unit_factor(product, ln.get("unit_name"), _dec(ln.get("factor"), "1"))
        lt = max(qty * unit_price - discount, Decimal("0"))
        new_total += lt
        cost = Decimal("0")
        if product.id in suppressed_ids:
            cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=Decimal("0"), reason="exchange-sale", ref=ref,
                unit_cost=cost, value=Decimal("0"), note=COUNT_SUPPRESSED_NOTE, created_at=sale.created_at,
            ))
        elif not product.is_service:
            base_qty = qty * factor
            _make_available(db, product, base_qty, ref=ref, note="Auto-opened for a corrected item", created_at=sale.created_at)
            _deduct_stock(product, base_qty)
            cost = Decimal(str(product.cost_price or 0))
            db.add(models.StockMovement(
                product_id=product.id, qty_base=-base_qty, reason="exchange-sale", ref=ref,
                unit_cost=cost, value=-base_qty * cost, note="Corrected item", created_at=sale.created_at,
            ))
        sale.lines.append(models.SaleLine(
            product_id=product.id, product_name=product.name, unit_name=ln.get("unit_name"), unit_factor=factor,
            qty=qty, unit_price=unit_price, discount=discount, line_total=_money(lt), is_vat=vat_applied,
            price_tier=(ln.get("tier") or "fixed"), unit_cost=_money(cost),
        ))
    if not any((l.qty or 0) < 0 for l in sale.lines):
        db.rollback()
        return JSONResponse({"ok": False, "error": "None of the returned items matched a real product."}, status_code=400)

    # 4. Money, worked out the same way as at the counter. A whole-sale
    #    discount (kept from a converted sale) comes off the new items.
    discount_total = Decimal("0") if is_refund else min(max(_dec(data.get("discount_total")), Decimal("0")), new_total)
    diff = _money(new_total - discount_total - returned_total)   # >0 customer pays, <0 money back
    vat_signed = Decimal("0")
    if vat_applied:
        vat_signed = _vat_of(abs(diff)) * (1 if diff >= 0 else -1)
    sale.subtotal = _money(new_total) if not is_refund else diff
    sale.vat_amount = vat_signed
    sale.net_amount = diff - vat_signed
    sale.total = diff
    sale.discount_total = _money(discount_total)
    if converting:
        # Now the Sale × Return the POS would have made: an exchange on the
        # same invoice # and date. Its returned items weren't matched to an
        # invoice, so it's flagged for the same spot-check as at the counter.
        sale.txn_type = "exchange"
        sale.no_invoice_return = True
    post_method, credit_applied = method, Decimal("0")
    if diff > 0:
        if method == "receivable":
            if not sale.customer_id:
                db.rollback()
                return JSONResponse({"ok": False, "error": EDIT_ITEMS_ERRORS["needs_customer"]}, status_code=400)
            sale.receivable_amount = diff
            sale.amount_tendered = sale.change_amount = Decimal("0")
            sale.payment_method = METHOD_LABELS["receivable"]
            if not sale.due_date:
                customer = db.get(models.Customer, sale.customer_id)
                days = customer.credit_days if customer and customer.credit_days is not None else 15
                sale.due_date = (stock_dates.local_date(sale.created_at) or date.today()) + timedelta(days=int(days))
        else:
            post_method = method if method in EDIT_PAYMENT_METHODS else "cash"
            sale.payments.append(models.Payment(method=post_method, amount=diff))
            sale.amount_tendered, sale.change_amount = diff, Decimal("0")
            sale.payment_method = METHOD_LABELS[post_method]
    elif diff < 0:
        post_method = method if method in EDIT_PAYMENT_METHODS else "cash"
        gross = -diff
        if orig:
            outstanding = _sale_outstanding(db, orig)
            if outstanding > 0:
                credit_applied = min(gross, outstanding)
        cash_out = gross - credit_applied
        sale.amount_tendered, sale.change_amount = Decimal("0"), cash_out
        sale.payment_method = (
            ("Applied to credit" if cash_out <= 0 else METHOD_LABELS[post_method] + " refund + credit applied")
            if credit_applied > 0 else METHOD_LABELS[post_method] + " refund"
        )
        if credit_applied > 0:
            db.add(models.ReceivableSettlement(
                sale_id=orig.id, method="credit_note", amount=credit_applied,
                source_sale_id=sale.id, cashier_id=user.id, created_at=note_stamp,
            ))
    else:
        sale.amount_tendered = sale.change_amount = Decimal("0")
        sale.payment_method = "Even exchange"

    # 5. Books: reverse the slip's entry and post the corrected one, both on its own date.
    accounting.reverse_sale_posting(db, sale, reason=f"Items corrected on {sale.invoice_no}",
                                    entered_by_id=user.id, same_date=True)
    try:
        accounting.post_return(db, sale, method=post_method, credit_applied=credit_applied, entered_by_id=user.id)
    except accounting.PostingError:
        pass

    audit.record(
        db, user=user, request=request, action="update", entity_type="sale",
        entity_id=sale.id, entity_label=sale.invoice_no,
        summary=(f"Added returned items to sale {sale.invoice_no} (now a Sale × Return): " if converting
                 else f"Corrected items on {sale.txn_type} {sale.invoice_no}: ")
                + f"{old_line_count} line(s) → {len(sale.lines)}, total {old_total:,.2f} → {sale.total:,.2f}",
        changes={"total": [str(old_total), str(sale.total)]},
    )
    db.commit()
    return {"ok": True, "sale_id": sale.id}


@router.get("/pos/receipt/{sale_id:int}/pdf")
def pos_receipt_pdf(sale_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A simple downloadable PDF version of the receipt — invoice header,
    the items bought, and the total. No frills, matches what's on screen."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    sale = db.get(models.Sale, sale_id)
    if not sale:
        return RedirectResponse("/pos", status_code=302)

    import io
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from fastapi.responses import Response as FileResponse
    from .pdf_utils import letterhead

    biz = settings_store.get_all(db)
    doc_label = "Refund Slip" if sale.txn_type == "refund" else ("Exchange Slip" if sale.txn_type == "exchange" else "Sales Invoice")

    display_invoice = f"{sale.receipt_type}{sale.invoice_no}" if (sale.receipt_type and sale.invoice_no) else sale.invoice_no
    doc_meta = [
        f"Invoice #: {display_invoice}",
        f"Date: {sale.created_at.strftime('%b %d, %Y %I:%M %p') if sale.created_at else ''}",
    ]
    if sale.cashier:
        doc_meta.append(f"Cashier: {sale.cashier.full_name or sale.cashier.username}")

    party_lines = [sale.customer_name or "Walk-in"]
    if sale.customer and sale.customer.tin:
        party_lines.append(f"TIN {sale.customer.tin}")
    # The sale's own delivery address (editable per sale) wins over the
    # customer's saved one — same as what's shown on the on-screen receipt.
    delivery_addr = sale.delivery_address or (sale.customer.address if sale.customer else None)
    if delivery_addr:
        party_lines.append(f"Delivery Address: {delivery_addr}")
    if sale.notes:
        party_lines.append(f"Note: {sale.notes}")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=18 * mm, bottomMargin=18 * mm, leftMargin=18 * mm, rightMargin=18 * mm)
    styles = getSampleStyleSheet()
    elements = letterhead(biz, doc_label, doc_meta, "Customer", party_lines)

    table_data = [["Item", "Qty", "Unit Price", "Amount"]]
    for l in sale.lines:
        table_data.append([
            l.product_name,
            f"{l.qty} {l.unit_name or ''}".strip(),
            f"{l.unit_price:,.2f}",
            f"{l.line_total:,.2f}",
        ])
    table = Table(table_data, colWidths=[220, 90, 90, 90])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F6FEB")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cccccc")),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elements.append(table)
    elements.append(Spacer(1, 14))
    elements.append(Paragraph(f"<b>TOTAL: {sale.total:,.2f}</b>", styles["Heading3"]))

    doc.build(elements)
    buf.seek(0)
    return FileResponse(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="receipt_{sale.invoice_no}.pdf"'},
    )
