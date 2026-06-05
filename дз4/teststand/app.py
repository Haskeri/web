"""
Тестовый стенд 3.11.1 — Flask-приложение (исправленная версия).

Устранённые уязвимости:
  T-S-01  — rate limiting: не более 5 попыток за 10 минут (по IP)
  T-SS-02 — ротация session ID после успешной 2FA
  T-SS-01 — флаги HttpOnly, Secure, SameSite=Lax на сессионных cookie
  T-S-05  — email-восстановление требует подтверждения TOTP
  T-S-02  — WebAuthn challenge берётся с сервера, не от клиента

Частично сохранившаяся уязвимость:
  SESS-002 — Flask использует подписанные cookie-сессии; истинная смена
             идентификатора на уровне транспорта возможна только при переходе
             на серверное хранилище сессий (flask-session + Redis/DB).
             В тестовой среде выполняется эмуляция: данные копируются,
             сессия очищается и переинициализируется заново.
"""

import time
import base64
import secrets
import json
import pyotp
from flask import (
    Flask,
    request,
    session,
    jsonify,
    render_template,
    redirect,
    url_for,
)

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)

# [FIX T-SS-01] Защитные флаги cookie
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# ---------------------------------------------------------------------------
# In-memory хранилища
# ---------------------------------------------------------------------------
USERS: dict[str, dict] = {}

# [FIX T-S-02] Серверное хранилище WebAuthn-челленджей: token -> challenge
WEBAUTHN_CHALLENGES: dict[str, str] = {}

# [FIX T-S-01] Rate limiting: ip -> [(timestamp, ...)]
_RATE_LIMIT: dict[str, list[float]] = {}
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW = 600  # секунд (10 минут)


def _check_rate_limit(key: str) -> bool:
    """Возвращает True если запрос разрешён, False если превышен лимит."""
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW
    attempts = [t for t in _RATE_LIMIT.get(key, []) if t > window_start]
    if len(attempts) >= RATE_LIMIT_MAX:
        _RATE_LIMIT[key] = attempts
        return False
    attempts.append(now)
    _RATE_LIMIT[key] = attempts
    return True


def _get_user(email: str) -> dict | None:
    return USERS.get(email)


def _current_user() -> dict | None:
    return _get_user(session.get("email", ""))


