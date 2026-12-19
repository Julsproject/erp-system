"""Count by shelf — one stock count split into a form per shelf.

The whole store is counted in one go: a manager starts a count by shelf, which
opens one form per shelf, and assigns each form to the person who'll count it
(a Counter helper account, or anyone on staff). Each person counts only their
shelf on the phone (/scan, Count tab) or on a printed sheet that a manager
types in afterwards.

How the numbers fit together:
  * A form's entry is "how many of this item are on THIS shelf".
  * An item kept in two places (sacks in the warehouse, a few on display) is
    counted on both forms, and its count line is the SUM of its entries —
    only that total is compared with the system. sync_line keeps the line in
    step after every save, so the rest of Stock Count (Complete, Counted
    Items, the effective date) works on it unchanged.
  * "Not here" saves 0 for an item the system has on a shelf that isn't
    there; an item nobody counted anywhere stays out of the count, and its
    stock isn't touched.

Who sees what:
  * counters and cashiers count blind — never the system qty or the
    short/over — and only the forms assigned to them;
  * managers/admins see everything, run the board, review (Recount sends an
    item back to its shelf forms, Accept marks its short/over as checked),
    and finish the count once every form is done.
"""
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import audit, models
from .database import get_db
from .deps import can_count, get_current_user, is_admin, is_counter, is_staff, safe_back_url, url_with
from .pos import MANILA
from .products import ADJUSTMENT_REASONS
from .scanner import _ladder, stock_text
from .search_utils import multi_word_ilike
from .templating import peso, qty, templates

router = APIRouter()

REVIEW_PAGE_SIZE = 100
REVIEW_VIEWS = {
    "variance": "Short / over",
    "recount": "Sent back for recount",
    "accepted": "Accepted",
    "matches": "Matches",
    "uncounted": "Not counted anywhere",
}


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def open_shelf_count(db: Session):
    return (
        db.query(models.StockCount)
        .filter(models.StockCount.status == "open", models.StockCount.by_shelf.is_(True))
        .first()
    )


def who(u) -> str:
    return (u.full_name or u.username) if u else ""


def _countable(db: Session):
    return db.query(models.Product).filter(models.Product.is_active.is_(True), models.Product.is_service.is_(False))


def _shelf_filter(q, shelf_id):
    return q.filter(models.Product.shelf_id == shelf_id) if shelf_id else q.filter(models.Product.shelf_id.is_(None))


def _unit(p) -> str:
    return p.unit_type.name if p and p.unit_type else "unit"


def _num(v) -> str:
    """A quantity for an input box: no trailing zeros."""
    d = Decimal(str(v or 0)).normalize()
    return format(d, "f")


def _variance(line):
    return Decimal(str(line.counted_qty or 0)) - Decimal(str(line.system_qty or 0))


def _variance_text(p, var: Decimal) -> str:
    if var == 0:
        return "matches"
    return f"{qty(abs(var))} {_unit(p)} {'short' if var < 0 else 'over'}"


def _kind(var: Decimal) -> str:
    return "ok" if var == 0 else ("short" if var < 0 else "over")


def _entry_units(entry) -> dict:
    try:
        return json.loads(entry.unit_breakdown) if entry and entry.unit_breakdown else {}
    except (ValueError, TypeError):
        return {}


def parse_count(p: models.Product, data: dict):
    """(total in base units, breakdown JSON or None, error). `units` is a
    per-unit count ({"bag": "12", "Kg": "6.5"}); `counted_qty` a plain total."""
    units = data.get("units")
    if isinstance(units, dict):
        factors = {name: f for name, f in _ladder(p)}
        total, breakdown = Decimal("0"), {}
        for name, raw in units.items():
            if name not in factors:
                continue
            raw = str(raw if raw is not None else "").strip().replace(",", "")
            if raw == "":
                continue
            try:
                n = Decimal(raw)
            except InvalidOperation:
                return None, None, "Use numbers only."
            if n < 0:
                return None, None, f"{name} can't be negative."
            breakdown[name] = raw
            total += n * factors[name]
        if not breakdown:
            return None, None, "Enter the quantity you counted (0 if there are none)."
        return total, json.dumps(breakdown), None
    raw = str(data.get("counted_qty", "")).strip().replace(",", "")
    if raw == "":
        return None, None, "Enter the quantity you counted (0 if there are none)."
    try:
        n = Decimal(raw)
    except InvalidOperation:
        return None, None, "Use numbers only."
    if n < 0:
        return None, None, "The quantity can't be negative."
    return n, None, None


