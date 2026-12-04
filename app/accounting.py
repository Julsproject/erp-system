"""Accounting: Chart of Accounts, the posting engine, and the reports that
read off it (General Ledger, Trial Balance).

Phase 1 only auto-posts Sales (see pos.py's _finalize_sale / void_sale).
Purchases, Expenses, and Banking are deliberately not wired yet — see the
accounting module plan for why, and the order they're meant to land in.
"""
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import quote
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from . import audit, models
from .database import SessionLocal, get_db
from .deps import get_current_user, is_admin, is_staff, safe_back_url, url_with
from .templating import templates

router = APIRouter()

MANILA = ZoneInfo("Asia/Manila")
CENTS = Decimal("0.01")
ZERO = Decimal("0")

ACCOUNT_TYPES = [
    ("asset", "Asset"), ("liability", "Liability"), ("equity", "Equity"),
    ("revenue", "Revenue"), ("cost_of_sales", "Cost of Sales"), ("expense", "Expense"),
]


def _dec(value, default="0") -> Decimal:
    try:
        return Decimal(str(value).strip().replace(",", "") or default)
    except (InvalidOperation, AttributeError, ValueError):
        return Decimal(default)


def _money(value) -> Decimal:
    return _dec(value).quantize(CENTS, rounding=ROUND_HALF_UP)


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
    """Same custom-range-overrides-preset logic used across every other
    report module — duplicated per this codebase's convention rather than
    imported, so each module can evolve its own filters independently."""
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


# --------------------------------------------------------------------------- #
# Posting engine
# --------------------------------------------------------------------------- #
class PostingError(Exception):
    pass


def _resolve_mapping(db: Session, function_key: str) -> models.Account:
    mapping = db.query(models.AccountMapping).filter(models.AccountMapping.function_key == function_key).first()
    if not mapping:
        raise PostingError(f"No account mapped for “{function_key}”. Set it up in Accounting Setup first.")
    if not mapping.account.is_active:
        raise PostingError(f"The account mapped to “{function_key}” ({mapping.account.name}) is inactive.")
    return mapping.account


def _next_journal_no(db: Session) -> str:
    # Row-lock the table via a real row (the max existing entry) so two
    # concurrent checkouts on different terminals can't both compute the
    # same next number — same discipline _finalize_sale already uses for
    # stock via with_for_update.
    last = (
        db.query(models.JournalEntry)
        .order_by(models.JournalEntry.id.desc())
        .with_for_update()
        .first()
    )
    next_n = (last.id + 1) if last else 1
    return f"JE-{next_n:06d}"


def post_journal(db: Session, *, txn_date, source_type: str, source_id, description: str,
                  lines: list, reference_no: str = None, entered_by_id: int = None, status: str = "posted") -> models.JournalEntry:
    """lines: [{"function_key": "SALE_CASH", "amount": Decimal, "side": "debit"|"credit", "memo": "..."}, ...]
    A line can give "_account_id" directly instead of "function_key" — for
    the handful of cases (like an Expense's per-category account) where the
    target account is a real FK on the source record, not a fixed function
    the whole shop shares one mapping for. The manual Journal Entry screen
    uses "_account_id" for every line and passes status="draft" so it lands
    in the books only once someone approves it (see post_draft_entry) — every
    balance-summing query in this module excludes status="draft" for exactly
    this reason.
    Does NOT commit — caller commits once, so the source transaction and its
    journal entry land or roll back together."""
    resolved = []
    total_debit = ZERO
    total_credit = ZERO
    for ln in lines:
        amount = _money(ln["amount"])
        if amount <= 0:
            continue
        if ln.get("_account_id"):
            account = db.get(models.Account, ln["_account_id"])
            if not account or not account.is_active:
                raise PostingError(f"Account #{ln['_account_id']} is missing or inactive.")
        else:
            account = _resolve_mapping(db, ln["function_key"])
        debit = amount if ln["side"] == "debit" else ZERO
        credit = amount if ln["side"] == "credit" else ZERO
        total_debit += debit
        total_credit += credit
        resolved.append({"account_id": account.id, "debit": debit, "credit": credit, "memo": ln.get("memo")})

    if not resolved:
        raise PostingError("Nothing to post — every line was zero.")
    if total_debit != total_credit:
        raise PostingError(f"Journal entry doesn't balance: debit {total_debit} vs credit {total_credit}.")

    entry = models.JournalEntry(
        journal_no=_next_journal_no(db), txn_date=txn_date, reference_no=reference_no,
        source_type=source_type, source_id=source_id, description=description,
        entered_by_id=entered_by_id, status=status,
    )
    db.add(entry)
    db.flush()  # need entry.id for the lines
    for ln in resolved:
        db.add(models.JournalLine(entry_id=entry.id, **ln))
    return entry


def post_draft_entry(db: Session, entry: models.JournalEntry) -> bool:
    """The 'approve' step of the manual Journal Entry workflow — flips a
    draft into the books. Returns False (no-op) if it wasn't a draft."""
    if entry.status != "draft":
        return False
    entry.status = "posted"
    return True


def manual_entry_is_editable(entry: models.JournalEntry) -> bool:
    """A draft never affected any balance, so it's always fair game. A
    posted entry can still be edited/deleted outright, but only on the same
    calendar day it was actually entered (posted_at, not its possibly
    backdated txn_date) — same cutoff every other same-day-correction flow
    in this app uses (see pos.py's edit_sale, credits._apply_batch_payment).
    Past that day, a report may already reflect it, so a real correction has
    to go through Reverse instead, which leaves a visible trail. A reversed
    entry (or the reversal itself) is never editable — that pair is already
    permanent history."""
    if entry.source_type != "manual" or entry.status not in ("draft", "posted"):
        return False
    if entry.status == "draft":
        return True
    posted_date = entry.posted_at.astimezone(MANILA).date() if entry.posted_at else None
    return posted_date == _today()


def delete_draft_entry(db: Session, entry: models.JournalEntry) -> bool:
    """Deletes a draft, or a posted entry still within its same-day edit
    window (see manual_entry_is_editable) — outright, no reversal needed,
    since nothing outside this window could have relied on it yet. Returns
    False (no-op) otherwise."""
    if not manual_entry_is_editable(entry):
        return False
    for line in list(entry.lines):
        db.delete(line)
    db.delete(entry)
    return True


def update_manual_entry(db: Session, entry: models.JournalEntry, *, txn_date, description: str,
                         reference_no: str, lines: list) -> models.JournalEntry:
    """Replaces a draft's or same-day posted entry's lines wholesale (see
    manual_entry_is_editable) — simpler and safer than diffing old vs new
    lines, and fine here because both cases are guaranteed to have no
    dependent reversal or report relying on the old numbers yet. Raises
    PostingError on the same validation post_journal applies (must balance,
    must have at least one line)."""
    resolved = []
    total_debit = ZERO
    total_credit = ZERO
    for ln in lines:
        amount = _money(ln["amount"])
        if amount <= 0:
            continue
        account = db.get(models.Account, ln["_account_id"])
        if not account or not account.is_active:
            raise PostingError(f"Account #{ln['_account_id']} is missing or inactive.")
        debit = amount if ln["side"] == "debit" else ZERO
        credit = amount if ln["side"] == "credit" else ZERO
        total_debit += debit
        total_credit += credit
        resolved.append({"account_id": account.id, "debit": debit, "credit": credit, "memo": ln.get("memo")})

    if not resolved:
        raise PostingError("Nothing to post — every line was zero.")
    if total_debit != total_credit:
        raise PostingError(f"Journal entry doesn't balance: debit {total_debit} vs credit {total_credit}.")

    entry.txn_date = txn_date
    entry.description = description
    entry.reference_no = reference_no
    for line in list(entry.lines):
        db.delete(line)
    db.flush()
    for ln in resolved:
        db.add(models.JournalLine(entry_id=entry.id, **ln))
    return entry


def reverse_journal(db: Session, entry: models.JournalEntry, *, reason: str = None, entered_by_id: int = None, txn_date=None) -> models.JournalEntry:
    """Insert a mirror-image entry (every debit becomes a credit and vice
    versa) and mark the original reversed. Never mutates or deletes the
    original entry's lines.

    `txn_date` defaults to today (a void happening now should hit today's
    books). A caller that's about to immediately re-post a corrected
    version of this same entry should instead pass the original entry's own
    txn_date — otherwise the reversal (dated today) and the backdated
    replacement land in different reporting periods, so any period ending
    between the two shows the mistake and its correction as two separate,
    un-netted Output/Input VAT lines instead of one clean corrected one."""
    reversal = models.JournalEntry(
        journal_no=_next_journal_no(db), txn_date=txn_date or _today(), reference_no=entry.reference_no,
        source_type="reversal", source_id=entry.id,
        description=f"Reversal of {entry.journal_no}" + (f": {reason}" if reason else ""),
        is_reversal_of_id=entry.id, entered_by_id=entered_by_id,
    )
    db.add(reversal)
    db.flush()
    for line in entry.lines:
        db.add(models.JournalLine(
            entry_id=reversal.id, account_id=line.account_id,
            debit=line.credit, credit=line.debit, memo=line.memo,
        ))
    entry.status = "reversed"
    return reversal


SALE_FUNCTION_KEYS = {
    "cash": "SALE_CASH", "gcash": "SALE_GCASH", "maya": "SALE_MAYA", "other_ewallet": "SALE_OTHER_EWALLET",
    "card": "SALE_CARD", "bank_transfer": "SALE_BANK_TRANSFER",
    "cheque": "SALE_BANK_TRANSFER",  # a cheque clears into the bank — reuse that mapping rather than add a new one
}


def sale_cogs(sale: models.Sale) -> Decimal:
    """Net cost of what this transaction took off the shelf: qty x factor x
    the cost frozen on each line — the same formula the operational P&L's
    gross profit uses, so the two agree. An exchange's returned lines carry
    a negative qty, so they net against what went out; a refund's lines are
    all goods coming back (positive qty), so its cost is negative. An SI
    just re-documents DRs that already carried theirs."""
    if sale.txn_type not in ("sale", "exchange", "refund"):
        return ZERO
    total = sum(
        (Decimal(str(ln.qty or 0)) * Decimal(str(ln.unit_factor or 1)) * Decimal(str(ln.unit_cost or 0))
         for ln in sale.lines),
        ZERO,
    )
    return _money(-total if sale.txn_type == "refund" else total)


def sale_freebie_cost(sale: models.Sale) -> Decimal:
    """The part of sale_cogs that's 🎁 freebies (lines with price_tier
    "freebie", given at ₱0 with the purchase). Their cost is a promotion
    expense — booked to Promotions & Freebies, the account an Inventory
    Adjustment "Freebie / promo" uses — not Cost of Sales. Same sign rule as
    sale_cogs."""
    total = sum(
        (Decimal(str(ln.qty or 0)) * Decimal(str(ln.unit_factor or 1)) * Decimal(str(ln.unit_cost or 0))
         for ln in sale.lines if (ln.price_tier or "") == "freebie"),
        ZERO,
    )
    return _money(-total if sale.txn_type == "refund" else total)


def _cogs_lines(amount: Decimal) -> list:
    """Dr Cost of Sales / Cr Inventory (swapped for a negative amount)."""
    if not amount:
        return []
    forward = amount > 0
    return [
        {"function_key": "SALE_COGS", "amount": abs(amount), "side": "debit" if forward else "credit", "memo": "cost of goods sold"},
        {"function_key": "SALE_INVENTORY", "amount": abs(amount), "side": "credit" if forward else "debit", "memo": "cost of goods sold"},
    ]


def _signed_line(target: dict, amount: Decimal, side: str, memo: str = None) -> dict:
    """A journal line on `side` for a positive amount, the other side for a negative one."""
    other = "credit" if side == "debit" else "debit"
    return {**target, "amount": abs(amount), "side": side if amount > 0 else other, "memo": memo}


def _sale_cost_lines(db: Session, sale: models.Sale) -> list:
    """Dr Cost of Sales for the goods' full cost. Cr Inventory for the part
    that actually left the shelf; the part a Stock Count had already taken
    out (a sale dated on/before the count) is credited to the account that
    count booked its difference to — otherwise Inventory drops twice. See
    stock_books.sale_count_covered."""
    from .stock_books import sale_count_covered
    cogs = sale_cogs(sale)
    if not cogs:
        return []
    covered = sale_count_covered(db, sale)
    memo = "cost of goods sold"
    freebie = sale_freebie_cost(sale)
    lines = []
    if cogs - freebie:
        lines.append(_signed_line({"function_key": "SALE_COGS"}, cogs - freebie, "debit", memo))
    if freebie:
        lines.append(_signed_line({"function_key": "INV_ADJ_FREEBIE"}, freebie, "debit", "freebie given with the sale"))
    inv = cogs - sum(covered.values(), ZERO)
    if inv:
        lines.append(_signed_line({"function_key": "SALE_INVENTORY"}, inv, "credit", memo))
    for account_id, amount in covered.items():
        lines.append(_signed_line({"_account_id": account_id}, amount, "credit", "already taken out by a stock count"))
    return lines


def _purchase_goods_lines(db: Session, purchase: models.Purchase, goods_side: str) -> list:
    """The goods side of a delivery (goods_side="debit") or return ("credit"):
    Inventory at net cost, Input VAT — except the part a Stock Count already
    accounted for (dated on/before it, so no stock moved), which goes to the
    account that count booked to. See stock_books.purchase_count_covered."""
    from .stock_books import purchase_count_covered
    total = Decimal(str(purchase.total or 0))
    vat = Decimal(str(purchase.vat_amount or 0))
    covered = purchase_count_covered(db, purchase)
    lines = []
    inv = total - vat - sum(covered.values(), ZERO)
    if inv:
        lines.append(_signed_line({"function_key": "INVENTORY_MERCHANDISE"}, inv, goods_side))
    for account_id, amount in covered.items():
        lines.append(_signed_line({"_account_id": account_id}, amount, goods_side, "already in a stock count"))
    if vat > 0:
        lines.append({"function_key": "INPUT_VAT", "amount": vat, "side": goods_side})
    return lines


def _sale_txn_date(sale: models.Sale) -> date:
    return sale.created_at.astimezone(MANILA).date() if sale.created_at else _today()


