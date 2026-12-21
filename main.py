import hmac
import json
from contextlib import contextmanager
import logging
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import Request as URLRequest, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("medika")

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

# Расписание по умолчанию: будни, с 09:00 до 18:00, шаг 30 минут.
SLOTS = [f"{hour:02}:{minute:02}" for hour in range(9, 18) for minute in (0, 30)]


def now_local() -> datetime:
    return datetime.now(CLINIC_TZ)


def today_local() -> date:
    return now_local().date()


@contextmanager
def connect():
    connection = sqlite3.connect(DB, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    try:
        yield connection
    except BaseException:
        connection.rollback()
        raise
    else:
        connection.commit()
    finally:
        connection.close()


def get_setting(key: str) -> str | None:
    with connect() as connection:
        row = connection.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with connect() as connection:
        connection.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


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
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS active_slot
        ON appointments(doctor_id, day, time) WHERE status != 'cancelled';
        CREATE TABLE IF NOT EXISTS blocked (
            doctor_id INTEGER NOT NULL REFERENCES doctors(id),
            day TEXT NOT NULL,
            PRIMARY KEY(doctor_id, day)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Мягкая миграция старой базы: если created_at не было, добавляем его.
    appointment_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(appointments)")
    }
    if "created_at" not in appointment_columns:
        # SQLite не разрешает CURRENT_TIMESTAMP как динамический DEFAULT в ALTER TABLE.
        connection.execute("ALTER TABLE appointments ADD COLUMN created_at TEXT")
        connection.execute(
            "UPDATE appointments SET created_at=CURRENT_TIMESTAMP WHERE created_at IS NULL"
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


def valid_day(day_value: str) -> date:
    try:
        return date.fromisoformat(day_value)
    except ValueError as exc:
        raise HTTPException(400, "Некорректная дата") from exc


def available(connection: sqlite3.Connection, doctor_id: int, day_value: str) -> list[str]:
    chosen_day = valid_day(day_value)
    is_blocked = connection.execute(
        "SELECT 1 FROM blocked WHERE doctor_id=? AND day=?",
        (doctor_id, day_value),
    ).fetchone()
    if chosen_day < today_local() or chosen_day.weekday() >= 5 or is_blocked:
        return []

    busy = {
        row["time"]
        for row in connection.execute(
            "SELECT time FROM appointments "
            "WHERE doctor_id=? AND day=? AND status!='cancelled'",
            (doctor_id, day_value),
        )
    }
    current_time = now_local()
    free = []
    for slot in SLOTS:
        slot_datetime = datetime.fromisoformat(
            f"{day_value}T{slot}"
        ).replace(tzinfo=CLINIC_TZ)
        if slot not in busy and slot_datetime > current_time:
            free.append(slot)
    return free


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


def telegram_api(method: str, payload: dict) -> dict:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = URLRequest(
        f"https://api.telegram.org/bot{token}/{method}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API: {result}")
    return result.get("result", {})


def register_telegram_webhook() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    webhook_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    public_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if not token:
        logger.info("Telegram отключён: TELEGRAM_BOT_TOKEN не задан.")
        return
    if not webhook_secret or not public_domain:
        logger.warning(
            "Telegram пока не подключён: проверь TELEGRAM_WEBHOOK_SECRET и домен Railway."
        )
        return
    try:
        telegram_api(
            "setWebhook",
            {
                "url": f"https://{public_domain}/telegram/webhook",
                "secret_token": webhook_secret,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        logger.info("Telegram webhook зарегистрирован.")
    except Exception:
        logger.exception("Не удалось зарегистрировать Telegram webhook.")


@app.on_event("startup")
def startup() -> None:
    register_telegram_webhook()


def send_booking_to_telegram(appointment_id: int) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    admin_chat_id = get_setting("telegram_admin_chat_id")
    if not token or not admin_chat_id:
        logger.info(
            "Заявка #%s сохранена. Telegram-уведомление пропущено: бот ещё не подключён.",
            appointment_id,
        )
        return

    with connect() as connection:
        appointment = connection.execute(
            "SELECT a.*, d.name AS doctor, d.specialty "
            "FROM appointments a JOIN doctors d ON d.id=a.doctor_id "
            "WHERE a.id=?",
            (appointment_id,),
        ).fetchone()
    if not appointment:
        return

    day_formatted = datetime.strptime(appointment["day"], "%Y-%m-%d").strftime("%d.%m.%Y")
    message = (
        f"Новая запись в клинику «Медика»\n"
        f"Заявка: #{appointment_id}\n"
        f"Пациент: {appointment['name']}\n"
        f"Телефон: {appointment['phone']}\n"
        f"Врач: {appointment['doctor']} ({appointment['specialty']})\n"
        f"Дата: {day_formatted}\n"
        f"Время: {appointment['time']}\n"
        f"Статус: ожидает подтверждения"
    )
    keyboard = {
        "inline_keyboard": [[
            {"text": "✅ Подтвердить", "callback_data": f"confirm:{appointment_id}"},
            {"text": "❌ Отменить", "callback_data": f"cancel:{appointment_id}"},
        ]]
    }
    try:
        telegram_api(
            "sendMessage",
            {"chat_id": admin_chat_id, "text": message, "reply_markup": keyboard},
        )
        logger.info("Telegram: отправлено уведомление о заявке #%s.", appointment_id)
    except Exception:
        # Ошибка уведомления не отменяет запись в базе.
        logger.exception("Не удалось отправить Telegram-уведомление о заявке #%s.", appointment_id)


def telegram_reply(chat_id: str | int, text: str) -> None:
    try:
        telegram_api("sendMessage", {"chat_id": chat_id, "text": text})
    except Exception:
        logger.exception("Не удалось отправить ответ Telegram.")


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

    try:
        with connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute(
                "SELECT 1 FROM doctors WHERE id=?", (doctor,)
            ).fetchone():
                raise HTTPException(404, "Врач не найден")
            if time not in available(connection, doctor, day):
                raise HTTPException(409, "Это время уже занято. Выберите другое.")
            cursor = connection.execute(
                "INSERT INTO appointments(doctor_id, day, time, name, phone) "
                "VALUES (?, ?, ?, ?, ?)",
                (doctor, day, time, name.strip(), phone.strip()),
            )
            appointment_id = cursor.lastrowid
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            409, "Это время только что занял другой пациент. Выберите другое."
        ) from exc

    # База уже сохранила запись. Уведомление отправляется отдельно и не влияет на запись.
    send_booking_to_telegram(appointment_id)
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
            "JOIN doctors d ON a.doctor_id=d.id "
            "ORDER BY CASE a.status WHEN 'pending' THEN 0 WHEN 'confirmed' THEN 1 ELSE 2 END, day, time"
        ).fetchall()
        doctors = connection.execute("SELECT * FROM doctors ORDER BY id").fetchall()
        counts = {
            row["status"]: row["total"]
            for row in connection.execute(
                "SELECT status, COUNT(*) AS total FROM appointments GROUP BY status"
            )
        }
    telegram_enabled = bool(
        os.environ.get("TELEGRAM_BOT_TOKEN")
        and os.environ.get("TELEGRAM_WEBHOOK_SECRET")
    )
    telegram_connected = bool(get_setting("telegram_admin_chat_id"))
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "request": request,
            "rows": rows,
            "doctors": doctors,
            "csrf": csrf_token(request),
            "today": today_local().isoformat(),
            "counts": counts,
            "telegram_enabled": telegram_enabled,
            "telegram_connected": telegram_connected,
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
            cursor = connection.execute(
                "UPDATE appointments SET status=? WHERE id=?",
                (status, appointment_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(404, "Запись не найдена")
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
        connection.execute(
            "INSERT OR IGNORE INTO blocked(doctor_id, day) VALUES (?, ?)", (doctor, day)
        )
    return RedirectResponse("/admin", 303)


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    expected_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected_secret or not hmac.compare_digest(expected_secret, received_secret):
        raise HTTPException(403, "Недействительный секрет webhook")

    update = await request.json()
    message = update.get("message")
    if message:
        chat = message.get("chat", {})
        chat_id = str(chat.get("id", ""))
        if chat.get("type") != "private" or not chat_id:
            return {"ok": True}
        text = (message.get("text") or "").strip()

        if text.startswith("/claim "):
            supplied_code = text.split(maxsplit=1)[1].strip()
            expected_code = os.environ.get("TELEGRAM_SETUP_CODE", "").strip()
            if not expected_code or not hmac.compare_digest(expected_code, supplied_code):
                telegram_reply(chat_id, "Код подключения неверный. Проверьте TELEGRAM_SETUP_CODE в Railway.")
                return {"ok": True}
            current_admin = get_setting("telegram_admin_chat_id")
            if current_admin and current_admin != chat_id:
                telegram_reply(chat_id, "Бот уже подключён к другому чату администратора.")
                return {"ok": True}
            set_setting("telegram_admin_chat_id", chat_id)
            telegram_reply(
                chat_id,
                "✅ Медика подключена! Теперь новые заявки будут приходить сюда. "
                "В сообщениях будут кнопки подтверждения и отмены приёма.",
            )
        elif text.startswith("/start"):
            telegram_reply(
                chat_id,
                "Бот уведомлений клиники «Медика».\n"
                "Для подключения чата администратора отправьте команду:\n"
                "/claim ВАШ_КОД_ПОДКЛЮЧЕНИЯ",
            )
        elif text.startswith("/unlink"):
            if get_setting("telegram_admin_chat_id") == chat_id:
                with connect() as connection:
                    connection.execute(
                        "DELETE FROM settings WHERE key='telegram_admin_chat_id'"
                    )
                telegram_reply(chat_id, "Уведомления отключены для этого чата.")
            else:
                telegram_reply(chat_id, "Этот чат не подключён как администратор.")
        else:
            telegram_reply(chat_id, "Доступные команды: /start и /unlink.")
        return {"ok": True}

    callback = update.get("callback_query")
    if callback:
        callback_id = callback.get("id")
        callback_message = callback.get("message", {})
        callback_chat_id = str(callback_message.get("chat", {}).get("id", ""))
        admin_chat_id = get_setting("telegram_admin_chat_id")
        if not admin_chat_id or callback_chat_id != admin_chat_id:
            if callback_id:
                telegram_api("answerCallbackQuery", {
                    "callback_query_id": callback_id,
                    "text": "Нет доступа к управлению записями.",
                    "show_alert": True,
                })
            return {"ok": True}

        try:
            action, appointment_text = callback.get("data", "").split(":", 1)
            appointment_id = int(appointment_text)
        except (ValueError, TypeError):
            return {"ok": True}

        new_status = {"confirm": "confirmed", "cancel": "cancelled"}.get(action)
        if not new_status:
            return {"ok": True}

        with connect() as connection:
            appointment = connection.execute(
                "SELECT status FROM appointments WHERE id=?", (appointment_id,)
            ).fetchone()
            if not appointment:
                result_text = "Запись не найдена."
            elif appointment["status"] != "pending":
                result_text = f"Эта запись уже обработана. Статус: {appointment['status']}."
            else:
                connection.execute(
                    "UPDATE appointments SET status=? WHERE id=?",
                    (new_status, appointment_id),
                )
                result_text = (
                    f"✅ Запись #{appointment_id} подтверждена."
                    if new_status == "confirmed"
                    else f"❌ Запись #{appointment_id} отменена. Время снова доступно."
                )

        try:
            telegram_api(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": result_text},
            )
            telegram_api(
                "editMessageText",
                {
                    "chat_id": callback_chat_id,
                    "message_id": callback_message.get("message_id"),
                    "text": (callback_message.get("text") or "") + "\n\n" + result_text,
                },
            )
        except Exception:
            logger.exception("Не удалось обновить Telegram-сообщение после действия с заявкой.")
        return {"ok": True}

    return {"ok": True}
