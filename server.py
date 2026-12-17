import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Hostel Smart Laundry API")

DB_PATH = "laundry.db"
WASH_PRICE = 25
WASH_DURATION_MINUTES = 35


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            phone TEXT PRIMARY KEY,
            pin_hash TEXT NOT NULL,
            balance INTEGER DEFAULT 0,
            token TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS machines (
            machine_id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            status TEXT DEFAULT 'IDLE',
            current_user TEXT,
            end_time TEXT
        )
    """)
    machines_seed = [
        ("M01", "Machine M01 (Top Load 10kg)"),
        ("M02", "Machine M02 (Top Load 10kg)"),
    ]
    for m_id, label in machines_seed:
        cur.execute(
            "INSERT OR IGNORE INTO machines (machine_id, label, status) VALUES (?, ?, 'IDLE')",
            (m_id, label),
        )
    conn.commit()
    conn.close()


init_db()


def hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode("utf-8")).hexdigest()


def get_current_user(authorization: str, conn: sqlite3.Connection):
    token = authorization.replace("Bearer ", "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing session token")
    user = conn.execute("SELECT * FROM users WHERE token = ?", (token,)).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Session expired. Please log in again.")
    return user


class AuthRequest(BaseModel):
    phone: str = Field(..., pattern=r"^\d{10}$")
    pin: str = Field(..., pattern=r"^\d{4}$")


class TopupRequest(BaseModel):
    amount: int = Field(..., ge=10, le=2000)


@app.get("/", response_class=HTMLResponse)
def serve_frontend():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/api/auth")
def login_or_register(req: AuthRequest):
    conn = get_db()
    cur = conn.cursor()
    user = cur.execute("SELECT * FROM users WHERE phone = ?", (req.phone,)).fetchone()
    token = secrets.token_hex(16)

    if user is None:
        cur.execute(
            "INSERT INTO users (phone, pin_hash, balance, token) VALUES (?, ?, 0, ?)",
            (req.phone, hash_pin(req.pin), token),
        )
        balance = 0
        is_new = True
    else:
        if user["pin_hash"] != hash_pin(req.pin):
            conn.close()
            raise HTTPException(status_code=401, detail="Incorrect 4-digit PIN")
        cur.execute("UPDATE users SET token = ? WHERE phone = ?", (token, req.phone))
        balance = user["balance"]
        is_new = False

    conn.commit()
    conn.close()
    return {"phone": req.phone, "balance": balance, "token": token, "is_new": is_new}


@app.get("/api/dashboard")
def get_dashboard(authorization: str = Header(default="")):
    conn = get_db()
    try:
        user = get_current_user(authorization, conn)
        machines = [dict(row) for row in conn.execute("SELECT * FROM machines").fetchall()]
        return {
            "phone": user["phone"],
            "balance": user["balance"],
            "wash_price": WASH_PRICE,
            "machines": machines,
        }
    finally:
        conn.close()


@app.post("/api/wallet/topup")
def topup_wallet(req: TopupRequest, authorization: str = Header(default="")):
    conn = get_db()
    try:
        user = get_current_user(authorization, conn)
        new_balance = user["balance"] + req.amount
        conn.execute(
            "UPDATE users SET balance = ? WHERE phone = ?",
            (new_balance, user["phone"]),
        )
        conn.commit()
        return {"balance": new_balance}
    finally:
        conn.close()


@app.post("/api/machines/{machine_id}/unlock")
def unlock_machine(machine_id: str, authorization: str = Header(default="")):
    machine_id = machine_id.upper()
    conn = get_db()
    try:
        user = get_current_user(authorization, conn)
        machine = conn.execute(
            "SELECT * FROM machines WHERE machine_id = ?", (machine_id,)
        ).fetchone()
        if not machine:
            raise HTTPException(status_code=404, detail="Machine not found")
        if machine["status"] != "IDLE":
            raise HTTPException(status_code=400, detail="Machine is currently busy")
        if user["balance"] < WASH_PRICE:
            raise HTTPException(status_code=400, detail="Insufficient wallet balance")

        end_time = (
            datetime.now(timezone.utc) + timedelta(minutes=WASH_DURATION_MINUTES)
        ).isoformat()

        conn.execute(
            "UPDATE users SET balance = balance - ? WHERE phone = ?",
            (WASH_PRICE, user["phone"]),
        )
        conn.execute(
            """
            UPDATE machines
            SET status = 'ACTIVE', current_user = ?, end_time = ?
            WHERE machine_id = ?
            """,
            (user["phone"], end_time, machine_id),
        )
        conn.commit()
        return {"status": "ACTIVE", "machine_id": machine_id, "end_time": end_time}
    finally:
        conn.close()


@app.post("/api/machines/{machine_id}/pickup")
def confirm_pickup(machine_id: str, authorization: str = Header(default="")):
    machine_id = machine_id.upper()
    conn = get_db()
    try:
        user = get_current_user(authorization, conn)
        machine = conn.execute(
            "SELECT * FROM machines WHERE machine_id = ?", (machine_id,)
        ).fetchone()
        if not machine:
            raise HTTPException(status_code=404, detail="Machine not found")
        if machine["current_user"] and machine["current_user"] != user["phone"]:
            raise HTTPException(status_code=403, detail="Only the active user can release this machine")

        conn.execute(
            """
            UPDATE machines
            SET status = 'IDLE', current_user = NULL, end_time = NULL
            WHERE machine_id = ?
            """,
            (machine_id,),
        )
        conn.commit()
        return {"status": "IDLE", "machine_id": machine_id}
    finally:
        conn.close()


# --- Endpoints called by ESP32 (or simulate_esp32.py) ---
@app.get("/api/machines/{machine_id}")
def poll_machine(machine_id: str):
    conn = get_db()
    machine = conn.execute(
        "SELECT machine_id, status, end_time FROM machines WHERE machine_id = ?",
        (machine_id.upper(),),
    ).fetchone()
    conn.close()
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    return dict(machine)


@app.post("/api/machines/{machine_id}/complete")
def mark_complete(machine_id: str):
    conn = get_db()
    conn.execute(
        "UPDATE machines SET status = 'COMPLETED' WHERE machine_id = ?",
        (machine_id.upper(),),
    )
    conn.commit()
    conn.close()
    return {"status": "COMPLETED", "machine_id": machine_id.upper()}
    