def sync_line(db: Session, count: models.StockCount, p: models.Product):
    """Make the item's count line the sum of its entries on every form. The
    line (and its system snapshot) is created by the item's first entry and
    dropped when its last entry is removed. A changed count clears any
    review mark — it has to be looked at again."""
    db.flush()
    entries = (
        db.query(models.StockCountEntry)
        .filter(models.StockCountEntry.stock_count_id == count.id, models.StockCountEntry.product_id == p.id)
        .all()
    )
    line = (
        db.query(models.StockCountLine)
        .filter(models.StockCountLine.stock_count_id == count.id, models.StockCountLine.product_id == p.id)
        .first()
    )
    if not entries:
        if line:
            db.delete(line)
        return None
    total = sum((Decimal(str(e.counted_qty or 0)) for e in entries), Decimal("0"))
    if not line:
        line = models.StockCountLine(
            stock_count_id=count.id, product_id=p.id, product_name=p.name,
            system_qty=Decimal(str(p.total_qty or 0)), counted_qty=total,
        )
        db.add(line)
    line.counted_qty = total
    line.unit_breakdown = None
    line.review_status = None
    line.reviewed_by = None
    line.reviewed_at = None
    return line


def save_entry(db, count, form, p, total, breakdown, user):
    entry = (
        db.query(models.StockCountEntry)
        .filter(models.StockCountEntry.form_id == form.id, models.StockCountEntry.product_id == p.id)
        .first()
    )
    if not entry:
        entry = models.StockCountEntry(stock_count_id=count.id, form_id=form.id, product_id=p.id)
        db.add(entry)
    entry.counted_qty = total
    entry.unit_breakdown = breakdown
    entry.counted_by = user.id
    entry.counted_at = func.now()
    line = sync_line(db, count, p)
    return entry, line


def board_rows(db: Session, count: models.StockCount) -> list[dict]:
    """Progress for every form of the count — what the board and the phone's
    form list show."""
    forms = list(count.forms)
    # Every countable item's usual shelf.
    shelf_of = dict(db.query(models.Product.id, models.Product.shelf_id)
                    .filter(models.Product.is_active.is_(True), models.Product.is_service.is_(False)).all())
    on_shelf: dict = {}
    for pid, sid in shelf_of.items():
        on_shelf.setdefault(sid, set()).add(pid)
    entries = (
        db.query(models.StockCountEntry.form_id, models.StockCountEntry.product_id)
        .filter(models.StockCountEntry.stock_count_id == count.id).all()
    )
    shelf_by_form = {f.id: f.shelf_id for f in forms}
    per_form: dict = {}
    counted_on_shelf: dict = {}
    for fid, pid in entries:
        per_form.setdefault(fid, set()).add(pid)
        counted_on_shelf.setdefault(shelf_by_form.get(fid), set()).add(pid)
    lines = {l.product_id: l for l in db.query(models.StockCountLine)
             .filter(models.StockCountLine.stock_count_id == count.id).all()}
    rows = []
    for f in forms:
        mine = per_form.get(f.id, set())
        shelf_items = on_shelf.get(f.shelf_id, set())
        left = len(shelf_items - counted_on_shelf.get(f.shelf_id, set()))
        short = over = recount = 0
        for pid in mine:
            line = lines.get(pid)
            if not line:
                continue
            v = _variance(line)
            short += v < 0
            over += v > 0
            recount += line.review_status == "recount"
        rows.append({
            "form": f, "id": f.id, "label": f.label, "status": f.status,
            "assigned_id": f.assigned_user_id, "assigned": who(f.assigned_user),
            "counted": len(mine), "shelf_items": len(shelf_items), "left": left,
            "short": short, "over": over, "recount": recount,
            "pct": 100 if not shelf_items else round(100 * (len(shelf_items) - left) / len(shelf_items)),
        })
    return rows


def _shelf_name(shelf_id, shelves) -> str:
    return shelves.get(shelf_id, "No shelf")


def _counters(db: Session):
    return (
        db.query(models.User)
        .filter(models.User.is_active.is_(True), models.User.role.in_(("admin", "manager", "cashier", "counter")))
        .order_by(models.User.role != "counter", models.User.full_name, models.User.username)
        .all()
    )


def _get_open(db, count_id):
    count = db.get(models.StockCount, count_id)
    if not count or not count.by_shelf:
        return None
    return count


# ---------------------------------------------------------------------------
# Computer: start, board, assign, forms, print
# ---------------------------------------------------------------------------

