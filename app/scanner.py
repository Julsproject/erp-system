"""Phone scanner — a phone-sized page for a Bluetooth barcode scanner.

Open /scan on a phone (same login as the rest of the ERP) and scan: the item's
stock, prices, shelf and last delivery come up straight away. A barcode that
isn't on any item can be linked to one (manager/admin), or flagged so the
owner sees it in Notifications (anyone at the counter).

A Bluetooth scanner in keyboard (HID) mode "types" the code and presses Enter,
so the page only needs a focused text box — no app, no driver.

Who sees what follows the usual rings (see deps.py):
  floor staff (cashier+)  scan, see stock and selling prices, flag a code
  staff (manager+)        also assign/replace a barcode, print its label
  admin                   also the cost price and last supplier

Flags are kept in app_settings as one row per code ("scanflag:<code>") rather
than a table of their own; notifications._current_alerts turns each one into an
"Unknown barcode" alert, which resolves itself once the code is on an item.
"""
import json
from datetime import datetime
from decimal import Decimal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from . import audit, models
from .database import get_db
from .deps import can_count, get_current_user, is_admin, is_counter, is_floor_staff, is_staff
from .products import (
    _barcode_data_uri,
    _product_snapshot,
    days_of_stock_left,
    mover_of,
    recent_sold,
    sale_days_map,
)
from .search_utils import multi_word_ilike
from .templating import peso, qty, quarter_qty, split_qty, templates

router = APIRouter()

MANILA = ZoneInfo("Asia/Manila")
FLAG_PREFIX = "scanflag:"
# app_settings.key is 60 characters; the prefix takes 9 of them.
FLAG_CODE_MAX = 60 - len(FLAG_PREFIX)

MOVER_LABELS = {"fast": "Fast mover", "regular": "Regular", "slow": "Slow mover", "none": "Not moving"}


def _deny(user):
    if not user:
        return JSONResponse({"ok": False, "error": "Please sign in again."}, status_code=401)
    return JSONResponse({"ok": False, "error": "You don't have access to the scanner."}, status_code=403)


def _ladder(p: models.Product):
    """(name, factor) for every unit, biggest first — base unit included."""
    base = p.unit_type.name if p.unit_type else "unit"
    entries = [(base, Decimal("1"))]
    for u in p.units:
        f = Decimal(str(u.factor_to_base or 0))
        if f > 0:
            entries.append((u.name, f))
    return sorted(entries, key=lambda e: e[1], reverse=True)


