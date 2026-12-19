"""FastAPI application: auth + module routers.

Phase 1 - Step 1: login/logout + dashboard.
Phase 1 - Step 2: Inventory (Products) module.
"""
import logging
import threading

from fastapi import Depends, FastAPI, Form, Request, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from . import (
    accounting, activity, audit, backup, banking, cheque_books, count_forms, credits, customers, dashboard, deliveries,
    display, encoders, expenses, inventory_adjustments, models, unit_change, notifications, payments, pdc, pos, products, purchases, quotations,
    reports, sales, scanner, shelves, shifts, si_numbers, stock_count, suppliers, users,
)
from . import settings as settings_module   # app/settings.py — the Settings UI router
from . import settings_store
from .auth import verify_password
from .config import settings
from .database import SessionLocal, get_db
from .deps import safe_back_url
from .templating import templates

app = FastAPI(title=settings.app_name)
# max_age=None -> no Max-Age/Expires on the cookie, so it's a true browser
# session cookie: still logged in as long as the browser stays open (including
# across tabs/reloads), but closing the browser entirely clears it, requiring
# login again next time — instead of Starlette's 14-day-persistent default.
app.mount("/static", StaticFiles(directory="app/static"), name="static")


# Where a signed-in `display` account is allowed to go. Everything else is
# bounced back to the screen itself.
_DISPLAY_ALLOWED = ("/display", "/static", "/logout", "/login", "/health", "/favicon.ico")
# Where a signed-in `counter` (stock-count helper) may go: the phone scanner
# and nothing else. The scanner's own routes then limit it further to the
# shelf forms it's assigned (see deps.is_counter, count_forms.py).
_COUNTER_ALLOWED = ("/scan", "/static", "/logout", "/login", "/health", "/favicon.ico")


@app.middleware("http")
async def confine_display(request: Request, call_next):
    """Pin the store-display account to the display screen, and make it
    read-only.

    This is enforced centrally rather than route by route on purpose. Some
    routes carry no role gate at all — `/pos` only checks that *somebody* is
    signed in — so a per-route approach would have handed the wall tablet a
    working till. Doing it here means a route added next year is covered
    without anyone having to remember, which is exactly how the last set of
    ungated routes slipped through.
    """
    user_id = request.session.get("user_id")
    if user_id:
        db = SessionLocal()
        try:
            role = (db.query(models.User.role).filter(models.User.id == user_id).scalar() or "").lower()
        finally:
            db.close()
        if role == "display":
            path = request.url.path
            if not path.startswith(_DISPLAY_ALLOWED):
                return RedirectResponse("/display", status_code=status.HTTP_302_FOUND)
            # Belt and braces: a screen never writes anything.
            if request.method not in ("GET", "HEAD"):
                return RedirectResponse("/display", status_code=status.HTTP_302_FOUND)
        elif role == "counter":
            # A count helper: the phone scanner only. Writes are allowed —
            # saving a count is the whole job — but only under /scan.
            if not request.url.path.startswith(_COUNTER_ALLOWED):
                return RedirectResponse("/scan", status_code=status.HTTP_302_FOUND)
    return await call_next(request)


# Registered AFTER confine_display on purpose. Starlette runs the most
# recently added middleware outermost, and confine_display reads
# request.session — so the session layer has to wrap it, not sit inside it.
# Adding this above the middleware instead fails with "SessionMiddleware must
# be installed to access request.session".
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=None)


@app.on_event("startup")
def load_business_name() -> None:
    """Adopt the DB-saved business name as the app title so login, page titles
    and receipts all reflect a name changed from the Settings screen. Falls
    back to the .env APP_NAME when nothing has been saved yet."""
    app.title = settings_store.business_name()


