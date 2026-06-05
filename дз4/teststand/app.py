"""
Тестовый стенд 3.11.1 — Flask-приложение с намеренно внесёнными уязвимостями.

Уязвимости введены намеренно для верификации комплекса защиты:
  T-S-01  — отсутствие rate limiting на /api/2fa/verify
  T-SS-02 — отсутствие ротации session ID после успешной 2FA
  T-SS-01 — отсутствие флагов HttpOnly и Secure на сессионных cookie
  T-S-05  — email-восстановление без требования 2FA
  T-S-02  — принятие клиентского challenge при WebAuthn-верификации
"""

import os
import base64
import secrets
import pyotp
from flask import (
    Flask,
    request,
    session,
    jsonify,
    render_template,
    redirect,
    url_for,
    make_response,
)

app = Flask(__name__)
app.secret_key = "dev-secret-key-not-for-production"

# [T-SS-01] HttpOnly и Secure намеренно отключены
app.config["SESSION_COOKIE_HTTPONLY"] = False
app.config["SESSION_COOKIE_SECURE"] = False
app.config["SESSION_COOKIE_SAMESITE"] = None

# ---------------------------------------------------------------------------
# In-memory хранилище пользователей
# ---------------------------------------------------------------------------
USERS: dict[str, dict] = {}  # email -> {password, totp_secret, recovery_email}

# Серверное хранилище WebAuthn-челленджей (правильная реализация хранила бы здесь)
WEBAUTHN_CHALLENGES: dict[str, str] = {}  # session_id -> challenge


def _get_user(email: str) -> dict | None:
    return USERS.get(email)


def _current_user() -> dict | None:
    return _get_user(session.get("email", ""))


# ---------------------------------------------------------------------------
# Вспомогательные страницы
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    user = _current_user()
    return render_template("index.html", user=user)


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
                "2fa_verified": False,
            }
            totp = pyotp.TOTP(secret)
            totp_uri = totp.provisioning_uri(name=email, issuer_name="TestStand")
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
            # [T-SS-02] session ID НЕ ротируется — намеренная уязвимость.
            # Правильно: session.clear() + переинициализация до session["email"].
            session["email"] = email
            session["2fa_verified"] = False
            return redirect(url_for("verify_2fa_page"))
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route("/2fa")
def verify_2fa_page():
    if not session.get("email"):
        return redirect(url_for("login"))
    return render_template("verify_2fa.html")


@app.route("/recover")
def recover_page():
    return render_template("recover.html")


@app.route("/dashboard")
def dashboard():
    if not session.get("email") or not session.get("2fa_verified"):
        return redirect(url_for("login"))
    return render_template("dashboard.html", user=_current_user(), email=session["email"])


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@app.route("/api/2fa/verify", methods=["POST"])
def api_2fa_verify():
    """
    [T-S-01] Нет rate limiting — атакующий может перебирать 6-значные коды
    неограниченное число раз в секунду.
    """
    email = session.get("email")
    if not email:
        return jsonify({"ok": False, "error": "Не аутентифицирован"}), 401

    user = _get_user(email)
    if not user:
        return jsonify({"ok": False, "error": "Пользователь не найден"}), 404

    code = request.json.get("code", "") if request.is_json else request.form.get("code", "")
    totp = pyotp.TOTP(user["totp_secret"])

    if totp.verify(code):
        # [T-SS-02] Session ID не обновляется после успешной 2FA.
        session["2fa_verified"] = True
        return jsonify({"ok": True, "redirect": url_for("dashboard")})

    return jsonify({"ok": False, "error": "Неверный код"}), 403


@app.route("/api/recover", methods=["POST"])
def api_recover():
    """
    [T-S-05] Восстановление пароля по email выполняется без подтверждения 2FA.
    Достаточно знать email — новый пароль устанавливается сразу.
    """
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    new_password = data.get("new_password") or ""

    user = _get_user(email)
    if not user:
        # Возвращаем 200 намеренно, чтобы не раскрывать факт существования.
        return jsonify({"ok": True, "message": "Если аккаунт существует, пароль обновлён."})

    # [T-S-05] Нет проверки TOTP / второго фактора перед сменой пароля.
    user["password"] = new_password
    return jsonify({"ok": True, "message": "Пароль успешно изменён."})


@app.route("/api/webauthn/challenge", methods=["POST"])
def api_webauthn_challenge():
    """Генерация WebAuthn-челленджа для текущей сессии."""
    sid = request.cookies.get("session")
    if not sid:
        return jsonify({"ok": False, "error": "Нет сессии"}), 401

    challenge = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    # Сохраняем серверный челлендж (правильная реализация)
    WEBAUTHN_CHALLENGES[sid] = challenge
    return jsonify({"ok": True, "challenge": challenge})


@app.route("/api/webauthn/verify", methods=["POST"])
def api_webauthn_verify():
    """
    [T-S-02] Сервер принимает challenge из тела запроса, присланного клиентом,
    вместо того чтобы извлекать его из серверного хранилища WEBAUTHN_CHALLENGES.
    Атакующий может подставить любой challenge и совпадающую подпись.
    """
    data = request.get_json(force=True, silent=True) or {}

    # [T-S-02] Намеренная уязвимость: берём challenge от клиента, не с сервера.
    client_challenge = data.get("challenge", "")
    client_data_json = data.get("clientDataJSON", "")

    try:
        decoded = base64.urlsafe_b64decode(client_data_json + "==")
        import json as _json
        cd = _json.loads(decoded)
        challenge_in_cd = cd.get("challenge", "")
    except Exception:
        return jsonify({"ok": False, "error": "Некорректный clientDataJSON"}), 400

    # Сравниваем с клиентским challenge — это и есть уязвимость.
    if challenge_in_cd == client_challenge:
        session["2fa_verified"] = True
        return jsonify({"ok": True, "message": "WebAuthn успешно верифицирован (уязвимо)"})

    return jsonify({"ok": False, "error": "Верификация не прошла"}), 403


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(debug=True, port=5001)
