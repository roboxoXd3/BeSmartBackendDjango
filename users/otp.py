"""
Django-native authentication service (replaces Supabase Auth).

Sign-in is email + password, checked by Django. Email one-time codes (only the
salted hash is stored, verified in constant time, Resend-delivered) are used
for: verifying the email at signup, forgot-password, and the second step of
admin sign-in. On success Django issues its own JWT pair (simplejwt).

Passwords of pre-migration accounts are the bcrypt hashes in Supabase's
auth.users (copied with the data). They are imported on first sign-in, so
existing customers keep their current password.
"""
import hashlib
import hmac
import secrets
from datetime import timedelta
from html import escape
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from .models import EmailOTP, Profile
from besmart_backend.utils.logger import get_logger

logger = get_logger(__name__)
User = get_user_model()

# Tunable via env (see settings.py / .env)
CODE_LENGTH = int(getattr(settings, "OTP_LENGTH", 6) or 6)
EXP_MINUTES = int(getattr(settings, "OTP_EXP_MINUTES", 10) or 10)
MAX_ATTEMPTS = 5          # wrong-code tries per issued OTP
RESEND_COOLDOWN_SECS = 60  # min gap between requests to one email
MAX_PER_HOUR = 5          # issued codes per email per hour


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def _hash_code(email: str, code: str) -> str:
    # Salted with SECRET_KEY + email so the stored hash is useless off-box and
    # not reusable across addresses. Verified with hmac.compare_digest.
    return hashlib.sha256(f"{settings.SECRET_KEY}:{_norm(email)}:{code}".encode()).hexdigest()


def can_request(email: str):
    """(allowed, message). Rate-limits code requests per email."""
    email = _norm(email)
    now = timezone.now()
    if EmailOTP.objects.filter(email=email, created_at__gte=now - timedelta(seconds=RESEND_COOLDOWN_SECS)).exists():
        return False, "Please wait a minute before requesting another code."
    if EmailOTP.objects.filter(email=email, created_at__gte=now - timedelta(hours=1)).count() >= MAX_PER_HOUR:
        return False, "Too many code requests. Please try again later."
    return True, None


EMAIL_SUBJECTS = {
    "signup": "Verify your Be Smart account",
    "reset": "Reset your Be Smart password",
    "admin_login": "Your Be Smart admin sign-in code",
}


def generate_and_send(email: str, purpose: str, payload: dict | None = None) -> None:
    """Create an OTP row (hash only) for one purpose and email the plaintext code."""
    email = _norm(email)
    code = "".join(secrets.choice("0123456789") for _ in range(CODE_LENGTH))
    # A new code replaces any outstanding code of the same purpose.
    EmailOTP.objects.filter(email=email, purpose=purpose, consumed=False).update(consumed=True)
    EmailOTP.objects.create(
        email=email,
        code_hash=_hash_code(email, code),
        purpose=purpose,
        payload=payload,
        expires_at=timezone.now() + timedelta(minutes=EXP_MINUTES),
    )
    text = f"Your Be Smart verification code is {code}. It expires in {EXP_MINUTES} minutes."
    html = (
        f"<p>Your Be Smart verification code is "
        f"<b style='font-size:22px;letter-spacing:3px'>{code}</b>.</p>"
        f"<p>It expires in {EXP_MINUTES} minutes. If you didn't request this, you can ignore this email.</p>"
    )
    if purpose == "reset":
        # Older app builds have no screen to type the code into: offer the website.
        reset_url = f"{settings.WEBSITE_URL}/auth/reset-password?{urlencode({'email': email})}"
        text += (
            f"\n\nEnter the code in the Be Smart app, or reset your password on the website: {reset_url}"
        )
        html += (
            f"<p>Enter the code in the Be Smart app, or "
            f"<a href=\"{escape(reset_url)}\">reset your password on the website</a>.</p>"
        )
    send_mail(
        subject=EMAIL_SUBJECTS.get(purpose, "Your Be Smart verification code"),
        message=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        html_message=html,
        fail_silently=False,
    )


