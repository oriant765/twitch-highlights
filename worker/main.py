import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, urlencode, parse_qs

import psycopg
import httpx
from fastapi import BackgroundTasks, Cookie, FastAPI, File, Form, Header, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, HttpUrl
from groq_pipeline import prepare_groq_chunks, transcribe_pending_chunks
from gemini_video_pipeline import analyze_video, GeminiKeysExhausted
from segment_pipeline import create_segments_from_clips

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("twitch-highlights-worker")

app = FastAPI(title="Oriant Twitch Highlights Worker", version="0.2.2")
_RECOVERY_TASKS = set()
_RECOVERY_LOOP_TASK = None
_GEMINI_RECOVERY_LOOP_TASK = None
_GEMINI_RECOVERY_JOB_IDS = set()
_SEGMENT_RECOVERY_LOOP_TASK = None
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https://[a-z0-9-]+\.vercel\.app",
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["content-type", "x-client-key", "x-upload-expires", "x-upload-signature"],
)
WORKER_API_SECRET = os.getenv("WORKER_API_SECRET", "")
WORKER_ID = os.getenv("WORKER_ID", "primary").strip().lower()
# One CPU/memory-heavy pipeline at a time per worker; shared by highlights and segmentation.
WORKER_TASK_LOCK = threading.Lock()
SECONDARY_WORKER_URL = os.getenv("SECONDARY_WORKER_URL", "").rstrip("/")
DATABASE_URL = os.getenv("DATABASE_URL", "")
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "")
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://twitch-highlights.vercel.app").rstrip("/")
AUTH_SESSION_COOKIE = "oriant_session"
AUTH_STATE_COOKIE = "oriant_oauth_state"
HF_TOKEN = os.getenv("HF_TOKEN", "")
HF_BUCKET = os.getenv("HF_BUCKET", "oriant765/twitch-highlights-vods")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
MAX_DOWNLOAD_GB = float(os.getenv("MAX_DOWNLOAD_GB", "18"))
MAX_UPLOAD_GB = float(os.getenv("MAX_UPLOAD_GB", str(MAX_DOWNLOAD_GB)))
QUALITY_HEIGHTS = {"1080p": 1080, "720p": 720, "480p": 480}
HIGHLIGHT_WORDS = {
    "wow", "what", "no", "yes", "omg", "crazy", "insane", "amazing",
    "unbelievable", "lets go", "let's go", "nice", "clutch", "gg",
    "боже", "ого", "ничего", "жесть", "капец", "офигеть", "невероятно",
    "красиво", "изи", "победа", "ура", "ахах", "хаха", "лол", "нет",
    "да ладно", "что", "вот это", "погнали", "есть"
}

class JobRequest(BaseModel):
    vod_url: HttpUrl
    target_percent: int = Field(default=30, ge=30, le=30)
    quality: str = "1080p"


class InternalProcessJobRequest(BaseModel):
    job_id: str


class InternalProcessSegmentJobRequest(BaseModel):
    segment_job_id: str

def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL, connect_timeout=15)

def require_secret(value: str):
    if not WORKER_API_SECRET or value != WORKER_API_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

def client_hash(value: str) -> str:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=401, detail="Valid client key required")
    return hashlib.sha256(value.encode()).hexdigest()


