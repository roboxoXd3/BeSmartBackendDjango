"""
Django-native email-OTP authentication service.

Replaces Supabase Auth: Django generates a short numeric code, stores only its
salted hash with an expiry, verifies it in constant time, and on success issues
a Django-signed JWT (simplejwt). Resend delivers the email (SMTP, see settings).
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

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


def generate_and_send(email: str, purpose: str = "login") -> None:
    """Create an OTP row (hash only) and email the plaintext code via Resend."""
    email = _norm(email)
    code = "".join(secrets.choice("0123456789") for _ in range(CODE_LENGTH))
    EmailOTP.objects.create(
        email=email,
        code_hash=_hash_code(email, code),
        purpose=purpose,
        expires_at=timezone.now() + timedelta(minutes=EXP_MINUTES),
    )
    send_mail(
        subject="Your Be Smart verification code",
        message=f"Your Be Smart verification code is {code}. It expires in {EXP_MINUTES} minutes.",
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        html_message=(
            f"<p>Your Be Smart verification code is "
            f"<b style='font-size:22px;letter-spacing:3px'>{code}</b>.</p>"
            f"<p>It expires in {EXP_MINUTES} minutes. If you didn't request this, you can ignore this email.</p>"
        ),
        fail_silently=False,
    )


def verify(email: str, code: str):
    """(ok, message). Consumes the OTP on success; counts attempts; constant-time."""
    email = _norm(email)
    now = timezone.now()
    otp = (
        EmailOTP.objects.filter(email=email, consumed=False, expires_at__gte=now)
        .order_by("-created_at")
        .first()
    )
    if otp is None:
        return False, "Invalid or expired code."
    if otp.attempts >= MAX_ATTEMPTS:
        return False, "Too many incorrect attempts. Please request a new code."
    otp.attempts += 1
    otp.save(update_fields=["attempts"])
    if hmac.compare_digest(otp.code_hash, _hash_code(email, code or "")):
        # Burn this code and any other outstanding codes for the address.
        EmailOTP.objects.filter(email=email, consumed=False).update(consumed=True)
        return True, None
    return False, "Invalid or expired code."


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


def get_or_create_user(email: str):
    """Resolve the Django user for an email, creating a passwordless one if new."""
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
    from rest_framework_simplejwt.serializers import TokenRefreshSerializer as JWTRefreshSerializer
    from rest_framework_simplejwt.tokens import AccessToken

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

    now = timezone.now()
    return {
        "access_token": access_str,
        "refresh_token": new_refresh,
        "token_type": "bearer",
        "expires_in": int(access.lifetime.total_seconds()),
        "expires_at": int((now + access.lifetime).timestamp()),
        "access": access_str,
        "refresh": new_refresh,
    }, 200


def issue_tokens(user) -> dict:
    """Mint a Django simplejwt access+refresh pair in the app's standard shape."""
    refresh = RefreshToken.for_user(user)
    access = refresh.access_token
    now = timezone.now()
    return {
        "access_token": str(access),
        "refresh_token": str(refresh),
        "token_type": "bearer",
        "expires_in": int(access.lifetime.total_seconds()),
        "expires_at": int((now + access.lifetime).timestamp()),
        # aliases kept for older clients / parity with TokenRefreshView
        "access": str(access),
        "refresh": str(refresh),
    }