def verify(email: str, code: str, purpose: str):
    """
    (otp_row | None, message). Only a code issued for `purpose` is accepted.
    Consumes the code on success; counts attempts; constant-time compare.
    """
    email = _norm(email)
    now = timezone.now()
    otp = (
        EmailOTP.objects.filter(email=email, purpose=purpose, consumed=False, expires_at__gte=now)
        .order_by("-created_at")
        .first()
    )
    if otp is None:
        return None, "Invalid or expired code."
    if otp.attempts >= MAX_ATTEMPTS:
        return None, "Too many incorrect attempts. Please request a new code."
    otp.attempts += 1
    otp.save(update_fields=["attempts"])
    if hmac.compare_digest(otp.code_hash, _hash_code(email, code or "")):
        EmailOTP.objects.filter(email=email, purpose=purpose, consumed=False).update(consumed=True)
        return otp, None
    return None, "Invalid or expired code."


def legacy_auth_user(email: str):
    """
    (id, created_at) of the pre-migration Supabase account for this email, read
    from the auth.users table that is copied along with the data. Historical rows
    (orders, carts, wishlist, addresses, profiles, loyalty) are keyed by that id,
    so a returning customer must keep it. None if the table/row doesn't exist.
    """
    from django.db import DatabaseError, connection, transaction

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT id, created_at FROM auth.users WHERE lower(email) = lower(%s) "
                    "ORDER BY created_at LIMIT 1",
                    [_norm(email)],
                )
                return cur.fetchone()
    except DatabaseError:
        return None


def legacy_password_hash(email: str):
    """
    bcrypt hash of the confirmed pre-migration Supabase account for this email
    (auth.users.encrypted_password), or None. Unconfirmed Supabase sign-ups are
    ignored: they never proved they own the address.
    """
    from django.db import DatabaseError, connection, transaction

    try:
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT encrypted_password FROM auth.users WHERE lower(email) = lower(%s) "
                    "AND email_confirmed_at IS NOT NULL ORDER BY created_at LIMIT 1",
                    [_norm(email)],
                )
                row = cur.fetchone()
    except DatabaseError:
        return None
    if row and row[0] and str(row[0]).startswith("$2"):
        return str(row[0])
    return None


def find_user(email: str):
    return User.objects.filter(email__iexact=_norm(email)).order_by("date_joined").first()


def has_password(user) -> bool:
    """A real password is set. An empty string (rows created by the Supabase
    sync) counts as none, even though Django calls it "usable"."""
    return bool(user.password) and user.has_usable_password()


def authenticate_password(email: str, password: str):
    """
    The user for this email + password, or None. A Django user with no usable
    password yet (pre-migration account, or one created by an earlier
    passwordless build) is checked against its Supabase bcrypt hash; on a match
    the hash is stored on the user and upgraded to PBKDF2 by check_password().
    Inactive users are returned too — the caller decides (403 vs 401).
    """
    email = _norm(email)
    if not email or not password:
        return None
    user = find_user(email)
    if user is not None and has_password(user):
        return user if user.check_password(password) else None

    legacy_hash = legacy_password_hash(email)
    if not legacy_hash:
        return None
    import bcrypt
    try:
        if not bcrypt.checkpw(password.encode(), legacy_hash.encode()):
            return None
    except ValueError:
        return None
    if user is None:
        user = get_or_create_user(email)
    user.set_password(password)  # store as PBKDF2 straight away
    user.save(update_fields=["password"])
    logger.info("legacy_password_imported", user_id=str(user.id))
    return user


def get_or_create_user(email: str):
    """Resolve the Django user for an email, creating one (no password yet) if new."""
    email = _norm(email)
    user = User.objects.filter(email__iexact=email).order_by("date_joined").first()
    if user is None:
        legacy = legacy_auth_user(email)
        kwargs = {"email": email, "username": email}
        if legacy and not User.objects.filter(id=legacy[0]).exists():
            kwargs["id"] = legacy[0]
            if legacy[1]:
                kwargs["date_joined"] = legacy[1]
        user = User.objects.create(**kwargs)
        user.set_unusable_password()
        user.save(update_fields=["password"])
        Profile.objects.get_or_create(id=user, defaults={"role": "customer"})
        logger.info("otp_user_created", email=email, user_id=str(user.id), reused_legacy_id="id" in kwargs)
    return user