def post_sale(db: Session, sale: models.Sale, *, method_rows: list, receivable_amount: Decimal, entered_by_id: int = None):
    """Called from pos.py's _finalize_sale right after sale.id is flushed,
    and again by every correction flow after reversing the old entry.
    Posts revenue + VAT + whatever the customer actually paid with, plus
    the cost leg (Dr Cost of Sales / Cr Inventory, see sale_cogs) in the
    same entry — so a void, un-void or item correction that reverses or
    re-posts this entry carries the cost with it automatically."""
    # Money rows are what was handed over, which on an over-tender is more
    # than the sale (the rest comes back as change). Only what the shop keeps
    # belongs in the entry — without this the entry wouldn't balance, and
    # _finalize_sale swallows that, leaving the sale with no ledger entry at
    # all (58 August sales were found that way).
    money_rows = [(m, Decimal(str(a))) for m, a in method_rows if m not in ("receivable", "cheque")]
    keep = Decimal(str(sale.total or 0)) - Decimal(str(receivable_amount or 0))
    excess = sum((a for _, a in money_rows), ZERO) - keep
    if excess > 0:
        trimmed = []
        for method, amount in reversed(money_rows):   # change comes out of the last row paid, normally cash
            take = min(amount, excess)
            amount, excess = amount - take, excess - take
            if amount > 0:
                trimmed.append((method, amount))
        money_rows = list(reversed(trimmed))

    lines = []
    for method, amount in money_rows:
        fkey = SALE_FUNCTION_KEYS.get(method)
        if not fkey:
            continue
        lines.append({"function_key": fkey, "amount": amount, "side": "debit", "memo": method})
    if receivable_amount and receivable_amount > 0:
        lines.append({"function_key": "AR", "amount": receivable_amount, "side": "debit", "memo": "credit/cheque"})

    net = Decimal(str(sale.net_amount or 0))
    vat = Decimal(str(sale.vat_amount or 0))
    if net > 0:
        for account_id, amount, memo in _service_income_split(db, sale, net):
            lines.append({"_account_id": account_id, "amount": amount, "side": "credit", "memo": memo})
            net -= amount
        if net > 0:
            lines.append({"function_key": "SALES_REVENUE", "amount": net, "side": "credit"})
    if vat > 0:
        lines.append({"function_key": "OUTPUT_VAT", "amount": vat, "side": "credit"})
    lines.extend(_sale_cost_lines(db, sale))

    if not lines:
        return None
    txn_date = sale.created_at.date() if sale.created_at else _today()
    return post_journal(
        db, txn_date=txn_date, source_type="sale", source_id=sale.id,
        description=f"Sale {sale.invoice_no}", reference_no=sale.invoice_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def _service_income_split(db: Session, sale: models.Sale, net: Decimal) -> list:
    """[(account_id, amount, memo)] — the part of a sale's net-of-VAT revenue
    that belongs to service items (mixer rental → Rental Income) instead of
    Sales. Each service line gets its share of `net` in proportion to its
    line total, so header discounts and VAT are spread the same way."""
    gross = sum((Decimal(str(l.line_total or 0)) for l in sale.lines), ZERO)
    if gross <= 0:
        return []
    by_account = {}
    for line in sale.lines:
        product = db.get(models.Product, line.product_id) if line.product_id else None
        if not product or not product.is_service or not product.income_account_id:
            continue
        account = db.get(models.Account, product.income_account_id)
        if not account or not account.is_active:
            continue
        share = (net * Decimal(str(line.line_total or 0)) / gross).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if share > 0:
            amt, names = by_account.get(account.id, (ZERO, []))
            by_account[account.id] = (amt + share, names + [product.name])
    return [(aid, min(amt, net), ", ".join(dict.fromkeys(names))[:255]) for aid, (amt, names) in by_account.items()]


def post_return(db: Session, sale: models.Sale, *, method: str = None, credit_applied: Decimal = ZERO,
                entered_by_id: int = None):
    """A refund or exchange (pos_refund / pos_exchange). Posted under
    source_type "sale" like any sale, so a date correction moves it too.

    Customer pays the difference (exchange for more): Dr cash/AR, Cr Sales
    Revenue + Output VAT — same as a sale. Customer gets money back (refund,
    or exchange for less): Dr Sales Returns & Allowances + Output VAT back,
    Cr AR for whatever went against the original sale's unpaid balance
    (credit_applied) and Cr the refund channel for the rest. Either way the
    goods' cost moves too: returned stock back into Inventory, anything new
    taken out (see sale_cogs)."""
    total = Decimal(str(sale.total or 0))
    net = Decimal(str(sale.net_amount or 0))
    vat = Decimal(str(sale.vat_amount or 0))
    lines = []
    if total > 0:
        receivable = Decimal(str(sale.receivable_amount or 0))
        if receivable > 0:
            lines.append({"function_key": "AR", "amount": receivable, "side": "debit", "memo": "credit/cheque"})
        if total - receivable > 0:
            lines.append({"function_key": SALE_FUNCTION_KEYS.get(method, "SALE_CASH"), "amount": total - receivable,
                          "side": "debit", "memo": method})
        if net > 0:
            lines.append({"function_key": "SALES_REVENUE", "amount": net, "side": "credit"})
        if vat > 0:
            lines.append({"function_key": "OUTPUT_VAT", "amount": vat, "side": "credit"})
    elif total < 0:
        gross = -total
        credit_applied = min(Decimal(str(credit_applied or 0)), gross)
        if -net > 0:
            lines.append({"function_key": "SALE_RETURNS", "amount": -net, "side": "debit"})
        if -vat > 0:
            lines.append({"function_key": "OUTPUT_VAT", "amount": -vat, "side": "debit"})
        if credit_applied > 0:
            lines.append({"function_key": "AR", "amount": credit_applied, "side": "credit", "memo": "applied to credit"})
        if gross - credit_applied > 0:
            lines.append({"function_key": SALE_FUNCTION_KEYS.get(method, "SALE_CASH"), "amount": gross - credit_applied,
                          "side": "credit", "memo": f"{method or 'cash'} refund"})
    freebie = sale_freebie_cost(sale)
    lines.extend(_cogs_lines(sale_cogs(sale) - freebie))
    if freebie:  # 🎁 a freebie given with the exchange: Promotions & Freebies, not Cost of Sales
        lines.append(_signed_line({"function_key": "INV_ADJ_FREEBIE"}, freebie, "debit", "freebie given with the sale"))
        lines.append(_signed_line({"function_key": "SALE_INVENTORY"}, freebie, "credit", "freebie given with the sale"))
    if not lines:
        return None
    label = "Refund" if sale.txn_type == "refund" else "Exchange"
    return post_journal(
        db, txn_date=_sale_txn_date(sale), source_type="sale", source_id=sale.id,
        description=f"{label} {sale.invoice_no}", reference_no=sale.invoice_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def post_si_conversion(db: Session, si_sale: models.Sale, *, entered_by_id: int = None, txn_date=None):
    """An SI issued later, at collection, to formally invoice Output VAT on
    one or more DRs that already recognized their own revenue (and AR) at
    delivery time — a DR itself is never allowed to carry VAT, see
    pos._finalize_sale. Pure reclassification: debit Sales Revenue / credit
    Output VAT for the VAT portion only, dated to the SI's own issue date
    (this is what determines its VAT period, not the DR's original date) —
    defaults to today, or `txn_date` when the SI is being backdated to the
    day it was actually paid. No cash or AR moves here — that already
    happened on the DR(s); si_sale itself carries receivable_amount=0 for
    the same reason."""
    vat = Decimal(str(si_sale.vat_amount or 0))
    if vat <= 0:
        return None
    lines = [
        {"function_key": "SALES_REVENUE", "amount": vat, "side": "debit"},
        {"function_key": "OUTPUT_VAT", "amount": vat, "side": "credit"},
    ]
    return post_journal(
        db, txn_date=txn_date or _today(), source_type="sale", source_id=si_sale.id,
        description=f"SI {si_sale.invoice_no}", reference_no=si_sale.invoice_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def reverse_sale_posting(db: Session, sale: models.Sale, *, reason: str, entered_by_id: int = None, same_date: bool = False):
    """Called from pos.py's void_sale, and from its payment-method
    correction flows. No-op (not an error) if the sale predates Phase 1 and
    never got a journal entry in the first place.

    `same_date=True` is for a correction that immediately re-posts a
    replacement entry (see reverse_journal) — it dates this reversal to
    match the entry being reversed instead of today, so the mistake and its
    fix always net to zero within the sale's own original period. Leave it
    False for an actual void, which has no replacement and should hit the
    books on the day it was voided."""
    # Everything currently in effect for the sale: its live "sale" entry,
    # any separate "sale_cogs" entries older sales got their cost through
    # (a re-post now carries COGS inline, so they must go too), and — after
    # an un-void — the restoring entries. A restore never flips the original
    # back to "posted" (it reverses the reversal instead), so looking only
    # for a posted "sale" entry would find nothing on a second void and
    # leave the sale's revenue in the books.
    first = None
    for entry in _sale_effective_entries(db, sale):
        reversal = reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id,
                                   txn_date=entry.txn_date if same_date else None)
        first = first or reversal
    return first


# pos.void_sale reverses with reason f"{VOID_REASON_PREFIX}{why}" — how
# restore_sale_posting tells a void's reversals from a correction's.
VOID_REASON_PREFIX = "Voided: "


def _sale_entry_chain(db: Session, sale: models.Sale):
    """[(entry, depth)] for every posted/reversed entry tied to this sale:
    its "sale"/"sale_cogs" entries (depth 0), their reversals (1), the
    reversals of those — an un-void's restore — (2), and so on."""
    level = (db.query(models.JournalEntry)
             .filter(models.JournalEntry.source_type.in_(("sale", "sale_cogs")),
                     models.JournalEntry.source_id == sale.id, models.JournalEntry.status != "draft")
             .all())
    chain, depth = [], 0
    while level:
        chain.extend((e, depth) for e in level)
        depth += 1
        level = (db.query(models.JournalEntry)
                 .filter(models.JournalEntry.is_reversal_of_id.in_([e.id for e in level]),
                         models.JournalEntry.status != "draft")
                 .all())
    return chain


def _sale_effective_entries(db: Session, sale: models.Sale):
    """Entries whose effect is live right now: posted and at an even depth
    (an original, or a restore of one — an odd depth undoes something)."""
    db.flush()
    return [e for e, d in _sale_entry_chain(db, sale) if e.status == "posted" and d % 2 == 0]


def restore_sale_posting(db: Session, sale: models.Sale, *, reason: str, entered_by_id: int = None):
    """Called from pos.py's unvoid_sale (restoring an accidentally-voided
    sale). Finds the reversing entry reverse_sale_posting posted at void
    time and reverses THAT — a mirror of a mirror, landing back at the
    sale's original net effect — rather than posting a brand new entry, so
    nothing here is ever mutated or deleted, same as every other journal
    entry (see reverse_journal). No-op if the sale never had a journal
    entry, or was never actually reversed."""
    # Undo exactly what the void undid: the live reversals in the sale's
    # chain written by a void (pos.void_sale passes a "Voided: ..." reason).
    # Other live reversals belong to a payment/item correction that replaced
    # its entry with a new one — restoring those would bring back the
    # superseded, pre-correction entry. An earlier void that was already
    # restored has its reversals marked reversed, so only this void's count.
    db.flush()
    undone = [e for e, d in _sale_entry_chain(db, sale)
              if e.status == "posted" and d % 2 == 1 and f": {VOID_REASON_PREFIX}" in (e.description or "")]
    if not undone:
        return None
    restored = None
    for reversal in sorted(undone, key=lambda e: e.id):
        entry = reverse_journal(db, reversal, reason=reason, entered_by_id=entered_by_id)
        restored = restored or entry
    # The restored entry brings back exactly what was reversed — for a sale
    # posted before COGS went inline that's revenue only, so top up the
    # cost, on the day it was restored (same as the restore itself).
    db.flush()
    try:
        sync_sale_cogs(db, sale, entered_by_id=entered_by_id, txn_date=_today())
    except PostingError:
        pass
    return restored


def booked_cogs_by_sale(db: Session, sale_ids=None) -> dict:
    """Net Cost of Sales the ledger actually holds for each sale: every
    "sale"/"sale_cogs" entry tied to it, plus reversals of those (and
    reversals of reversals, from an un-void), summed on the Cost of Sales
    account. {sale_id: Decimal}; a sale with nothing booked is left out."""
    cogs_account = _resolve_mapping(db, "SALE_COGS")
    q = db.query(models.JournalEntry.id, models.JournalEntry.source_id).filter(
        models.JournalEntry.source_type.in_(("sale", "sale_cogs")),
        models.JournalEntry.status != "draft",
    )
    if sale_ids is not None:
        q = q.filter(models.JournalEntry.source_id.in_(list(sale_ids) or [0]))
    owner = {eid: sid for eid, sid in q.all()}
    frontier = set(owner)
    while frontier:
        rows = (
            db.query(models.JournalEntry.id, models.JournalEntry.is_reversal_of_id)
            .filter(models.JournalEntry.is_reversal_of_id.in_(frontier), models.JournalEntry.status != "draft")
            .all()
        )
        frontier = set()
        for eid, of in rows:
            if eid not in owner:
                owner[eid] = owner[of]
                frontier.add(eid)
    booked = {}
    ids = list(owner)
    for i in range(0, len(ids), 5000):
        for entry_id, debit, credit in (
            db.query(models.JournalLine.entry_id, models.JournalLine.debit, models.JournalLine.credit)
            .filter(models.JournalLine.entry_id.in_(ids[i:i + 5000]), models.JournalLine.account_id == cogs_account.id)
            .all()
        ):
            sid = owner[entry_id]
            booked[sid] = booked.get(sid, ZERO) + Decimal(str(debit or 0)) - Decimal(str(credit or 0))
    return booked


def _sale_has_revenue_entry(db: Session, sale_id: int) -> bool:
    return db.query(models.JournalEntry.id).filter(
        models.JournalEntry.source_type == "sale", models.JournalEntry.source_id == sale_id,
    ).first() is not None


def sync_sale_cogs(db: Session, sale: models.Sale, *, booked: Decimal = None, entered_by_id: int = None, txn_date=None):
    """Post whatever Cost of Sales this sale is missing (or has too much of)
    as a separate "sale_cogs" entry, dated the sale's own date unless told
    otherwise. What it should hold: sale_cogs() for a live sale, nothing for
    a voided one. Skips a sale whose revenue never reached the books at all
    — that's a gap for Reconcile Sales to fix first, not half-post. Returns
    the entry, or None when it was already right."""
    if not _sale_has_revenue_entry(db, sale.id):
        return None
    should = ZERO if sale.is_voided else sale_cogs(sale) - sale_freebie_cost(sale)
    if booked is None:
        booked = booked_cogs_by_sale(db, [sale.id]).get(sale.id, ZERO)
    diff = _money(should - booked)
    if not diff:
        return None
    return post_journal(
        db, txn_date=txn_date or _sale_txn_date(sale), source_type="sale_cogs", source_id=sale.id,
        description=f"Cost of sales — {sale.invoice_no}", reference_no=sale.invoice_no,
        lines=_cogs_lines(diff), entered_by_id=entered_by_id,
    )


def sales_missing_cogs(db: Session, period_start: date = None, period_end: date = None):
    """[(sale, booked, should)] for every sale whose booked Cost of Sales
    doesn't match its lines — mostly sales posted before COGS went inline.
    Only sales whose revenue reached the books (see sync_sale_cogs)."""
    booked = booked_cogs_by_sale(db)
    with_revenue = {sid for (sid,) in db.query(models.JournalEntry.source_id.distinct())
                    .filter(models.JournalEntry.source_type == "sale").all()}
    q = (
        db.query(models.Sale)
        .options(selectinload(models.Sale.lines))
        .filter(models.Sale.id.in_(with_revenue or {0}), models.Sale.txn_type.in_(("sale", "exchange", "refund")))
    )
    if period_start and period_end:
        q = q.filter(_local_date(models.Sale.created_at).between(period_start, period_end))
    out = []
    for sale in q.order_by(models.Sale.created_at).all():
        should = ZERO if sale.is_voided else sale_cogs(sale) - sale_freebie_cost(sale)
        have = booked.get(sale.id, ZERO)
        if _money(should - have):
            out.append((sale, have, should))
    return out


def post_receivable_settlement(db: Session, sale: models.Sale, *, amount: Decimal, method: str, entered_by_id: int = None, txn_date=None):
    """Called from sales.py's settle_pay and credits.py's pay_full_submit —
    a customer paying down what they owe on a credit sale. Dr the mapped
    money account, Cr Accounts Receivable. The cheque branch in both
    callers defers to a PDC and posts nothing yet, same as everywhere else
    a cheque appears in this app. `txn_date` lets a backdated payment (cash
    actually collected yesterday, encoded today) post to the day it was
    really collected instead of today; defaults to today when not given."""
    fkey = SALE_FUNCTION_KEYS.get(method)
    if not fkey:
        return None  # unrecognized method — nothing sane to post
    lines = [
        {"function_key": fkey, "amount": amount, "side": "debit", "memo": method},
        {"function_key": "AR", "amount": amount, "side": "credit"},
    ]
    return post_journal(
        db, txn_date=txn_date or _today(), source_type="sale_settlement", source_id=sale.id,
        description=f"Payment on {sale.invoice_no}", reference_no=sale.invoice_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def post_customer_credit(db: Session, *, kind: str, amount: Decimal, customer: models.Customer,
                         method: str = None, sale: models.Sale = None, entered_by_id: int = None, txn_date=None):
    """A customer credit balance movement (see models.CustomerCredit), always
    against CUSTOMER_CREDIT (2050 Customer Deposits / Advances):
      overpayment     — Dr money received   / Cr Customer Deposits
      refund          — Dr Customer Deposits / Cr money paid out
      applied         — Dr Customer Deposits / Cr AR   (credit pays an invoice)
      invoice_reduced — Dr AR / Cr Customer Deposits   (a paid invoice went down)
    The two that touch AR are tagged to the sale, so the AR-by-customer
    report still finds the customer; the other two to the customer."""
    amount = Decimal(str(amount))
    if amount <= 0:
        return None
    if kind in ("overpayment", "refund"):
        fkey = SALE_FUNCTION_KEYS.get(method)
        if not fkey:
            return None
        money = {"function_key": fkey, "amount": amount, "memo": method}
        credit_line = {"function_key": "CUSTOMER_CREDIT", "amount": amount}
        if kind == "overpayment":
            lines = [dict(money, side="debit"), dict(credit_line, side="credit")]
            desc = f"Overpayment kept as credit — {customer.name}"
        else:
            lines = [dict(credit_line, side="debit"), dict(money, side="credit")]
            desc = f"Credit balance refunded — {customer.name}"
        return post_journal(db, txn_date=txn_date or _today(), source_type="customer_credit", source_id=customer.id,
                            description=desc, lines=lines, entered_by_id=entered_by_id)
    if kind == "applied":
        lines = [{"function_key": "CUSTOMER_CREDIT", "amount": amount, "side": "debit"},
                 {"function_key": "AR", "amount": amount, "side": "credit"}]
        desc = f"Credit balance applied to {sale.invoice_no}"
    elif kind == "invoice_reduced":
        lines = [{"function_key": "AR", "amount": amount, "side": "debit"},
                 {"function_key": "CUSTOMER_CREDIT", "amount": amount, "side": "credit"}]
        desc = f"{sale.invoice_no} corrected below what was paid — excess kept as credit"
    else:
        raise ValueError(kind)
    return post_journal(db, txn_date=txn_date or _today(), source_type="sale_settlement", source_id=sale.id,
                        description=desc, reference_no=sale.invoice_no, lines=lines, entered_by_id=entered_by_id)


def reverse_receivable_settlement(db: Session, settlement: models.ReceivableSettlement, *, reason: str = None, entered_by_id: int = None, txn_date=None):
    """Undoes one accidental payment — reverses the specific journal entry
    this settlement posted (via journal_entry_id, not source_type/source_id,
    since a sale can have several settlements and that pair alone can't tell
    them apart). No-op if this settlement never posted one (credit_note
    settlements don't; older rows predating this link don't either)."""
    if not settlement.journal_entry_id:
        return None
    entry = db.get(models.JournalEntry, settlement.journal_entry_id)
    if not entry or entry.status != "posted":
        return None
    return reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id, txn_date=txn_date)


PURCHASE_PAY_FUNCTION_KEYS = {
    "cash": "PURCHASE_PAY_CASH", "gcash": "PURCHASE_PAY_GCASH",
    "maya": "PURCHASE_PAY_MAYA", "other_ewallet": "PURCHASE_PAY_OTHER_EWALLET",
    "bank_transfer": "PURCHASE_PAY_BANK_TRANSFER", "cheque": "PURCHASE_PAY_CHEQUE", "other": "PURCHASE_PAY_OTHER",
}


def post_purchase_receive(db: Session, purchase: models.Purchase, *, is_payable: bool, payment_method: str = None, entered_by_id: int = None):
    """Called from purchases.py's create_purchase for a receive. Dr Inventory
    (net of VAT) plus an Input VAT line if vat_amount > 0; Cr Accounts
    Payable if left unpaid, otherwise Cr whichever money account the payment
    method maps to (a cheque here is treated the same way the operational
    Purchase record already treats it — settled at receive time, not
    deferred like a Sales cheque is via receivable)."""
    total = Decimal(str(purchase.total or 0))
    if total <= 0:
        return None
    credit_key = "AP" if is_payable else PURCHASE_PAY_FUNCTION_KEYS.get(payment_method, "PURCHASE_PAY_OTHER")
    lines = _purchase_goods_lines(db, purchase, "debit")
    lines.append({"function_key": credit_key, "amount": total, "side": "credit", "memo": payment_method or "payable"})
    txn_date = purchase.created_at.date() if purchase.created_at else _today()
    return post_journal(
        db, txn_date=txn_date, source_type="purchase", source_id=purchase.id,
        description=f"Receive {purchase.ref_no}", reference_no=purchase.ref_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def post_purchase_return(db: Session, purchase: models.Purchase, *, entered_by_id: int = None):
    """A return is posted as a straight vendor credit (reduces what's owed)
    regardless of how the original delivery was paid — the common
    small-business treatment. If the supplier actually refunds cash instead
    of issuing a credit, that needs a manual adjustment (Phase 2+'s manual
    Journal Entry UI, not yet built)."""
    total = Decimal(str(purchase.total or 0))
    if total <= 0:
        return None
    # The mirror of a receive: the goods leave Inventory at their net cost
    # and the VAT claimed on them comes back out of Input VAT.
    lines = [{"function_key": "AP", "amount": total, "side": "debit"}] + _purchase_goods_lines(db, purchase, "credit")
    txn_date = purchase.created_at.date() if purchase.created_at else _today()
    return post_journal(
        db, txn_date=txn_date, source_type="purchase", source_id=purchase.id,
        description=f"Return {purchase.ref_no}", reference_no=purchase.ref_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def post_purchase_settlement(db: Session, purchase: models.Purchase, *, amount: Decimal, method: str, entered_by_id: int = None, txn_date=None):
    """Called from purchases.py's settle_purchase_pay, only on the branch
    that actually records a PurchaseSettlement (the cheque branch defers to
    a PDC instead and posts nothing yet, same idea as Sales). `txn_date`
    lets a backdated payment (paid to the supplier earlier, encoded now)
    post to the day it actually happened instead of today; defaults to
    today when not given."""
    credit_key = PURCHASE_PAY_FUNCTION_KEYS.get(method, "PURCHASE_PAY_OTHER")
    lines = [
        {"function_key": "AP", "amount": amount, "side": "debit"},
        {"function_key": credit_key, "amount": amount, "side": "credit", "memo": method},
    ]
    return post_journal(
        db, txn_date=txn_date or _today(), source_type="purchase_settlement", source_id=purchase.id,
        description=f"Payment on {purchase.ref_no}", reference_no=purchase.ref_no,
        lines=lines, entered_by_id=entered_by_id,
    )


def reverse_purchase_settlement(db: Session, settlement: models.PurchaseSettlement, *, reason: str = None, entered_by_id: int = None, txn_date=None):
    """Undoes one payment to a supplier — the AP mirror of
    reverse_receivable_settlement. Reverses the specific entry this
    settlement posted (via journal_entry_id, since a purchase can have
    several settlements and source_type/source_id can't tell them apart).
    No-op for older rows that predate the link and never recorded one."""
    if not settlement.journal_entry_id:
        return None
    entry = db.get(models.JournalEntry, settlement.journal_entry_id)
    if not entry or entry.status != "posted":
        return None
    return reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id, txn_date=txn_date)


def reverse_purchase_posting(db: Session, purchase: models.Purchase, *, reason: str, entered_by_id: int = None, same_date: bool = False):
    """Called from purchases.py's cancel_purchase, and from its
    payment-method/VAT correction flows. Reverses only the original
    receive/return entry (source_type="purchase") — NOT any
    PurchaseSettlement postings already made against it. Cancelling a
    purchase that's already been partially paid down is a pre-existing gap
    in the operational code too (cancel_purchase doesn't block on it), so
    this mirrors that rather than silently fixing scope beyond Phase 2.

    `same_date=True` is for a correction that immediately re-posts a
    replacement entry — see reverse_sale_posting's same param for why."""
    entry = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.source_type == "purchase", models.JournalEntry.source_id == purchase.id,
                models.JournalEntry.status == "posted")
        .first()
    )
    if not entry:
        return None
    return reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id,
                            txn_date=entry.txn_date if same_date else None)