@router.post("/stock-count/start-by-shelf")
def count_start_by_shelf(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    existing = db.query(models.StockCount).filter(models.StockCount.status == "open").first()
    if existing:
        if existing.by_shelf:
            return RedirectResponse(f"/stock-count/{existing.id}/board", status_code=302)
        return RedirectResponse("/stock-count?start_error=open", status_code=302)
    count = models.StockCount(status="open", created_by=user.id, count_date=datetime.now(MANILA).date(), by_shelf=True)
    db.add(count)
    db.flush()
    count.ref_no = f"SC-{count.id:06d}"
    # One form per shelf that has something on it, plus one for items with no
    # shelf if there are any. Empty shelves can be added from the board.
    used = {sid for (sid,) in _countable(db).with_entities(models.Product.shelf_id).distinct().all()}
    shelves = db.query(models.Shelf).order_by(models.Shelf.name).all()
    made = 0
    for s in shelves:
        if s.id in used:
            db.add(models.StockCountForm(stock_count_id=count.id, shelf_id=s.id, part=1))
            made += 1
    if None in used:
        db.add(models.StockCountForm(stock_count_id=count.id, shelf_id=None, part=1))
        made += 1
    db.flush()
    audit.record(db, user=user, request=request, action="create", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no,
                 summary=f"Started count by shelf {count.ref_no} ({made} shelf forms)")
    db.commit()
    return RedirectResponse(f"/stock-count/{count.id}/board", status_code=302)


@router.get("/stock-count/{count_id:int}/board", response_class=HTMLResponse)
def count_board(count_id: int, request: Request, msg: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count:
        return RedirectResponse("/stock-count", status_code=302)
    if count.status != "open":
        return RedirectResponse(f"/stock-count/{count.id}", status_code=302)
    rows = board_rows(db, count)
    total_items = _countable(db).count()
    counted_items = db.query(models.StockCountLine).filter(models.StockCountLine.stock_count_id == count.id).count()
    done = sum(r["status"] == "done" for r in rows)
    started = sum(r["status"] != "done" and r["counted"] > 0 for r in rows)
    shelves = db.query(models.Shelf).order_by(models.Shelf.name).all()
    return templates.TemplateResponse("stock_count/board.html", {
        "request": request, "app_name": request.app.title, "user": user,
        "count": count, "rows": rows, "counters": _counters(db), "shelves": shelves,
        "total_items": total_items, "counted_items": counted_items,
        "done": done, "started": started, "not_started": len(rows) - done - started,
        "short": sum(r["short"] for r in rows), "over": sum(r["over"] for r in rows),
        "recount": sum(r["recount"] for r in rows),
        "today_iso": datetime.now(MANILA).date().isoformat(), "msg": msg, "is_admin": is_admin(user),
    })


def _board(count, msg=""):
    return RedirectResponse(url_with(f"/stock-count/{count.id}/board", msg=msg), status_code=302)


def _staff_form(db, user, count_id, form_id):
    """(count, form) for a board action — open count by shelf, staff only."""
    if not user or not is_staff(user):
        return None, None
    count = _get_open(db, count_id)
    if not count or count.status != "open":
        return None, None
    form = db.get(models.StockCountForm, form_id)
    if not form or form.stock_count_id != count.id:
        return count, None
    return count, form


@router.post("/stock-count/{count_id:int}/forms/{form_id:int}/assign")
def form_assign(count_id: int, form_id: int, request: Request, user_id: int = Form(0),
                db: Session = Depends(get_db), user=Depends(get_current_user)):
    count, form = _staff_form(db, user, count_id, form_id)
    if not form:
        return RedirectResponse(f"/stock-count/{count_id}/board" if count else "/stock-count", status_code=302)
    target = db.get(models.User, user_id) if user_id else None
    if target and (not target.is_active or not can_count(target)):
        return _board(count, "That account can't count.")
    before = who(form.assigned_user) or "nobody"
    form.assigned_user_id = target.id if target else None
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no,
                 summary=f"{count.ref_no}: {form.label} assigned to {who(target) or 'nobody'}",
                 changes={"counter": [before, who(target) or "nobody"]})
    db.commit()
    return _board(count)


@router.post("/stock-count/{count_id:int}/forms/add")
def form_add(count_id: int, request: Request, shelf_id: str = Form(""),
             db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Another form for a shelf — a second person on a big shelf (part 2),
    or a shelf that had nothing on it when the count started."""
    if not user or not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count or count.status != "open":
        return RedirectResponse("/stock-count", status_code=302)
    sid = int(shelf_id) if shelf_id.strip().isdigit() and int(shelf_id) > 0 else None
    if shelf_id.strip() == "":
        return _board(count, "Pick a shelf.")
    if sid and not db.get(models.Shelf, sid):
        return _board(count, "That shelf doesn't exist anymore.")
    parts = [f.part for f in count.forms if f.shelf_id == sid]
    form = models.StockCountForm(stock_count_id=count.id, shelf_id=sid, part=(max(parts) + 1) if parts else 1)
    db.add(form)
    db.flush()
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no, summary=f"{count.ref_no}: added form {form.label}")
    db.commit()
    return _board(count, f"Added {form.label}.")


@router.post("/stock-count/{count_id:int}/forms/{form_id:int}/delete")
def form_delete(count_id: int, form_id: int, request: Request,
                db: Session = Depends(get_db), user=Depends(get_current_user)):
    count, form = _staff_form(db, user, count_id, form_id)
    if not form:
        return RedirectResponse(f"/stock-count/{count_id}/board" if count else "/stock-count", status_code=302)
    if form.entries:
        return _board(count, f"{form.label} already has counts on it — it can't be removed.")
    label = form.label
    db.delete(form)
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no, summary=f"{count.ref_no}: removed form {label}")
    db.commit()
    return _board(count, f"Removed {label}.")


def _set_done(db, count, form, done: bool, user, request):
    form.status = "done" if done else "open"
    form.done_at = func.now() if done else None
    form.done_by = user.id if done else None
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no,
                 summary=f"{count.ref_no}: {form.label} {'marked done' if done else 'reopened'}")


@router.post("/stock-count/{count_id:int}/forms/{form_id:int}/done")
def form_done_board(count_id: int, form_id: int, request: Request, done: int = Form(1), back: str = Form(""),
                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    count, form = _staff_form(db, user, count_id, form_id)
    if not form:
        return RedirectResponse(f"/stock-count/{count_id}/board" if count else "/stock-count", status_code=302)
    _set_done(db, count, form, bool(done), user, request)
    db.commit()
    return RedirectResponse(safe_back_url(back, f"/stock-count/{count.id}/board"), status_code=302)


@router.get("/stock-count/{count_id:int}/forms/{form_id:int}", response_class=HTMLResponse)
def form_page(count_id: int, form_id: int, request: Request, add: int = 0,
              db: Session = Depends(get_db), user=Depends(get_current_user)):
    """One shelf form on the computer — for typing in a paper sheet, or
    checking what was counted on that shelf. `add` puts an item that isn't
    on this shelf's list at the top, ready to be counted here."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    count, form = _staff_form(db, user, count_id, form_id)
    if not form:
        return RedirectResponse(f"/stock-count/{count_id}/board" if count else "/stock-count", status_code=302)
    items = _shelf_filter(_countable(db), form.shelf_id).order_by(models.Product.name).all()
    mine = {e.product_id: e for e in form.entries}
    extra = [e.product for e in form.entries if e.product and e.product.shelf_id != form.shelf_id]
    extra.sort(key=lambda p: p.name)
    added = db.get(models.Product, add) if add else None
    if added and (not added.is_active or added.is_service or added.id in {p.id for p in items + extra}):
        added = None
    if added:
        extra.insert(0, added)
    all_ids = [p.id for p in items] + [p.id for p in extra]
    others: dict = {}
    if all_ids:
        rows = (
            db.query(models.StockCountEntry)
            .filter(models.StockCountEntry.stock_count_id == count.id,
                    models.StockCountEntry.product_id.in_(all_ids),
                    models.StockCountEntry.form_id != form.id).all()
        )
        for e in rows:
            others.setdefault(e.product_id, []).append(e)
    lines = {l.product_id: l for l in db.query(models.StockCountLine)
             .filter(models.StockCountLine.stock_count_id == count.id,
                     models.StockCountLine.product_id.in_(all_ids or [0])).all()}

    def row(p, extra_item=False):
        e = mine.get(p.id)
        ladder = _ladder(p)
        units = [{"name": n, "factor": float(f)} for n, f in ladder] if len(ladder) > 1 else []
        had = _entry_units(e)
        line = lines.get(p.id)
        var = _variance(line) if line else None
        return {
            "p": p, "extra": extra_item, "added": bool(added and p.id == added.id),
            "unit": _unit(p), "units": units,
            "value": (_num(e.counted_qty) if e and not had else ""), "had": had, "has_entry": bool(e),
            "who": who(e.counter) if e else "",
            "others": [{"where": o.form.label, "who": who(o.counter), "text": stock_text(p, o.counted_qty)}
                       for o in others.get(p.id, [])],
            "system_text": stock_text(p, line.system_qty if line else p.total_qty),
            "var_text": _variance_text(p, var) if var is not None else "",
            "var_kind": _kind(var) if var is not None else "",
            "review": line.review_status if line else None,
        }

    return templates.TemplateResponse("stock_count/form.html", {
        "request": request, "app_name": request.app.title, "user": user,
        "count": count, "form": form,
        # An item just added goes first, so it's in view.
        "rows": ([row(extra[0], True)] if added else [])
                + [row(p) for p in items] + [row(p, True) for p in extra[1 if added else 0:]],
        "counted": len(mine),
    })


@router.get("/stock-count/{count_id:int}/forms/{form_id:int}/print", response_class=HTMLResponse)
def form_print(count_id: int, form_id: int, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A paper count sheet for one shelf — blind (no system quantities)."""
    if not user:
        return RedirectResponse("/login", status_code=302)
    count, form = _staff_form(db, user, count_id, form_id)
    if not form:
        return RedirectResponse(f"/stock-count/{count_id}/board" if count else "/stock-count", status_code=302)
    items = _shelf_filter(_countable(db), form.shelf_id).order_by(models.Product.name).all()
    rows = [{"p": p, "units": [n for n, _ in _ladder(p)]} for p in items]
    return templates.TemplateResponse("stock_count/form_print.html", {
        "request": request, "app_name": request.app.title, "count": count, "form": form, "rows": rows,
    })


# ---------------------------------------------------------------------------
# Computer: review and finish
# ---------------------------------------------------------------------------

@router.get("/stock-count/{count_id:int}/review", response_class=HTMLResponse)
def count_review(count_id: int, request: Request, view: str = "variance", form_id: int = 0, page: int = 1,
                 db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count:
        return RedirectResponse("/stock-count", status_code=302)
    if count.status != "open":
        return RedirectResponse(f"/stock-count/{count.id}", status_code=302)
    view = view if view in REVIEW_VIEWS else "variance"
    admin = is_admin(user)
    forms = list(count.forms)
    form_label = {f.id: f.label for f in forms}

    lines = (db.query(models.StockCountLine)
             .filter(models.StockCountLine.stock_count_id == count.id).all())
    entries: dict = {}
    for e in db.query(models.StockCountEntry).filter(models.StockCountEntry.stock_count_id == count.id).all():
        entries.setdefault(e.product_id, []).append(e)

    tallies = {k: 0 for k in REVIEW_VIEWS}
    picked = []
    for l in lines:
        v = _variance(l)
        bucket = ("recount" if l.review_status == "recount" else
                  "accepted" if l.review_status == "accepted" and v != 0 else
                  "matches" if v == 0 else "variance")
        tallies[bucket] += 1
        if bucket != view:
            continue
        if form_id and not any(e.form_id == form_id for e in entries.get(l.product_id, [])):
            continue
        picked.append((l, v))

    counted_ids = {l.product_id for l in lines}
    uncounted_q = _countable(db).filter(~models.Product.id.in_(counted_ids or [0]))
    tallies["uncounted"] = uncounted_q.count()

    if view == "uncounted":
        q = uncounted_q
        if form_id:
            f = db.get(models.StockCountForm, form_id)
            q = _shelf_filter(q, f.shelf_id) if f else q
        total = q.count()
        pages = max((total + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE, 1)
        page = min(max(page, 1), pages)
        prods = q.order_by(models.Product.shelf_id, models.Product.name).offset((page - 1) * REVIEW_PAGE_SIZE).limit(REVIEW_PAGE_SIZE).all()
        rows = [{"p": p, "shelf": p.shelf.name if p.shelf else "No shelf", "system_text": stock_text(p),
                 "home_form": next((f.id for f in forms if f.shelf_id == p.shelf_id), None)} for p in prods]
    else:
        # Biggest peso difference first — what's worth a recount.
        picked.sort(key=lambda lv: abs(lv[1] * Decimal(str(lv[0].product.cost_price or 0) if lv[0].product else 0)), reverse=True)
        total = len(picked)
        pages = max((total + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE, 1)
        page = min(max(page, 1), pages)
        rows = []
        for l, v in picked[(page - 1) * REVIEW_PAGE_SIZE: page * REVIEW_PAGE_SIZE]:
            p = l.product
            rows.append({
                "line": l, "p": p,
                "parts": [{"where": form_label.get(e.form_id, "?"), "who": who(e.counter),
                           "text": stock_text(p, e.counted_qty)} for e in entries.get(l.product_id, [])],
                "counted_text": stock_text(p, l.counted_qty), "system_text": stock_text(p, l.system_qty),
                "var_text": _variance_text(p, v), "var_kind": _kind(v),
                "value": peso(v * Decimal(str(p.cost_price or 0))) if admin and p else None,
                "reviewer": who(l.reviewer),
            })

    rows_b = board_rows(db, count)
    not_done = [r for r in rows_b if r["status"] != "done"]
    return templates.TemplateResponse("stock_count/review.html", {
        "request": request, "app_name": request.app.title, "user": user, "count": count,
        "view": view, "views": REVIEW_VIEWS, "tallies": tallies, "rows": rows,
        "forms": forms, "form_id": form_id, "page": page, "pages": pages, "total": total,
        "not_done": not_done, "forms_total": len(rows_b),
        "can_finish": not not_done and tallies["recount"] == 0,
        "adjustment_reasons": ADJUSTMENT_REASONS, "is_admin": admin,
    })


@router.post("/stock-count/{count_id:int}/review/{line_id:int}")
def count_review_mark(count_id: int, line_id: int, request: Request, action: str = Form(""), back: str = Form(""),
                      db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Recount: send the item back to every shelf form it was counted on (and
    reopen those forms). Accept: its short/over was checked and stands.
    Clear: undo either."""
    if not user or not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count or count.status != "open":
        return RedirectResponse("/stock-count", status_code=302)
    line = db.get(models.StockCountLine, line_id)
    dest = safe_back_url(back, f"/stock-count/{count.id}/review")
    if not line or line.stock_count_id != count.id or action not in ("recount", "accept", "clear"):
        return RedirectResponse(dest, status_code=302)
    line.review_status = {"recount": "recount", "accept": "accepted", "clear": None}[action]
    line.reviewed_by = user.id if action != "clear" else None
    line.reviewed_at = func.now() if action != "clear" else None
    if action == "recount":
        forms = (db.query(models.StockCountForm)
                 .join(models.StockCountEntry, models.StockCountEntry.form_id == models.StockCountForm.id)
                 .filter(models.StockCountEntry.stock_count_id == count.id,
                         models.StockCountEntry.product_id == line.product_id).all())
        for f in forms:
            if f.status == "done":
                f.status, f.done_at, f.done_by = "open", None, None
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no,
                 summary=f"{count.ref_no}: {line.product_name} — "
                         + {"recount": "sent back for a recount", "accept": "short/over accepted",
                            "clear": "review mark cleared"}[action])
    db.commit()
    return RedirectResponse(dest, status_code=302)


@router.post("/stock-count/{count_id:int}/review/zero/{product_id:int}")
def count_review_zero(count_id: int, product_id: int, request: Request, back: str = Form(""),
                      db: Session = Depends(get_db), user=Depends(get_current_user)):
    """An item nobody counted that really isn't anywhere: count it as 0 on
    its usual shelf's form, so finishing sets its stock to 0."""
    if not user or not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count or count.status != "open":
        return RedirectResponse("/stock-count", status_code=302)
    dest = safe_back_url(back, f"/stock-count/{count.id}/review?view=uncounted")
    p = db.get(models.Product, product_id)
    if not p or not p.is_active or p.is_service:
        return RedirectResponse(dest, status_code=302)
    form = next((f for f in count.forms if f.shelf_id == p.shelf_id), None)
    if not form:
        form = models.StockCountForm(stock_count_id=count.id, shelf_id=p.shelf_id, part=1, status="done",
                                     done_at=func.now(), done_by=user.id)
        db.add(form)
        db.flush()
    save_entry(db, count, form, p, Decimal("0"), None, user)
    audit.record(db, user=user, request=request, action="update", entity_type="stock_count",
                 entity_id=count.id, entity_label=count.ref_no,
                 summary=f"{count.ref_no}: {p.name} counted as 0 on {form.label} (not found anywhere)")
    db.commit()
    return RedirectResponse(dest, status_code=302)


@router.post("/stock-count/{count_id:int}/finish")
def count_finish(count_id: int, request: Request, reason: str = Form("count_correction"),
                 db: Session = Depends(get_db), user=Depends(get_current_user)):
    from .stock_count import complete_count
    if not user or not is_staff(user):
        return RedirectResponse("/stock-count", status_code=302)
    count = _get_open(db, count_id)
    if not count or count.status != "open":
        return RedirectResponse("/stock-count", status_code=302)
    if any(f.status != "done" for f in count.forms):
        return RedirectResponse(f"/stock-count/{count.id}/review", status_code=302)
    pending = (db.query(models.StockCountLine)
               .filter(models.StockCountLine.stock_count_id == count.id,
                       models.StockCountLine.review_status == "recount").count())
    if pending:
        return RedirectResponse(f"/stock-count/{count.id}/review?view=recount", status_code=302)
    complete_count(db, count, reason, user, request)
    return RedirectResponse(f"/stock-count/{count.id}", status_code=302)


# ---------------------------------------------------------------------------
# Phone (/scan, Count tab). Under /scan so a Counter account can reach it.
# ---------------------------------------------------------------------------

def _err(msg, status=400):
    return JSONResponse({"ok": False, "error": msg}, status_code=status)


def _phone_form(db, user, form_id, write=False):
    """(form, error response) — the form if this person may open it."""
    if not user:
        return None, _err("Please sign in again.", 401)
    if not can_count(user):
        return None, _err("You don't have access to counting.", 403)
    form = db.get(models.StockCountForm, form_id)
    if not form or form.stock_count.status != "open":
        return None, _err("This count is closed.")
    if not is_staff(user) and form.assigned_user_id != user.id:
        return None, _err("This shelf form isn't assigned to you.", 403)
    if write and form.status == "done" and not is_staff(user):
        return None, _err(f"{form.label} is marked done. Ask a manager to reopen it if you need to change something.")
    return form, None


def _count_info(count):
    d = count.count_date
    today = datetime.now(MANILA).date()
    return {"id": count.id, "ref": count.ref_no, "date_label": f"{d:%b} {d.day}, {d.year}" if d else "",
            "is_today": bool(d and d == today)}


def _phone_row(r, staff):
    out = {k: r[k] for k in ("id", "label", "status", "assigned", "counted", "shelf_items", "left", "recount", "pct")}
    if staff:
        out["short"], out["over"] = r["short"], r["over"]
    return out


@router.get("/scan/forms")
def phone_forms(db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return _err("Please sign in again.", 401)
    if not can_count(user):
        return _err("You don't have access to counting.", 403)
    count = open_shelf_count(db)
    if not count:
        return {"ok": True, "count": None}
    staff = is_staff(user)
    rows = board_rows(db, count)
    return {
        "ok": True, "count": _count_info(count), "staff": staff,
        "mine": [_phone_row(r, staff) for r in rows if r["assigned_id"] == user.id],
        "all": [_phone_row(r, staff) for r in rows] if staff else [],
    }


def _entry_payload(p, e):
    return {"qty": float(e.counted_qty or 0), "text": stock_text(p, e.counted_qty), "units": _entry_units(e),
            "plain": _num(e.counted_qty)}


@router.get("/scan/forms/{form_id:int}")
def phone_form(form_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    form, err = _phone_form(db, user, form_id)
    if err:
        return err
    count = form.stock_count
    staff = is_staff(user)
    entries = sorted(form.entries, key=lambda e: e.counted_at or datetime.min.replace(tzinfo=MANILA), reverse=True)
    lines = {l.product_id: l for l in db.query(models.StockCountLine)
             .filter(models.StockCountLine.stock_count_id == count.id).all()}
    counted = []
    recount = []
    for e in entries:
        p = e.product
        line = lines.get(e.product_id)
        item = {"id": p.id, "name": p.name, "text": stock_text(p, e.counted_qty), "who": who(e.counter)}
        if staff and line:
            v = _variance(line)
            item["var_text"], item["var_kind"] = _variance_text(p, v), _kind(v)
        counted.append(item)
        if line and line.review_status == "recount":
            recount.append(item)
    # Not counted yet: on this shelf, and not on any form of this shelf.
    same_shelf = [f.id for f in count.forms if f.shelf_id == form.shelf_id]
    done_ids = {pid for (pid,) in db.query(models.StockCountEntry.product_id)
                .filter(models.StockCountEntry.form_id.in_(same_shelf)).all()}
    shelf_items = _shelf_filter(_countable(db), form.shelf_id).order_by(models.Product.name).all()
    left = [{"id": p.id, "name": p.name, "barcode": p.barcode or ""} for p in shelf_items if p.id not in done_ids]
    return {
        "ok": True, "count": _count_info(count), "staff": staff,
        "form": {"id": form.id, "label": form.label, "status": form.status, "assigned": who(form.assigned_user),
                 "shelf_items": len(shelf_items), "left_n": len(left),
                 "can_reopen": staff and form.status == "done",
                 "can_edit": form.status == "open" or staff},
        "recount": recount, "counted": counted, "left": left,
    }


def _search_items(db, q, staff, limit=15):
    rows = (_countable(db).filter(multi_word_ilike(models.Product.name, q))
            .order_by(models.Product.name).limit(limit).all())
    return [{"id": p.id, "name": p.name,
             "sub": (stock_text(p) if staff else (p.shelf.name if p.shelf else "No shelf"))} for p in rows]


@router.get("/scan/forms/{form_id:int}/item")
def phone_form_item(form_id: int, code: str = "", id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    form, err = _phone_form(db, user, form_id)
    if err:
        return err
    count = form.stock_count
    staff = is_staff(user)
    code = (code or "").strip()
    p = None
    if id:
        p = db.get(models.Product, id)
    elif code:
        p = db.query(models.Product).filter(models.Product.barcode == code, models.Product.is_active.is_(True)).first()
        if not p:
            matches = _search_items(db, code, staff)
            if len(matches) != 1:
                return {"ok": True, "found": False, "code": code, "choices": matches}
            p = db.get(models.Product, matches[0]["id"])
    if not p or not p.is_active:
        return _err("Item not found.")
    if p.is_service:
        return _err(f"“{p.name}” is a service — it has no stock to count.")
    all_entries = (db.query(models.StockCountEntry)
                   .filter(models.StockCountEntry.stock_count_id == count.id,
                           models.StockCountEntry.product_id == p.id).all())
    mine = next((e for e in all_entries if e.form_id == form.id), None)
    ladder = _ladder(p)
    units = [{"name": n, "factor": float(f)} for n, f in ladder]
    line = (db.query(models.StockCountLine)
            .filter(models.StockCountLine.stock_count_id == count.id,
                    models.StockCountLine.product_id == p.id).first())
    out = {
        "ok": True, "found": True,
        "product": {"id": p.id, "name": p.name, "barcode": p.barcode or "", "unit": _unit(p),
                    "units": units if len(units) > 1 else [],
                    "shelf": p.shelf.name if p.shelf else "No shelf",
                    "here": p.shelf_id == form.shelf_id},
        "entry": _entry_payload(p, mine) if mine else None,
        "others": [{"where": e.form.label, "who": who(e.counter), "qty": float(e.counted_qty or 0),
                    "text": stock_text(p, e.counted_qty)} for e in all_entries if e.form_id != form.id],
        "recount": bool(line and line.review_status == "recount"),
    }
    if staff:
        sys_qty = line.system_qty if line else p.total_qty
        out["system_qty"] = float(sys_qty or 0)
        out["system_text"] = stock_text(p, sys_qty)
    return out


@router.post("/scan/forms/{form_id:int}/save")
def phone_form_save(form_id: int, data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """How many of one item are on this shelf — replaces this form's earlier
    figure for it (a recount of this shelf); other shelves' counts stand."""
    form, err = _phone_form(db, user, form_id, write=True)
    if err:
        return err
    count = form.stock_count
    try:
        p = db.get(models.Product, int(data.get("product_id") or 0))
    except (TypeError, ValueError):
        p = None
    if not p or not p.is_active or p.is_service:
        return _err("Item not found.")
    total, breakdown, error = parse_count(p, data)
    if error:
        return _err(error)
    entry, line = save_entry(db, count, form, p, total, breakdown, user)
    db.commit()
    out = {"ok": True, "name": p.name, "text": stock_text(p, total)}
    if is_staff(user) and line:
        v = _variance(line)
        out["total_text"] = stock_text(p, line.counted_qty)
        out["var_text"], out["var_kind"] = _variance_text(p, v), _kind(v)
    return out


@router.post("/scan/forms/{form_id:int}/remove")
def phone_form_remove(form_id: int, data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Take an item off this shelf's form (scanned by mistake). Its counts on
    other shelves stand."""
    form, err = _phone_form(db, user, form_id, write=True)
    if err:
        return err
    try:
        pid = int(data.get("product_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    entry = (db.query(models.StockCountEntry)
             .filter(models.StockCountEntry.form_id == form.id, models.StockCountEntry.product_id == pid).first())
    if not entry:
        return _err("It isn't on this form.")
    p = entry.product
    db.delete(entry)
    sync_line(db, form.stock_count, p)
    db.commit()
    return {"ok": True, "name": p.name}


@router.post("/scan/forms/{form_id:int}/done")
def phone_form_done(form_id: int, request: Request, data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Mark this shelf done (its counter or staff), or reopen it (staff)."""
    done = bool(data.get("done", True))
    form, err = _phone_form(db, user, form_id, write=done)
    if err:
        return err
    if not done and not is_staff(user):
        return _err("Only a manager can reopen a shelf.", 403)
    _set_done(db, form.stock_count, form, done, user, request)
    db.commit()
    return {"ok": True, "status": form.status}
