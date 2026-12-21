import hmac
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

TIMEZONE_NAME = os.environ.get("CLINIC_TIMEZONE", "Europe/Moscow")
try:
    CLINIC_TZ = ZoneInfo(TIMEZONE_NAME)
except ZoneInfoNotFoundError as exc:
    raise RuntimeError(f"Неизвестный часовой пояс CLINIC_TIMEZONE: {exc}") from exc

app = FastAPI(title="Медика — онлайн-запись в клинику")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET", secrets.token_urlsafe(48)),
    same_site="lax",
    https_only=os.environ.get("SESSION_COOKIE_SECURE", "true").lower() == "true",
)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

DB = os.environ.get("DATABASE_PATH", "clinic.db")
Path(DB).parent.mkdir(parents=True, exist_ok=True)


def now_local() -> datetime:
    return datetime.now(CLINIC_TZ)


def today_local() -> date:
    return now_local().date()


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


with connect() as connection:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS doctors (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            specialty TEXT NOT NULL,
            price INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY,
            doctor_id INTEGER NOT NULL REFERENCES doctors(id),
            day TEXT NOT NULL,
            time TEXT NOT NULL,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS active_slot
        ON appointments(doctor_id, day, time) WHERE status != 'cancelled';
        CREATE TABLE IF NOT EXISTS blocked (
            doctor_id INTEGER NOT NULL REFERENCES doctors(id),
            day TEXT NOT NULL,
            PRIMARY KEY(doctor_id, day)
        );
        """
    )
    if not connection.execute("SELECT 1 FROM doctors LIMIT 1").fetchone():
        connection.executemany(
            "INSERT INTO doctors(name, specialty, price) VALUES (?, ?, ?)",
            [
                ("Анна Смирнова", "Терапевт", 2500),
                ("Илья Волков", "Кардиолог", 3200),
                ("Мария Кузнецова", "Невролог", 3000),
            ],
        )

SLOTS = [f"{hour:02}:{minute:02}" for hour in range(9, 18) for minute in (0, 30)]


def valid_day(day_value: str) -> date:
    try:
        return date.fromisoformat(day_value)
    except ValueError as exc:
        raise HTTPException(400, "Некорректная дата") from exc


def available(connection: sqlite3.Connection, doctor_id: int, day_value: str) -> list[str]:
    chosen_day = valid_day(day_value)
    if (
        chosen_day < today_local()
        or chosen_day.weekday() >= 5
        or connection.execute(
            "SELECT 1 FROM blocked WHERE doctor_id=? AND day=?",
            (doctor_id, day_value),
        ).fetchone()
    ):
        return []

    used = {
        row[0]
        for row in connection.execute(
            "SELECT time FROM appointments WHERE doctor_id=? AND day=? AND status!='cancelled'",
            (doctor_id, day_value),
        )
    }
    current_time = now_local()
    free_slots = []
    for slot in SLOTS:
        slot_datetime = datetime.fromisoformat(f"{day_value}T{slot}").replace(tzinfo=CLINIC_TZ)
        if slot not in used and slot_datetime > current_time:
            free_slots.append(slot)
    return free_slots


def require_admin(request: Request) -> None:
    if not request.session.get("admin"):
        raise HTTPException(403, "Требуется вход администратора")


def verify_csrf(request: Request, submitted_token: str) -> None:
    session_token = request.session.get("csrf")
    if not session_token or not hmac.compare_digest(session_token, submitted_token):
        raise HTTPException(403, "Обновите страницу и попробуйте ещё раз")


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with connect() as connection:
        doctors = connection.execute("SELECT * FROM doctors ORDER BY id").fetchall()
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "request": request,
            "doctors": doctors,
            "today": today_local().isoformat(),
            "csrf": csrf_token(request),
        },
    )


@app.get("/api/calendar")
def calendar(doctor: int, month: str) -> dict[str, dict[str, int | bool]]:
    try:
        start = date.fromisoformat(month + "-01")
    except ValueError as exc:
        raise HTTPException(400, "Некорректный месяц") from exc
    with connect() as connection:
        if not connection.execute("SELECT 1 FROM doctors WHERE id=?", (doctor,)).fetchone():
            raise HTTPException(404, "Врач не найден")
        days: dict[str, dict[str, int | bool]] = {}
        current_day = start
        while current_day.month == start.month:
            day_text = current_day.isoformat()
            is_closed = (
                current_day < today_local()
                or current_day.weekday() >= 5
                or connection.execute(
                    "SELECT 1 FROM blocked WHERE doctor_id=? AND day=?",
                    (doctor, day_text),
                ).fetchone() is not None
            )
            free_count = 0 if is_closed else len(available(connection, doctor, day_text))
            days[day_text] = {
                "available": free_count,
                "fully_booked": not is_closed and free_count == 0,
                "closed": is_closed,
            }
            current_day += timedelta(days=1)
    return days


@app.get("/api/slots")
def slots(doctor: int, day: str) -> list[str]:
    with connect() as connection:
        if not connection.execute("SELECT 1 FROM doctors WHERE id=?", (doctor,)).fetchone():
            raise HTTPException(404, "Врач не найден")
        return available(connection, doctor, day)


@app.post("/book")
def book(
    request: Request,
    doctor: int = Form(...),
    day: str = Form(...),
    time: str = Form(...),
    name: str = Form(...),
    phone: str = Form(...),
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    verify_csrf(request, csrf_token_value)
    if not 2 <= len(name.strip()) <= 100 or not 5 <= len(phone.strip()) <= 30:
        raise HTTPException(400, "Проверьте имя и номер телефона")

    with connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("SELECT 1 FROM doctors WHERE id=?", (doctor,)).fetchone():
            raise HTTPException(404, "Врач не найден")
        if time not in available(connection, doctor, day):
            raise HTTPException(409, "Это время уже занято. Выберите другое.")
        connection.execute(
            "INSERT INTO appointments(doctor_id, day, time, name, phone) VALUES (?, ?, ?, ?, ?)",
            (doctor, day, time, name.strip(), phone.strip()),
        )
    return RedirectResponse("/?success=1", 303)


@app.get("/admin", response_class=HTMLResponse)
def dashboard(request: Request):
    if not request.session.get("admin"):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"request": request, "csrf": csrf_token(request)},
        )
    with connect() as connection:
        rows = connection.execute(
            "SELECT a.*, d.name AS doctor FROM appointments a "
            "JOIN doctors d ON a.doctor_id=d.id ORDER BY day, time"
        ).fetchall()
        doctors = connection.execute("SELECT * FROM doctors ORDER BY id").fetchall()
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "request": request,
            "rows": rows,
            "doctors": doctors,
            "csrf": csrf_token(request),
            "today": today_local().isoformat(),
        },
    )


@app.post("/admin/login")
def login(
    request: Request,
    password: str = Form(...),
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    verify_csrf(request, csrf_token_value)
    expected_password = os.environ.get("ADMIN_PASSWORD", "")
    if not expected_password or not hmac.compare_digest(password, expected_password):
        raise HTTPException(403, "Неверный пароль или пароль администратора не настроен")
    request.session.clear()
    request.session["admin"] = True
    return RedirectResponse("/admin", 303)


@app.post("/admin/logout")
def logout(
    request: Request,
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    require_admin(request)
    verify_csrf(request, csrf_token_value)
    request.session.clear()
    return RedirectResponse("/admin", 303)


@app.post("/admin/status")
def update_appointment_status(
    request: Request,
    appointment_id: int = Form(..., alias="id"),
    status: str = Form(...),
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    require_admin(request)
    verify_csrf(request, csrf_token_value)
    if status not in ("pending", "confirmed", "cancelled"):
        raise HTTPException(400, "Неизвестный статус записи")
    try:
        with connect() as connection:
            connection.execute(
                "UPDATE appointments SET status=? WHERE id=?", (status, appointment_id)
            )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Это время уже занято") from exc
    return RedirectResponse("/admin", 303)


@app.post("/admin/doctor")
def add_doctor(
    request: Request,
    name: str = Form(...),
    specialty: str = Form(...),
    price: int = Form(...),
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    require_admin(request)
    verify_csrf(request, csrf_token_value)
    if not name.strip() or not specialty.strip() or price < 0:
        raise HTTPException(400, "Проверьте данные врача и стоимость приёма")
    with connect() as connection:
        connection.execute(
            "INSERT INTO doctors(name, specialty, price) VALUES (?, ?, ?)",
            (name.strip(), specialty.strip(), price),
        )
    return RedirectResponse("/admin", 303)


@app.post("/admin/block")
def block_day(
    request: Request,
    doctor: int = Form(...),
    day: str = Form(...),
    csrf_token_value: str = Form(..., alias="csrf_token"),
):
    require_admin(request)
    verify_csrf(request, csrf_token_value)
    valid_day(day)
    with connect() as connection:
        if not connection.execute("SELECT 1 FROM doctors WHERE id=?", (doctor,)).fetchone():
            raise HTTPException(404, "Врач не найден")
        if connection.execute(
            "SELECT 1 FROM appointments WHERE doctor_id=? AND day=? AND status!='cancelled'",
            (doctor, day),
        ).fetchone():
            raise HTTPException(409, "Сначала отмените существующие записи")
        connection.execute("INSERT OR IGNORE INTO blocked VALUES (?, ?)", (doctor, day))
    return RedirectResponse("/admin", 303)