def repost_purchase_receive(db: Session, purchase: models.Purchase, *, reason: str, entered_by_id: int = None):
    """A receive's amounts changed after it was posted (items corrected, VAT
    switched on/off): reverse its entry and post the corrected one, both on
    the purchase's own date. The credit side stays on whatever account the
    original entry credited — Accounts Payable if it was received on credit
    (even if it has since been settled, which flips purchase.status to
    "paid"; the settlements already debited AP on their own), otherwise the
    cash/bank account it was paid from. Deciding that from purchase.status
    instead would credit Cash for a settled payable and double-count it."""
    entry = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.source_type == "purchase", models.JournalEntry.source_id == purchase.id,
                models.JournalEntry.status == "posted")
        .first()
    )
    is_return = purchase.txn_type == "return"
    if not entry:
        if is_return:
            return post_purchase_return(db, purchase, entered_by_id=entered_by_id)
        return post_purchase_receive(db, purchase, is_payable=(purchase.status == "confirmed"),
                                     payment_method=purchase.payment_method, entered_by_id=entered_by_id)
    # The supplier-side line: the one credit on a receive, the one debit on a return.
    side = "debit" if is_return else "credit"
    party_lines = [ln for ln in entry.lines if (getattr(ln, side) or 0) > 0]
    party_account_ids = {ln.account_id for ln in party_lines}
    if len(party_account_ids) != 1:
        raise PostingError(f"{entry.journal_no} doesn't have a single payment/AP line to carry over — correct it by hand.")
    party_account_id = party_account_ids.pop()
    memo = party_lines[0].memo
    txn_date = entry.txn_date
    reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id, txn_date=txn_date)

    total = Decimal(str(purchase.total or 0))
    if total <= 0:
        return None
    lines = _purchase_goods_lines(db, purchase, "credit" if is_return else "debit")
    lines.append({"_account_id": party_account_id, "amount": total, "side": side, "memo": memo})
    return post_journal(
        db, txn_date=txn_date, source_type="purchase", source_id=purchase.id,
        description=f"{'Return' if is_return else 'Receive'} {purchase.ref_no} (corrected)", reference_no=purchase.ref_no,
        lines=lines, entered_by_id=entered_by_id,
    )


EXPENSE_PAY_FUNCTION_KEYS = {
    "cash": "EXPENSE_PAY_CASH", "gcash": "EXPENSE_PAY_GCASH",
    "maya": "EXPENSE_PAY_MAYA", "other_ewallet": "EXPENSE_PAY_OTHER_EWALLET",
    "bank_transfer": "EXPENSE_PAY_BANK_TRANSFER", "cheque": "EXPENSE_PAY_CHEQUE",
    "petty_cash": "EXPENSE_PAY_CASH", "credit_card": "EXPENSE_PAY_CREDIT_CARD",
}


def post_expense(db: Session, expense: models.Expense, *, entered_by_id: int = None):
    """Called from expenses.py's create_expense. Dr the expense category's
    own mapped account (falls back to EXPENSE_DEFAULT if the category has
    none set) plus an Input VAT line if vat_amount > 0; Cr whichever money
    account the payment method maps to — or, if the expense points at a
    specific paid_from_account (e.g. which Petty Cash box), credit that
    account's own gl_account_id directly instead of the generic mapping."""
    amount = Decimal(str(expense.amount or 0))
    if amount <= 0:
        return None
    vat = Decimal(str(expense.vat_amount or 0))
    net = amount - vat
    lines = []
    if expense.category and expense.category.account_id and expense.category.account.is_active:
        lines.append({"function_key": None, "amount": net, "side": "debit",
                       "_account_id": expense.category.account_id, "memo": expense.category.name})
    else:
        lines.append({"function_key": "EXPENSE_DEFAULT", "amount": net, "side": "debit"})
    if vat > 0:
        lines.append({"function_key": "INPUT_VAT", "amount": vat, "side": "debit"})
    paid_from = expense.paid_from_account
    if paid_from and paid_from.gl_account_id:
        lines.append({"function_key": None, "amount": amount, "side": "credit",
                       "_account_id": paid_from.gl_account_id, "memo": paid_from.name})
    else:
        pay_key = EXPENSE_PAY_FUNCTION_KEYS.get(expense.payment_method, "EXPENSE_PAY_CASH")
        lines.append({"function_key": pay_key, "amount": amount, "side": "credit", "memo": expense.payment_method})

    return post_journal(
        db, txn_date=expense.expense_date or _today(), source_type="expense", source_id=expense.id,
        description=f"Expense {expense.ref_no}" + (f" — {expense.payee}" if expense.payee else ""),
        reference_no=expense.reference_no, lines=lines, entered_by_id=entered_by_id,
    )


def reverse_expense_posting(db: Session, expense: models.Expense, *, reason: str, entered_by_id: int = None, same_date: bool = False):
    """Called from expenses.py's void_expense and update_expense. No-op if
    this expense predates Phase 3 and never got a journal entry.

    `same_date=True` is for a correction that immediately re-posts a
    replacement entry (see reverse_journal) — it dates this reversal to
    match the entry being reversed instead of today, so the mistake and its
    fix always net to zero within the expense's own original period. Leave
    it False for an actual void, which has no replacement and should hit
    the books on the day it was voided."""
    entry = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.source_type == "expense", models.JournalEntry.source_id == expense.id,
                models.JournalEntry.status == "posted")
        .first()
    )
    if not entry:
        return None
    return reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id,
                            txn_date=entry.txn_date if same_date else None)


def post_bank_transaction(db: Session, txn: models.BankTransaction, *, entered_by_id: int = None):
    """Called from banking.py's create_transaction. Only posts if BOTH the
    BankAccount has a gl_account_id AND the transaction was given a contra
    account — most deposits/withdrawals happen through Sales/Purchases/
    Expenses instead (which already post themselves via their own account);
    this is for the rest (capital injections, inter-account transfers,
    bank fees/interest not otherwise recorded)."""
    account = txn.account
    if not account or not account.gl_account_id or not txn.contra_account_id:
        return None
    amount = Decimal(str(txn.amount or 0))
    if amount <= 0:
        return None
    if txn.txn_type == "deposit":
        lines = [
            {"function_key": None, "_account_id": account.gl_account_id, "amount": amount, "side": "debit"},
            {"function_key": None, "_account_id": txn.contra_account_id, "amount": amount, "side": "credit"},
        ]
    else:
        lines = [
            {"function_key": None, "_account_id": txn.contra_account_id, "amount": amount, "side": "debit"},
            {"function_key": None, "_account_id": account.gl_account_id, "amount": amount, "side": "credit"},
        ]
    return post_journal(
        db, txn_date=txn.txn_date, source_type="bank_transaction", source_id=txn.id,
        description=(txn.description or f"{txn.txn_type.title()} — {account.name}"),
        reference_no=txn.reference_no, lines=lines, entered_by_id=entered_by_id,
    )