# ---------------------------------------------------------------------------
# Страницы
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    return render_template("index.html", user=_current_user(), fixed=True)


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    totp_uri = None
    totp_secret = None

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not email or not password:
            error = "Заполните все поля."
        elif email in USERS:
            error = "Пользователь уже существует."
        else:
            secret = pyotp.random_base32()
            USERS[email] = {
                "password": password,
                "totp_secret": secret,
                "recovery_email": email,
            }
            totp = pyotp.TOTP(secret)
            totp_uri = totp.provisioning_uri(name=email, issuer_name="TestStand-Fixed")
            totp_secret = secret

    return render_template(
        "register.html",
        error=error,
        totp_uri=totp_uri,
        totp_secret=totp_secret,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = _get_user(email)
        if not user or user["password"] != password:
            error = "Неверный логин или пароль."
        else:
            # [FIX T-SS-02] Очищаем сессию перед установкой новых данных,
            # принудительно форсируя перевыпуск cookie Flask.
            session.clear()
            session["email"] = email
            session["2fa_verified"] = False
            session.modified = True
            return redirect(url_for("verify_2fa_page"))
    return render_template("login.html", error=error, fixed=True)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/2fa")
def verify_2fa_page():
    if not session.get("email"):
        return redirect(url_for("login"))
    return render_template("verify_2fa.html", fixed=True)


@app.route("/recover")
def recover_page():
    return render_template("recover.html", fixed=True)


@app.route("/dashboard")
def dashboard():
    if not session.get("email") or not session.get("2fa_verified"):
        return redirect(url_for("login"))
    return render_template("dashboard.html", user=_current_user(), email=session["email"], fixed=True)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@app.route("/api/2fa/verify", methods=["POST"])
def api_2fa_verify():
    """[FIX T-S-01] Rate limiting: не более 5 попыток за 10 минут по IP."""
    email = session.get("email")
    if not email:
        return jsonify({"ok": False, "error": "Не аутентифицирован"}), 401

    # [FIX T-S-01] Ключ — IP + email, чтобы не блокировать других пользователей.
    rl_key = f"{request.remote_addr}:{email}"
    if not _check_rate_limit(rl_key):
        return jsonify({
            "ok": False,
            "error": f"Превышен лимит попыток. Повторите через {RATE_LIMIT_WINDOW // 60} минут."
        }), 429

    user = _get_user(email)
    if not user:
        return jsonify({"ok": False, "error": "Пользователь не найден"}), 404

    code = request.json.get("code", "") if request.is_json else request.form.get("code", "")
    totp = pyotp.TOTP(user["totp_secret"])

    if totp.verify(code):
        # [FIX T-SS-02] Ротация сессии: сохраняем данные, очищаем, восстанавливаем.
        saved_email = session["email"]
        session.clear()
        session["email"] = saved_email
        session["2fa_verified"] = True
        session.modified = True
        return jsonify({"ok": True, "redirect": url_for("dashboard")})

    return jsonify({"ok": False, "error": "Неверный код"}), 403


@app.route("/api/recover", methods=["POST"])
def api_recover():
    """[FIX T-S-05] Смена пароля требует действующего TOTP-кода."""
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    new_password = data.get("new_password") or ""
    totp_code = (data.get("totp_code") or "").strip()

    user = _get_user(email)
    if not user:
        return jsonify({"ok": True, "message": "Если аккаунт существует, пароль обновлён."})

    # [FIX T-S-05] Проверяем TOTP перед изменением пароля.
    if not totp_code:
        return jsonify({"ok": False, "error": "Требуется код 2FA."}), 403

    totp = pyotp.TOTP(user["totp_secret"])
    if not totp.verify(totp_code):
        return jsonify({"ok": False, "error": "Неверный код 2FA."}), 403

    user["password"] = new_password
    return jsonify({"ok": True, "message": "Пароль успешно изменён."})


@app.route("/api/webauthn/challenge", methods=["POST"])
def api_webauthn_challenge():
    """Генерация WebAuthn-челленджа; привязывается к одноразовому токену."""
    challenge = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    token = secrets.token_hex(16)
    # [FIX T-S-02] Челлендж хранится на сервере, клиенту передаётся только reference-токен.
    WEBAUTHN_CHALLENGES[token] = challenge
    return jsonify({"ok": True, "challenge": challenge, "token": token})


@app.route("/api/webauthn/verify", methods=["POST"])
def api_webauthn_verify():
    """[FIX T-S-02] Сервер использует серверный challenge, игнорирует клиентский."""
    data = request.get_json(force=True, silent=True) or {}
    token = data.get("token", "")
    client_data_json = data.get("clientDataJSON", "")

    # [FIX T-S-02] Извлекаем challenge с сервера по токену, удаляем (одноразовый).
    server_challenge = WEBAUTHN_CHALLENGES.pop(token, None)
    if not server_challenge:
        return jsonify({"ok": False, "error": "Недействительный или истёкший токен"}), 400

    try:
        decoded = base64.urlsafe_b64decode(client_data_json + "==")
        cd = json.loads(decoded)
        challenge_in_cd = cd.get("challenge", "")
    except Exception:
        return jsonify({"ok": False, "error": "Некорректный clientDataJSON"}), 400

    # Сравниваем с серверным значением.
    if challenge_in_cd == server_challenge:
        saved_email = session.get("email")
        session.clear()
        session["email"] = saved_email
        session["2fa_verified"] = True
        session.modified = True
        return jsonify({"ok": True, "message": "WebAuthn успешно верифицирован"})

    return jsonify({"ok": False, "error": "Верификация не прошла"}), 403


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Secure=True требует HTTPS; для локального теста используйте ngrok или mkcert.
    app.run(debug=False, port=5001)