def stock_text(p: models.Product, amount=None) -> str:
    """A quantity of this product the way the Inventory list shows stock:
    loose kilos in quarters, forward + ELF, every unit of a ladder, else the
    plain count. `amount` defaults to what's on hand now; pass a counted or
    system figure to show that instead."""
    if p.is_service:
        return "Service — no stock"
    total = Decimal(str(p.total_qty if amount is None else amount or 0))
    base = p.unit_type.name if p.unit_type else "unit"
    if p.replenish_from_id and base.lower() == "kg":
        return f"{quarter_qty(total)} {base}"
    if p.open_split:
        return split_qty(total, p.open_split)
    ladder = _ladder(p)
    if len(ladder) > 1 and total >= 0:
        # Same coin-change split as Product.unit_breakdown, on `total`.
        parts, rest = [], total
        for i, (name, f) in enumerate(ladder):
            n = rest / f if i == len(ladder) - 1 else (rest // f)
            rest -= n * f
            parts.append((name, n.quantize(Decimal("0.0001")).normalize()))
        shown = [x for x in parts if x[1] != 0] or [parts[-1]]
        return " ".join(f"{qty(n)} {name}" for name, n in shown)
    return f"{qty(total)} {base}"


def _prices(p: models.Product) -> list[dict]:
    base = p.unit_type.name if p.unit_type else "unit"
    rows = [{"label": f"per {base}", "price": peso(p.selling_price or 0), "set": bool(p.selling_price and p.selling_price > 0)}]
    for u in p.units:
        if (u.price or 0) > 0:
            rows.append({"label": f"per {u.name}", "price": peso(u.price), "set": True})
    return rows


def _last_delivery(db, p: models.Product, admin: bool):
    row = (
        db.query(models.PurchaseLine, models.Purchase)
        .join(models.Purchase, models.PurchaseLine.purchase_id == models.Purchase.id)
        .filter(
            models.PurchaseLine.product_id == p.id,
            models.Purchase.txn_type == "receive",
            models.Purchase.status != "cancelled",
        )
        .order_by(models.Purchase.delivery_date.desc().nullslast(), models.Purchase.id.desc())
        .first()
    )
    if not row:
        return None
    line, purchase = row
    when = purchase.delivery_date or (purchase.created_at.astimezone(MANILA).date().isoformat() if purchase.created_at else "")
    out = {"date": when, "qty": f"{qty(line.qty)} {line.unit_name or ''}".strip()}
    if admin:
        out["supplier"] = purchase.supplier.name if purchase.supplier else ""
        out["cost"] = f"{peso(line.unit_cost)} / {line.unit_name or 'unit'}"
    return out


def product_payload(db, p: models.Product, user) -> dict:
    admin = is_admin(user)
    total = Decimal(str(p.total_qty or 0))
    days = sale_days_map(db, [p.id]).get(p.id, 0)
    mover = mover_of(days)
    sold = recent_sold(db, [p.id]).get(p.id)
    left = days_of_stock_left(total, sold) if sold and total > 0 else None

    linked = []
    if p.replenish_from and p.replenish_from.is_active:
        linked.append({"id": p.replenish_from.id, "role": "Sealed item", "name": p.replenish_from.name,
                       "stock": stock_text(p.replenish_from)})
    for o in p.open_items or []:
        if o.is_active:
            linked.append({"id": o.id, "role": "Open / loose", "name": o.name, "stock": stock_text(o)})

    return {
        "id": p.id,
        "name": p.name,
        "barcode": p.barcode or "",
        "active": bool(p.is_active),
        "service": bool(p.is_service),
        "stock": stock_text(p),
        "out": (not p.is_service) and total <= 0,
        "low": (not p.is_service) and total > 0 and (p.reorder_level or 0) > 0 and total <= p.reorder_level,
        "no_restock": bool(p.no_restock),
        "shelf": p.shelf.name if p.shelf else "",
        "mover": mover,
        "mover_label": MOVER_LABELS.get(mover, ""),
        "days_left": (round(left) if left is not None and left >= 1 else ("under 1" if left is not None else None)),
        "prices": _prices(p),
        "cost": f"{peso(p.cost_price or 0)} / {p.unit_type.name if p.unit_type else 'unit'}" if admin else None,
        "last_delivery": _last_delivery(db, p, admin),
        "linked": linked,
    }


def _flag_info(db, code: str):
    row = db.get(models.AppSetting, FLAG_PREFIX + code) if len(code) <= FLAG_CODE_MAX else None
    if not row:
        return None
    try:
        return json.loads(row.value or "{}")
    except ValueError:
        return {}


def _clear_flag(db, code: str) -> None:
    if len(code) <= FLAG_CODE_MAX:
        row = db.get(models.AppSetting, FLAG_PREFIX + code)
        if row:
            db.delete(row)


def _search(db, q: str, limit: int = 20):
    q = (q or "").strip()
    if not q:
        return []
    rows = (
        db.query(models.Product)
        .filter(models.Product.is_active.is_(True), multi_word_ilike(models.Product.name, q))
        .order_by(models.Product.name)
        .limit(limit)
        .all()
    )
    return [{"id": p.id, "name": p.name, "barcode": p.barcode or "", "stock": stock_text(p)} for p in rows]


@router.get("/scan", response_class=HTMLResponse)
def scan_page(request: Request, code: str = "", id: int = 0, user=Depends(get_current_user)):
    """`code` or `id` opens straight onto that item (a notification link, or
    "Back to scanner" from the phone stock card)."""
    if not user:
        here = "/scan" + (f"?code={quote(code)}" if code else (f"?id={id}" if id else ""))
        return RedirectResponse("/login?next=" + quote(here, safe=""), status_code=302)
    if not can_count(user):
        return RedirectResponse("/", status_code=302)
    counter = is_counter(user)
    return templates.TemplateResponse("scanner/scan.html", {
        "request": request, "user": user, "app_name": request.app.title,
        "can_assign": is_staff(user), "is_admin": is_admin(user), "is_staff": is_staff(user),
        # A Counter helper only gets the Count tab (its shelf forms).
        "is_counter": counter,
        "start_code": "" if counter else (code or "").strip(), "start_id": 0 if counter else id,
    })


@router.get("/scan/stock-card/{product_id:int}", response_class=HTMLResponse)
def scan_stock_card(product_id: int, request: Request, date_from: str = "", date_to: str = "",
                    limit: int = 50, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """The Stock Card on a phone: same movements and running balance as
    Inventory's Stock Card (products.stock_card works them out; this only
    lays them out as cards), without the sidebar or the wide table. Same
    access as the desktop one: manager and admin."""
    from .products import stock_card
    if not user:
        return RedirectResponse("/login?next=" + quote(f"/scan/stock-card/{product_id}", safe=""), status_code=302)
    if not is_staff(user):
        return RedirectResponse(f"/scan?id={product_id}", status_code=302)
    desk = stock_card(product_id, request, back="", unit=0, base=0, date_from=date_from, date_to=date_to,
                      view="qty", db=db, user=user)
    ctx = getattr(desk, "context", None)
    if not ctx:
        return RedirectResponse("/scan", status_code=302)

    p = ctx["product"]
    lens = bool(ctx["view_unit_id"])

    def q(value, disp=None):
        """The desktop card's q() macro: the pack lens's own text, loose kilos
        in quarters, forward + ELF, else the plain number."""
        if lens and disp is not None:
            return disp
        if ctx["loose_kg"]:
            return quarter_qty(value)
        if ctx["open_split"]:
            return split_qty(value, ctx["open_split"])
        return qty(value)

    unit = ctx["view_unit_name"]
    admin = is_admin(user)
    limit = max(50, min(limit, 2000))
    rows = []
    for r in ctx["rows"][:limit]:
        m = r["movement"]
        when = m.created_at
        rows.append({
            "date": f"{when:%b} {when.day}, {when.year}" if when else "—",
            "time": when.strftime("%I:%M %p").lstrip("0") if when else "",
            "label": r["label"],
            "note": m.note or "",
            "ref": m.ref or "",
            "in": ("+" + q(r["in_qty"], r["in_qty_disp"])) if r["in_qty"] is not None else "",
            "out": ("−" + q(r["out_qty"], r["out_qty_disp"])) if r["out_qty"] is not None else "",
            "balance": q(r["balance"], r["balance_disp"]),
            "sold": (peso(r["sold_price"]) + (f" / {r['sold_unit']}" if r["sold_unit"] else "")) if r["sold_price"] is not None else "",
            "cost": (peso(r["unit_cost"]) + (f" / {r['sold_unit']}" if r["sold_unit"] else "")) if admin and r["unit_cost"] else "",
        })
    # The pack lens and forward + ELF already name their units; a plain
    # number (or quarter kilos) gets the unit added after it.
    show_unit = not (ctx["open_split"] or lens)
    return templates.TemplateResponse("scanner/stock_card.html", {
        "request": request, "user": user, "app_name": request.app.title,
        "product": p, "rows": rows, "unit": unit, "show_unit": show_unit,
        "on_hand": q(ctx["current_total"], ctx["current_total_disp"]),
        "total_in": q(ctx["range_in"], ctx["range_in_disp"]),
        "total_out": q(ctx["range_out"], ctx["range_out_disp"]),
        "opening": q(ctx["range_opening"], ctx["range_opening_disp"]),
        "shown": len(rows), "range_count": ctx["range_count"], "count": ctx["count"],
        "date_from": ctx["date_from"], "date_to": ctx["date_to"],
        "more_url": f"/scan/stock-card/{p.id}?" + "&".join(
            x for x in (f"date_from={ctx['date_from']}" if ctx["date_from"] else "",
                        f"date_to={ctx['date_to']}" if ctx["date_to"] else "",
                        f"limit={limit + 50}") if x),
    })


@router.get("/scan/lookup")
def scan_lookup(code: str = "", id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """One scan (or a tap on a search result): the item, or "not on file"
    with any items whose name matches what was typed."""
    if not is_floor_staff(user):
        return _deny(user)
    code = (code or "").strip()
    p = None
    if id:
        p = db.get(models.Product, id)
    elif code:
        p = db.query(models.Product).filter(models.Product.barcode == code).first()
    if p:
        return {"ok": True, "found": True, "product": product_payload(db, p, user)}
    if not code:
        return {"ok": False, "error": "Item not found."}
    return {"ok": True, "found": False, "code": code, "flag": _flag_info(db, code), "matches": _search(db, code, 10)}


@router.get("/scan/search")
def scan_search(q: str = "", db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not is_floor_staff(user):
        return _deny(user)
    return {"ok": True, "items": _search(db, q)}


@router.post("/scan/assign")
def scan_assign(data: dict, request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Put the scanned code on an item. Same checks and audit trail as Edit
    product and Print labels: unique, printable, at most 64 characters."""
    if not user:
        return _deny(user)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "Only a manager or admin can set barcodes."}, status_code=403)
    try:
        product_id = int(data.get("product_id") or 0)
    except (TypeError, ValueError):
        product_id = 0
    product = db.get(models.Product, product_id) if product_id else None
    if not product:
        return JSONResponse({"ok": False, "error": "Item not found."}, status_code=404)
    code = str(data.get("code") or "").strip()
    if not code:
        return {"ok": False, "error": "Scan a barcode first."}
    if len(code) > 64:
        return {"ok": False, "error": "Barcode is too long (64 characters max)."}
    other = db.query(models.Product).filter(models.Product.barcode == code, models.Product.id != product.id).first()
    if other:
        return {"ok": False, "error": f"Barcode “{code}” is already on “{other.name}”."}
    try:
        _barcode_data_uri(code)
    except Exception:
        return {"ok": False, "error": f"“{code}” can't be printed as a barcode — use letters and numbers only."}

    old = product.barcode or ""
    if code != old:
        before = _product_snapshot(product)
        product.barcode = code
        db.flush()
        changes = audit.diff(before, _product_snapshot(product))
        if changes:
            summary = (f"Changed barcode of “{product.name}” from {old} to {code} (phone scanner)" if old
                       else f"Set barcode of “{product.name}” to {code} (phone scanner)")
            audit.record(
                db, user=user, request=request, action="update",
                entity_type="product", entity_id=product.id, entity_label=product.name,
                summary=summary, changes=changes,
            )
    _clear_flag(db, code)
    db.commit()
    return {"ok": True, "replaced": old if old and old != code else "", "product": product_payload(db, product, user)}


@router.post("/scan/flag")
def scan_flag(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A code nobody at the counter can place: leave it for the owner."""
    if not is_floor_staff(user):
        return _deny(user)
    code = str(data.get("code") or "").strip()
    note = str(data.get("note") or "").strip()[:200]
    if not code:
        return {"ok": False, "error": "Scan a barcode first."}
    if len(code) > FLAG_CODE_MAX:
        return {"ok": False, "error": f"That code is too long to flag ({FLAG_CODE_MAX} characters max)."}
    if db.query(models.Product.id).filter(models.Product.barcode == code).first():
        return {"ok": False, "error": "That barcode is already on an item — scan it again."}
    info = {"by": user.username, "at": datetime.now(MANILA).isoformat(timespec="minutes"), "note": note}
    row = db.get(models.AppSetting, FLAG_PREFIX + code)
    if row:
        row.value = json.dumps(info)
    else:
        db.add(models.AppSetting(key=FLAG_PREFIX + code, value=json.dumps(info)))
    db.commit()
    return {"ok": True, "flag": info}


@router.post("/scan/flag/dismiss")
def scan_flag_dismiss(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not user:
        return _deny(user)
    if not is_staff(user):
        return JSONResponse({"ok": False, "error": "Only a manager or admin can dismiss a flag."}, status_code=403)
    _clear_flag(db, str(data.get("code") or "").strip())
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Count mode — the phone works the same open Stock Count session as the
# Stock Count page (one open count, store-wide). It only adds and corrects
# lines; finishing the count (and its stock correction) stays on the
# computer. The line routes in stock_count.py are reused as plain functions
# so the snapshot/variance rules live in one place.
# ---------------------------------------------------------------------------

def _open_count(db):
    return db.query(models.StockCount).filter(models.StockCount.status == "open").first()


def _unit_name(p) -> str:
    return p.unit_type.name if p and p.unit_type else "unit"


def _count_line_payload(line) -> dict:
    from .stock_count import _line_dict
    d = _line_dict(line)
    p = line.product
    base = _unit_name(p)
    var = Decimal(str(d["variance"]))
    d["unit"] = base
    d["counted_text"] = stock_text(p, d["counted_qty"]) if p else f"{qty(d['counted_qty'])} {base}"
    d["system_text"] = stock_text(p, d["system_qty"]) if p else f"{qty(d['system_qty'])} {base}"
    d["variance_text"] = ("matches" if var == 0 else
                          f"{qty(abs(var))} {base} {'short' if var < 0 else 'over'}")
    d["variance_kind"] = "ok" if var == 0 else ("short" if var < 0 else "over")
    return d


def _count_summary(db, count):
    if not count:
        return None
    n = db.query(models.StockCountLine).filter(models.StockCountLine.stock_count_id == count.id).count()
    today = datetime.now(MANILA).date()
    d = count.count_date
    return {
        "id": count.id, "ref": count.ref_no,
        "date": d.isoformat() if d else "",
        "date_label": f"{d:%b} {d.day}, {d.year}" if d else "",
        "is_today": bool(count.count_date and count.count_date == today),
        "lines": n,
    }


def _recent_lines(db, count, limit=30):
    rows = (
        db.query(models.StockCountLine)
        .filter(models.StockCountLine.stock_count_id == count.id)
        .order_by(models.StockCountLine.id.desc())
        .limit(limit)
        .all()
    )
    return [_count_line_payload(l) for l in rows]


def _body(r):
    """A stock_count route's result as (ok, dict) — they return a dict on
    success and a JSONResponse on failure."""
    if isinstance(r, dict):
        return r.get("ok", True), r
    data = json.loads(r.body)
    return data.get("ok", False), data


@router.get("/scan/count")
def scan_count(shelf_id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not is_floor_staff(user):
        return _deny(user)
    count = _open_count(db)
    if count and count.by_shelf:
        # Counted on shelf forms instead (count_forms.py, /scan/forms).
        return {"ok": True, "by_shelf": True}
    out = {"ok": True, "count": _count_summary(db, count), "lines": _recent_lines(db, count) if count else []}
    if count and shelf_id:
        counted = {pid for (pid,) in db.query(models.StockCountLine.product_id)
                   .filter(models.StockCountLine.stock_count_id == count.id).all()}
        left = (
            db.query(models.Product)
            .filter(models.Product.shelf_id == shelf_id, models.Product.is_active.is_(True),
                    models.Product.is_service.is_(False))
            .order_by(models.Product.name)
            .all()
        )
        out["shelf_left"] = [{"id": p.id, "name": p.name, "stock": stock_text(p)} for p in left if p.id not in counted]
    return out


@router.post("/scan/count/start")
def scan_count_start(db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Same as Start count on the Stock Count page: reuses the open count if
    there is one, else opens a new one dated today."""
    if not is_floor_staff(user):
        return _deny(user)
    count = _open_count(db)
    if count and count.by_shelf:
        return {"ok": True, "by_shelf": True}
    if not count:
        count = models.StockCount(status="open", created_by=user.id, count_date=datetime.now(MANILA).date())
        db.add(count)
        db.flush()
        count.ref_no = f"SC-{count.id:06d}"
        db.commit()
    return {"ok": True, "count": _count_summary(db, count), "lines": _recent_lines(db, count)}


@router.get("/scan/count/item")
def scan_count_item(code: str = "", id: int = 0, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """A scan in Count mode: the item with its units and, if it's already in
    the count, what was counted so far."""
    if not is_floor_staff(user):
        return _deny(user)
    count = _open_count(db)
    if not count:
        return {"ok": False, "error": "No count is open. Start one first."}
    if count.by_shelf:
        return {"ok": False, "by_shelf": True, "error": "This count is by shelf — open your shelf form."}
    code = (code or "").strip()
    p = None
    if id:
        p = db.get(models.Product, id)
    elif code:
        p = db.query(models.Product).filter(models.Product.barcode == code, models.Product.is_active.is_(True)).first()
        if not p:
            matches = [m for m in _search(db, code, 15)]
            if not matches:
                return {"ok": True, "found": False, "code": code, "choices": []}
            if len(matches) > 1:
                return {"ok": True, "found": False, "code": code, "choices": matches}
            p = db.get(models.Product, matches[0]["id"])
    if not p or not p.is_active:
        return {"ok": False, "error": "Item not found."}
    if p.is_service:
        return {"ok": False, "error": f"“{p.name}” is a service — it has no stock to count."}
    line = (
        db.query(models.StockCountLine)
        .filter(models.StockCountLine.stock_count_id == count.id, models.StockCountLine.product_id == p.id)
        .first()
    )
    base = _unit_name(p)
    units = [{"name": name, "factor": float(f)} for name, f in _ladder(p)]  # biggest unit first
    return {
        "ok": True, "found": True,
        "product": {
            "id": p.id, "name": p.name, "barcode": p.barcode or "", "unit": base,
            "shelf": p.shelf.name if p.shelf else "",
            "units": units if len(units) > 1 else [],
            "system_qty": float(p.total_qty or 0),
            "system_text": stock_text(p),
        },
        "line": _count_line_payload(line) if line else None,
    }


@router.post("/scan/count/save")
def scan_count_save(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Set what was counted for one item — replaces any earlier figure for it
    in this count (a recount), it doesn't add to it. `units` is the per-unit
    breakdown ({"bag": "12", "Kg": "6.5"}); `counted_qty` a plain total."""
    from .stock_count import stock_count_scan, stock_count_set_line, stock_count_set_line_units
    if not is_floor_staff(user):
        return _deny(user)
    count = _open_count(db)
    if not count:
        return {"ok": False, "error": "No count is open. Start one first."}
    try:
        product_id = int(data.get("product_id") or 0)
    except (TypeError, ValueError):
        product_id = 0
    product = db.get(models.Product, product_id) if product_id else None
    if not product or not product.is_active:
        return {"ok": False, "error": "Item not found."}
    if product.is_service:
        return {"ok": False, "error": "A service has no stock to count."}

    units = data.get("units")
    if units is None and str(data.get("counted_qty", "")).strip() == "":
        return {"ok": False, "error": "Enter the quantity you counted."}

    line = (
        db.query(models.StockCountLine)
        .filter(models.StockCountLine.stock_count_id == count.id, models.StockCountLine.product_id == product.id)
        .first()
    )
    if not line:
        # Adds the line with the system snapshot taken now, counted 0.
        ok, body = _body(stock_count_scan(count.id, {"product_id": product.id, "qty": "0"}, db=db, user=user))
        if not ok:
            return {"ok": False, "error": body.get("error") or "Could not add it to the count."}
        line_id = body["line"]["id"]
    else:
        line_id = line.id

    if isinstance(units, dict):
        ok, body = _body(stock_count_set_line_units(count.id, line_id, {"units": units}, db=db, user=user))
    else:
        ok, body = _body(stock_count_set_line(count.id, line_id, {"counted_qty": data.get("counted_qty")}, db=db, user=user))
    if not ok:
        return {"ok": False, "error": body.get("error") or "Could not save the count."}
    line = db.get(models.StockCountLine, line_id)
    return {"ok": True, "line": _count_line_payload(line), "count": _count_summary(db, count)}


@router.post("/scan/count/remove")
def scan_count_remove(data: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Take an item scanned by mistake back off the count (no stock moves)."""
    from .stock_count import stock_count_delete_line
    if not is_floor_staff(user):
        return _deny(user)
    count = _open_count(db)
    if not count:
        return {"ok": False, "error": "No count is open."}
    try:
        line_id = int(data.get("line_id") or 0)
    except (TypeError, ValueError):
        line_id = 0
    ok, body = _body(stock_count_delete_line(count.id, line_id, db=db, user=user))
    if not ok:
        return {"ok": False, "error": body.get("error") or "Could not remove it."}
    return {"ok": True, "count": _count_summary(db, count)}


# ---------------------------------------------------------------------------
# Shelf mode — stand at a shelf, scan what's on it. An item with no shelf is
# put on this one (anyone at the counter, like Stock Count's assign-shelf);
# an item already on ANOTHER shelf is only moved by a manager/admin, and only
# after they confirm, so stock is never quietly relocated.
# ---------------------------------------------------------------------------

@router.get("/scan/shelves")
def scan_shelves(db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not is_floor_staff(user):
        return _deny(user)
    from sqlalchemy import func
    counts = dict(
        db.query(models.Product.shelf_id, func.count(models.Product.id))
        .filter(models.Product.is_active.is_(True), models.Product.shelf_id.isnot(None))
        .group_by(models.Product.shelf_id).all()
    )
    shelves = db.query(models.Shelf).order_by(models.Shelf.name).all()
    return {"ok": True, "shelves": [{"id": s.id, "name": s.name, "items": counts.get(s.id, 0)} for s in shelves]}


@router.get("/scan/shelf/{shelf_id:int}")
def scan_shelf(shelf_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not is_floor_staff(user):
        return _deny(user)
    shelf = db.get(models.Shelf, shelf_id)
    if not shelf:
        return {"ok": False, "error": "That shelf no longer exists."}
    items = (
        db.query(models.Product)
        .filter(models.Product.shelf_id == shelf.id, models.Product.is_active.is_(True))
        .order_by(models.Product.name)
        .all()
    )
    return {"ok": True, "shelf": {"id": shelf.id, "name": shelf.name},
            "items": [{"id": p.id, "name": p.name, "stock": stock_text(p), "barcode": p.barcode or ""} for p in items]}


@router.post("/scan/shelf/{shelf_id:int}/place")
def scan_shelf_place(shelf_id: int, data: dict, request: Request,
                     db: Session = Depends(get_db), user=Depends(get_current_user)):
    if not is_floor_staff(user):
        return _deny(user)
    shelf = db.get(models.Shelf, shelf_id)
    if not shelf:
        return {"ok": False, "error": "That shelf no longer exists."}
    p = None
    try:
        pid = int(data.get("product_id") or 0)
    except (TypeError, ValueError):
        pid = 0
    code = str(data.get("code") or "").strip()
    if pid:
        p = db.get(models.Product, pid)
    elif code:
        p = db.query(models.Product).filter(models.Product.barcode == code, models.Product.is_active.is_(True)).first()
        if not p:
            matches = _search(db, code, 15)
            if len(matches) == 1:
                p = db.get(models.Product, matches[0]["id"])
            else:
                return {"ok": True, "status": "choose" if matches else "unknown", "code": code, "choices": matches}
    if not p or not p.is_active:
        return {"ok": False, "error": "Item not found."}

    item = {"id": p.id, "name": p.name, "stock": stock_text(p), "barcode": p.barcode or ""}
    if p.shelf_id == shelf.id:
        return {"ok": True, "status": "already", "item": item}
    old = p.shelf.name if p.shelf else None
    if old and not data.get("move"):
        return {"ok": True, "status": "elsewhere", "item": item, "from": old, "can_move": is_staff(user)}
    if old and not is_staff(user):
        return JSONResponse({"ok": False, "error": f"It's on {old}. Only a manager or admin can move it."}, status_code=403)

    p.shelf = shelf
    audit.record(
        db, user=user, request=request, action="update", entity_type="product",
        entity_id=p.id, entity_label=p.name,
        summary=(f"Moved “{p.name}” from shelf {old} to {shelf.name} (phone scanner)" if old
                 else f"Put “{p.name}” on shelf {shelf.name} (phone scanner)"),
        changes={"shelf": [old, shelf.name]},
    )
    db.commit()
    return {"ok": True, "status": "moved" if old else "placed", "item": item, "from": old}


def flagged_barcode_alerts(db) -> dict:
    """Unknown-barcode alerts for the Notifications Center: one per flagged
    code that still isn't on any item."""
    alerts = {}
    rows = db.query(models.AppSetting).filter(models.AppSetting.key.like(FLAG_PREFIX + "%")).all()
    for row in rows:
        code = row.key[len(FLAG_PREFIX):]
        if db.query(models.Product.id).filter(models.Product.barcode == code).first():
            continue
        try:
            info = json.loads(row.value or "{}")
        except ValueError:
            info = {}
        when = (info.get("at") or "")[:16].replace("T", " ")
        body = f"Scanned on the phone by {info.get('by') or 'someone'}" + (f" on {when}" if when else "") + "."
        if info.get("note"):
            body += f" Note: {info['note']}"
        alerts[f"barcode_unknown:{code}"] = {
            "category": "barcode", "severity": "info",
            "title": f"Unknown barcode: {code}"[:150],
            "body": body[:300],
            "link": f"/scan?code={quote(code)}"[:120],
        }
    return alerts