def reverse_bank_transaction_posting(db: Session, txn: models.BankTransaction, *, reason: str, entered_by_id: int = None):
    """Called from banking.py's void_transaction. No-op if this transaction
    was never posted (no gl_account_id/contra_account_id set at the time)."""
    entry = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.source_type == "bank_transaction", models.JournalEntry.source_id == txn.id,
                models.JournalEntry.status == "posted")
        .first()
    )
    if not entry:
        return None
    return reverse_journal(db, entry, reason=reason, entered_by_id=entered_by_id)


# --------------------------------------------------------------------------- #
# Chart of Accounts
# --------------------------------------------------------------------------- #
@router.get("/accounting/coa", response_class=HTMLResponse)
def coa_list(request: Request, error: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    accounts = db.query(models.Account).order_by(models.Account.code).all()
    return templates.TemplateResponse(
        "accounting/coa.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "accounts": accounts, "account_types": ACCOUNT_TYPES, "error": error},
    )


@router.post("/accounting/coa")
def coa_create(
    code: str = Form(...), name: str = Form(...), account_type: str = Form(...),
    normal_balance: str = Form(...), parent_id: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    code = (code or "").strip()
    name = (name or "").strip()
    if not code or not name:
        return RedirectResponse("/accounting/coa?error=Code+and+name+are+required.", status_code=302)
    if db.query(models.Account).filter(models.Account.code == code).first():
        return RedirectResponse(f"/accounting/coa?error=Code+%E2%80%9C{code}%E2%80%9D+is+already+used.", status_code=302)
    account = models.Account(
        code=code, name=name, account_type=account_type, normal_balance=normal_balance,
        parent_id=int(parent_id) if parent_id else None, is_system=False,
    )
    db.add(account)
    db.commit()
    return RedirectResponse("/accounting/coa", status_code=302)


@router.post("/accounting/coa/{account_id:int}/rename")
def coa_rename(account_id: int, name: str = Form(...), db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    account = db.get(models.Account, account_id)
    name = (name or "").strip()
    if account and name:
        account.name = name
        db.commit()
    return RedirectResponse("/accounting/coa", status_code=302)


@router.post("/accounting/coa/{account_id:int}/toggle")
def coa_toggle(account_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    account = db.get(models.Account, account_id)
    if not account:
        return RedirectResponse("/accounting/coa", status_code=302)
    if account.is_active:
        if account.is_system:
            return RedirectResponse(
                f"/accounting/coa?error=%E2%80%9C{account.name}%E2%80%9D+is+a+system+account+and+can%E2%80%99t+be+deactivated.",
                status_code=302,
            )
        still_mapped = db.query(models.AccountMapping.id).filter(models.AccountMapping.account_id == account.id).first()
        if still_mapped:
            return RedirectResponse(
                f"/accounting/coa?error=%E2%80%9C{account.name}%E2%80%9D+is+still+used+in+Accounting+Setup+%E2%80%94+remap+that+first.",
                status_code=302,
            )
    account.is_active = not account.is_active
    db.commit()
    return RedirectResponse("/accounting/coa", status_code=302)


# --------------------------------------------------------------------------- #
# Accounting Setup (function -> account mapping)
# --------------------------------------------------------------------------- #
@router.get("/accounting/mappings", response_class=HTMLResponse)
def mappings_list(request: Request, back: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    mappings = db.query(models.AccountMapping).order_by(models.AccountMapping.function_key).all()
    accounts = db.query(models.Account).filter(models.Account.is_active.is_(True)).order_by(models.Account.code).all()
    expense_accounts = [a for a in accounts if a.account_type == "expense"]
    expense_categories = db.query(models.ExpenseCategory).order_by(models.ExpenseCategory.name).all()
    return templates.TemplateResponse(
        "accounting/mappings.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "mappings": mappings, "accounts": accounts,
         "expense_accounts": expense_accounts, "expense_categories": expense_categories,
         "back": safe_back_url(back, "/accounting/coa")},
    )


# Both Save buttons return to the Setup page as it was opened (`back`: its
# own URL, so its "← Back" link survives the save).
@router.post("/accounting/expense-category-account/{category_id:int}")
def expense_category_account_update(category_id: int, account_id: str = Form(""), back: str = Form(""),
                                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    category = db.get(models.ExpenseCategory, category_id)
    if category:
        category.account_id = int(account_id) if account_id else None
        db.commit()
    return RedirectResponse(safe_back_url(back, "/accounting/mappings"), status_code=302)


@router.post("/accounting/mappings/{mapping_id:int}")
def mappings_update(mapping_id: int, account_id: int = Form(...), back: str = Form(""),
                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    mapping = db.get(models.AccountMapping, mapping_id)
    account = db.get(models.Account, account_id)
    if mapping and account and account.is_active:
        mapping.account_id = account.id
        db.commit()
    return RedirectResponse(safe_back_url(back, "/accounting/mappings"), status_code=302)


# --------------------------------------------------------------------------- #
# General Ledger
# --------------------------------------------------------------------------- #
def _account_balance_before(db: Session, account: models.Account, before: date) -> Decimal:
    row = (
        db.query(func.coalesce(func.sum(models.JournalLine.debit), 0), func.coalesce(func.sum(models.JournalLine.credit), 0))
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .filter(models.JournalLine.account_id == account.id, models.JournalEntry.txn_date < before,
                models.JournalEntry.status != "draft")
        .one()
    )
    debit, credit = Decimal(str(row[0] or 0)), Decimal(str(row[1] or 0))
    return (debit - credit) if account.normal_balance == "debit" else (credit - debit)


@router.get("/accounting/general-ledger", response_class=HTMLResponse)
def general_ledger(
    request: Request, account_id: int = 0, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    accounts = db.query(models.Account).order_by(models.Account.code).all()
    account = db.get(models.Account, account_id) if account_id else (accounts[0] if accounts else None)

    rows = []
    opening = closing = ZERO
    if account:
        opening = _account_balance_before(db, account, period_start)
        entries = (
            db.query(models.JournalLine, models.JournalEntry)
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id == account.id,
                    models.JournalEntry.txn_date.between(period_start, period_end),
                    models.JournalEntry.status != "draft")
            .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
            .all()
        )
        running = opening
        for line, entry in entries:
            delta = (line.debit - line.credit) if account.normal_balance == "debit" else (line.credit - line.debit)
            running += delta
            rows.append({"entry": entry, "line": line, "balance": running})
        closing = running

    return templates.TemplateResponse(
        "accounting/general_ledger.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "accounts": accounts, "account": account, "rows": rows, "opening": opening, "closing": closing,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


# --------------------------------------------------------------------------- #
# Trial Balance
# --------------------------------------------------------------------------- #
def _trial_balance_rows(db: Session, as_of: date):
    accounts = db.query(models.Account).filter(models.Account.is_active.is_(True)).order_by(models.Account.code).all()
    rows = []
    total_debit = total_credit = ZERO
    for account in accounts:
        totals = (
            db.query(func.coalesce(func.sum(models.JournalLine.debit), 0), func.coalesce(func.sum(models.JournalLine.credit), 0))
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id == account.id, models.JournalEntry.txn_date <= as_of,
                    models.JournalEntry.status != "draft")
            .one()
        )
        debit, credit = Decimal(str(totals[0] or 0)), Decimal(str(totals[1] or 0))
        if debit == 0 and credit == 0:
            continue
        net = debit - credit
        row_debit = net if net > 0 else ZERO
        row_credit = -net if net < 0 else ZERO
        rows.append({"account": account, "debit": row_debit, "credit": row_credit})
        total_debit += row_debit
        total_credit += row_credit
    return rows, total_debit, total_credit


@router.get("/accounting/trial-balance", response_class=HTMLResponse)
def trial_balance(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    rows, total_debit, total_credit = _trial_balance_rows(db, period_end)
    return templates.TemplateResponse(
        "accounting/trial_balance.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "rows": rows, "total_debit": total_debit, "total_credit": total_credit,
         "balanced": total_debit == total_credit,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


@router.get("/accounting/trial-balance/export")
def export_trial_balance(days: int = 30, date_from: str = "", date_to: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    rows, total_debit, total_credit = _trial_balance_rows(db, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Trial Balance"
    ws.append(["Account Code", "Account Name", "Debit", "Credit"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in rows:
        ws.append([r["account"].code, r["account"].name, float(r["debit"]), float(r["credit"])])
    ws.append(["", "Total", float(total_debit), float(total_credit)])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    widths = [14, 32, 16, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    import io
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"trial_balance_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------- #
# Cash Book / Bank Ledger — General Ledger, filtered to cash-like accounts
# --------------------------------------------------------------------------- #
def _cash_accounts(db: Session):
    linked_ids = [
        aid for (aid,) in db.query(models.BankAccount.gl_account_id)
        .filter(models.BankAccount.gl_account_id.isnot(None)).all()
    ]
    return (
        db.query(models.Account)
        .filter(
            models.Account.is_active.is_(True),
            (models.Account.system_key.in_(("CASH_ON_HAND", "GCASH", "MAYA", "OTHER_EWALLET", "BANK")) | models.Account.id.in_(linked_ids or [0])),
        )
        .order_by(models.Account.code)
        .all()
    )


@router.get("/accounting/cash-book", response_class=HTMLResponse)
def cash_book(
    request: Request, account_id: int = 0, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    accounts = _cash_accounts(db)

    # account_id == -1 means "All accounts" — the unified Cash Ledger
    # (Phase 5): every cash-type account's movement combined into one
    # chronological, running-balance table instead of one at a time.
    all_accounts = account_id == -1
    account = None
    if not all_accounts:
        account = db.get(models.Account, account_id) if account_id else (accounts[0] if accounts else None)
        if account and account not in accounts:
            account = accounts[0] if accounts else None

    rows = []
    opening = closing = ZERO
    if all_accounts and accounts:
        account_ids = [a.id for a in accounts]
        by_id = {a.id: a for a in accounts}
        for a in accounts:
            opening += _account_balance_before(db, a, period_start)
        entries = (
            db.query(models.JournalLine, models.JournalEntry)
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id.in_(account_ids),
                    models.JournalEntry.txn_date.between(period_start, period_end),
                    models.JournalEntry.status != "draft")
            .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
            .all()
        )
        running = opening
        for line, entry in entries:
            a = by_id[line.account_id]
            delta = (line.debit - line.credit) if a.normal_balance == "debit" else (line.credit - line.debit)
            running += delta
            rows.append({"entry": entry, "line": line, "account": a, "balance": running})
        closing = running
    elif account:
        opening = _account_balance_before(db, account, period_start)
        entries = (
            db.query(models.JournalLine, models.JournalEntry)
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id == account.id,
                    models.JournalEntry.txn_date.between(period_start, period_end),
                    models.JournalEntry.status != "draft")
            .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
            .all()
        )
        running = opening
        for line, entry in entries:
            delta = (line.debit - line.credit) if account.normal_balance == "debit" else (line.credit - line.debit)
            running += delta
            rows.append({"entry": entry, "line": line, "account": account, "balance": running})
        closing = running

    return templates.TemplateResponse(
        "accounting/cash_book.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "accounts": accounts, "account": account, "all_accounts": all_accounts,
         "rows": rows, "opening": opening, "closing": closing,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


# --------------------------------------------------------------------------- #
# Cash Flow Statement — cash-account movement grouped by what the OTHER
# side of each entry was, into Inflows vs Outflows.
# --------------------------------------------------------------------------- #
def _classify_counter(account: models.Account) -> str:
    """Labels the "why" of a cash movement from the account on the other
    side of the entry. system_key first (more precise than account_type
    for AR/AP, which are still technically 'asset'/'liability'), then
    account_type as a catch-all."""
    key = account.system_key or ""
    if key == "AR":
        return "Accounts Receivable Collections"
    if key == "AP":
        return "Supplier Payments"
    if key in ("SALES_REVENUE",):
        return "Sales"
    if key in ("OWNERS_EQUITY", "RETAINED_EARNINGS"):
        return "Owner's Equity"
    if account.account_type == "revenue":
        return "Other Income"
    if account.account_type == "expense":
        return "Operating Expenses"
    if account.account_type == "cost_of_sales":
        return "Cost of Sales"
    if account.account_type == "liability":
        return "Other Liabilities"
    if account.account_type == "asset":
        # Another cash-type account on the other side = an inter-account
        # transfer, not really an "inflow/outflow" from outside the business.
        return "Transfers Between Accounts" if account.system_key else "Other Assets"
    return "Other"


def _cash_flow_data(db: Session, period_start: date, period_end: date):
    """One entry's cash movement can have several non-cash lines (e.g. an
    expense split into net + Input VAT) — each is attributed a weighted
    share of the cash movement, proportional to its own debit+credit, so a
    ₱112 cash payment split Dr Expense 100 / Dr Input VAT 12 correctly
    shows as ₱100 Operating Expenses + ₱12 (whatever Input VAT classifies
    as) rather than all-or-nothing to one bucket."""
    cash_ids = {a.id for a in _cash_accounts(db)}
    entries = (
        db.query(models.JournalEntry)
        .join(models.JournalLine, models.JournalLine.entry_id == models.JournalEntry.id)
        .filter(models.JournalLine.account_id.in_(cash_ids or [0]),
                models.JournalEntry.txn_date.between(period_start, period_end),
                models.JournalEntry.status != "draft")
        .distinct()
        .all()
    )
    inflows, outflows = {}, {}
    for entry in entries:
        cash_lines = [ln for ln in entry.lines if ln.account_id in cash_ids]
        other_lines = [ln for ln in entry.lines if ln.account_id not in cash_ids]
        cash_net = sum((ln.debit - ln.credit) for ln in cash_lines)
        if cash_net == 0 or not other_lines:
            continue
        other_total = sum((ln.debit + ln.credit) for ln in other_lines) or Decimal("1")
        bucket = inflows if cash_net > 0 else outflows
        for ln in other_lines:
            weight = (ln.debit + ln.credit) / other_total
            label = _classify_counter(ln.account)
            bucket[label] = bucket.get(label, ZERO) + abs(cash_net) * weight
    return inflows, outflows


@router.get("/accounting/cash-flow-statement", response_class=HTMLResponse)
def cash_flow_statement(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    inflows, outflows = _cash_flow_data(db, period_start, period_end)

    inflow_rows = sorted(({"label": k, "amount": v} for k, v in inflows.items()), key=lambda r: -r["amount"])
    outflow_rows = sorted(({"label": k, "amount": v} for k, v in outflows.items()), key=lambda r: -r["amount"])
    total_in = sum((r["amount"] for r in inflow_rows), ZERO)
    total_out = sum((r["amount"] for r in outflow_rows), ZERO)

    return templates.TemplateResponse(
        "accounting/cash_flow_statement.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "inflow_rows": inflow_rows, "outflow_rows": outflow_rows,
         "total_in": total_in, "total_out": total_out, "net": total_in - total_out,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


@router.get("/accounting/cash-flow-statement/export")
def export_cash_flow_statement(days: int = 30, date_from: str = "", date_to: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, _ = _resolve_period(days, date_from, date_to)
    inflows, outflows = _cash_flow_data(db, period_start, period_end)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cash Flow Statement"
    ws.append(["Type", "Category", "Amount"])
    header_fill = PatternFill("solid", fgColor="1F6FEB")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for label, amount in sorted(inflows.items(), key=lambda kv: -kv[1]):
        ws.append(["Inflow", label, float(amount)])
    for label, amount in sorted(outflows.items(), key=lambda kv: -kv[1]):
        ws.append(["Outflow", label, float(amount)])
    total_in = sum(inflows.values(), ZERO)
    total_out = sum(outflows.values(), ZERO)
    ws.append(["", "Net Cash Flow", float(total_in - total_out)])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    widths = [12, 34, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    import io
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"cash_flow_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------- #
# Balance Sheet + ledger-based P&L
# --------------------------------------------------------------------------- #
def _type_balance(db: Session, account_type: str, as_of: date) -> Decimal:
    """Cumulative balance of every active account of one account_type, signed
    by each account's own normal_balance, summed since inception through
    as_of. Cumulative (not period-only) because there's no formal
    period-close workflow — see plan Phase 2+ item 5."""
    if account_type in ("revenue", "cost_of_sales", "expense"):
        # Same rule as the P&L (_pl_ledger_data): revenue is credit − debit
        # for every revenue account, so Sales Returns (debit-normal) reduces
        # it instead of adding to it; costs/expenses are debit − credit.
        row = (
            db.query(func.coalesce(func.sum(models.JournalLine.debit), 0), func.coalesce(func.sum(models.JournalLine.credit), 0))
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .join(models.Account, models.JournalLine.account_id == models.Account.id)
            .filter(models.Account.account_type == account_type, models.JournalEntry.txn_date <= as_of,
                    models.JournalEntry.status != "draft")
            .one()
        )
        debit, credit = Decimal(str(row[0] or 0)), Decimal(str(row[1] or 0))
        return (credit - debit) if account_type == "revenue" else (debit - credit)
    accounts = db.query(models.Account).filter(
        models.Account.is_active.is_(True), models.Account.account_type == account_type,
    ).all()
    total = ZERO
    for account in accounts:
        total += _account_balance_before(db, account, as_of + timedelta(days=1))
    return total


def _pl_ledger_data(db: Session, period_start: date, period_end: date):
    """Ledger-based P&L: unlike Balance Sheet's cumulative-since-inception
    balances, this is scoped to the period — sum of JournalLine movement
    (not opening balance) for revenue/cost_of_sales/expense accounts."""
    def _period_total(account_type: str) -> Decimal:
        # Revenue is credit − debit for EVERY revenue account, so a contra
        # account like Sales Returns (debit-normal) reduces sales; reading it
        # by its own normal balance added returns to sales instead. Costs and
        # expenses are debit − credit. Inactive accounts still count — their
        # past postings are real.
        row = (
            db.query(func.coalesce(func.sum(models.JournalLine.debit), 0), func.coalesce(func.sum(models.JournalLine.credit), 0))
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .join(models.Account, models.JournalLine.account_id == models.Account.id)
            .filter(models.Account.account_type == account_type,
                    models.JournalEntry.txn_date.between(period_start, period_end),
                    models.JournalEntry.status != "draft")
            .one()
        )
        debit, credit = Decimal(str(row[0] or 0)), Decimal(str(row[1] or 0))
        return (credit - debit) if account_type == "revenue" else (debit - credit)

    revenue = _period_total("revenue")
    cost_of_sales = _period_total("cost_of_sales")
    expenses = _period_total("expense")
    return {
        "revenue": revenue, "cost_of_sales": cost_of_sales, "expenses": expenses,
        "gross_profit": revenue - cost_of_sales,
        "net_profit": revenue - cost_of_sales - expenses,
    }


@router.get("/accounting/balance-sheet", response_class=HTMLResponse)
def balance_sheet(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    _, period_end, custom = _resolve_period(days, date_from, date_to)

    def _accounts_of(account_type: str):
        accounts = db.query(models.Account).filter(
            models.Account.is_active.is_(True), models.Account.account_type == account_type,
        ).order_by(models.Account.code).all()
        rows = []
        total = ZERO
        for a in accounts:
            bal = _account_balance_before(db, a, period_end + timedelta(days=1))
            if bal == 0:
                continue
            rows.append({"account": a, "balance": bal})
            total += bal
        return rows, total

    asset_rows, total_assets = _accounts_of("asset")
    liability_rows, total_liabilities = _accounts_of("liability")
    equity_rows, equity_account_total = _accounts_of("equity")

    revenue = _type_balance(db, "revenue", period_end)
    cost_of_sales = _type_balance(db, "cost_of_sales", period_end)
    expenses = _type_balance(db, "expense", period_end)
    net_income = revenue - cost_of_sales - expenses
    total_equity = equity_account_total + net_income

    return templates.TemplateResponse(
        "accounting/balance_sheet.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "asset_rows": asset_rows, "liability_rows": liability_rows, "equity_rows": equity_rows,
         "total_assets": total_assets, "total_liabilities": total_liabilities,
         "equity_account_total": equity_account_total, "net_income": net_income, "total_equity": total_equity,
         "total_liab_and_equity": total_liabilities + total_equity,
         "balanced": total_assets == (total_liabilities + total_equity),
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_end": period_end, "custom": custom},
    )


@router.get("/accounting/profit-loss", response_class=HTMLResponse)
def ledger_profit_loss(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    data = _pl_ledger_data(db, period_start, period_end)

    # Reconcile against the existing operational P&L (app/reports.py) for
    # the same period, same idea as reconcile-sales — surface a mismatch
    # rather than silently trusting a second, independently-computed number.
    from . import reports as reports_module
    operational = reports_module._pl_data(db, period_start, period_end)

    return templates.TemplateResponse(
        "accounting/profit_loss.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "data": data, "operational": operational,
         "net_diff": data["net_profit"] - operational["net_profit"],
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


# --------------------------------------------------------------------------- #
# VAT Report — Output VAT (from Sales) vs Input VAT (from Expenses), netted
# --------------------------------------------------------------------------- #
def _vat_period_total(db: Session, system_key: str, period_start: date, period_end: date) -> Decimal:
    """Net period movement for the account currently tagged with this
    system_key, signed by its own normal_balance so it reads as a positive
    accrual regardless of which side it normally sits on."""
    account = db.query(models.Account).filter(models.Account.system_key == system_key).first()
    if not account:
        return ZERO
    row = (
        db.query(func.coalesce(func.sum(models.JournalLine.debit), 0), func.coalesce(func.sum(models.JournalLine.credit), 0))
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .filter(models.JournalLine.account_id == account.id,
                models.JournalEntry.txn_date.between(period_start, period_end),
                models.JournalEntry.status != "draft")
        .one()
    )
    debit, credit = Decimal(str(row[0] or 0)), Decimal(str(row[1] or 0))
    return (debit - credit) if account.normal_balance == "debit" else (credit - debit)


def _manual_bill_vat_rows(db: Session, entry, vat_amount: Decimal):
    """A bills entry made from a Journal Entries template (PLDT & Smart,
    Light & water) as one VAT-report row per bill — payee, TIN, before-VAT
    and total — the same as when each bill is logged on the Expenses page,
    instead of one nameless row for the whole entry. The bills are the lines
    on the templates' VAT-included accounts; the entry's VAT is shared over
    them by amount (the last takes the odd centavo). None when the entry has
    no such line, so it keeps the plain one-row form."""
    codes = {key[5:] for lines in JOURNAL_TEMPLATES.values() for key, _side, *extra in lines
             if key.startswith("code:") and "vatin" in extra[1:]}
    bills = [l for l in entry.lines if l.account and l.account.code in codes and l.debit != l.credit]
    if not bills:
        return None
    sign = 1 if vat_amount > 0 else -1
    nets = [abs(l.debit - l.credit) for l in bills]
    total_net, vat_left = sum(nets), abs(vat_amount)
    rows = []
    for i, (line, net) in enumerate(zip(bills, nets)):
        vat = vat_left if i == len(bills) - 1 else (abs(vat_amount) * net / total_net).quantize(Decimal("0.01"))
        vat_left -= vat
        # Payee and TIN from the latest bill of that kind on the Expenses page.
        same_kind = (db.query(models.Expense).join(models.ExpenseCategory, models.Expense.category_id == models.ExpenseCategory.id)
                     .filter(models.ExpenseCategory.account_id == line.account_id)
                     .order_by(models.Expense.expense_date.desc(), models.Expense.id.desc()))
        last = same_kind.filter(models.Expense.payee.isnot(None), models.Expense.payee != "").first()
        with_tin = same_kind.filter(models.Expense.tin.isnot(None), models.Expense.tin != "").first()
        rows.append({
            "date": entry.txn_date, "supplier_invoice": entry.reference_no or entry.journal_no,
            "supplier_name": (last.payee if last else None) or line.account.name,
            "supplier_tin": with_tin.tin if with_tin else "",
            "source_link": f"/accounting/journal-entries/{entry.id}/view",
            "amount": sign * vat, "net_of_vat": sign * net, "total_due": sign * (net + vat),
        })
    return rows


def _drop_cancelled_pairs(rows):
    """Leaves out an entry and its reversal when both fall in the period — a
    bill re-dated or corrected (posted, reversed, posted again) nets to zero
    and only clutters the VAT report. A reversal in a later period than its
    entry stays, since it changes that period's VAT."""
    ids = {entry.id for _line, entry in rows}
    cancelled = {entry.is_reversal_of_id for _line, entry in rows
                 if entry.source_type == "reversal" and entry.is_reversal_of_id in ids}
    return [(line, entry) for line, entry in rows
            if entry.id not in cancelled
            and not (entry.source_type == "reversal" and entry.is_reversal_of_id in cancelled)]


def _vat_input_detail(db: Session, period_start: date, period_end: date):
    """Per-transaction breakdown of what fed the Input VAT account this
    period — a Purchase receive or an Expense, resolved back through a
    reversal the same way _resolve_party does for the AR/AP subledger, so a
    cancelled purchase's reversal still reads as that purchase, not as a
    nameless 'reversal' line. Shaped to match _vat_output_detail's columns
    (date / invoice / party name / TIN) — a Purchase's own supplier invoice
    # (invoice_no, not the internal ref_no) and its Supplier.tin; an Expense
    has no linked supplier record, so it falls back to its receipt # and
    payee name, with Expense.tin (entered per-expense — see the Log Expense
    form) instead of a supplier's."""
    account = db.query(models.Account).filter(models.Account.system_key == "INPUT_VAT").first()
    if not account:
        return []
    rows = (
        db.query(models.JournalLine, models.JournalEntry)
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .filter(models.JournalLine.account_id == account.id,
                models.JournalEntry.txn_date.between(period_start, period_end),
                models.JournalEntry.status != "draft")
        .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
        .all()
    )
    rows = _drop_cancelled_pairs(rows)
    detail = []
    for line, entry in rows:
        amount = line.debit - line.credit
        if amount == 0:
            continue
        source_type, source_id = entry.source_type, entry.source_id
        is_reversal = source_type == "reversal"
        if is_reversal and entry.is_reversal_of_id:
            original = db.get(models.JournalEntry, entry.is_reversal_of_id)
            if original:
                source_type, source_id = original.source_type, original.source_id
        supplier_invoice, supplier_name, supplier_tin, source_link = entry.description, "Unspecified", "", None
        net_of_vat, total_due = None, None
        if source_type == "manual":
            bill_rows = _manual_bill_vat_rows(db, entry, amount)
            if bill_rows:
                detail.extend(bill_rows)
                continue
        if source_type == "purchase" and source_id:
            purchase = db.get(models.Purchase, source_id)
            if purchase:
                supplier_invoice = purchase.invoice_no or purchase.ref_no
                supplier_name = purchase.supplier.name if purchase.supplier else "Unspecified supplier"
                supplier_tin = purchase.supplier.tin if purchase.supplier else ""
                source_link = f"/purchases/{purchase.id}"
                net_of_vat, total_due = purchase.net_amount, purchase.total
        elif source_type == "expense" and source_id:
            expense = db.get(models.Expense, source_id)
            if expense:
                supplier_invoice = expense.receipt_no or expense.reference_no or expense.ref_no
                supplier_name = expense.payee or "Unspecified payee"
                supplier_tin = expense.tin or ""
                source_link = f"/expenses/{expense.id}/edit"
                net_of_vat, total_due = expense.amount - expense.vat_amount, expense.amount
        # A reversal (e.g. a cancelled purchase) posts the opposite sign of
        # the original entry — amount above already reflects that via
        # debit/credit, but net_of_vat/total_due were just read off the
        # original record, so negate them the same way to keep this row's
        # own numbers consistent (amount == total_due - net_of_vat).
        if is_reversal:
            if net_of_vat is not None:
                net_of_vat = -net_of_vat
            if total_due is not None:
                total_due = -total_due
        detail.append({
            "date": entry.txn_date, "supplier_invoice": supplier_invoice,
            "supplier_name": supplier_name, "supplier_tin": supplier_tin,
            "source_link": source_link, "amount": amount,
            "net_of_vat": net_of_vat, "total_due": total_due,
        })
    return detail


def _vat_output_detail(db: Session, period_start: date, period_end: date):
    """Per-transaction breakdown of what fed the Output VAT account this
    period — one row per Sale (a refund/exchange included, since post_sale
    posts OUTPUT_VAT for those too), with the customer name and TIN a BIR
    VAT summary needs. Resolved back through a reversal (a void) the same
    way _vat_input_detail resolves a cancelled purchase."""
    account = db.query(models.Account).filter(models.Account.system_key == "OUTPUT_VAT").first()
    if not account:
        return []
    rows = (
        db.query(models.JournalLine, models.JournalEntry)
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .filter(models.JournalLine.account_id == account.id,
                models.JournalEntry.txn_date.between(period_start, period_end),
                models.JournalEntry.status != "draft")
        .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
        .all()
    )
    rows = _drop_cancelled_pairs(rows)
    detail = []
    for line, entry in rows:
        amount = line.credit - line.debit
        if amount == 0:
            continue
        source_type, source_id = entry.source_type, entry.source_id
        is_reversal = source_type == "reversal"
        if is_reversal and entry.is_reversal_of_id:
            original = db.get(models.JournalEntry, entry.is_reversal_of_id)
            if original:
                source_type, source_id = original.source_type, original.source_id
        invoice_no, customer_name, customer_tin, source_link = entry.description, "Walk-in / Unspecified", "", None
        net_of_vat, total_due = None, None
        if source_type == "sale" and source_id:
            sale = db.get(models.Sale, source_id)
            if sale:
                invoice_no = sale.invoice_no or entry.description
                customer_name = (sale.customer.name if sale.customer else None) or sale.customer_name or "Walk-in / Unspecified"
                customer_tin = sale.customer.tin if sale.customer else ""
                source_link = f"/pos/receipt/{sale.id}"
                net_of_vat, total_due = sale.net_amount, sale.total
        # See _vat_input_detail's comment: negate a reversal's net/total so
        # this row's own numbers stay internally consistent with its amount.
        if is_reversal:
            if net_of_vat is not None:
                net_of_vat = -net_of_vat
            if total_due is not None:
                total_due = -total_due
        detail.append({
            "date": entry.txn_date, "invoice_no": invoice_no,
            "customer_name": customer_name, "customer_tin": customer_tin,
            "source_link": source_link, "amount": amount,
            "net_of_vat": net_of_vat, "total_due": total_due,
        })
    return detail


VAT_GAP_RANGE_LIMIT = 5000
# More unused numbers than this between two used ones = a different pad.
VAT_SERIES_BREAK = 100


def _vat_output_invoice_gaps(db: Session, period_start: date, period_end: date):
    """Runs pos.py's invoice-gap check automatically over whichever
    booklet(s) and number range actually turn up in this period's Output
    VAT — a BIR VAT summary needs every invoice number accounted for, so
    this surfaces that right on the report instead of making someone run
    /pos/invoice-gaps by hand and guess the range. One result per booklet,
    since DRS 52260 and SI 52260 are different receipts (see pos.py)."""
    from .pos import _invoice_gap_check, _numeric_core  # local import: pos.py imports this module, so a
                                                          # top-level import here would be circular.

    rows = (
        db.query(models.Sale.receipt_type, models.Sale.invoice_no)
        .filter(models.Sale.receipt_type.isnot(None),
                _local_date(models.Sale.created_at).between(period_start, period_end))
        .all()
    )
    by_booklet = {}  # receipt_type -> ({numbers used this period}, width)
    for receipt_type, invoice_no in rows:
        core = _numeric_core(invoice_no)
        if core is None:
            continue
        nums, width = by_booklet.get(receipt_type, (set(), 0))
        nums.add(core)
        by_booklet[receipt_type] = (nums, max(width, len(invoice_no or "")))

    results = []
    for receipt_type, (nums, width) in sorted(by_booklet.items()):
        # Two pads of the same booklet type are often in use at once (DRB
        # 53,xxx and 54,5xx side by side), so lowest-to-highest would call
        # every not-yet-written number between the pads "missing". Check each
        # run of numbers separately instead — a jump of more than
        # VAT_SERIES_BREAK unused numbers starts a new run.
        runs, ordered = [], sorted(nums)
        start = prev = ordered[0]
        for n in ordered[1:]:
            if n - prev > VAT_SERIES_BREAK:
                runs.append((start, prev))
                start = n
            prev = n
        runs.append((start, prev))
        merged = None
        for lo, hi in runs:
            if hi - lo + 1 > VAT_GAP_RANGE_LIMIT:
                continue  # unusually wide span for one period — leave it to the standalone tool
            r = _invoice_gap_check(db, receipt_type, lo, hi, width)
            r["ranges"] = [(str(lo).zfill(width), str(hi).zfill(width))]
            if merged is None:
                merged = r
            else:
                for key in ("checked_count", "accounted_count", "missing_count"):
                    merged[key] += r[key]
                merged["missing"] += r["missing"]
                merged["cancelled_in_range"] += r["cancelled_in_range"]
                merged["ranges"] += r["ranges"]
        if merged is not None:
            results.append(merged)
    return results


@router.get("/accounting/vat-report", response_class=HTMLResponse)
def vat_report(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)

    output_vat = _vat_period_total(db, "OUTPUT_VAT", period_start, period_end)
    input_vat = _vat_period_total(db, "INPUT_VAT", period_start, period_end)
    vat_payable = output_vat - input_vat
    input_vat_detail = _vat_input_detail(db, period_start, period_end)
    output_vat_detail = _vat_output_detail(db, period_start, period_end)
    output_vat_gaps = _vat_output_invoice_gaps(db, period_start, period_end)
    output_vat_missing_count = sum(r["missing_count"] for r in output_vat_gaps)
    output_vat_net_total = sum((r["net_of_vat"] for r in output_vat_detail if r["net_of_vat"] is not None), Decimal(0))
    output_vat_total_due = sum((r["total_due"] for r in output_vat_detail if r["total_due"] is not None), Decimal(0))
    input_vat_net_total = sum((r["net_of_vat"] for r in input_vat_detail if r["net_of_vat"] is not None), Decimal(0))
    input_vat_total_due = sum((r["total_due"] for r in input_vat_detail if r["total_due"] is not None), Decimal(0))

    # Reconciliation vs. the operational figures those postings came from.
    sale_vat_total = (
        db.query(func.coalesce(func.sum(models.Sale.vat_amount), 0))
        .filter(models.Sale.txn_type == "sale", models.Sale.is_voided.is_(False),
                _local_date(models.Sale.created_at).between(period_start, period_end))
        .scalar()
    )
    sale_vat_total = Decimal(str(sale_vat_total or 0))

    # Both Purchases (post_purchase_receive) and Expenses post Input VAT —
    # reconcile against the sum of both, not just Expense.vat_amount.
    purchase_vat_total = (
        db.query(func.coalesce(func.sum(models.Purchase.vat_amount), 0))
        .filter(models.Purchase.txn_type == "receive", models.Purchase.status != "cancelled",
                _local_date(models.Purchase.created_at).between(period_start, period_end))
        .scalar()
    )
    purchase_vat_total = Decimal(str(purchase_vat_total or 0))

    expense_vat_total = (
        db.query(func.coalesce(func.sum(models.Expense.vat_amount), 0))
        .filter(models.Expense.is_voided.is_(False), models.Expense.expense_date.between(period_start, period_end))
        .scalar()
    )
    expense_vat_total = Decimal(str(expense_vat_total or 0))
    input_operational_total = purchase_vat_total + expense_vat_total

    return templates.TemplateResponse(
        "accounting/vat_report.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "output_vat": output_vat, "input_vat": input_vat, "vat_payable": vat_payable,
         "input_vat_detail": input_vat_detail, "output_vat_detail": output_vat_detail,
         "output_vat_net_total": output_vat_net_total, "output_vat_total_due": output_vat_total_due,
         "input_vat_net_total": input_vat_net_total, "input_vat_total_due": input_vat_total_due,
         "output_vat_gaps": output_vat_gaps, "output_vat_missing_count": output_vat_missing_count,
         "sale_vat_total": sale_vat_total, "purchase_vat_total": purchase_vat_total,
         "expense_vat_total": expense_vat_total, "input_operational_total": input_operational_total,
         "output_diff": output_vat - sale_vat_total, "input_diff": input_vat - input_operational_total,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


@router.get("/accounting/vat-report/export")
def export_vat_report(days: int = 30, date_from: str = "", date_to: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, _ = _resolve_period(days, date_from, date_to)

    output_vat = _vat_period_total(db, "OUTPUT_VAT", period_start, period_end)
    input_vat = _vat_period_total(db, "INPUT_VAT", period_start, period_end)
    output_detail = _vat_output_detail(db, period_start, period_end)
    input_detail = _vat_input_detail(db, period_start, period_end)

    wb = openpyxl.Workbook()
    header_fill = PatternFill("solid", fgColor="1F6FEB")

    ws = wb.active
    ws.title = "Summary"
    ws.append(["Period", f"{period_start.isoformat()} to {period_end.isoformat()}"])
    ws.append([])
    ws.append(["Output VAT (collected on Sales)", float(output_vat)])
    ws.append(["Input VAT (paid on Purchases/Expenses)", float(input_vat)])
    ws.append(["VAT Payable", float(output_vat - input_vat)])
    for row in ws.iter_rows(min_row=3, max_row=5):
        row[0].font = Font(bold=True)
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 20

    output_net_total = sum((r["net_of_vat"] for r in output_detail if r["net_of_vat"] is not None), Decimal(0))
    output_total_due = sum((r["total_due"] for r in output_detail if r["total_due"] is not None), Decimal(0))
    input_net_total = sum((r["net_of_vat"] for r in input_detail if r["net_of_vat"] is not None), Decimal(0))
    input_total_due = sum((r["total_due"] for r in input_detail if r["total_due"] is not None), Decimal(0))

    ws2 = wb.create_sheet("Output VAT")
    ws2.append(["Date", "Invoice #", "Customer", "TIN #", "Sales", "Output VAT", "Total Amount"])
    for cell in ws2[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in output_detail:
        ws2.append([r["date"].isoformat(), r["invoice_no"], r["customer_name"], r["customer_tin"] or "",
                    float(r["net_of_vat"]) if r["net_of_vat"] is not None else None,
                    float(r["amount"]),
                    float(r["total_due"]) if r["total_due"] is not None else None])
    ws2.append(["", "", "", "Total", float(output_net_total), float(output_vat), float(output_total_due)])
    for cell in ws2[ws2.max_row]:
        cell.font = Font(bold=True)
    for i, w in enumerate([13, 16, 32, 20, 16, 16, 18], start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = "A2"

    ws3 = wb.create_sheet("Input VAT")
    ws3.append(["Date", "Supplier Invoice #", "Supplier Name", "TIN #", "Purchases", "Input VAT", "Total Amount"])
    for cell in ws3[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
    for r in input_detail:
        ws3.append([r["date"].isoformat(), r["supplier_invoice"], r["supplier_name"], r["supplier_tin"] or "",
                    float(r["net_of_vat"]) if r["net_of_vat"] is not None else None,
                    float(r["amount"]),
                    float(r["total_due"]) if r["total_due"] is not None else None])
    ws3.append(["", "", "", "Total", float(input_net_total), float(input_vat), float(input_total_due)])
    for cell in ws3[ws3.max_row]:
        cell.font = Font(bold=True)
    for i, w in enumerate([13, 18, 32, 20, 16, 16, 18], start=1):
        ws3.column_dimensions[get_column_letter(i)].width = w
    ws3.freeze_panes = "A2"

    import io
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"vat_report_{period_start.isoformat()}_to_{period_end.isoformat()}.xlsx"
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------- #
# AR / AP subledgers — per-customer / per-supplier drill-down of the AR/AP
# account's GL, joined via JournalEntry.source_id + source_type
# --------------------------------------------------------------------------- #
def _resolve_party(db: Session, entry: models.JournalEntry, kind: str):
    """Walks a reversal entry back to what it reversed so a voided sale's
    settlement still attributes to the right customer. Returns (id, name)."""
    source_type, source_id = entry.source_type, entry.source_id
    if source_type == "reversal" and entry.is_reversal_of_id:
        original = db.get(models.JournalEntry, entry.is_reversal_of_id)
        if original:
            source_type, source_id = original.source_type, original.source_id
    if kind == "ar" and source_type in ("sale", "sale_settlement") and source_id:
        sale = db.get(models.Sale, source_id)
        if sale and sale.customer:
            return sale.customer.id, sale.customer.name
    if kind == "ap" and source_type in ("purchase", "purchase_settlement") and source_id:
        purchase = db.get(models.Purchase, source_id)
        if purchase and purchase.supplier:
            return purchase.supplier.id, purchase.supplier.name
    return None, "Walk-in / Unspecified"


def _subledger(request: Request, db: Session, user, *, kind: str, system_key: str, party_id: int, days: int, date_from: str, date_to: str):
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)
    account = db.query(models.Account).filter(models.Account.system_key == system_key).first()

    summary = {}
    detail_rows = []
    opening = closing = ZERO
    if account:
        all_rows = (
            db.query(models.JournalLine, models.JournalEntry)
            .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
            .filter(models.JournalLine.account_id == account.id, models.JournalEntry.txn_date <= period_end,
                    models.JournalEntry.status != "draft")
            .order_by(models.JournalEntry.txn_date, models.JournalEntry.id)
            .all()
        )
        sign = 1 if account.normal_balance == "debit" else -1
        for line, entry in all_rows:
            pid, pname = _resolve_party(db, entry, kind)
            delta = sign * (line.debit - line.credit)
            key = pid or 0
            if key not in summary:
                summary[key] = {"id": pid, "name": pname, "balance": ZERO}
            summary[key]["balance"] += delta

            if entry.txn_date < period_start and (pid or 0) == party_id:
                opening += delta
            if party_id and (pid or 0) == party_id and period_start <= entry.txn_date <= period_end:
                detail_rows.append({"entry": entry, "line": line, "delta": delta})

        running = opening
        for r in detail_rows:
            running += r["delta"]
            r["balance"] = running
        closing = running

    summary_rows = sorted(
        [v for v in summary.values() if v["balance"] != 0],
        key=lambda r: r["balance"], reverse=True,
    )
    selected_party = next((v for v in summary.values() if (v["id"] or 0) == party_id), None) if party_id else None

    return templates.TemplateResponse(
        "accounting/ar_ap_subledger.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "kind": kind, "title": "Accounts Receivable" if kind == "ar" else "Accounts Payable",
         "party_label": "Customer" if kind == "ar" else "Supplier",
         "route": "/accounting/ar-subledger" if kind == "ar" else "/accounting/ap-subledger",
         "summary_rows": summary_rows, "party_id": party_id, "selected_party": selected_party,
         "detail_rows": detail_rows, "opening": opening, "closing": closing,
         "total_outstanding": sum((r["balance"] for r in summary_rows), ZERO),
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


@router.get("/accounting/ar-subledger", response_class=HTMLResponse)
def ar_subledger(
    request: Request, party_id: int = 0, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    return _subledger(request, db, user, kind="ar", system_key="AR", party_id=party_id, days=days, date_from=date_from, date_to=date_to)


@router.get("/accounting/ap-subledger", response_class=HTMLResponse)
def ap_subledger(
    request: Request, party_id: int = 0, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    return _subledger(request, db, user, kind="ap", system_key="AP", party_id=party_id, days=days, date_from=date_from, date_to=date_to)


# --------------------------------------------------------------------------- #
# Manual Journal Entry — draft/post/reverse workflow. Built last on purpose
# (see the accounting plan): a "fix it by hand" UI is exactly where a real
# posting bug could get hidden instead of caught, so every automatic
# posting path had to be trustworthy first. Two-step (draft, then a
# separate explicit "Post" click) so a mistake doesn't hit the books
# before someone's looked at it a second time — the same approve-gate idea
# as _can_void_sale in pos.py, just without a separate role for it since
# every other accounting screen in this app is already is_staff-gated.
# --------------------------------------------------------------------------- #
@router.get("/accounting/journal-entries", response_class=HTMLResponse)
def journal_entries_list(request: Request, date_from: str = "", date_to: str = "", q: str = "",
                         db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    JE, JL = models.JournalEntry, models.JournalLine
    query = db.query(JE).filter(JE.source_type == "manual")
    # No range = the latest 100, as before; a range shows every entry dated in it.
    custom = bool(_parse_date(date_from) and _parse_date(date_to))
    if custom:
        period_start, period_end, _ = _resolve_period(30, date_from, date_to)
        query = query.filter(JE.txn_date.between(period_start, period_end))
    else:
        period_start = period_end = None
    # Search: every word must appear in the journal #, description, reference,
    # a line's memo or account name; a number also matches a line's amount
    # ("54,879" or "54879.00").
    q = (q or "").strip()
    if q:
        for word in q.split():
            like = f"%{word}%"
            line_hit = (
                db.query(JL.entry_id).join(models.Account, JL.account_id == models.Account.id)
                .filter(or_(JL.memo.ilike(like), models.Account.name.ilike(like), models.Account.code == word))
            )
            conds = [JE.journal_no.ilike(like), JE.description.ilike(like), JE.reference_no.ilike(like), JE.id.in_(line_hit)]
            try:
                amount = Decimal(word.replace(",", "").replace("₱", ""))
                conds.append(JE.id.in_(db.query(JL.entry_id).filter(or_(JL.debit == amount, JL.credit == amount))))
            except (InvalidOperation, ValueError):
                pass
            query = query.filter(or_(*conds))
    entries = query.order_by(JE.id.desc()).limit(None if (custom or q) else 100).all()
    editable_ids = {e.id for e in entries if manual_entry_is_editable(e)}
    return templates.TemplateResponse(
        "accounting/journal_entries.html",
        {"request": request, "app_name": request.app.title, "user": user, "entries": entries,
         "editable_ids": editable_ids, "days": 0, "custom": custom, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "q": q},
    )


# Starting line sets for the "+ New Entry" shortcut linked from elsewhere in
# the app, keyed by the `template` query param — e.g. Collect Payment links
# here (see credits/collect.html) for a customer whose invoice isn't in its
# own picker, pre-shaping the entry as "money received, VAT recognized on
# it" (Dr Cash + Dr Sales Revenue / Cr Accounts Receivable + Cr Output VAT)
# instead of a blank 2-line form. Amounts are deliberately left blank —
# this exists precisely for a transaction the system has no figures for.
#
# Each line is (account, side) or (account, side, note[, flag]). The
# account is a mapping function key, or "code:XXXX" for a plain chart
# account. The note pre-fills the memo so whoever is typing knows what goes
# on that line; "auto" makes that line fill itself with whatever balances the
# entry (e.g. the cash actually paid out), so only the known figures are typed.
# "vatin" marks a bill typed VAT-included in a "Total bill" box above the
# lines — the form splits it into this line (before VAT) and the "vat" line.
JOURNAL_TEMPLATES = {
    "customer_payment": [
        ("SALE_CASH", "debit"), ("SALES_REVENUE", "debit"),
        ("AR", "credit"), ("OUTPUT_VAT", "credit"),
    ],
    # Other income (renting out the mixer, etc.): money in, credited to
    # Rental Income — plus Output VAT only when an SI was issued for it.
    "other_income": [
        ("code:4500", "credit", "Rental income — before VAT if an SI was issued, else the full amount"),
        ("code:2100", "credit", "Output VAT — only if an SI was issued, else leave blank"),
        ("code:1000", "debit", "Cash received (fills itself in) — change to Bank/GCash if paid that way", "auto"),
    ],
    # Payday: gross salaries out, employees' shares held back as payables.
    "payroll": [
        ("code:6200", "debit", "Gross pay — total salaries before deductions"),
        ("code:2300", "credit", "SSS — employees' share deducted"),
        ("code:2310", "credit", "PhilHealth — employees' share deducted"),
        ("code:2320", "credit", "Pag-IBIG — employees' share deducted"),
        ("code:1000", "credit", "Net pay handed out in cash (fills itself in)", "auto"),
    ],
    # Paying SSS / PhilHealth / Pag-IBIG: clear the employees' shares held
    # since payday, and book the employer's share as expense now.
    "gov_remittance": [
        ("code:2300", "debit", "SSS — employees' share (deducted on payday)"),
        ("code:2310", "debit", "PhilHealth — employees' share (deducted on payday)"),
        ("code:2320", "debit", "Pag-IBIG — employees' share (deducted on payday)"),
        ("code:6210", "debit", "SSS — employer's share"),
        ("code:6220", "debit", "PhilHealth — employer's share"),
        ("code:6230", "debit", "Pag-IBIG — employer's share"),
        ("code:1000", "credit", "Total paid in cash (fills itself in)", "auto"),
    ],
    # Monthly phone/internet bills: each provider's bill before VAT on its
    # own account (its own P&L line), the VAT on the bills as Input VAT.
    "communication": [
        ("code:6300", "debit", "PLDT bill — before VAT (leave blank if none this month)", "vatin"),
        ("code:6310", "debit", "Smart bill — before VAT (leave blank if none this month)", "vatin"),
        ("INPUT_VAT", "debit", "VAT shown on the bills (both added together)", "vat"),
        ("code:1000", "credit", "Total paid in cash (fills itself in) — change to Bank/GCash if paid that way", "auto"),
    ],
    # Monthly light and water: the Meralco bill carries VAT (typed VAT-included
    # and split, like the phone bills); the KVAI water bill has none, so it's
    # entered at its full amount.
    "utilities": [
        ("code:6320", "debit", "Meralco (light) bill — before VAT", "vatin"),
        ("code:6330", "debit", "KVAI (water) bill — no VAT, the full amount"),
        ("INPUT_VAT", "debit", "VAT on the Meralco bill", "vat"),
        ("code:1000", "credit", "Total paid in cash (fills itself in) — change to Bank/GCash if paid that way", "auto"),
    ],
}
# Templates a manager (not just admin) may open and save — as a draft only,
# limited to that template's own accounts; the admin checks and Posts it.
# Everything else about Journal Entries stays admin-only.
STAFF_JOURNAL_TEMPLATES = ("payroll", "gov_remittance", "communication", "utilities")
# Templates that open with the amounts of the last posted entry of the same
# kind (payroll and remittances repeat almost unchanged), to be edited where
# this time differs. An entry counts as "the same kind" when it uses only the
# template's accounts and includes the ones named here.
TEMPLATE_PREFILL_FROM_LAST = {"payroll": ("6200", "2300"), "gov_remittance": ("6210",)}
# Templates that always open with one fixed month's bills from Expenses (the
# owner's choice: August 2026 for the PLDT and Smart bills), to be edited.
# PLDT & Smart opens with September (PLDT 3,932.39, the 2 Smart bills); light & water with August.
TEMPLATE_PREFILL_MONTH = {"communication": date(2026, 9, 1), "utilities": date(2026, 8, 1)}


def _last_entry_like(db: Session, template: str, account_ids: set):
    """The newest posted entry that is this template's kind — see
    TEMPLATE_PREFILL_FROM_LAST — or None."""
    needed = TEMPLATE_PREFILL_FROM_LAST.get(template)
    if not needed or not account_ids:
        return None
    needed_ids = {a.id for a in db.query(models.Account).filter(models.Account.code.in_(needed))}
    candidates = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.status == "posted", models.JournalEntry.source_type == "manual",
                models.JournalEntry.id.in_(
                    db.query(models.JournalLine.entry_id).filter(models.JournalLine.account_id.in_(needed_ids))))
        .order_by(models.JournalEntry.txn_date.desc(), models.JournalEntry.id.desc())
        .limit(50)
    )
    for entry in candidates:
        used = {l.account_id for l in entry.lines}
        if needed_ids <= used <= account_ids:
            return entry
    return None


def _template_lines(db: Session, template: str) -> list:
    lines = []
    for function_key, side, *extra in JOURNAL_TEMPLATES.get(template, []):
        if function_key.startswith("code:"):
            account = db.query(models.Account).filter(
                models.Account.code == function_key[5:], models.Account.is_active.is_(True)).first()
            if not account:
                continue  # not set up yet — leave that line out rather than guess an account
        else:
            try:
                account = _resolve_mapping(db, function_key)
            except PostingError:
                continue  # not set up yet — fall back to a blank form instead of a half-filled one
        lines.append({"account_id": account.id, "side": side, "memo": extra[0] if extra else "",
                      "auto": "auto" in extra[1:], "amount": None, "gross": None,
                      "role": next((f for f in extra[1:] if f in ("vatin", "vat")), ""),
                      "label": f"{account.code} {account.name}"})
    return lines


def _prefill_from_last(db: Session, template: str, lines: list):
    """Fills each line (except the self-balancing one) with what the last
    entry of this kind had on that account and side. Returns (label, url)
    naming where the amounts came from, or None."""
    if template in TEMPLATE_PREFILL_MONTH:
        return _prefill_from_expenses(db, lines, TEMPLATE_PREFILL_MONTH[template])
    last = _last_entry_like(db, template, {l["account_id"] for l in lines})
    if not last:
        return None
    for line in lines:
        if line["auto"]:
            continue
        total = sum((Decimal(str(jl.debit if line["side"] == "debit" else jl.credit) or 0)
                     for jl in last.lines if jl.account_id == line["account_id"]), Decimal("0"))
        line["amount"] = total if total > 0 else None
    return (f"{last.journal_no} ({last.txn_date:%b %d, %Y} — {last.description})",
            f"/accounting/journal-entries/{last.id}/view")


def _prefill_from_expenses(db: Session, lines: list, month: date):
    """Each bill account's Expenses in `month` (the first of it) under the
    category linked to that account — its bills before VAT — and the VAT on
    them, so the form opens with that month's figures to correct. A bill with
    nothing in that month (water, first entered in September) uses its latest
    month instead."""
    vat_total, months = Decimal("0"), []
    for line in lines:
        category = db.query(models.ExpenseCategory).filter_by(account_id=line["account_id"]).first()
        if not category or line["side"] != "debit":
            continue
        all_bills = [e for e in db.query(models.Expense).filter_by(category_id=category.id) if e.expense_date]
        if not all_bills:
            continue
        bill_month = month
        if not any(e.expense_date.replace(day=1) == month for e in all_bills):
            bill_month = max(e.expense_date for e in all_bills).replace(day=1)
        bills = [e for e in all_bills if e.expense_date.replace(day=1) == bill_month]
        gross = sum((Decimal(str(e.amount or 0)) for e in bills), Decimal("0"))
        vat = sum((Decimal(str(e.vat_amount or 0)) for e in bills), Decimal("0"))
        line["amount"] = gross - vat
        line["gross"] = gross
        vat_total += vat
        months.append(f"{category.name} {bill_month:%b %Y}")
    if not months:
        return None
    vat_line = next((l for l in lines if l["side"] == "debit" and l["account_id"] not in
                     {c.account_id for c in db.query(models.ExpenseCategory).filter(models.ExpenseCategory.account_id.isnot(None))}), None)
    if vat_line and vat_total:
        vat_line["amount"] = vat_total
    return ("the bills entered under Expenses: " + ", ".join(months), "/expenses")


def _can_use_journal_form(user, template: str) -> bool:
    return is_admin(user) or (is_staff(user) and template in STAFF_JOURNAL_TEMPLATES)


JOURNAL_TEMPLATE_DESCRIPTIONS = {
    "other_income": "Mixer rental — ",
    "payroll": "Salaries for ",
    "gov_remittance": "SSS / PhilHealth / Pag-IBIG payment for ",
    "communication": "PLDT & Smart bills for ",
    "utilities": "Meralco & KVAI bills for ",
}


@router.get("/accounting/journal-entries/new", response_class=HTMLResponse)
def journal_entry_new(request: Request, error: str = "", description: str = "", template: str = "", back: str = "",
                       saved: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _can_use_journal_form(user, template):
        return RedirectResponse("/pos", status_code=302)
    template_lines = _template_lines(db, template)
    prefilled_from = _prefill_from_last(db, template, template_lines)
    accounts = db.query(models.Account).filter(models.Account.is_active.is_(True)).order_by(models.Account.code).all()
    if not is_admin(user):
        # A manager only ever sees the template's own accounts.
        allowed = {l["account_id"] for l in template_lines}
        accounts = [a for a in accounts if a.id in allowed]
    if not description and template in JOURNAL_TEMPLATE_DESCRIPTIONS:
        description = JOURNAL_TEMPLATE_DESCRIPTIONS[template]
    return templates.TemplateResponse(
        "accounting/journal_entry_form.html",
        {"request": request, "app_name": request.app.title, "user": user, "accounts": accounts,
         "today": _today().isoformat(), "error": error, "prefill_description": description,
         "template_lines": template_lines, "je_template": template, "saved": saved, "prefilled_from": prefilled_from,
         "is_admin_user": is_admin(user),
         "back": safe_back_url(back, "/accounting/journal-entries" if is_admin(user) else "/expenses")},
    )


@router.post("/accounting/journal-entries")
def journal_entry_create(
    txn_date: str = Form(""),
    description: str = Form(""),
    reference_no: str = Form(""),
    account_id: list[str] = Form([]),
    side: list[str] = Form([]),
    amount: list[str] = Form([]),
    memo: list[str] = Form([]),
    template: str = Form(""),
    back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _can_use_journal_form(user, template):
        return RedirectResponse("/pos", status_code=302)
    back = safe_back_url(back, "")
    txn_date = _parse_date(txn_date) or _today()
    description = (description or "").strip()
    reference_no = (reference_no or "").strip() or None

    account_ids = account_id
    sides = side
    amounts = amount
    memos = memo

    lines = []
    for account_id, side, amount, memo in zip(account_ids, sides, amounts, memos):
        if not account_id or not amount:
            continue
        amt = _money(amount)
        if amt <= 0:
            continue
        lines.append({"_account_id": int(account_id), "amount": amt, "side": side, "memo": (memo or "").strip() or None})

    # An error re-opens the form with its starting template, description
    # and back link (e.g. to Collect Payment) intact.
    if not description:
        return RedirectResponse(url_with("/accounting/journal-entries/new", error="Description is required.",
                                         template=template, back=back), status_code=302)
    if not is_admin(user):
        # A manager's entry may only use this template's own accounts.
        allowed = {l["account_id"] for l in _template_lines(db, template)}
        if any(l["_account_id"] not in allowed for l in lines):
            return RedirectResponse(url_with("/accounting/journal-entries/new", error="Only this form's own accounts can be used.",
                                             template=template, description=description, back=back), status_code=302)

    try:
        entry = post_journal(
            db, txn_date=txn_date, source_type="manual", source_id=None, description=description,
            lines=lines, reference_no=reference_no, entered_by_id=user.id, status="draft",
        )
    except PostingError as e:
        return RedirectResponse(url_with("/accounting/journal-entries/new", error=str(e), template=template,
                                         description=description, back=back), status_code=302)
    db.commit()
    if not is_admin(user):
        # A manager can't open the Journal Entries list — back to the form with
        # a confirmation. It stays a draft until the admin checks and Posts it.
        return RedirectResponse(url_with("/accounting/journal-entries/new", saved=entry.journal_no,
                                         template=template, back=back), status_code=302)
    return RedirectResponse(f"/accounting/journal-entries?created={entry.journal_no}", status_code=302)


# Where each kind of automatic entry came from — so a ledger line opens the
# record to fix (the Expense, the delivery, the receipt…) instead of a dead
# journal number. source_id means: a sale's id for sale / sale_cogs /
# sale_settlement, a purchase's for purchase / purchase_settlement, a stock
# movement's for cost_variance / stock_correction, else the record named.
_SOURCE_PAGES = {
    "sale": ("Sale", "Sale receipt", "/pos/receipt/{}"),
    "sale_cogs": ("Sale", "Sale receipt", "/pos/receipt/{}"),
    "sale_settlement": ("Sale", "Sale receipt", "/pos/receipt/{}"),
    "customer_credit": ("Customer", "Customer statement", "/credits/{}"),
    "purchase": ("Purchase", "Delivery", "/purchases/{}"),
    "purchase_settlement": ("Purchase", "Delivery", "/purchases/{}"),
    "expense": ("Expense", "Expense", "/expenses/{}/edit"),
    "inventory_adjustment": ("InventoryAdjustment", "Inventory adjustment", "/inventory-adjustments/{}"),
    "stock_count": ("StockCount", "Stock count", "/stock-count/{}"),
}


def je_source_links(entries) -> dict:
    """{entry_id: (label, url)} for the record behind each entry, loaded in
    a few batched queries. A reversal points at whatever its original came
    from; manual and one-off system entries (opening balance, true-ups) get
    nothing — their own journal entry page is the record."""
    entries = [e for e in entries if e is not None]
    if not entries:
        return {}
    db = SessionLocal()
    try:
        originals = {}
        rev_ids = {e.is_reversal_of_id for e in entries if e.source_type == "reversal" and e.is_reversal_of_id}
        if rev_ids:
            originals = {o.id: o for o in db.query(models.JournalEntry).filter(models.JournalEntry.id.in_(rev_ids))}
        target = {e.id: originals.get(e.is_reversal_of_id, e) if e.source_type == "reversal" else e for e in entries}

        wanted = {}
        for t in target.values():
            if t.source_id:
                if t.source_type in _SOURCE_PAGES:
                    wanted.setdefault(_SOURCE_PAGES[t.source_type][0], set()).add(t.source_id)
                elif t.source_type in ("cost_variance", "stock_correction"):
                    wanted.setdefault("StockMovement", set()).add(t.source_id)
        found = {}
        for model_name, ids in wanted.items():
            model = getattr(models, model_name)
            found[model_name] = {r.id: r for r in db.query(model).filter(model.id.in_(ids))}
        product_names = {}
        if found.get("StockMovement"):
            pids = {mv.product_id for mv in found["StockMovement"].values()}
            product_names = dict(db.query(models.Product.id, models.Product.name).filter(models.Product.id.in_(pids)))

        links = {}
        for e in entries:
            t = target[e.id]
            if t.source_type in _SOURCE_PAGES:
                model_name, label, url = _SOURCE_PAGES[t.source_type]
                rec = found.get(model_name, {}).get(t.source_id)
                if rec is not None:
                    ref = getattr(rec, "ref_no", None) or getattr(rec, "invoice_no", None) or getattr(rec, "name", None) or f"#{rec.id}"
                    links[e.id] = (f"{label} {ref}", url.format(rec.id))
            elif t.source_type in ("cost_variance", "stock_correction"):
                mv = found.get("StockMovement", {}).get(t.source_id)
                if mv is not None:
                    links[e.id] = (f"Stock card — {product_names.get(mv.product_id, 'item')}",
                                   f"/products/{mv.product_id}/stock-card")
        return links
    finally:
        db.close()


templates.env.globals["je_source_links"] = je_source_links


@router.get("/accounting/journal-entries/{entry_id:int}/view", response_class=HTMLResponse)
def journal_entry_view(entry_id: int, request: Request, back: str = "",
                       db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    back = safe_back_url(back, "/accounting/journal-entries")
    # Any entry opens here read-only — a reversal ("Reversed by …") or an
    # inventory adjustment's entry links here too. Only a manual one gets
    # Edit/Post/Delete/Reverse (the template and those handlers check).
    entry = db.get(models.JournalEntry, entry_id)
    if not entry:
        return RedirectResponse(back, status_code=302)
    reversal_of = db.get(models.JournalEntry, entry.is_reversal_of_id) if entry.is_reversal_of_id else None
    reversed_by = (
        db.query(models.JournalEntry)
        .filter(models.JournalEntry.is_reversal_of_id == entry.id)
        .first()
    )
    return templates.TemplateResponse(
        "accounting/journal_entry_view.html",
        {"request": request, "app_name": request.app.title, "user": user, "entry": entry,
         "reversal_of": reversal_of, "reversed_by": reversed_by,
         "editable": manual_entry_is_editable(entry), "back": back},
    )


# Post/Delete/Reverse return to the page they were clicked on (`back`: the
# list with its date range, or the entry itself) — minus an old "created"
# notice, so it doesn't show again.
@router.post("/accounting/journal-entries/{entry_id:int}/post")
def journal_entry_post(entry_id: int, back: str = Form(""),
                       db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    entry = db.get(models.JournalEntry, entry_id)
    if entry and entry.source_type == "manual":
        post_draft_entry(db, entry)
        db.commit()
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/journal-entries"), created=None), status_code=302)


@router.post("/accounting/journal-entries/{entry_id:int}/delete")
def journal_entry_delete(entry_id: int, back: str = Form(""),
                         db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    entry = db.get(models.JournalEntry, entry_id)
    if entry and entry.source_type == "manual":
        delete_draft_entry(db, entry)
        db.commit()
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/journal-entries"), created=None), status_code=302)


@router.get("/accounting/journal-entries/{entry_id:int}/edit", response_class=HTMLResponse)
def journal_entry_edit_form(entry_id: int, request: Request, error: str = "", back: str = "",
                             db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    entry = db.get(models.JournalEntry, entry_id)
    if not entry or not manual_entry_is_editable(entry):
        return RedirectResponse(safe_back_url(back, "/accounting/journal-entries"), status_code=302)
    accounts = db.query(models.Account).filter(models.Account.is_active.is_(True)).order_by(models.Account.code).all()
    return templates.TemplateResponse(
        "accounting/journal_entry_form.html",
        {"request": request, "app_name": request.app.title, "user": user, "accounts": accounts,
         "today": _today().isoformat(), "error": error, "entry": entry,
         "back": safe_back_url(back, f"/accounting/journal-entries/{entry.id}/view")},
    )


@router.post("/accounting/journal-entries/{entry_id:int}/edit")
def journal_entry_edit_submit(
    entry_id: int,
    txn_date: str = Form(""),
    description: str = Form(""),
    reference_no: str = Form(""),
    account_id: list[str] = Form([]),
    side: list[str] = Form([]),
    amount: list[str] = Form([]),
    memo: list[str] = Form([]),
    back: str = Form(""),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    entry = db.get(models.JournalEntry, entry_id)
    if not entry or not manual_entry_is_editable(entry):
        return RedirectResponse(safe_back_url(back, "/accounting/journal-entries"), status_code=302)
    back = safe_back_url(back, f"/accounting/journal-entries/{entry_id}/view")

    parsed_date = _parse_date(txn_date) or _today()
    description = (description or "").strip()
    reference_no = (reference_no or "").strip() or None
    if not description:
        return RedirectResponse(url_with(f"/accounting/journal-entries/{entry_id}/edit",
                                         error="Description is required.", back=back), status_code=302)

    lines = []
    for aid, sd, amt, mm in zip(account_id, side, amount, memo):
        if not aid or not amt:
            continue
        lines.append({"_account_id": int(aid), "amount": amt, "side": sd, "memo": (mm or "").strip() or None})

    try:
        update_manual_entry(db, entry, txn_date=parsed_date, description=description, reference_no=reference_no, lines=lines)
    except PostingError as e:
        return RedirectResponse(url_with(f"/accounting/journal-entries/{entry_id}/edit", error=str(e), back=back),
                                status_code=302)
    db.commit()
    return RedirectResponse(url_with(back, created=None), status_code=302)


@router.post("/accounting/journal-entries/{entry_id:int}/reverse")
def journal_entry_reverse(entry_id: int, back: str = Form(""),
                          db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    entry = db.get(models.JournalEntry, entry_id)
    if entry and entry.source_type == "manual" and entry.status == "posted":
        # Dated to the original entry's own txn_date (not today) so the
        # mistake and its reversal always net to zero within the period the
        # entry was actually posted in, instead of leaking into whatever
        # period the reversal happens to be clicked in.
        reverse_journal(db, entry, reason="Manual reversal", entered_by_id=user.id, txn_date=entry.txn_date)
        db.commit()
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/journal-entries"), created=None), status_code=302)


# --------------------------------------------------------------------------- #
# Financial Dashboard — rollup of every other report. Built last on purpose:
# a rollup built before the reports underneath it were trustworthy would
# just have been showing confidently wrong numbers.
# --------------------------------------------------------------------------- #
@router.get("/accounting/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)

    _, total_debit, total_credit = _trial_balance_rows(db, period_end)
    balanced = total_debit == total_credit

    total_assets = _type_balance(db, "asset", period_end)
    total_liabilities = _type_balance(db, "liability", period_end)
    equity_accounts = _type_balance(db, "equity", period_end)
    revenue_to_date = _type_balance(db, "revenue", period_end)
    cost_of_sales_to_date = _type_balance(db, "cost_of_sales", period_end)
    expenses_to_date = _type_balance(db, "expense", period_end)
    net_income_to_date = revenue_to_date - cost_of_sales_to_date - expenses_to_date
    total_equity = equity_accounts + net_income_to_date

    pl_period = _pl_ledger_data(db, period_start, period_end)

    cash_total = ZERO
    for account in _cash_accounts(db):
        cash_total += _account_balance_before(db, account, period_end + timedelta(days=1))

    ar_account = db.query(models.Account).filter(models.Account.system_key == "AR").first()
    ap_account = db.query(models.Account).filter(models.Account.system_key == "AP").first()
    ar_total = _account_balance_before(db, ar_account, period_end + timedelta(days=1)) if ar_account else ZERO
    ap_total = _account_balance_before(db, ap_account, period_end + timedelta(days=1)) if ap_account else ZERO

    output_vat = _vat_period_total(db, "OUTPUT_VAT", period_start, period_end)
    input_vat = _vat_period_total(db, "INPUT_VAT", period_start, period_end)
    vat_payable = output_vat - input_vat

    return templates.TemplateResponse(
        "accounting/dashboard.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "balanced": balanced, "total_debit": total_debit, "total_credit": total_credit,
         "total_assets": total_assets, "total_liabilities": total_liabilities, "total_equity": total_equity,
         "net_income_to_date": net_income_to_date, "pl_period": pl_period,
         "cash_total": cash_total, "ar_total": ar_total, "ap_total": ap_total, "vat_payable": vat_payable,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


# --------------------------------------------------------------------------- #
# Reconciliation: ledger Sales total vs the existing operational Sales report
# --------------------------------------------------------------------------- #
@router.get("/accounting/reconcile-sales", response_class=HTMLResponse)
def reconcile_sales(
    request: Request, days: int = 30, date_from: str = "", date_to: str = "",
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    period_start, period_end, custom = _resolve_period(days, date_from, date_to)

    ledger_total = (
        db.query(func.coalesce(func.sum(models.JournalLine.credit), 0))
        .join(models.JournalEntry, models.JournalLine.entry_id == models.JournalEntry.id)
        .join(models.Account, models.JournalLine.account_id == models.Account.id)
        .filter(
            models.Account.system_key.in_(("SALES_REVENUE", "OUTPUT_VAT")),
            models.JournalEntry.txn_date.between(period_start, period_end),
            models.JournalEntry.status == "posted",
            ~((models.JournalEntry.source_type == "sale") & models.JournalEntry.source_id.in_(
                db.query(models.Sale.id).filter(models.Sale.txn_type.in_(("refund", "exchange"))))),
        )
        .scalar()
    )
    ledger_total = Decimal(str(ledger_total or 0))

    # Scoped to plain "sale" transactions only — Phase 1 doesn't post
    # refunds/exchanges, so comparing against the broader P&L revenue figure
    # (which nets those in) would show a mismatch that isn't actually a bug.
    report_total = (
        db.query(func.coalesce(func.sum(models.Sale.total), 0))
        .filter(
            models.Sale.txn_type == "sale", models.Sale.is_voided.is_(False),
            _local_date(models.Sale.created_at).between(period_start, period_end),
        )
        .scalar()
    )
    report_total = Decimal(str(report_total or 0))

    unposted = []
    if ledger_total != report_total:
        sales = (
            db.query(models.Sale)
            .filter(models.Sale.txn_type == "sale", models.Sale.is_voided.is_(False),
                    _local_date(models.Sale.created_at).between(period_start, period_end))
            .all()
        )
        posted_ids = {
            sid for (sid,) in db.query(models.JournalEntry.source_id)
            .filter(models.JournalEntry.source_type == "sale", models.JournalEntry.status == "posted",
                    models.JournalEntry.source_id.in_([s.id for s in sales]))
            .all()
        }
        unposted = [s for s in sales if s.id not in posted_ids]

    # Cost of sales: what the ledger holds vs what the sales' own lines say.
    try:
        missing_all = sales_missing_cogs(db)
        cogs_error = ""
    except PostingError as e:
        missing_all, cogs_error = [], str(e)
    missing_period = [
        m for m in missing_all
        if m[0].created_at and period_start <= m[0].created_at.astimezone(MANILA).date() <= period_end
    ]
    missing_total = sum((should - have for _, have, should in missing_all), ZERO)

    from .inventory_adjustments import unbooked_stock_movements
    unbooked = unbooked_stock_movements(db)
    unbooked_total = sum((Decimal(str(m.value)) for m in unbooked), ZERO)

    # Inventory on the ledger vs on the shelf (stock x current cost), today.
    # Every item, archived ones included — the ledger holds their value too.
    from . import stock_books
    try:
        ledger_inventory = stock_books.ledger_inventory(db)
    except PostingError:
        ledger_inventory = ZERO
    stock_value = stock_books.shelf_value(db)

    return templates.TemplateResponse(
        "accounting/reconcile_sales.html",
        {"request": request, "app_name": request.app.title, "user": user,
         "ledger_total": ledger_total, "report_total": report_total,
         "diff": ledger_total - report_total, "unposted": unposted,
         "missing_all": missing_all, "missing_period": missing_period, "missing_total": missing_total,
         "cogs_error": cogs_error, "cogs_msg": request.query_params.get("cogs_msg", ""),
         "ledger_inventory": ledger_inventory, "stock_value": stock_value,
         "unbooked_count": len(unbooked), "unbooked_total": unbooked_total,
         "days": days, "date_from": date_from, "date_to": date_to,
         "period_start": period_start, "period_end": period_end, "custom": custom},
    )


@router.post("/accounting/reconcile-sales/true-up")
def reconcile_true_up(request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Book whatever is left between the ledger's Inventory and stock on
    hand x cost to INV_TRUE_UP (Inventory Corrections by default)."""
    from . import stock_books
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    try:
        entry, diff = stock_books.post_true_up(db, entered_by_id=user.id)
    except PostingError as e:
        db.rollback()
        return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"),
                                         cogs_msg="Could not post: " + str(e)), status_code=302)
    if entry:
        audit.record(db, user=user, request=request, action="create", entity_type="journal_entry",
                     entity_id=entry.id, entity_label=entry.journal_no,
                     summary=f"Inventory true-up {entry.journal_no}: ₱{diff:,.2f}")
    db.commit()
    msg = f"Posted {entry.journal_no}: inventory trued up by ₱{diff:,.2f}." if entry else "Already in step — nothing to post."
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"), cogs_msg=msg), status_code=302)


@router.post("/accounting/reconcile-sales/post-stock")
def reconcile_post_unbooked_stock(request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Catch-up for stock count / bulk import movements whose posting failed."""
    from .inventory_adjustments import book_unbooked_stock_movements
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    try:
        entries = book_unbooked_stock_movements(db, entered_by_id=user.id)
    except PostingError as e:
        db.rollback()
        return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"),
                                         cogs_msg="Could not post: " + str(e)), status_code=302)
    audit.record(db, user=user, request=request, action="create", entity_type="journal_entry",
                 summary=f"Booked unposted stock counts / imports: {len(entries)} entr(ies)")
    db.commit()
    msg = f"Booked {len(entries)} stock count / import entr{'y' if len(entries) == 1 else 'ies'}."
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"), cogs_msg=msg), status_code=302)


@router.post("/accounting/reconcile-sales/post-cogs")
def reconcile_post_missing_cogs(request: Request, back: str = Form(""), db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Catch-up for sales posted before COGS went inline (and any other
    mismatch): one "sale_cogs" entry per sale, dated the sale's own date,
    for exactly the difference. Safe to run again — a sale already right
    is skipped."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_admin(user):
        return RedirectResponse("/pos", status_code=302)
    try:
        missing = sales_missing_cogs(db)
        total = ZERO
        for sale, have, should in missing:
            sync_sale_cogs(db, sale, booked=have, entered_by_id=user.id)
            total += should - have
    except PostingError as e:
        db.rollback()
        return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"),
                                         cogs_msg="Could not post: " + str(e)), status_code=302)
    audit.record(
        db, user=user, request=request, action="create", entity_type="journal_entry",
        summary=f"Posted missing cost of sales for {len(missing)} sale(s), net ₱{total:,.2f}",
    )
    db.commit()
    msg = f"Posted cost of sales for {len(missing)} sale(s), net ₱{total:,.2f}."
    return RedirectResponse(url_with(safe_back_url(back, "/accounting/reconcile-sales"), cogs_msg=msg), status_code=302)