def reserve_user_credit(conn, user_id, credit_type: str, reason: str, reference_id: str):
    columns = {"highlights": "credits_highlights", "segments": "credits_segments"}
    column = columns.get(credit_type)
    if not column:
        raise ValueError("Unsupported credit type")
    inserted = conn.execute(
        """INSERT INTO twitch_highlights.credit_ledger
           (user_id, credit_type, amount, reason, reference_id)
           VALUES (%s, %s, -1, %s, %s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (user_id, credit_type, reason, reference_id)
    ).fetchone()
    if not inserted:
        return
    updated = conn.execute(
        f"""UPDATE twitch_highlights.users
            SET {column} = {column} - 1, updated_at = now()
            WHERE id = %s AND {column} > 0 RETURNING id""",
        (user_id,)
    ).fetchone()
    if not updated:
        raise HTTPException(status_code=402, detail="Недостаточно кредитов. Пополни баланс в окне аккаунта.")


def refund_user_credit(conn, user_id, credit_type: str, debit_reason: str,
                       refund_reason: str, reference_id: str):
    columns = {"highlights": "credits_highlights", "segments": "credits_segments"}
    column = columns.get(credit_type)
    if not user_id or not column:
        return
    debit = conn.execute(
        """SELECT 1 FROM twitch_highlights.credit_ledger
           WHERE user_id = %s AND credit_type = %s AND reason = %s
             AND reference_id = %s AND amount = -1""",
        (user_id, credit_type, debit_reason, reference_id)
    ).fetchone()
    if not debit:
        return
    inserted = conn.execute(
        """INSERT INTO twitch_highlights.credit_ledger
           (user_id, credit_type, amount, reason, reference_id)
           VALUES (%s, %s, 1, %s, %s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (user_id, credit_type, refund_reason, reference_id)
    ).fetchone()
    if inserted:
        conn.execute(
            f"UPDATE twitch_highlights.users SET {column} = {column} + 1, updated_at = now() WHERE id = %s",
            (user_id,)
        )


def auth_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def github_api_request(url: str, token: str = "", form_data=None):
    headers = {"Accept": "application/json", "User-Agent": "Oriant-Twitch-Highlights"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = urlencode(form_data).encode() if form_data is not None else None
    if form_data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode("utf-8"))


def get_session_user(token: str):
    if not token:
        return None
    token_hash = auth_token_hash(token)
    with db() as conn:
        row = conn.execute(
            """SELECT u.id, u.github_login, u.display_name, u.email, u.avatar_url,
                      u.client_key, s.id
               FROM twitch_highlights.user_sessions s
               JOIN twitch_highlights.users u ON u.id = s.user_id
               WHERE s.token_hash = %s AND s.expires_at > now()""",
            (token_hash,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE twitch_highlights.user_sessions SET last_seen_at = now() WHERE id = %s",
                (row[6],)
            )
    if not row:
        return None
    return {
        "id": str(row[0]), "github_login": row[1], "name": row[2],
        "email": row[3], "avatar_url": row[4], "client_key": str(row[5])
    }


@app.get("/auth/sso/start")
def auth_sso_start(
    return_to: str = "",
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    allowed_return = "https://chess-highlights-brown.vercel.app/api/auth/callback"
    if return_to != allowed_return:
        raise HTTPException(status_code=400, detail="Invalid SSO return URL")
    user = get_session_user(oriant_session)
    if user:
        code = secrets.token_urlsafe(32)
        with db() as conn:
            conn.execute(
                """INSERT INTO twitch_highlights.sso_codes (token_hash, user_id, expires_at)
                   VALUES (%s, %s, now() + interval '2 minutes')""",
                (auth_token_hash(code), user["id"])
            )
        return RedirectResponse(f"{return_to}?code={code}", status_code=302)

    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
    state = secrets.token_urlsafe(32)
    query = urlencode({
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": f"{APP_BASE_URL}/api/auth/callback",
        "scope": "read:user user:email",
        "state": state,
        "allow_signup": "true"
    })
    response = RedirectResponse(f"https://github.com/login/oauth/authorize?{query}", status_code=302)
    response.set_cookie(
        AUTH_STATE_COOKIE, state, max_age=600, httponly=True, secure=True,
        samesite="lax", path="/api/auth"
    )
    response.set_cookie(
        "oriant_sso_return", return_to, max_age=600, httponly=True, secure=True,
        samesite="lax", path="/api/auth"
    )
    return response


@app.post("/auth/sso/redeem")
def auth_sso_redeem(payload: dict, x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    code = payload.get("code") if isinstance(payload, dict) else None
    if not isinstance(code, str) or len(code) < 32 or len(code) > 256:
        raise HTTPException(status_code=400, detail="Invalid SSO code")
    with db() as conn:
        row = conn.execute(
            """DELETE FROM twitch_highlights.sso_codes
               WHERE token_hash = %s AND expires_at > now()
               RETURNING user_id""",
            (auth_token_hash(code),)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="SSO code is invalid or expired")
        user = conn.execute(
            """SELECT id, github_login, display_name, email, avatar_url
               FROM twitch_highlights.users WHERE id = %s""",
            (row[0],)
        ).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Account not found")
    return {"user": {
        "id": str(user[0]), "github_login": user[1], "name": user[2],
        "email": user[3], "avatar_url": user[4]
    }}


@app.get("/auth/github/start")
def auth_github_start(x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
    state = secrets.token_urlsafe(32)
    redirect_uri = f"{APP_BASE_URL}/api/auth/callback"
    query = urlencode({
        "client_id": GITHUB_CLIENT_ID, "redirect_uri": redirect_uri,
        "scope": "read:user user:email", "state": state, "allow_signup": "true"
    })
    response = RedirectResponse(f"https://github.com/login/oauth/authorize?{query}", status_code=302)
    response.set_cookie(
        AUTH_STATE_COOKIE, state, max_age=600, httponly=True, secure=True,
        samesite="lax", path="/api/auth"
    )
    return response


@app.get("/auth/callback")
def auth_github_callback(
    code: str = "",
    state: str = "",
    oriant_oauth_state: str = Cookie(default=""),
    oriant_sso_return: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
    if not code or not state or not oriant_oauth_state or not secrets.compare_digest(state, oriant_oauth_state):
        raise HTTPException(status_code=400, detail="GitHub sign-in state is invalid or expired")
    try:
        token_data = github_api_request(
            "https://github.com/login/oauth/access_token",
            form_data={
                "client_id": GITHUB_CLIENT_ID, "client_secret": GITHUB_CLIENT_SECRET,
                "code": code, "redirect_uri": f"{APP_BASE_URL}/api/auth/callback"
            }
        )
        access_token = token_data.get("access_token")
        if not access_token:
            raise RuntimeError("GitHub did not return an access token")
        profile = github_api_request("https://api.github.com/user", token=access_token)
        email = profile.get("email")
        if not email:
            try:
                emails = github_api_request("https://api.github.com/user/emails", token=access_token)
                preferred = next((item for item in emails if item.get("primary") and item.get("verified")), None)
                email = preferred.get("email") if preferred else None
            except Exception:
                logger.warning("Could not retrieve verified GitHub email for account %s", profile.get("id"))
        github_id = int(profile["id"])
        login = str(profile.get("login") or "")
        if not login:
            raise RuntimeError("GitHub profile did not include a login")
        display_name = profile.get("name") or login
        avatar_url = profile.get("avatar_url")
        with db() as conn:
            conn.execute("DELETE FROM twitch_highlights.user_sessions WHERE expires_at <= now()")
            user = conn.execute(
                """INSERT INTO twitch_highlights.users
                   (github_id, github_login, display_name, email, avatar_url, last_login_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, now(), now())
                   ON CONFLICT (github_id) DO UPDATE SET
                     github_login = EXCLUDED.github_login,
                     display_name = EXCLUDED.display_name,
                     email = COALESCE(EXCLUDED.email, twitch_highlights.users.email),
                     avatar_url = EXCLUDED.avatar_url,
                     last_login_at = now(), updated_at = now()
                   RETURNING id, github_login, display_name, email, avatar_url, client_key""",
                (github_id, login, display_name, email, avatar_url)
            ).fetchone()
            session_token = secrets.token_urlsafe(48)
            conn.execute(
                """INSERT INTO twitch_highlights.user_sessions (user_id, token_hash, expires_at)
                   VALUES (%s, %s, now() + interval '30 days')""",
                (user[0], auth_token_hash(session_token))
            )
        sso_return = "https://chess-highlights-brown.vercel.app/api/auth/callback"
        if oriant_sso_return == sso_return:
            sso_code = secrets.token_urlsafe(32)
            with db() as conn:
                conn.execute(
                    """INSERT INTO twitch_highlights.sso_codes (token_hash, user_id, expires_at)
                       VALUES (%s, %s, now() + interval '2 minutes')""",
                    (auth_token_hash(sso_code), user[0])
                )
            response = RedirectResponse(f"{sso_return}?code={sso_code}", status_code=302)
        else:
            response = RedirectResponse(f"{APP_BASE_URL}/", status_code=302)
        response.set_cookie(
            AUTH_SESSION_COOKIE, session_token, max_age=30 * 24 * 60 * 60,
            httponly=True, secure=True, samesite="lax", path="/"
        )
        response.delete_cookie(AUTH_STATE_COOKIE, path="/api/auth", secure=True, httponly=True, samesite="lax")
        response.delete_cookie("oriant_sso_return", path="/api/auth", secure=True, httponly=True, samesite="lax")
        return response
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("GitHub OAuth callback failed")
        raise HTTPException(status_code=502, detail=f"GitHub sign-in failed: {str(exc)[:250]}")



YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
PACKAGE_PRICE = "7.00"


def yookassa_api_request(path: str, method: str = "GET", payload=None, idempotence_key: str = ""):
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        raise RuntimeError("YooKassa credentials are not configured")
    credentials = base64.b64encode(f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}".encode()).decode()
    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Oriant-Twitch-Highlights"
    }
    if idempotence_key:
        headers["Idempotence-Key"] = idempotence_key
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        f"https://api.yookassa.ru/v3{path}", data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        if hasattr(exc, "read"):
            detail = exc.read().decode("utf-8", "replace")
            logger.error("YooKassa API error: %s", detail[:1200])
        raise


@app.post("/payments/create")
def create_package_payment(
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        raise HTTPException(status_code=401, detail="Войди через GitHub, чтобы купить пакет.")
    order_id = str(uuid.uuid4())
    idempotency_key = str(uuid.uuid4())
    return_url = f"{APP_BASE_URL}/?payment_id={order_id}"
    with db() as conn:
        conn.execute(
            """INSERT INTO twitch_highlights.payments
               (id, user_id, provider, idempotency_key, amount, currency, status)
               VALUES (%s, %s, 'yookassa', %s, %s, 'RUB', 'pending')""",
            (order_id, user["id"], idempotency_key, PACKAGE_PRICE)
        )
    try:
        payment = yookassa_api_request(
            "/payments", method="POST", idempotence_key=idempotency_key,
            payload={
                "amount": {"value": PACKAGE_PRICE, "currency": "RUB"},
                "capture": True,
                "confirmation": {"type": "redirect", "return_url": return_url},
                "description": "Пакет Twitch Highlights — 1 нарезка и 1 сегментация",
                "metadata": {"order_id": order_id, "user_id": user["id"]}
            }
        )
        confirmation_url = (payment.get("confirmation") or {}).get("confirmation_url")
        if not payment.get("id") or not confirmation_url:
            raise RuntimeError("YooKassa did not return a confirmation URL")
        with db() as conn:
            conn.execute(
                """UPDATE twitch_highlights.payments
                   SET provider_payment_id = %s, status = %s, updated_at = now()
                   WHERE id = %s""",
                (payment["id"], payment.get("status", "pending"), order_id)
            )
        return {"ok": True, "payment_id": order_id, "confirmation_url": confirmation_url}
    except Exception:
        with db() as conn:
            conn.execute(
                """UPDATE twitch_highlights.payments
                   SET status = 'failed', updated_at = now() WHERE id = %s AND provider_payment_id IS NULL""",
                (order_id,)
            )
        logger.exception("Could not create YooKassa payment for order %s", order_id)
        raise HTTPException(status_code=502, detail="Не удалось создать платёж. Попробуй ещё раз.")



def settle_yookassa_payment(provider_payment_id: str, confirmed: dict):
    status = confirmed.get("status")
    if status == "canceled":
        with db() as conn:
            conn.execute(
                """UPDATE twitch_highlights.payments SET status = 'canceled', updated_at = now()
                   WHERE provider = 'yookassa' AND provider_payment_id = %s AND credited_at IS NULL""",
                (provider_payment_id,)
            )
        return {"status": "canceled", "credited": False}
    if status != "succeeded" or confirmed.get("paid") is not True:
        return {"status": status or "pending", "credited": False}
    amount = confirmed.get("amount") or {}
    metadata = confirmed.get("metadata") or {}
    order_id = metadata.get("order_id")
    if amount.get("value") != PACKAGE_PRICE or amount.get("currency") != "RUB" or not order_id:
        logger.error("YooKassa payment %s has unexpected amount or metadata", provider_payment_id)
        raise HTTPException(status_code=400, detail="Payment data mismatch")
    with db() as conn:
        payment_row = conn.execute(
            """SELECT id, user_id, amount, currency, credited_at
               FROM twitch_highlights.payments
               WHERE id = %s AND provider = 'yookassa' AND provider_payment_id = %s
               FOR UPDATE""",
            (order_id, provider_payment_id)
        ).fetchone()
        if not payment_row:
            raise HTTPException(status_code=404, detail="Payment order not found")
        payment_id, user_id, stored_amount, currency, credited_at = payment_row
        if str(stored_amount) not in {"7.00", "7"} or currency != "RUB":
            raise HTTPException(status_code=400, detail="Stored payment amount mismatch")
        if credited_at is None:
            conn.execute(
                """UPDATE twitch_highlights.users
                   SET credits_highlights = credits_highlights + 1,
                       credits_segments = credits_segments + 1,
                       updated_at = now()
                   WHERE id = %s""",
                (user_id,)
            )
            conn.execute(
                """INSERT INTO twitch_highlights.credit_ledger
                   (user_id, credit_type, amount, reason, reference_id)
                   VALUES (%s, 'highlights', 1, 'package_purchase', %s),
                          (%s, 'segments', 1, 'package_purchase', %s)
                   ON CONFLICT DO NOTHING""",
                (user_id, str(payment_id), user_id, str(payment_id))
            )
            conn.execute(
                """UPDATE twitch_highlights.payments
                   SET status = 'succeeded', credited_at = now(), updated_at = now()
                   WHERE id = %s""",
                (payment_id,)
            )
    with db() as conn:
        result = conn.execute(
            "SELECT status, credited_at FROM twitch_highlights.payments WHERE id = %s",
            (order_id,)
        ).fetchone()
    return {"status": result[0], "credited": result[1] is not None}


@app.get("/payments/status/{order_id}")
def get_payment_status(
    order_id: str,
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")
    with db() as conn:
        row = conn.execute(
            """SELECT provider_payment_id, status, credited_at
               FROM twitch_highlights.payments
               WHERE id = %s AND user_id = %s""",
            (order_id, user["id"])
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Payment not found")
    provider_payment_id, stored_status, credited_at = row
    if credited_at is not None:
        return {"status": "succeeded", "credited": True}
    if provider_payment_id:
        try:
            confirmed = yookassa_api_request(f"/payments/{provider_payment_id}")
            result = settle_yookassa_payment(provider_payment_id, confirmed)
            return result
        except HTTPException:
            raise
        except Exception:
            logger.exception("Could not poll YooKassa status for payment %s", provider_payment_id)
            # A temporary provider error must not mark a valid payment as failed.
    return {"status": stored_status or "pending", "credited": False}


@app.post("/payments/yookassa/webhook")
def yookassa_webhook(payload: dict):
    event = payload.get("event")
    obj = payload.get("object") or {}
    provider_payment_id = obj.get("id")
    if not provider_payment_id:
        return {"ok": True}
    if event not in {"payment.succeeded", "payment.canceled"}:
        return {"ok": True}
    # Never trust webhook fields alone: fetch the payment directly from YooKassa.
    try:
        confirmed = yookassa_api_request(f"/payments/{provider_payment_id}")
        settle_yookassa_payment(provider_payment_id, confirmed)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not verify YooKassa webhook for payment %s", provider_payment_id)
        raise HTTPException(status_code=503, detail="Payment verification temporarily unavailable")
    return {"ok": True}


class RedeemTokenRequest(BaseModel):
    token: str = Field(min_length=10, max_length=160)


@app.get("/credits")
def get_credits(
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")
    with db() as conn:
        row = conn.execute(
            """SELECT credits_highlights, credits_segments
               FROM twitch_highlights.users WHERE id = %s""",
            (user["id"],)
        ).fetchone()
    return {"credits": {"highlights": row[0], "segments": row[1]} if row else {"highlights": 0, "segments": 0}}


@app.post("/credits/redeem")
def redeem_highlights_token(
    payload: RedeemTokenRequest,
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        raise HTTPException(status_code=401, detail="Войди в аккаунт, чтобы активировать токен.")
    token_hash = hashlib.sha256(payload.token.strip().encode()).hexdigest()
    with db() as conn:
        token_row = conn.execute(
            """SELECT id, credits_highlights, credits_segments, expires_at, redeemed_at
               FROM twitch_highlights.redeem_tokens
               WHERE token_hash = %s
               FOR UPDATE""",
            (token_hash,)
        ).fetchone()
        if not token_row:
            raise HTTPException(status_code=404, detail="Токен не найден. Проверь код.")
        token_id, highlights, segments, expires_at, redeemed_at = token_row
        if redeemed_at is not None:
            raise HTTPException(status_code=409, detail="Этот токен уже использован.")
        if expires_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=410, detail="Срок действия токена истёк.")
        conn.execute(
            """UPDATE twitch_highlights.users
               SET credits_highlights = credits_highlights + %s,
                   credits_segments = credits_segments + %s,
                   updated_at = now()
               WHERE id = %s""",
            (highlights, segments, user["id"])
        )
        if highlights:
            conn.execute(
                """INSERT INTO twitch_highlights.credit_ledger
                   (user_id, credit_type, amount, reason, reference_id)
                   VALUES (%s, 'highlights', %s, 'token_redeem', %s)
                   ON CONFLICT DO NOTHING""",
                (user["id"], highlights, str(token_id))
            )
        if segments:
            conn.execute(
                """INSERT INTO twitch_highlights.credit_ledger
                   (user_id, credit_type, amount, reason, reference_id)
                   VALUES (%s, 'segments', %s, 'token_redeem', %s)
                   ON CONFLICT DO NOTHING""",
                (user["id"], segments, str(token_id))
            )
        conn.execute(
            """UPDATE twitch_highlights.redeem_tokens
               SET redeemed_by = %s, redeemed_at = now()
               WHERE id = %s""",
            (user["id"], token_id)
        )
        balances = conn.execute(
            """SELECT credits_highlights, credits_segments
               FROM twitch_highlights.users WHERE id = %s""",
            (user["id"],)
        ).fetchone()
    return {
        "ok": True,
        "added": {"highlights": highlights, "segments": segments},
        "credits": {"highlights": balances[0], "segments": balances[1]}
    }


@app.get("/auth/me")
def auth_me(oriant_session: str = Cookie(default=""), x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        return {"user": None}
    return {"user": {key: value for key, value in user.items() if key != "client_key"}}


@app.get("/auth/session")
def auth_session(
    oriant_session: str = Cookie(default=""),
    x_worker_secret: str = Header(default=""),
    x_guest_client_key: str = Header(default="")
):
    require_secret(x_worker_secret)
    user = get_session_user(oriant_session)
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")
    if x_guest_client_key and x_guest_client_key != user["client_key"]:
        try:
            guest_hash = client_hash(x_guest_client_key)
            account_hash = client_hash(user["client_key"])
            with db() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.jobs
                       SET client_key_hash = %s, user_id = COALESCE(user_id, %s)
                       WHERE client_key_hash = %s""",
                    (account_hash, user["id"], guest_hash)
                )
        except HTTPException:
            pass
    return {"user": user}


@app.post("/auth/logout")
def auth_logout(response: Response, oriant_session: str = Cookie(default=""), x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    if oriant_session:
        with db() as conn:
            conn.execute(
                "DELETE FROM twitch_highlights.user_sessions WHERE token_hash = %s",
                (auth_token_hash(oriant_session),)
            )
    response.delete_cookie(AUTH_SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return {"ok": True}


def is_hf_s3_video_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.port not in (None, 443)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.s3\.hf\.co", host)
            or not parsed.path.lower().endswith(".mp4")):
        return False
    query = parse_qs(parsed.query)
    required = {"X-Amz-Algorithm", "X-Amz-Credential", "X-Amz-Date", "X-Amz-Expires", "X-Amz-Signature"}
    return required.issubset(query) and query.get("X-Amz-Algorithm", [""])[0] == "AWS4-HMAC-SHA256"


def is_photos_public_download_url(url: str) -> bool:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    token = query.get("token", [""])[0]
    file_id = query.get("id", [""])[0]
    return (
        parsed.scheme == "https"
        and parsed.hostname == "oriant-photos.vercel.app"
        and parsed.port in (None, 443)
        and not parsed.username and not parsed.password
        and parsed.path == "/api/public-download"
        and set(query) == {"token", "id"}
        and len(token) == 48 and re.fullmatch(r"[0-9a-f]{48}", token) is not None
        and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", file_id, re.I) is not None
    )


def is_external_mp4_source(url: str) -> bool:
    return is_hf_s3_video_url(url) or is_photos_public_download_url(url)


def safe_display_source_url(url: str) -> str:
    parsed = urlparse(url)
    if is_photos_public_download_url(url):
        return "https://oriant-photos.vercel.app/api/public-download"
    if is_hf_s3_video_url(url):
        return parsed._replace(query="", fragment="").geturl()
    return url

def twitch_video_id(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host not in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
        raise HTTPException(status_code=400, detail="Only Twitch VOD links are supported")
    match = re.search(r"/(?:videos/|[^/]+/video/)(\d+)", urlparse(url).path)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid Twitch VOD URL")
    return match.group(1)

def run(cmd, **kwargs):
    proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "Command failed")[-4000:])
    return proc.stdout.strip()

def set_job(job_id, status, **fields):
    allowed = {
        "source_duration_seconds", "output_duration_seconds",
        "source_storage_uri", "output_storage_uri", "error_message"
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    assignments = ["status = %s", "updated_at = now()"]
    values = [status]
    for key, value in fields.items():
        assignments.append(f"{key} = %s")
        values.append(value)
    values.append(job_id)
    if status == "completed":
        assignments.append("completed_at = COALESCE(completed_at, now())")
    with db() as conn:
        user_row = None
        if status == "failed":
            user_row = conn.execute(
                "SELECT user_id FROM twitch_highlights.jobs WHERE id = %s FOR UPDATE",
                (job_id,)
            ).fetchone()
        conn.execute(
            f"UPDATE twitch_highlights.jobs SET {', '.join(assignments)} WHERE id = %s",
            values
        )
        if user_row and user_row[0]:
            refund_user_credit(conn, user_row[0], "highlights", "job_start", "job_refund", str(job_id))


def schedule_gemini_retry(job_id: str, error: Exception):
    """Pause the job and let the existing scheduler retry it in one hour."""
    with db() as conn:
        conn.execute(
            """UPDATE twitch_highlights.jobs
               SET status = 'waiting_transcription',
                   transcription_next_at = now() + interval '1 hour',
                   error_message = %s,
                   updated_at = now()
               WHERE id = %s""",
            (f"Gemini temporarily unavailable; automatic retry scheduled in 1 hour. {str(error)[:3500]}", job_id)
        )
    logger.warning("Job %s paused; Gemini retry scheduled in 1 hour", job_id)

def store_asset(job_id, asset_type, uri, content_type=None, size_bytes=None):
    with db() as conn:
        conn.execute(
            """INSERT INTO twitch_highlights.assets
               (job_id, asset_type, storage_uri, content_type, size_bytes)
               VALUES (%s, %s, %s, %s, %s)""",
            (job_id, asset_type, uri, content_type, size_bytes)
        )

def upload_to_hf(local_path: Path, remote_uri: str):
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is not configured")
    env = os.environ.copy()
    env["HF_TOKEN"] = HF_TOKEN
    run(["hf", "buckets", "cp", str(local_path), remote_uri], env=env)

def download_from_hf(remote_uri: str, local_path: Path):
    """Stream bucket downloads straight into the destination, avoiding hf-cli reconstruction copies."""
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is not configured")
    local_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HF_TOKEN"] = HF_TOKEN
    # Keep a safety margin for FFmpeg, transcript chunks and OS/runtime overhead.
    min_free_bytes = int(float(os.getenv("DOWNLOAD_MIN_FREE_GB", "1.0")) * 1024**3)
    proc = None
    try:
        if shutil.disk_usage(local_path.parent).free < min_free_bytes:
            raise RuntimeError(
                "Недостаточно свободного места на диске воркера перед скачиванием. "
                "Освободи место или увеличь диск Railway; исходник в хранилище сохранён."
            )
        # Hugging Face supports '-' as stdout. Streaming it ourselves prevents the CLI
        # from reconstructing a second full-size local copy before writing the target.
        with tempfile.TemporaryFile() as stderr_file, local_path.open("wb") as target:
            proc = subprocess.Popen(
                ["hf", "buckets", "cp", remote_uri, "-"],
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                env=env
            )
            while True:
                chunk = proc.stdout.read(8 * 1024 * 1024)
                if not chunk:
                    break
                if shutil.disk_usage(local_path.parent).free < min_free_bytes + len(chunk):
                    raise RuntimeError(
                        "Скачивание остановлено до заполнения диска: недостаточно свободного места "
                        "для полного исходника. Исходник в Hugging Face сохранён; увеличь диск Railway."
                    )
                target.write(chunk)
            proc.stdout.close()
            return_code = proc.wait()
            stderr_file.seek(0)
            error_text = stderr_file.read().decode("utf-8", "replace")
            if return_code:
                raise RuntimeError((error_text or f"hf buckets cp завершился с кодом {return_code}")[-4000:])
        if not local_path.exists() or local_path.stat().st_size == 0:
            raise RuntimeError("Не удалось скачать файл из Hugging Face Bucket")
    except Exception:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        local_path.unlink(missing_ok=True)
        raise


def get_streamer_name(url: str):
    if is_photos_public_download_url(url):
        return "Oriant Photos"
    if is_hf_s3_video_url(url):
        return "Hugging Face"
    """Resolve the Twitch channel display name from public VOD metadata."""
    try:
        raw = run(["yt-dlp", "--no-playlist", "--no-warnings", "--dump-single-json", "--skip-download", url])
        info = json.loads(raw)
        name = info.get("uploader") or info.get("channel") or info.get("creator")
        return str(name).strip() if name else None
    except Exception as exc:
        logger.warning("Could not resolve Twitch streamer name: %s", exc)
        return None

def get_vod_title(url: str):
    """Resolve the actual Twitch VOD title, not the channel name."""
    if is_photos_public_download_url(url):
        return "Oriant Photos video"
    if is_hf_s3_video_url(url):
        return Path(urlparse(url).path).name
    try:
        raw = run(["yt-dlp", "--no-playlist", "--no-warnings", "--dump-single-json", "--skip-download", url])
        info = json.loads(raw)
        title = info.get("title")
        return str(title).strip() if title else None
    except Exception as exc:
        logger.warning("Could not resolve Twitch VOD title: %s", exc)
        return None


def download_vod(url: str, folder: Path) -> Path:
    if is_photos_public_download_url(url):
        source = folder / "source.mp4"
        total = 0
        try:
            with httpx.stream("GET", url, follow_redirects=False, timeout=httpx.Timeout(60.0, connect=20.0)) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    raise RuntimeError("Oriant Photos returned a redirect; the public download link cannot be used.")
                if response.status_code in (401, 403, 404):
                    raise RuntimeError("The Oriant Photos link is invalid, expired, or the file is no longer public.")
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if content_type not in {"video/mp4", "application/octet-stream", "binary/octet-stream"}:
                    raise RuntimeError(f"Oriant Photos did not return an MP4 file (content type: {content_type or 'unknown'}).")
                with source.open("wb") as target:
                    for chunk in response.iter_bytes(chunk_size=8 * 1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_GB * 1024**3:
                            raise RuntimeError(f"Video exceeds the configured {MAX_DOWNLOAD_GB:g} GB processing limit.")
                        target.write(chunk)
            with source.open("rb") as downloaded:
                header = downloaded.read(12)
            if len(header) < 12 or header[4:8] != b"ftyp":
                raise RuntimeError("The Oriant Photos download is not a valid MP4 file.")
            return source
        except Exception:
            source.unlink(missing_ok=True)
            raise

    if is_hf_s3_video_url(url):
        source = folder / "source.mp4"
        total = 0
        try:
            with httpx.stream("GET", url, follow_redirects=False, timeout=httpx.Timeout(60.0, connect=20.0)) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    raise RuntimeError("Hugging Face returned a redirect; use a fresh direct S3 download link.")
                if response.status_code == 403:
                    raise RuntimeError("The Hugging Face download link has expired or is invalid. Generate a fresh link and try again.")
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if content_type not in {"video/mp4", "application/octet-stream", "binary/octet-stream"}:
                    raise RuntimeError(f"The link did not return an MP4 file (content type: {content_type or 'unknown'}).")
                with source.open("wb") as target:
                    for chunk in response.iter_bytes(chunk_size=8 * 1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_GB * 1024**3:
                            raise RuntimeError(f"Video exceeds the configured {MAX_DOWNLOAD_GB:g} GB processing limit.")
                        target.write(chunk)
            with source.open("rb") as downloaded:
                header = downloaded.read(12)
            if len(header) < 12 or header[4:8] != b"ftyp":
                raise RuntimeError("The downloaded file is not a valid MP4 container.")
            return source
        except Exception:
            source.unlink(missing_ok=True)
            raise

    output = folder / "source.%(ext)s"
    run([
        "yt-dlp", "--no-playlist", "--no-warnings",
        "--format", "best[height<=1080]/best",
        "--merge-output-format", "mp4",
        "--output", str(output),
        url
    ])
    files = [p for p in folder.glob("source.*") if p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".webm"}]
    if not files:
        raise RuntimeError("Twitch did not provide a downloadable public VOD. Upload support will be added separately.")
    source = files[0]
    if source.stat().st_size > MAX_DOWNLOAD_GB * 1024**3:
        raise RuntimeError(f"VOD is larger than the configured {MAX_DOWNLOAD_GB:g} GB processing limit")
    return source

def probe_duration(path: Path) -> int:
    value = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ])
    return max(1, int(float(value)))

def select_highlights(transcript, duration: int, target_seconds: int, vision_events=None):
    """Select dialogue-led highlights enriched with visual event detection."""
    dialogue_markers = (
        "ты ", "тебя ", "тебе ", "твой ", "я ", "мы ", "вы ", "он ", "она ",
        "почему", "зачем", "как думаешь", "смотри", "слушай", "подожди",
        "давай", "помнишь", "серьёзно", "серьезно", "правда", "что ты",
        "what ", "why ", "how ", "you ", "i ", "we ", "do you", "did you",
        "are you", "wait", "look", "listen", "bro", "guys", "really",
        "i mean", "because", "tell me", "come on"
    )
    event_pattern = re.compile(
        r"\b(умер|умерла|умираю|смерть|погиб|погибла|убил|убили|убит|"
        r"сдох|килл|застрел|взорвал|взрыв|упал|падение|крипер|дракон|"
        r"death|died|dying|dead|kill|killed|killing|fell|falling|"
        r"explod\w*|creeper|ender dragon|boss fight|clutch|"
        r"last heart|one heart|final hit)\b",
        re.IGNORECASE
    )
    segments = sorted(
        [s for s in transcript if s.get("text") and float(s.get("end", 0)) > float(s.get("start", 0))],
        key=lambda s: float(s["start"])
    )
    vision_events = vision_events or []

    def metrics(start, end):
        parts = [s for s in segments if float(s["end"]) > start and float(s["start"]) < end]
        text = " ".join(str(s["text"]).lower() for s in parts)
        words = sum(len(str(s["text"]).split()) for s in parts)
        speech_density = words / max(1, end - start)
        marker_hits = sum(text.count(marker) for marker in dialogue_markers)
        questions = text.count("?") + sum(
            1 for s in parts if re.search(
                r"\b(почему|зачем|когда|где|кто|что|как|why|what|when|where|who|how)\b",
                str(s["text"]).lower()
            )
        )
        turns = 0
        previous_end = None
        for segment in parts:
            seg_start = float(segment["start"])
            if previous_end is not None and 0.15 <= seg_start - previous_end <= 2.8:
                turns += 1
            previous_end = max(float(segment["end"]), previous_end or 0)
        event_hits = len(list(event_pattern.finditer(text)))
        visual_hits = [
            event for event in vision_events
            if start <= float(event.get("timestamp", -1)) <= end
        ]
        visual_score = sum(
            max(0, min(10, int(event.get("interest", 0))))
            * max(0.0, min(1.0, float(event.get("confidence", 0))))
            for event in visual_hits
        )
        score = (
            speech_density * 2.0
            + min(marker_hits, 12) * 1.7
            + min(questions, 10) * 1.15
            + min(turns, 18) * 0.55
            + min(event_hits, 5) * 2.0
            + min(visual_score, 30) * 0.8
        )
        return score, speech_density, marker_hits, questions, turns, event_hits, visual_hits

    window = min(90, max(45, duration // 18))
    step = max(12, window // 4)
    candidates = []
    for start in range(0, max(1, duration - window + 1), step):
        end = min(duration, start + window)
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += min(density, 2.0) * 1.8
        candidates.append({
            "start": float(start), "end": float(end), "score": round(score, 3),
            "reason": (
                f"dialogue-led: {markers} conversational cues, {questions} questions, "
                f"{turns} turns; {len(visual)} visual events"
            )
        })

    # Sudden spoken reactions/exclamations get a short, focused clip:
    # five seconds of lead-in plus enough aftermath to understand the reaction.
    reaction_pattern = re.compile(
        r"^(?:вау|ого|ах+|ой|ай|эй|боже|жесть|капец|офигеть|"
        r"ничего\s+себе|да\s+ладно|неет|нет|что|чего|ура|есть|"
        r"бля+|блядь|блять|бл\*+|а{2,}|"
        r"wow|whoa|oh+|ah+|what|no|yes|omg|holy|damn|insane|"
        r"lets\s+go|let's\s+go|no\s+way)(?:\b|[!?,.])",
        re.IGNORECASE
    )
    for segment in segments:
        text = re.sub(r"^[\W_]+|[\W_]+$", "", str(segment["text"]).lower()).strip()
        if not event_pattern.search(text) and not reaction_pattern.search(text):
            continue
        anchor = float(segment["start"])
        is_reaction = bool(reaction_pattern.search(text))
        pre_roll = 5.0 if is_reaction else 38.0
        post_roll = 14.0 if is_reaction else 30.0
        start = max(0.0, anchor - pre_roll)
        end = min(float(duration), max(anchor + post_roll, start + (19.0 if is_reaction else 65.0)))
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += (24.0 if is_reaction else 12.0) + min(events, 4) * 2.5
        candidates.append({
            "start": start, "end": end, "score": round(score, 3),
            "reason": (
                f"short spoken reaction with 5s lead-in and aftermath; {len(visual)} visual cues"
                if is_reaction else
                f"spoken event with setup and aftermath; {len(visual)} visual cues"
            )
        })

    # Vision-only moments are also candidates: deaths, combat, victory, falls,
    # danger and other visible events can be found even if nobody says the keyword.
    for event in vision_events:
        confidence = max(0.0, min(1.0, float(event.get("confidence", 0))))
        interest = max(0, min(10, int(event.get("interest", 0))))
        if not event.get("event_detected") and (interest < 7 or confidence < 0.45):
            continue
        anchor = max(0.0, min(float(duration), float(event.get("timestamp", 0))))
        core_start = max(0.0, min(float(duration), float(event.get("core_start", anchor))))
        core_end = max(core_start + 1.0, min(float(duration), float(event.get("core_end", anchor + 8.0))))
        # Keep each detected event as its own clip. Context is added around the
        # actual event, then neighboring event clips are separated at their midpoint.
        start = max(0.0, core_start - 5.0)
        end = min(float(duration), core_end + 12.0)
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += 30.0 + interest * 2.0 + confidence * 10.0
        description = str(event.get("description", "visual event"))[:110]
        category = str(event.get("category", "gameplay"))[:40]
        candidates.append({
            "start": start, "end": end, "core_start": core_start, "core_end": core_end,
            "is_vision_event": True, "score": round(score, 3),
            "reason": f"separate visual {category}: {description}; 5s lead-in and 12s aftermath where available"
        })

    # Never merge separate visual events just because they are close together.
    # If their context windows touch, divide the gap at its midpoint so each event
    # remains a separately rendered clip with its own lead-in and payoff.
    vision_candidates = sorted(
        [item for item in candidates if item.get("is_vision_event")],
        key=lambda item: item["core_start"]
    )
    for previous, following in zip(vision_candidates, vision_candidates[1:]):
        if previous["core_end"] <= following["core_start"]:
            boundary = (previous["core_end"] + following["core_start"]) / 2.0
            previous["end"] = min(previous["end"], boundary)
            following["start"] = max(following["start"], boundary)

    if not candidates:
        candidates = [{
            "start": 0.0, "end": float(duration), "score": 1.0,
            "reason": "coverage fallback"
        }]

    target_seconds = min(int(duration), max(1, int(target_seconds)))
    selected = []
    used = 0
    for item in sorted(candidates, key=lambda x: x["score"], reverse=True):
        if used >= target_seconds:
            break
        start, end = item["start"], item["end"]
        if any(not (end <= old["start"] or start >= old["end"]) for old in selected):
            continue
        remaining = target_seconds - used
        chosen = dict(item)
        chosen["end"] = min(end, start + remaining)
        if chosen["end"] - chosen["start"] < 12:
            continue
        selected.append(chosen)
        used += chosen["end"] - chosen["start"]

    # If strong candidates do not reach the requested duration, take the best
    # remaining transcript windows before falling back to uncovered timeline gaps.
    if used < target_seconds:
        for item in sorted(candidates, key=lambda x: x["score"], reverse=True):
            remaining = target_seconds - used
            if remaining <= 0:
                break
            start, end = item["start"], item["end"]
            if any(not (end <= old["start"] or start >= old["end"]) for old in selected):
                continue
            chosen = dict(item)
            chosen["end"] = min(end, start + remaining)
            if chosen["end"] - chosen["start"] < 8:
                continue
            selected.append(chosen)
            used += chosen["end"] - chosen["start"]

    if used < target_seconds:
        cursor = 0.0
        for old in sorted(selected, key=lambda x: x["start"]):
            if old["start"] > cursor and used < target_seconds:
                take = min(old["start"] - cursor, target_seconds - used)
                if take > 0:
                    selected.append({
                        "start": cursor, "end": cursor + take, "score": 0.1,
                        "reason": "timeline coverage fallback"
                    })
                    used += take
            cursor = max(cursor, old["end"])
        if cursor < duration and used < target_seconds:
            take = min(float(duration) - cursor, target_seconds - used)
            if take > 0:
                selected.append({
                    "start": cursor, "end": cursor + take, "score": 0.1,
                    "reason": "timeline coverage fallback"
                })
                used += take

    if not selected:
        raise RuntimeError("Could not select any highlight segments")
    return sorted(selected, key=lambda x: x["start"])
def render_video(source: Path, clips, quality: str, folder: Path) -> tuple[Path, int]:
    height = QUALITY_HEIGHTS[quality]
    parts = []
    for index, clip in enumerate(clips, 1):
        part = folder / f"clip_{index:04d}.mp4"
        run([
            "ffmpeg", "-y", "-ss", str(clip["start"]), "-i", str(source),
            "-t", str(clip["end"] - clip["start"]),
            "-vf", f"scale=-2:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            str(part)
        ])
        parts.append(part)
    concat_file = folder / "concat.txt"
    concat_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    output = folder / "highlights.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
         "-c", "copy", "-movflags", "+faststart", str(output)])
    return output, probe_duration(output)

def keep_worker_awake(stop_event: threading.Event, job_id: str = ""):
    # Railway Serverless sleep is enabled; keep this process awake only while a
    # background render is active. A lightweight self-request resets idle time.
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    url = f"https://{domain}/internal/keepalive"
    while not stop_event.wait(60):
        if stop_event.is_set():
            break
        if job_id:
            try:
                with db() as conn:
                    conn.execute(
                        """UPDATE twitch_highlights.jobs SET updated_at = now()
                           WHERE id = %s AND status IN ('downloading', 'analyzing', 'rendering', 'uploading')""",
                        (job_id,)
                    )
            except Exception as exc:
                logger.warning("Job heartbeat update failed for %s: %s", job_id, exc)
        try:
            request = urllib.request.Request(url, headers={"x-worker-secret": WORKER_API_SECRET})
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read(64)
        except Exception as exc:
            # A transient ping failure must not fail the video job.
            logger.warning("Keepalive request failed: %s", exc)
        if stop_event.is_set():
            break

def calculate_auto_target_percent(duration: int, transcript, vision_events) -> int:
    """
    Conservative content-based duration estimate.
    Every distinct high-confidence, high-interest visual event contributes,
    even when moments occur seconds apart. Only near-identical detections are merged.
    """
    hours = max(0.25, float(duration) / 3600.0)

    # Count every genuinely separate high-quality event, regardless of spacing.
    # Only collapse near-identical detections (<=2s), which are likely model duplicates.
    strong_events = []
    for event in (vision_events or []):
        try:
            interest = max(0, min(10, int(event.get("interest", 0))))
            confidence = max(0.0, min(1.0, float(event.get("confidence", 0))))
            timestamp = float(event.get("timestamp", -1))
            if interest >= 8 and confidence >= 0.75 and timestamp >= 0:
                strong_events.append((timestamp, interest, confidence))
        except (TypeError, ValueError):
            continue

    strong_events.sort(key=lambda item: item[0])
    distinct_events = []
    for event in strong_events:
        if not distinct_events or event[0] - distinct_events[-1][0] > 2.0:
            distinct_events.append(event)
        elif event[1] * event[2] > distinct_events[-1][1] * distinct_events[-1][2]:
            distinct_events[-1] = event

    event_rate = len(distinct_events) / hours
    avg_quality = (
        sum((interest / 10.0) * confidence for _, interest, confidence in distinct_events)
        / len(distinct_events)
        if distinct_events else 0.0
    )

    # Ordinary speech volume alone is not a highlight. It adds only a small
    # amount when there is already strong visual evidence.
    words = sum(len(str(segment.get("text", "")).split()) for segment in transcript or [])
    words_per_minute = words / max(1.0, float(duration) / 60.0)
    dialogue_boost = min(5.0, max(0.0, (words_per_minute - 35.0) * 0.08))
    event_boost = min(50.0, event_rate * 3.2) * avg_quality

    # 30% is the guaranteed floor. 90% is reserved for unusually event-dense,
    # consistently strong streams; a noisy Gemini response cannot saturate it.
    target = int(round(30.0 + event_boost + (dialogue_boost if distinct_events else 0.0)))
    return max(30, min(90, target))


def update_gemini_progress(job_id: str, completed: int, total: int):
    with db() as conn:
        conn.execute(
            """UPDATE twitch_highlights.jobs
               SET gemini_completed_segments = %s, gemini_total_segments = %s, updated_at = now()
               WHERE id = %s""",
            (completed, total, job_id)
        )


def finish_job(job_id: str, source: Path, source_duration: int, target_seconds: int,
               quality: str, folder: Path, transcript):
    transcript_path = folder / "transcript.json"
    transcript_path.write_text(json.dumps({
        "language": "auto",
        "model": os.getenv("GROQ_MODEL", "whisper-large-v3-turbo"),
        "segments": transcript
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    transcript_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/transcript.json"
    upload_to_hf(transcript_path, transcript_uri)
    store_asset(job_id, "transcript", transcript_uri, "application/json", transcript_path.stat().st_size)

    set_job(job_id, "analyzing")
    vision_analysis = analyze_video(
        source, source_duration, transcript, folder,
        progress_callback=lambda completed, total: update_gemini_progress(job_id, completed, total)
    )
    vision_path = folder / "vision_analysis.json"
    vision_path.write_text(json.dumps(vision_analysis, ensure_ascii=False, indent=2), encoding="utf-8")
    vision_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/vision_analysis.json"
    upload_to_hf(vision_path, vision_uri)
    store_asset(job_id, "vision_analysis", vision_uri, "application/json", vision_path.stat().st_size)

    target_percent = calculate_auto_target_percent(source_duration, transcript, vision_analysis.get("events", []))
    target_seconds = max(1, int(source_duration * target_percent / 100))
    with db() as conn:
        conn.execute(
            "UPDATE twitch_highlights.jobs SET target_percent = %s, updated_at = now() WHERE id = %s",
            (target_percent, job_id)
        )
    logger.info(
        "Automatically selected montage length: %s%% (%ss of %ss)",
        target_percent, target_seconds, source_duration
    )
    clips = select_highlights(transcript, source_duration, target_seconds, vision_analysis.get("events", []))
    # Persisted clip boundaries are integer seconds; render with those exact
    # same boundaries so later segmentation can map complete clips onto the
    # montage timeline without cumulative timestamp drift.
    for clip in clips:
        clip["start"] = int(clip["start"])
        clip["end"] = max(clip["start"] + 1, int(clip["end"]))
    with db() as conn:
        conn.execute("DELETE FROM twitch_highlights.clips WHERE job_id = %s", (job_id,))
        for position, clip in enumerate(clips, 1):
            conn.execute(
                """INSERT INTO twitch_highlights.clips
                   (job_id, start_seconds, end_seconds, score, reason, position)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (job_id, int(clip["start"]), int(clip["end"]), clip["score"], clip["reason"], position)
            )

    set_job(job_id, "rendering")
    output, output_duration = render_video(source, clips, quality, folder)
    set_job(job_id, "uploading")
    output_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/highlights.mp4"
    upload_to_hf(output, output_uri)
    store_asset(job_id, "final_video", output_uri, "video/mp4", output.stat().st_size)
    set_job(job_id, "completed", output_duration_seconds=output_duration,
            output_storage_uri=output_uri, error_message=None)


def process_job(job_id: str, vod_url: str, target_percent: int, quality: str, uploaded_path: str = ""):
    WORKER_TASK_LOCK.acquire()
    job_id = str(job_id)
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop_heartbeat, job_id), daemon=True)
    heartbeat.start()
    try:
        if not DATABASE_URL or not HF_TOKEN:
            raise RuntimeError("DATABASE_URL and HF_TOKEN must be configured")
        if not os.getenv("GROQ_API_KEY"):
            raise RuntimeError("GROQ_API_KEY не настроен в Railway")
        if not any(os.getenv(name, "").strip() for name in (
            "GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3",
            "GEMINI_API_KEY_4", "GEMINI_API_KEYS"
        )):
            raise RuntimeError("Ни один Gemini API key не настроен в Railway")
        if quality not in QUALITY_HEIGHTS:
            raise RuntimeError("Unsupported output quality")
        with tempfile.TemporaryDirectory(prefix=f"th-{job_id[:8]}-") as temp:
            folder = Path(temp)
            set_job(job_id, "downloading", error_message=None)
            if uploaded_path:
                uploaded_source = Path(uploaded_path)
                if not uploaded_source.is_file():
                    raise RuntimeError("Uploaded MP4 is missing from temporary storage")
                source = folder / "source.mp4"
                shutil.move(str(uploaded_source), str(source))
                streamer_name = None
                stream_title = uploaded_source.stem[:200]
            else:
                source = download_vod(vod_url, folder)
                streamer_name = get_streamer_name(vod_url)
                stream_title = get_vod_title(vod_url)
            if streamer_name or stream_title:
                with db() as conn:
                    conn.execute(
                        "UPDATE twitch_highlights.jobs SET streamer_name = COALESCE(%s, streamer_name), stream_title = COALESCE(%s, stream_title) WHERE id = %s",
                        (streamer_name, stream_title, job_id)
                    )
            source_duration = probe_duration(source)
            target_seconds = max(1, int(source_duration * target_percent / 100))
            source_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/source{source.suffix.lower()}"
            upload_to_hf(source, source_uri)
            set_job(job_id, "analyzing", source_duration_seconds=source_duration,
                    source_storage_uri=source_uri)
            store_asset(job_id, "source_vod", source_uri, "video/mp4", source.stat().st_size)

            prepare_groq_chunks(job_id, source, source_duration, folder, db, upload_to_hf)
            transcript = transcribe_pending_chunks(job_id, folder, db, download_from_hf)
            if transcript is None:
                logger.info("Job %s paused until its next Groq quota window", job_id)
                return
            finish_job(job_id, source, source_duration, target_seconds, quality, folder, transcript)
    except GeminiKeysExhausted as exc:
        logger.warning("Job %s paused because all Gemini keys are unavailable: %s", job_id, exc)
        try:
            schedule_gemini_retry(job_id, exc)
        except Exception:
            logger.exception("Could not schedule Gemini retry for job %s", job_id)
    except Exception as exc:
        logger.exception("Job %s failed; stopping keepalive and marking job failed", job_id)
        try:
            set_job(job_id, "failed", error_message=str(exc)[:4000])
        except Exception:
            logger.exception("Could not persist failed status for job %s", job_id)
    finally:
        stop_heartbeat.set()
        heartbeat.join(timeout=6)
        if heartbeat.is_alive():
            logger.warning("Keepalive thread for job %s did not stop within 6 seconds", job_id)
        if uploaded_path:
            Path(uploaded_path).unlink(missing_ok=True)
        WORKER_TASK_LOCK.release()


def start_hf_range_server(remote_uri: str):
    """Expose a private HF bucket object as a seekable localhost HTTP Range source."""
    from huggingface_hub import HfFileSystem

    fs = HfFileSystem(token=HF_TOKEN, block_size=8 * 1024 * 1024)
    remote_path = remote_uri.removeprefix("hf://")
    metadata = fs.info(remote_path)
    size = int(metadata.get("size") or 0)
    if size <= 0:
        raise RuntimeError("Не удалось определить размер исходного VOD в Hugging Face Bucket")

    class RangeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _range(self):
            value = self.headers.get("Range", "")
            if not value:
                return 0, size - 1, False
            match = re.fullmatch(r"bytes=(\\d*)-(\\d*)", value.strip())
            if not match:
                return None
            first, last = match.groups()
            if not first:
                length = int(last or 0)
                if length <= 0:
                    return None
                return max(0, size - length), size - 1, True
            start = int(first)
            end = min(size - 1, int(last)) if last else size - 1
            if start >= size or end < start:
                return None
            return start, end, True

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            selected = self._range()
            if selected is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            start, end, partial = selected
            length = end - start + 1
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                with fs.open(remote_path, "rb", block_size=8 * 1024 * 1024) as remote:
                    remote.seek(start)
                    remaining = length
                    while remaining:
                        chunk = remote.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:
                logger.exception("HF ranged read failed at byte %s for %s", start, remote_uri)

    server = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="hf-range-source", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/source.mp4"
    logger.info("Started seekable HF range source for %s (%s bytes)", remote_uri, size)
    return url, server, thread


def mount_hf_bucket_readonly(bucket_name: str, mountpoint: Path, source_path: str):
    """Mount the HF bucket lazily so FFmpeg can seek/read remote VOD ranges without downloading the full file."""
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is not configured")
    if not shutil.which("hf-mount"):
        raise RuntimeError("hf-mount is not installed in this worker image")
    mountpoint.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HF_TOKEN"] = HF_TOKEN
    cache_dir = mountpoint.parent / "hf-mount-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    command = [
        "hf-mount", "start", "--read-only", "--read-ahead-mb", "128",
        "--cache-size", str(512 * 1024 * 1024), "--cache-dir", str(cache_dir),
        "bucket", bucket_name, str(mountpoint)
    ]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env, timeout=90)
    if result.returncode:
        raise RuntimeError(
            "Не удалось подключить Hugging Face Bucket как потоковый диск: "
            + (result.stderr or result.stdout or "hf-mount failed")[-2500:]
        )
    remote_file = mountpoint / source_path.lstrip("/")
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if remote_file.is_file():
                # Force a real remote read; stat alone can be served from metadata cache.
                with remote_file.open("rb") as handle:
                    header = handle.read(64)
                if len(header) < 12 or header[4:8] != b"ftyp":
                    raise RuntimeError("Исходник в Hugging Face не является корректным MP4.")
                probe_duration(remote_file)
                logger.info("Mounted remote VOD for seekable streaming: %s", remote_file)
                return remote_file
            time.sleep(1)
        raise RuntimeError(f"Файл исходного видео не появился в смонтированном Bucket: {source_path}")
    except Exception:
        subprocess.run(["hf-mount", "stop", str(mountpoint)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        raise


def resume_job(job_id: str):
    WORKER_TASK_LOCK.acquire()
    job_id = str(job_id)
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop_heartbeat, job_id), daemon=True)
    heartbeat.start()
    range_server = None
    try:
        with db() as conn:
            row = conn.execute(
                """SELECT source_duration_seconds, target_percent, quality, source_storage_uri
                   FROM twitch_highlights.jobs WHERE id = %s""",
                (job_id,)
            ).fetchone()
        if not row or not row[0] or not row[3]:
            raise RuntimeError("Не найдены исходный VOD или длительность задачи")
        source_duration, target_percent, quality, source_uri = row
        target_seconds = max(1, int(source_duration * target_percent / 100))
        with tempfile.TemporaryDirectory(prefix=f"th-resume-{job_id[:8]}-") as temp:
            folder = Path(temp)
            # Reuse completed Groq chunks; do not download or rebuild the 11+ GB source.
            transcript = transcribe_pending_chunks(job_id, folder, db, download_from_hf)
            if transcript is None:
                logger.info("Job %s remains paused for the next Groq quota window", job_id)
                return
            source_url, range_server, _range_thread = start_hf_range_server(source_uri)
            set_job(job_id, "analyzing")
            finish_job(job_id, source_url, source_duration, target_seconds, quality, folder, transcript)
    except GeminiKeysExhausted as exc:
        logger.warning("Resumed job %s paused because all Gemini keys are unavailable: %s", job_id, exc)
        try:
            schedule_gemini_retry(job_id, exc)
        except Exception:
            logger.exception("Could not schedule Gemini retry for resumed job %s", job_id)
    except Exception as exc:
        logger.exception("Resumed job %s failed", job_id)
        try:
            set_job(job_id, "failed", error_message=str(exc)[:4000])
        except Exception:
            logger.exception("Could not persist failed status for resumed job %s", job_id)
    finally:
        if range_server is not None:
            range_server.shutdown()
            range_server.server_close()
        stop_heartbeat.set()
        heartbeat.join(timeout=6)
        WORKER_TASK_LOCK.release()


def ensure_schema():
    """Add retention and display metadata columns without touching other schemas."""
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.users (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            github_id bigint NOT NULL UNIQUE,
            github_login text NOT NULL,
            display_name text,
            email text,
            avatar_url text,
            client_key uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            last_login_at timestamptz NOT NULL DEFAULT now()
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.sso_codes (
            token_hash text PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES twitch_highlights.users(id) ON DELETE CASCADE,
            expires_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )""")
        conn.execute("DELETE FROM twitch_highlights.sso_codes WHERE expires_at <= now()")
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.user_sessions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id uuid NOT NULL REFERENCES twitch_highlights.users(id) ON DELETE CASCADE,
            token_hash text NOT NULL UNIQUE,
            expires_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at timestamptz NOT NULL DEFAULT now()
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS user_sessions_user_id_idx ON twitch_highlights.user_sessions(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS user_sessions_expires_at_idx ON twitch_highlights.user_sessions(expires_at)")
        conn.execute("""ALTER TABLE twitch_highlights.jobs
            ADD COLUMN IF NOT EXISTS streamer_name text,
            ADD COLUMN IF NOT EXISTS stream_title text,
            ADD COLUMN IF NOT EXISTS completed_at timestamptz,
            ADD COLUMN IF NOT EXISTS source_deleted_at timestamptz,
            ADD COLUMN IF NOT EXISTS output_deleted_at timestamptz,
            ADD COLUMN IF NOT EXISTS gemini_completed_segments integer NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS gemini_total_segments integer NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS worker_id text,
            ADD COLUMN IF NOT EXISTS user_id uuid REFERENCES twitch_highlights.users(id)""")
        # Link existing account-owned jobs so segmentation can charge the correct wallet.
        for account_id, client_key in conn.execute(
            "SELECT id, client_key FROM twitch_highlights.users"
        ).fetchall():
            conn.execute(
                """UPDATE twitch_highlights.jobs SET user_id = %s
                   WHERE user_id IS NULL AND client_key_hash = %s""",
                (account_id, hashlib.sha256(str(client_key).encode()).hexdigest())
            )
        conn.execute("""CREATE INDEX IF NOT EXISTS jobs_worker_active_idx
            ON twitch_highlights.jobs (worker_id, status, created_at DESC)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.segment_jobs (
            id uuid PRIMARY KEY,
            source_job_id uuid NOT NULL REFERENCES twitch_highlights.jobs(id) ON DELETE CASCADE,
            status text NOT NULL DEFAULT 'queued',
            segments jsonb NOT NULL DEFAULT '[]'::jsonb,
            error_message text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )""")
        conn.execute("""ALTER TABLE twitch_highlights.segment_jobs
            ADD COLUMN IF NOT EXISTS name_template text NOT NULL DEFAULT 'segment-<x>'""")
        conn.execute("""ALTER TABLE twitch_highlights.segment_jobs
            ADD COLUMN IF NOT EXISTS start_number integer NOT NULL DEFAULT 1""")
        conn.execute("""ALTER TABLE twitch_highlights.segment_jobs
            ADD COLUMN IF NOT EXISTS segment_mode text NOT NULL DEFAULT 'long'""")
        conn.execute("""ALTER TABLE twitch_highlights.segment_jobs
            ADD COLUMN IF NOT EXISTS worker_id text""")
        conn.execute("""UPDATE twitch_highlights.segment_jobs sj
            SET worker_id = COALESCE(j.worker_id, 'primary')
            FROM twitch_highlights.jobs j
            WHERE sj.source_job_id = j.id AND sj.worker_id IS NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS segment_jobs_worker_recovery_idx
            ON twitch_highlights.segment_jobs (worker_id, status, updated_at)""")
        conn.execute("""UPDATE twitch_highlights.jobs
            SET completed_at = updated_at
            WHERE status = 'completed' AND completed_at IS NULL""")


async def recover_interrupted_downloads():
    """Requeue stale VOD downloads after a worker process restart, without creating or charging a new job."""
    while True:
        await asyncio.sleep(60)
        try:
            with db() as conn:
                rows = conn.execute(
                    """SELECT id, vod_url, target_percent, quality
                       FROM twitch_highlights.jobs
                       WHERE worker_id = %s
                         AND status = 'downloading'
                         AND source_storage_uri IS NULL
                         AND updated_at < now() - interval '3 minutes'
                       ORDER BY updated_at
                       LIMIT 3
                       FOR UPDATE SKIP LOCKED""",
                    (WORKER_ID,)
                ).fetchall()
                for row in rows:
                    conn.execute(
                        """UPDATE twitch_highlights.jobs
                           SET updated_at = now(), error_message = NULL
                           WHERE id = %s AND status = 'downloading'
                             AND source_storage_uri IS NULL""",
                        (row[0],)
                    )
            for row in rows:
                job_id, vod_url, target_percent, quality = row
                logger.warning("Recovering interrupted VOD download for existing job %s", job_id)
                task = asyncio.create_task(asyncio.to_thread(
                    process_job, str(job_id), str(vod_url), int(target_percent), str(quality)
                ))
                _RECOVERY_TASKS.add(task)
                task.add_done_callback(_RECOVERY_TASKS.discard)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Interrupted VOD recovery scan failed")


async def recover_interrupted_gemini_jobs():
    """Resume stale analysis jobs from durable source/transcript storage after a worker restart."""
    while True:
        await asyncio.sleep(60)
        try:
            with db() as conn:
                rows = conn.execute(
                    """SELECT id
                       FROM twitch_highlights.jobs
                       WHERE worker_id = %s
                         AND status = 'analyzing'
                         AND source_storage_uri IS NOT NULL
                         AND updated_at < now() - interval '5 minutes'
                       ORDER BY updated_at
                       LIMIT 3
                       FOR UPDATE SKIP LOCKED""",
                    (WORKER_ID,)
                ).fetchall()
                claimed_ids = []
                for row in rows:
                    job_id = str(row[0])
                    claimed = conn.execute(
                        """UPDATE twitch_highlights.jobs
                           SET updated_at = now(), error_message = NULL
                           WHERE id = %s AND worker_id = %s AND status = 'analyzing'
                             AND updated_at < now() - interval '5 minutes'
                           RETURNING id""",
                        (job_id, WORKER_ID)
                    ).fetchone()
                    if claimed and job_id not in _GEMINI_RECOVERY_JOB_IDS:
                        claimed_ids.append(job_id)

            for job_id in claimed_ids:
                _GEMINI_RECOVERY_JOB_IDS.add(job_id)
                logger.warning(
                    "Recovering stale Gemini analysis for existing job %s; resuming from stored source and transcript",
                    job_id
                )
                task = asyncio.create_task(asyncio.to_thread(resume_job, job_id))
                _RECOVERY_TASKS.add(task)
                task.add_done_callback(
                    lambda completed, recovered_id=job_id: (
                        _GEMINI_RECOVERY_JOB_IDS.discard(recovered_id),
                        _RECOVERY_TASKS.discard(completed)
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Interrupted Gemini analysis recovery scan failed")


@app.on_event("startup")
async def start_interrupted_download_recovery():
    global _RECOVERY_LOOP_TASK, _GEMINI_RECOVERY_LOOP_TASK, _SEGMENT_RECOVERY_LOOP_TASK
    _RECOVERY_LOOP_TASK = asyncio.create_task(recover_interrupted_downloads())
    _GEMINI_RECOVERY_LOOP_TASK = asyncio.create_task(recover_interrupted_gemini_jobs())
    _SEGMENT_RECOVERY_LOOP_TASK = asyncio.create_task(recover_interrupted_segment_jobs())




@app.get("/internal/keepalive")
def internal_keepalive(x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    return {"ok": True, "worker_id": WORKER_ID}


@app.post("/internal/process-segment-job", status_code=202)
def internal_process_segment_job(
    payload: InternalProcessSegmentJobRequest,
    background: BackgroundTasks,
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    with db() as conn:
        row = conn.execute(
            """UPDATE twitch_highlights.segment_jobs
               SET status='analyzing', worker_id=%s, updated_at=now()
               WHERE id=%s AND worker_id=%s AND status='queued'
               RETURNING source_job_id""",
            (WORKER_ID, payload.segment_job_id, WORKER_ID)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=409, detail="Segmentation job is not queued for this worker")
    background.add_task(process_segment_job, payload.segment_job_id, str(row[0]))
    return {"accepted": True, "worker_id": WORKER_ID}


@app.post("/internal/process-job", status_code=202)
def internal_process_job(
    payload: InternalProcessJobRequest,
    background: BackgroundTasks,
    x_worker_secret: str = Header(default="")
):
    require_secret(x_worker_secret)
    with db() as conn:
        row = conn.execute(
            """UPDATE twitch_highlights.jobs
               SET status = 'starting', updated_at = now()
               WHERE id = %s AND worker_id = %s AND status = 'queued'
               RETURNING vod_url, target_percent, quality""",
            (payload.job_id, WORKER_ID)
        ).fetchone()
        if not row:
            existing = conn.execute(
                "SELECT status, worker_id FROM twitch_highlights.jobs WHERE id = %s",
                (payload.job_id,)
            ).fetchone()
            if existing and existing[1] == WORKER_ID and existing[0] in {
                "starting", "downloading", "analyzing", "rendering", "uploading", "completed"
            }:
                return {"accepted": True, "already_started": True, "status": existing[0]}
            raise HTTPException(status_code=409, detail="Job is not queued for this worker")
    background.add_task(process_job, payload.job_id, row[0], row[1], row[2])
    logger.info("Worker %s accepted job %s", WORKER_ID, payload.job_id)
    return {"accepted": True, "worker_id": WORKER_ID}


@app.post("/internal/resume-due")
def resume_due(background: BackgroundTasks, x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    with db() as conn:
        rows = conn.execute(
            """SELECT id FROM twitch_highlights.jobs
               WHERE status = 'waiting_transcription'
                 AND transcription_next_at IS NOT NULL
                 AND transcription_next_at <= now()
               ORDER BY transcription_next_at
               LIMIT 3
               FOR UPDATE SKIP LOCKED"""
        ).fetchall()
        job_ids = [str(row[0]) for row in rows]
        for job_id in job_ids:
            conn.execute(
                """UPDATE twitch_highlights.jobs
                   SET status = 'analyzing', transcription_next_at = NULL, updated_at = now()
                   WHERE id = %s""",
                (job_id,)
            )
    for job_id in job_ids:
        background.add_task(resume_job, job_id)
    return {"queued": len(job_ids)}

@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "twitch-highlights-worker",
        "worker_id": WORKER_ID,
        "pipeline": "groq-whisper-gemini-native-video-ffmpeg-hf",
        "database_configured": bool(DATABASE_URL),
        "hf_configured": bool(HF_TOKEN),
        "groq_configured": bool(os.getenv("GROQ_API_KEY")),
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY")),
    }

@app.post("/jobs/upload", status_code=202)
async def upload_mp4_job(
    background: BackgroundTasks,
    file: UploadFile = File(...),
    quality: str = Form(default="1080p"),
    x_client_key: str = Header(default=""),
    x_upload_expires: str = Header(default=""),
    x_upload_signature: str = Header(default="")
):
    logger.info("MP4 upload request received: filename=%s content_type=%s worker=%s",
                file.filename, file.content_type, WORKER_ID)
    if not WORKER_API_SECRET:
        raise HTTPException(status_code=503, detail="Upload signing is not configured")
    try:
        expires = int(x_upload_expires)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Upload authorization is invalid")
    expected = hmac.new(
        WORKER_API_SECRET.encode(),
        f"mp4-upload:{x_client_key}:{expires}".encode(),
        hashlib.sha256
    ).hexdigest()
    if expires < int(time.time()) or expires > int(time.time()) + 960 or not hmac.compare_digest(expected, x_upload_signature):
        raise HTTPException(status_code=401, detail="Upload authorization expired. Refresh the page and try again.")
    owner_hash = client_hash(x_client_key)
    if quality not in QUALITY_HEIGHTS:
        raise HTTPException(status_code=400, detail="quality must be 1080p, 720p or 480p")
    if not file.filename or Path(file.filename).suffix.lower() != ".mp4":
        raise HTTPException(status_code=400, detail="Upload an MP4 file")
    if file.content_type not in {"video/mp4", "application/octet-stream"}:
        raise HTTPException(status_code=400, detail="Unsupported video content type")
    if not DATABASE_URL or not HF_TOKEN:
        raise HTTPException(status_code=503, detail="Worker storage/database credentials are missing")

    job_id = str(uuid.uuid4())
    staged_path = Path(tempfile.gettempdir()) / f"oriant-upload-{job_id}.mp4"
    total = 0
    try:
        with staged_path.open("wb") as target:
            while chunk := await file.read(8 * 1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_GB * 1024**3:
                    raise HTTPException(status_code=413, detail=f"MP4 exceeds the {MAX_UPLOAD_GB:g} GB upload limit")
                target.write(chunk)
        with staged_path.open("rb") as uploaded:
            header = uploaded.read(12)
        if len(header) < 12 or header[4:8] != b"ftyp":
            raise HTTPException(status_code=400, detail="The selected file is not a valid MP4 container")
        with db() as conn:
            account = conn.execute(
                "SELECT id FROM twitch_highlights.users WHERE client_key = %s",
                (uuid.UUID(x_client_key),)
            ).fetchone()
            user_id = account[0] if account else None
            if user_id:
                reserve_user_credit(conn, user_id, "highlights", "job_start", job_id)
            conn.execute(
                """INSERT INTO twitch_highlights.jobs
                   (id, vod_url, twitch_video_id, status, target_percent, quality,
                    client_key_hash, worker_id, user_id)
                   VALUES (%s, %s, %s, 'starting', 30, %s, %s, 'primary', %s)""",
                (job_id, f"upload://{job_id}", job_id, quality, owner_hash, user_id)
            )
        background.add_task(process_job, job_id, f"upload://{job_id}", 30, quality, str(staged_path))
        return {"id": job_id, "status": "queued", "target_percent": 30, "worker": "primary"}
    except HTTPException:
        staged_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        staged_path.unlink(missing_ok=True)
        logger.exception("Could not accept uploaded MP4")
        raise HTTPException(status_code=503, detail=f"Could not create upload job: {str(exc)[:300]}")
    finally:
        await file.close()


@app.post("/jobs", status_code=202)
def create_job(payload: JobRequest, background: BackgroundTasks,
               x_worker_secret: str = Header(default=""),
               x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    source_url = str(payload.vod_url)
    if is_external_mp4_source(source_url):
        video_id = ("photos-" if is_photos_public_download_url(source_url) else "hf-") + uuid.uuid4().hex
    else:
        video_id = twitch_video_id(source_url)
    if payload.quality not in QUALITY_HEIGHTS:
        raise HTTPException(status_code=400, detail="quality must be 1080p, 720p or 480p")
    if not DATABASE_URL or not HF_TOKEN:
        raise HTTPException(status_code=503, detail="Worker storage/database credentials are missing")

    job_id = str(uuid.uuid4())
    assigned_worker = "primary"
    try:
        with db() as conn:
            # Serialize assignment decisions so simultaneous submissions do not all
            # choose the same worker based on the same stale load snapshot.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('twitch_highlights_worker_dispatch'))")
            if SECONDARY_WORKER_URL:
                counts = dict(conn.execute(
                    """SELECT COALESCE(worker_id, 'primary'), count(*)
                       FROM twitch_highlights.jobs
                       WHERE status IN ('queued', 'starting', 'downloading', 'analyzing', 'rendering', 'uploading')
                       GROUP BY 1"""
                ).fetchall())
                primary_load = int(counts.get("primary", 0))
                secondary_load = int(counts.get("secondary", 0))
                if secondary_load < primary_load:
                    assigned_worker = "secondary"

            initial_status = "queued" if assigned_worker == "secondary" else "starting"
            account = conn.execute(
                "SELECT id FROM twitch_highlights.users WHERE client_key = %s",
                (uuid.UUID(x_client_key),)
            ).fetchone()
            user_id = account[0] if account else None
            if user_id:
                reserve_user_credit(conn, user_id, "highlights", "job_start", job_id)
            conn.execute(
                """INSERT INTO twitch_highlights.jobs
                   (id, vod_url, twitch_video_id, status, target_percent, quality,
                    client_key_hash, worker_id, user_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (job_id, str(payload.vod_url), video_id, initial_status,
                 payload.target_percent, payload.quality, owner_hash, assigned_worker, user_id)
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not create job: {str(exc)[:300]}")

    if assigned_worker == "secondary":
        try:
            response = httpx.post(
                f"{SECONDARY_WORKER_URL}/internal/process-job",
                json={"job_id": job_id},
                headers={"x-worker-secret": WORKER_API_SECRET},
                timeout=15
            )
            response.raise_for_status()
            logger.info("Dispatched job %s to secondary worker", job_id)
        except Exception as exc:
            logger.warning("Secondary worker dispatch failed for job %s: %s", job_id, exc)
            # Claim the still-queued job atomically. If the secondary already accepted
            # it but its response was lost, this update returns no row and prevents
            # duplicate processing on the primary worker.
            with db() as conn:
                fallback = conn.execute(
                    """UPDATE twitch_highlights.jobs
                       SET worker_id = 'primary', status = 'starting', updated_at = now()
                       WHERE id = %s AND worker_id = 'secondary' AND status = 'queued'
                       RETURNING id""",
                    (job_id,)
                ).fetchone()
            if fallback:
                assigned_worker = "primary"
                background.add_task(process_job, job_id, str(payload.vod_url),
                                    payload.target_percent, payload.quality)
            else:
                logger.info("Job %s was claimed by the secondary despite the dispatch response error", job_id)
    else:
        background.add_task(process_job, job_id, str(payload.vod_url),
                            payload.target_percent, payload.quality)

    return {"id": job_id, "status": "queued", "target_percent": payload.target_percent,
            "worker": assigned_worker}

def keep_segment_job_updated(segment_job_id: str, stop: threading.Event):
    """Refresh the lease timestamp so recovery never duplicates a live segmentation."""
    while not stop.wait(45):
        try:
            with db() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET updated_at=now()
                       WHERE id=%s AND status='analyzing'""",
                    (segment_job_id,)
                )
        except Exception:
            logger.exception("Could not refresh heartbeat for segment job %s", segment_job_id)


def process_segment_job(segment_job_id: str, source_job_id: str):
    WORKER_TASK_LOCK.acquire()
    stop = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop,), daemon=True)
    segment_heartbeat = threading.Thread(
        target=keep_segment_job_updated, args=(segment_job_id, stop), daemon=True
    )
    heartbeat.start()
    segment_heartbeat.start()
    try:
        with db() as conn:
            row = conn.execute(
                """SELECT output_storage_uri, output_duration_seconds, stream_title
                   FROM twitch_highlights.jobs WHERE id = %s AND status = 'completed'""",
                (source_job_id,)
            ).fetchone()
        if not row or not row[0]:
            raise RuntimeError("Исходное готовое видео не найдено или срок его хранения истёк")
        source_uri, duration, title = row
        with db() as conn:
            naming = conn.execute(
                "SELECT name_template, start_number, segment_mode FROM twitch_highlights.segment_jobs WHERE id=%s",
                (segment_job_id,)
            ).fetchone()
            name_template = naming[0] if naming and naming[0] else "segment-<x>"
            start_number = max(0, min(999999, int(naming[1] if naming else 1)))
            segment_mode = naming[2] if naming and naming[2] in ('short', 'long') else 'long'
            conn.execute(
                "UPDATE twitch_highlights.segment_jobs SET status='analyzing', worker_id=%s, updated_at=now() WHERE id=%s",
                (WORKER_ID, segment_job_id)
            )
        with tempfile.TemporaryDirectory(prefix=f"th-segments-{segment_job_id[:8]}-") as tmp:
            folder = Path(tmp)
            source = folder / "highlights-source.mp4"
            download_from_hf(source_uri, source)
            with db() as conn:
                source_clips = conn.execute(
                    """SELECT start_seconds, end_seconds, position, reason
                       FROM twitch_highlights.clips
                       WHERE job_id = %s
                       ORDER BY position""",
                    (source_job_id,)
                ).fetchall()
            clips_for_segments = [
                {"start_seconds": row[0], "end_seconds": row[1],
                 "position": row[2], "reason": row[3]}
                for row in source_clips
            ]
            def save_render_progress(total, rendered):
                progress = [{"index": i, "status": "pending"} for i in range(1, total + 1)]
                for item in rendered:
                    progress[item["index"] - 1] = {
                        "index": item["index"], "status": "rendered",
                        "start_seconds": item["start"], "end_seconds": item["end"],
                        "duration_seconds": item["duration_seconds"], "reason": item["reason"]
                    }
                with db() as progress_conn:
                    progress_conn.execute(
                        "UPDATE twitch_highlights.segment_jobs SET segments=%s, updated_at=now() WHERE id=%s AND status='analyzing'",
                        (json.dumps(progress, ensure_ascii=False), segment_job_id)
                    )

            segments = create_segments_from_clips(
                source, clips_for_segments, folder, segment_mode=segment_mode,
                progress_callback=save_render_progress
            )
            results = []
            progress_items = [{
                "index": i, "status": "rendered",
                "start_seconds": segment["start"], "end_seconds": segment["end"],
                "duration_seconds": segment["duration_seconds"], "reason": segment["reason"]
            } for i, segment in enumerate(segments, 1)]
            for index, segment in enumerate(segments, 1):
                with db() as conn:
                    current = conn.execute(
                        "SELECT status FROM twitch_highlights.segment_jobs WHERE id=%s",
                        (segment_job_id,)
                    ).fetchone()
                if not current or current[0] != "analyzing":
                    logger.info("Segment job %s was cancelled; stopping before upload", segment_job_id)
                    return
                uri = f"hf://buckets/{HF_BUCKET}/segments/{segment_job_id}/segment-{index:03d}.mp4"
                upload_to_hf(segment["path"], uri)
                display_number = start_number + index - 1
                expanded_name = name_template.replace("<x>", str(display_number)).replace("<X>", str(display_number))
                safe_name = "".join(
                    char for char in expanded_name
                    if char not in '<>:"/\\|?*' and ord(char) >= 32
                ).strip(" .")
                safe_name = " ".join(safe_name.split())[:120].rstrip(" .") or f"segment-{display_number}"
                uploaded_item = {
                    "index": index, "filename": f"{safe_name}.mp4",
                    "display_number": display_number, "storage_uri": uri,
                    "start_seconds": segment["start"], "end_seconds": segment["end"],
                    "duration_seconds": segment["duration_seconds"],
                    "reason": segment["reason"],
                    "boundary_confidence": segment.get("boundary_confidence", 1.0),
                    "status": "uploaded"
                }
                results.append(uploaded_item)
                progress_items[index - 1] = uploaded_item
                with db() as progress_conn:
                    progress_conn.execute(
                        "UPDATE twitch_highlights.segment_jobs SET segments=%s, updated_at=now() WHERE id=%s AND status='analyzing'",
                        (json.dumps(progress_items, ensure_ascii=False), segment_job_id)
                    )
            with db() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET status='completed', segments=%s, error_message=NULL, updated_at=now()
                       WHERE id=%s AND status='analyzing'""",
                    (json.dumps(results, ensure_ascii=False), segment_job_id)
                )
    except Exception as exc:
        logger.exception("Segment job %s failed", segment_job_id)
        try:
            with db() as conn:
                current = conn.execute(
                    "SELECT status FROM twitch_highlights.segment_jobs WHERE id=%s",
                    (segment_job_id,)
                ).fetchone()
                if not current or current[0] != "analyzing":
                    logger.info("Segment job %s already cancelled; preserving its status", segment_job_id)
                    return
                owner = conn.execute(
                    """SELECT j.user_id
                       FROM twitch_highlights.segment_jobs sj
                       JOIN twitch_highlights.jobs j ON j.id = sj.source_job_id
                       WHERE sj.id = %s""",
                    (segment_job_id,)
                ).fetchone()
                if owner and owner[0]:
                    refund_user_credit(conn, owner[0], "segments", "segment_job_start",
                                       "segment_job_refund", str(segment_job_id))
                conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET status='failed', error_message=%s, updated_at=now()
                       WHERE id=%s AND status='analyzing'""",
                    (str(exc)[:4000], segment_job_id)
                )
        except Exception:
            logger.exception("Could not save segment job failure")
    finally:
        stop.set()
        heartbeat.join(timeout=6)
        segment_heartbeat.join(timeout=6)
        WORKER_TASK_LOCK.release()


async def recover_interrupted_segment_jobs():
    """Resume queued or abandoned segmentation rows without creating jobs or charging credits again."""
    while True:
        await asyncio.sleep(30)
        try:
            with db() as conn:
                rows = conn.execute(
                    """SELECT id, source_job_id
                       FROM twitch_highlights.segment_jobs
                       WHERE worker_id = %s
                         AND ((status='queued' AND created_at < now() - interval '45 seconds')
                          OR (status='analyzing' AND updated_at < now() - interval '4 minutes'))
                       ORDER BY created_at
                       LIMIT 1
                       FOR UPDATE SKIP LOCKED"""
                , (WORKER_ID,)).fetchall()
                for segment_id, _source_id in rows:
                    conn.execute(
                        """UPDATE twitch_highlights.segment_jobs
                           SET status='analyzing', updated_at=now()
                           WHERE id=%s AND status IN ('queued','analyzing')""",
                        (segment_id,)
                    )
            for segment_id, source_id in rows:
                logger.warning(
                    "Recovering interrupted segmentation %s for source job %s",
                    segment_id, source_id
                )
                task = asyncio.create_task(asyncio.to_thread(
                    process_segment_job, str(segment_id), str(source_id)
                ))
                _RECOVERY_TASKS.add(task)
                task.add_done_callback(_RECOVERY_TASKS.discard)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Interrupted segment recovery scan failed")


def make_segment_zip_url(segment_job_id: str) -> str:
    expires = int(time.time()) + 7200
    payload = f"{segment_job_id}:zip:{expires}"
    signature = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/segment-zip/{segment_job_id}?expires={expires}&sig={signature}"


def make_segment_download_url(segment_job_id: str, index: int) -> str:
    expires = int(time.time()) + 7200
    payload = f"{segment_job_id}:{index}:{expires}"
    signature = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/segment-download/{segment_job_id}/{index}?expires={expires}&sig={signature}"



def make_download_url(job_id: str) -> str:
    expires = int(time.time()) + 7200
    signature = hmac.new(
        WORKER_API_SECRET.encode(),
        f"{job_id}:{expires}".encode(),
        hashlib.sha256
    ).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/download/{job_id}?expires={expires}&sig={signature}"

@app.get("/jobs")
def list_jobs(x_worker_secret: str = Header(default=""), x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    try:
        with db() as conn:
            rows = conn.execute(
                """SELECT id, vod_url, status, target_percent, quality,
                          source_duration_seconds, output_duration_seconds,
                          output_storage_uri, error_message, created_at, updated_at,
                          streamer_name, source_deleted_at, output_deleted_at, stream_title,
                          gemini_completed_segments, gemini_total_segments,
                          (SELECT count(*) FROM twitch_highlights.transcription_chunks tc WHERE tc.job_id = twitch_highlights.jobs.id AND tc.status = 'completed'),
                          (SELECT count(*) FROM twitch_highlights.transcription_chunks tc WHERE tc.job_id = twitch_highlights.jobs.id)
                   FROM twitch_highlights.jobs
                   WHERE client_key_hash = %s
                   ORDER BY created_at DESC LIMIT 100""",
                (owner_hash,)
            ).fetchall()
            refreshed_rows = []
            for row in rows:
                if not row[14]:
                    stream_title = get_vod_title(row[1])
                    if stream_title:
                        conn.execute(
                            "UPDATE twitch_highlights.jobs SET stream_title = %s WHERE id = %s",
                            (stream_title, row[0])
                        )
                        row = row[:14] + (stream_title,) + row[15:]
                if not row[11]:
                    streamer_name = get_streamer_name(row[1])
                    if streamer_name:
                        conn.execute(
                            "UPDATE twitch_highlights.jobs SET streamer_name = %s WHERE id = %s",
                            (streamer_name, row[0])
                        )
                        row = row[:11] + (streamer_name,) + row[12:]
                refreshed_rows.append(row)
            rows = refreshed_rows
        return {"jobs": [{
            "id": str(row[0]), "vod_url": safe_display_source_url(row[1]), "status": row[2],
            "target_percent": row[3], "quality": row[4],
            "source_duration_seconds": row[5], "output_duration_seconds": row[6],
            "output_storage_uri": row[7], "error": row[8],
            "download_url": make_download_url(str(row[0])) if row[2] == "completed" and row[7] else None,
            "created_at": row[9].isoformat(), "updated_at": row[10].isoformat(),
            "streamer_name": row[11], "stream_title": row[14],
            "gemini_completed_segments": row[15], "gemini_total_segments": row[16],
            "groq_completed_chunks": row[17], "groq_total_chunks": row[18],
            "source_deleted_at": row[12].isoformat() if row[12] else None,
            "output_deleted_at": row[13].isoformat() if row[13] else None
        } for row in rows]}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not list jobs: {str(exc)[:300]}")

@app.get("/jobs/{job_id}")
def get_job(job_id: str, x_worker_secret: str = Header(default=""), x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    try:
        with db() as conn:
            job = conn.execute(
                """SELECT id, vod_url, status, target_percent, quality,
                          source_duration_seconds, output_duration_seconds,
                          output_storage_uri, error_message, created_at, updated_at,
                          streamer_name, source_deleted_at, output_deleted_at, stream_title,
                          gemini_completed_segments, gemini_total_segments,
                          (SELECT count(*) FROM twitch_highlights.transcription_chunks tc WHERE tc.job_id = twitch_highlights.jobs.id AND tc.status = 'completed'),
                          (SELECT count(*) FROM twitch_highlights.transcription_chunks tc WHERE tc.job_id = twitch_highlights.jobs.id)
                   FROM twitch_highlights.jobs WHERE id = %s""",
                (job_id,)
            ).fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="Job not found")
            clips = conn.execute(
                """SELECT start_seconds, end_seconds, score, reason, position
                   FROM twitch_highlights.clips WHERE job_id = %s ORDER BY position""",
                (job_id,)
            ).fetchall()
        return {
            "id": str(job[0]), "vod_url": safe_display_source_url(job[1]), "status": job[2],
            "target_percent": job[3], "quality": job[4],
            "source_duration_seconds": job[5], "output_duration_seconds": job[6],
            "output_storage_uri": job[7], "error": job[8],
            "download_url": make_download_url(job_id) if job[2] == "completed" and job[7] else None,
            "created_at": job[9].isoformat(), "updated_at": job[10].isoformat(),
            "streamer_name": job[11], "stream_title": job[14],
            "gemini_completed_segments": job[15], "gemini_total_segments": job[16],
            "groq_completed_chunks": job[17], "groq_total_chunks": job[18],
            "source_deleted_at": job[12].isoformat() if job[12] else None,
            "output_deleted_at": job[13].isoformat() if job[13] else None,
            "clips": [{"start": c[0], "end": c[1], "score": float(c[2]) if c[2] is not None else None,
                       "reason": c[3], "position": c[4]} for c in clips]
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not read job: {str(exc)[:300]}")


@app.post("/segment-jobs", status_code=202)
def create_segment_job(payload: dict, background: BackgroundTasks,
                       x_worker_secret: str = Header(default=""),
                       x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    try:
        source_job_id = str(uuid.UUID(str(payload.get("source_job_id", ""))))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Некорректный ID исходного проекта")
    name_template = payload.get("name_template", "segment-<x>")
    if not isinstance(name_template, str):
        raise HTTPException(status_code=400, detail="Шаблон названия должен быть текстом")
    name_template = name_template.strip()[:160] or "segment-<x>"
    try:
        start_number = int(payload.get("start_number", 1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Начальный номер должен быть целым числом")
    if start_number < 0 or start_number > 999999:
        raise HTTPException(status_code=400, detail="Начальный номер должен быть от 0 до 999999")
    segment_mode = payload.get("segment_mode", "long")
    if segment_mode not in ("short", "long"):
        raise HTTPException(status_code=400, detail="Некорректный режим длительности сегментов")
    assigned_worker = "primary"
    with db() as conn:
        # Keep worker selection consistent with highlight-job dispatch.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('twitch_highlights_worker_dispatch'))")
        source = conn.execute(
            """SELECT status, output_storage_uri, output_duration_seconds, user_id
               FROM twitch_highlights.jobs WHERE id=%s AND client_key_hash=%s
               FOR UPDATE""",
            (source_job_id, owner_hash)
        ).fetchone()
        if not source or source[0] != "completed" or not source[1] or not source[2]:
            raise HTTPException(status_code=409, detail="Выбери проект с готовым видео, доступным в хранилище")
        if SECONDARY_WORKER_URL:
            loads = dict(conn.execute(
                """SELECT worker_id, sum(load_count)::int
                   FROM (
                     SELECT COALESCE(worker_id, 'primary') AS worker_id, count(*) AS load_count
                     FROM twitch_highlights.jobs
                     WHERE status IN ('queued', 'starting', 'downloading', 'analyzing', 'rendering', 'uploading')
                     GROUP BY 1
                     UNION ALL
                     SELECT COALESCE(worker_id, 'primary') AS worker_id, count(*) AS load_count
                     FROM twitch_highlights.segment_jobs
                     WHERE status IN ('queued', 'analyzing', 'uploading')
                     GROUP BY 1
                   ) active
                   GROUP BY worker_id"""
            ).fetchall())
            if int(loads.get("secondary", 0) or 0) < int(loads.get("primary", 0) or 0):
                assigned_worker = "secondary"
        segment_id = str(uuid.uuid4())
        if source[3]:
            reserve_user_credit(conn, source[3], "segments", "segment_job_start", segment_id)
        conn.execute(
            """INSERT INTO twitch_highlights.segment_jobs
               (id, source_job_id, status, name_template, start_number, segment_mode, worker_id)
               VALUES (%s,%s,'queued',%s,%s,%s,%s)""",
            (segment_id, source_job_id, name_template, start_number, segment_mode, assigned_worker)
        )

    if assigned_worker == "secondary":
        try:
            response = httpx.post(
                f"{SECONDARY_WORKER_URL}/internal/process-segment-job",
                json={"segment_job_id": segment_id},
                headers={"x-worker-secret": WORKER_API_SECRET},
                timeout=15
            )
            response.raise_for_status()
            logger.info("Dispatched segmentation %s to secondary worker", segment_id)
        except Exception as exc:
            logger.warning("Secondary segmentation dispatch failed for %s: %s", segment_id, exc)
            # If secondary did not claim it, move it back to primary atomically.
            with db() as conn:
                fallback = conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET worker_id='primary', updated_at=now()
                       WHERE id=%s AND worker_id='secondary' AND status='queued'
                       RETURNING id""",
                    (segment_id,)
                ).fetchone()
            if fallback:
                assigned_worker = "primary"
                background.add_task(process_segment_job, segment_id, source_job_id)
    else:
        background.add_task(process_segment_job, segment_id, source_job_id)
    return {"id": segment_id, "status": "queued", "worker_id": assigned_worker}


@app.get("/segment-jobs")
def list_segment_jobs(x_worker_secret: str = Header(default=""), x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    with db() as conn:
        rows = conn.execute(
            """SELECT sj.id, sj.source_job_id, sj.status, sj.segments, sj.error_message,
                      sj.created_at, sj.updated_at, j.stream_title, sj.segment_mode, sj.worker_id
               FROM twitch_highlights.segment_jobs sj
               JOIN twitch_highlights.jobs j ON j.id=sj.source_job_id
               WHERE j.client_key_hash=%s
               ORDER BY sj.created_at DESC LIMIT 100""",
            (owner_hash,)
        ).fetchall()
    return {"segment_jobs": [{
        "id": str(r[0]), "source_job_id": str(r[1]), "status": r[2],
        "segments": [
            {**item, "download_url": make_segment_download_url(str(r[0]), int(item["index"]))
             if item.get("storage_uri") else None}
            for item in (r[3] or [])
        ],
        "processed_segments": sum(1 for item in (r[3] or [])
                                  if item.get("status") in ("rendered", "uploaded") or item.get("storage_uri")),
        "total_segments": len(r[3] or []),
        "worker_id": r[9] or "primary",
        "error": r[4], "created_at": r[5].isoformat(), "updated_at": r[6].isoformat(),
        "stream_title": r[7], "segment_mode": r[8],
        "zip_download_url": make_segment_zip_url(str(r[0])) if r[2] == "completed" and r[3] else None
    } for r in rows]}


@app.get("/segment-zip/{segment_job_id}")
def download_segment_zip(segment_job_id: str, expires: int, sig: str):
    now = int(time.time())
    payload = f"{segment_job_id}:zip:{expires}"
    expected = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if expires < now or expires > now + 7200 or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid or expired download link")
    with db() as conn:
        row = conn.execute(
            "SELECT segments FROM twitch_highlights.segment_jobs WHERE id=%s AND status='completed'",
            (segment_job_id,)
        ).fetchone()
    if not row or not row[0]:
        raise HTTPException(status_code=404, detail="Segments not found")
    temp_dir = tempfile.mkdtemp(prefix="oriant-segment-zip-")
    archive_path = os.path.join(temp_dir, f"oriant-segments-{segment_job_id[:8]}.zip")
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
            for item in sorted(row[0], key=lambda x: int(x.get("index", 0))):
                index = int(item.get("index", 0))
                if not index or not item.get("storage_uri"):
                    raise RuntimeError("В списке сегментов обнаружена неполная запись")
                local_path = os.path.join(temp_dir, f"segment-{index:03d}.mp4")
                download_from_hf(item["storage_uri"], Path(local_path))
                archive.write(local_path, arcname=item.get("filename") or f"segment-{index:03d}.mp4")
        return FileResponse(
            archive_path, media_type="application/zip",
            filename=f"oriant-segments-{segment_job_id[:8]}.zip",
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True)
        )
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        logger.exception("Could not assemble segment ZIP for %s", segment_job_id)
        raise HTTPException(status_code=502, detail=f"Не удалось собрать ZIP-архив: {str(exc)[:300]}")


@app.get("/segment-download/{segment_job_id}/{index}")
def download_segment(segment_job_id: str, index: int, expires: int, sig: str):
    now = int(time.time())
    payload = f"{segment_job_id}:{index}:{expires}"
    expected = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if expires < now or expires > now + 7200 or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid or expired download link")
    with db() as conn:
        row = conn.execute(
            "SELECT segments FROM twitch_highlights.segment_jobs WHERE id=%s AND status='completed'",
            (segment_job_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Segments not found")
    item = next((x for x in (row[0] or []) if int(x.get("index", -1)) == index), None)
    if not item:
        raise HTTPException(status_code=404, detail="Segment not found")
    fd, local_path = tempfile.mkstemp(prefix="oriant-segment-", suffix=".mp4")
    os.close(fd)
    os.unlink(local_path)
    try:
        download_from_hf(item["storage_uri"], Path(local_path))
        return FileResponse(local_path, media_type="video/mp4",
            filename=item.get("filename") or f"oriant-segment-{index:03d}.mp4",
            background=BackgroundTask(os.remove, local_path))
    except Exception as exc:
        try:
            os.remove(local_path)
        except OSError:
            pass
        raise HTTPException(status_code=502, detail=f"Could not retrieve segment: {str(exc)[:300]}")


@app.get("/download/{job_id}")
def download_job(job_id: str, expires: int, sig: str):
    now = int(time.time())
    if expires < now or expires > now + 7200:
        raise HTTPException(status_code=403, detail="Download link expired")
    expected = hmac.new(
        WORKER_API_SECRET.encode(),
        f"{job_id}:{expires}".encode(),
        hashlib.sha256
    ).hexdigest()
    if not WORKER_API_SECRET or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid download signature")
    with db() as conn:
        row = conn.execute(
            "SELECT status, output_storage_uri FROM twitch_highlights.jobs WHERE id = %s",
            (job_id,)
        ).fetchone()
    if not row or row[0] != "completed" or not row[1]:
        raise HTTPException(status_code=404, detail="Finished video not found")
    fd, local_path = tempfile.mkstemp(prefix="oriant-highlights-", suffix=".mp4")
    os.close(fd)
    os.unlink(local_path)
    try:
        env = os.environ.copy()
        env["HF_TOKEN"] = HF_TOKEN
        run(["hf", "buckets", "cp", row[1], local_path], env=env)
        return FileResponse(
            local_path,
            media_type="video/mp4",
            filename=f"oriant-highlights-{job_id}.mp4",
            background=BackgroundTask(os.remove, local_path)
        )
    except Exception as exc:
        try:
            os.remove(local_path)
        except OSError:
            pass
        raise HTTPException(status_code=502, detail=f"Could not retrieve output file: {str(exc)[:300]}")