def _run_cheque_auto_clear() -> None:
    db = SessionLocal()
    try:
        n = pdc.auto_clear_due_cheques(db)
        if n:
            logging.getLogger(__name__).info("Auto-cleared %d cheque(s) on their cheque date", n)
    except Exception:
        db.rollback()
        logging.getLogger(__name__).exception("Cheque auto-clear failed")
    finally:
        db.close()


@app.on_event("startup")
def start_cheque_auto_clear() -> None:
    """Cheques clear themselves once their date comes: once at
    startup, then hourly, so one dated today clears soon after midnight."""
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            _run_cheque_auto_clear()
            stop.wait(3600)

    threading.Thread(target=loop, name="cheque-auto-clear", daemon=True).start()
    app.state.cheque_auto_clear_stop = stop


@app.on_event("shutdown")
def stop_cheque_auto_clear() -> None:
    stop = getattr(app.state, "cheque_auto_clear_stop", None)
    if stop is not None:
        stop.set()


app.include_router(products.router)
app.include_router(pos.router)
app.include_router(customers.router)
app.include_router(sales.router)
app.include_router(quotations.router)
app.include_router(credits.router)
app.include_router(suppliers.router)
app.include_router(purchases.router)
app.include_router(pdc.router)
app.include_router(payments.router)
app.include_router(cheque_books.router)
app.include_router(expenses.router)
app.include_router(deliveries.router)
app.include_router(reports.router)
app.include_router(banking.router)
app.include_router(notifications.router)
app.include_router(shifts.router)
app.include_router(stock_count.router)
app.include_router(scanner.router)
app.include_router(count_forms.router)
app.include_router(inventory_adjustments.router)
app.include_router(unit_change.router)
app.include_router(shelves.router)
app.include_router(encoders.router)
app.include_router(accounting.router)
app.include_router(backup.router)
app.include_router(activity.router)
app.include_router(audit.router)
app.include_router(users.router)
app.include_router(settings_module.router)
app.include_router(display.router)
app.include_router(dashboard.router)
app.include_router(si_numbers.router)


@app.get("/health")
def health():
    return {"status": "ok", "app": settings.app_name}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Browsers ask for /favicon.ico on every page — including the printable
    receipts that don't carry a <link rel="icon"> — so serve the store logo."""
    return FileResponse("app/static/img/favicon.ico", media_type="image/x-icon")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = ""):
    # `next`: where to go after signing in, e.g. the phone scanner (/scan)
    # sends a signed-out phone here and wants it back afterwards.
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "app_name": request.app.title, "error": None, "next": safe_back_url(next, "")},
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    db: Session = Depends(get_db),
):
    user = db.query(models.User).filter_by(username=username, is_active=True).first()
    if not user or not verify_password(password, user.password_hash):
        audit.record(
            db, request=request, action="login_failed", entity_type="auth",
            entity_label=username, summary=f"Failed sign-in attempt for “{username}”",
        )
        db.commit()
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "app_name": request.app.title,
                "error": "Invalid username or password.",
                "next": safe_back_url(next, ""),
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    request.session["user_id"] = user.id
    audit.record(
        db, user=user, request=request, action="login", entity_type="auth",
        entity_label=user.username, summary=f"{user.username} signed in",
    )
    db.commit()
    # The wall screen signs in once and is left running — land it on the
    # display rather than a dashboard it isn't allowed to open.
    role = (user.role or "").lower()
    if role == "display":
        landing = "/display"
    elif role == "counter":
        # A count helper only ever works the phone scanner.
        landing = next if safe_back_url(next, "").startswith("/scan") else "/scan"
    else:
        landing = safe_back_url(next, "/")
    return RedirectResponse(landing, status_code=status.HTTP_302_FOUND)


@app.get("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if user_id:
        user = db.query(models.User).filter_by(id=user_id).first()
        if user:
            audit.record(
                db, user=user, request=request, action="logout", entity_type="auth",
                entity_label=user.username, summary=f"{user.username} signed out",
            )
            db.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=status.HTTP_302_FOUND)


# "/" is served by the dashboard router.