def find_active_admin(email: str):
    """The active admin_users row for this email, or None."""
    from admin_api.models import AdminUser
    return AdminUser.objects.filter(email__iexact=_norm(email), is_active=True).first()


def reconcile_staff(user) -> None:
    """
    Mirror admin_users onto Django's is_staff on every OTP login (same rule the
    old Supabase sync used), so a new/deactivated admin takes effect without a
    manual flip. Superusers are left alone.
    """
    if user.is_superuser:
        return
    is_admin = find_active_admin(user.email) is not None
    if user.is_staff != is_admin:
        user.is_staff = is_admin
        user.save(update_fields=["is_staff"])


def link_admin_login(user, admin) -> None:
    """Attach the Django user to its admin_users row (if unlinked) and stamp last login."""
    fields = ["last_login_at"]
    if admin.user_id is None:
        admin.user = user
        fields.append("user")
    admin.last_login_at = timezone.now()
    admin.save(update_fields=fields)


def admin_profile(admin) -> dict:
    return {
        "id": str(admin.id),
        "user_id": str(admin.user_id) if admin.user_id else None,
        "email": admin.email,
        "full_name": admin.full_name,
        "role": admin.role,
        "permissions": admin.permissions,
        "is_active": admin.is_active,
        "profile_image_url": admin.profile_image_url,
        "last_login_at": admin.last_login_at.isoformat() if admin.last_login_at else None,
        "created_at": admin.created_at.isoformat() if admin.created_at else None,
        "updated_at": admin.updated_at.isoformat() if admin.updated_at else None,
    }


def looks_like_django_jwt(token: str) -> bool:
    """Django simplejwt tokens are JWTs; Supabase refresh tokens are opaque strings."""
    return isinstance(token, str) and token.count(".") == 2


def refresh_django_tokens(refresh_str: str):
    """
    Rotate a Django refresh token and return (body, status). Used by the legacy
    /token/refresh/ endpoint so mobile builds that call it keep working with
    OTP-issued tokens. Response keys match the app's access_token/refresh_token shape.
    """
    from rest_framework.exceptions import ValidationError
    from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
    from rest_framework_simplejwt.tokens import AccessToken
    from .jwt import CappedTokenRefreshSerializer as JWTRefreshSerializer

    ser = JWTRefreshSerializer(data={"refresh": refresh_str})
    try:
        ser.is_valid(raise_exception=True)
    except (InvalidToken, TokenError, ValidationError):
        return {"error": "Session expired. Please log in again."}, 401

    access_str = ser.validated_data["access"]
    new_refresh = ser.validated_data.get("refresh", refresh_str)
    access = AccessToken(access_str)
    user_id = access.get("user_id")
    if not User.objects.filter(id=user_id, is_active=True).exists():
        return {"error": "This account has been disabled."}, 403

    exp = int(access["exp"])
    return {
        "access_token": access_str,
        "refresh_token": new_refresh,
        "token_type": "bearer",
        "expires_in": max(0, exp - int(timezone.now().timestamp())),
        "expires_at": exp,
        "access": access_str,
        "refresh": new_refresh,
    }, 200


def issue_tokens(user, absolute_days: int | None = None) -> dict:
    """
    Mint a Django simplejwt access+refresh pair in the app's standard shape.
    `absolute_days` caps the whole session (used for admins): the refresh token
    carries `abs_exp`, which users.jwt.CappedTokenRefreshSerializer enforces on
    every rotation, so the session can't outlive it.
    """
    refresh = RefreshToken.for_user(user)
    if absolute_days:
        abs_exp = int((timezone.now() + timedelta(days=absolute_days)).timestamp())
        refresh["abs_exp"] = abs_exp
        if int(refresh["exp"]) > abs_exp:
            refresh["exp"] = abs_exp
    access = refresh.access_token
    if absolute_days and int(access["exp"]) > int(refresh["abs_exp"]):
        access["exp"] = int(refresh["abs_exp"])
    exp = int(access["exp"])
    return {
        "access_token": str(access),
        "refresh_token": str(refresh),
        "token_type": "bearer",
        "expires_in": max(0, exp - int(timezone.now().timestamp())),
        "expires_at": exp,
        # aliases kept for older clients / parity with TokenRefreshView
        "access": str(access),
        "refresh": str(refresh),
    }
