from rest_framework import generics, permissions, status, serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from django.contrib.auth import get_user_model
from .serializers import (
    RegisterSerializer, RegisterResponseSerializer, MessageSerializer, UserSerializer, ProfileSerializer,
    LogoutSerializer, LoginSerializer, PasswordResetSerializer, PasswordChangeSerializer,
    AccountDeleteSerializer, ProfilePhotoUploadSerializer, TokenRefreshSerializer,
    TokenRefreshResponseSerializer, LoginResponseSerializer, VendorLoginResponseSerializer,
    AdminLoginResponseSerializer, AuthErrorSerializer,
    SignupStartSerializer, EmailCodeSerializer, PasswordResetConfirmSerializer,
    OTPSentResponseSerializer, AdminLoginStartResponseSerializer, TokensWithUserSerializer,
)
from .authentication import sync_supabase_user
from .supabase_gateway import SupabaseAuthError, call_supabase
from . import otp as otp_service
from django.db import IntegrityError, transaction
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiResponse
from django.conf import settings
from django.core.files.storage import storages

import base64
import json
import os
import uuid
from besmart_backend.utils.logger import get_logger

logger = get_logger(__name__)

User = get_user_model()


def _session_tokens(session):
    return {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "token_type": session.token_type or "bearer",
        "expires_in": session.expires_in,
        "expires_at": session.expires_at,
    }


def _bearer_token(request):
    parts = request.headers.get('Authorization', '').split(' ')
    if len(parts) == 2 and parts[0].lower() == 'bearer' and parts[1]:
        return parts[1]
    return None


def _sync_user(event, supabase_user):
    """Mirror the Supabase user into Django; a conflicting Django row is a 409, not a 500."""
    try:
        return sync_supabase_user(supabase_user)
    except IntegrityError as e:
        logger.error(f"{event}_user_sync_conflict", supabase_user_id=str(supabase_user.id), error=str(e))
        raise SupabaseAuthError("This account conflicts with an existing user record. Please contact support.", 409)


def _field_errors(name, fields, description):
    return OpenApiResponse(
        response=inline_serializer(name=name, fields={
            f: serializers.ListField(child=serializers.CharField(), required=False) for f in fields
        }),
        description=description,
    )


def _error(description):
    return OpenApiResponse(response=AuthErrorSerializer, description=description)


UPSTREAM_ERROR_RESPONSES = {
    429: _error("Supabase Auth rate limit reached. Retry after a short wait."),
    502: _error("Supabase Auth could not be reached."),
    503: _error("Supabase credentials are not configured on the server."),
}

LOGIN_ERROR_RESPONSES = {
    400: _field_errors("LoginValidationError", ["email", "password"], "Validation error, keyed by field."),
    401: _error("Invalid email or password."),
    429: _error("Too many failed sign-in attempts for this email. Wait and retry."),
}

CODE_SEND_RESPONSES = {
    429: _error("A code was requested too recently / too often for this email."),
    502: _error("The code could not be emailed (mailer error). Retry shortly."),
}

# --- sign-in brute-force guard (per email, per process cache) ---------------
LOGIN_FAIL_LIMIT = 10
LOGIN_FAIL_WINDOW_SECS = 15 * 60


def _fail_key(email):
    return f"auth:login_fail:{(email or '').strip().lower()}"


def _login_locked(email):
    from django.core.cache import cache
    return (cache.get(_fail_key(email)) or 0) >= LOGIN_FAIL_LIMIT


def _record_login_fail(email):
    from django.core.cache import cache
    key = _fail_key(email)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, LOGIN_FAIL_WINDOW_SECS)


def _clear_login_fails(email):
    from django.core.cache import cache
    cache.delete(_fail_key(email))


def _password_sign_in(request, event):
    """
    Validate {email, password} and authenticate. Returns (user, None) or
    (None, Response). Inactive accounts get 403, wrong credentials 401.
    """
    serializer = LoginSerializer(data=request.data)
    if not serializer.is_valid():
        return None, Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    email = serializer.validated_data['email']
    if _login_locked(email):
        logger.warning(f"{event}_locked")
        return None, Response(
            {"error": "Too many failed sign-in attempts. Please wait a few minutes or reset your password."},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    user = otp_service.authenticate_password(email, serializer.validated_data['password'])
    if user is None:
        _record_login_fail(email)
        logger.warning(f"{event}_failed", reason="bad_credentials")
        return None, Response({"error": "Invalid email or password."}, status=status.HTTP_401_UNAUTHORIZED)
    if not user.is_active:
        logger.warning(f"{event}_failed", user_id=str(user.id), reason="inactive_user")
        return None, Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
    _clear_login_fails(email)
    otp_service.reconcile_staff(user)
    return user, None


def _send_code(email, purpose, payload=None):
    """Email a code for `purpose`. Returns an error Response, or None on success."""
    allowed, msg = otp_service.can_request(email)
    if not allowed:
        return Response({"error": msg}, status=status.HTTP_429_TOO_MANY_REQUESTS)
    try:
        otp_service.generate_and_send(email, purpose, payload)
    except Exception as exc:  # mailer/SMTP failure
        logger.error("otp_send_failed", purpose=purpose, error=str(exc))
        return Response(
            {"error": "We couldn't send the code right now. Please try again shortly."},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    return None


def _password_problem(password, email):
    """Human-readable reason the password is rejected by AUTH_PASSWORD_VALIDATORS, or None."""
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    try:
        validate_password(password, user=User(email=email, username=email))
    except ValidationError as e:
        return " ".join(e.messages)
    return None


def _account_exists(email):
    """True if this email already has a usable sign-in (Django password or a legacy Supabase one)."""
    user = otp_service.find_user(email)
    if user is not None and otp_service.has_password(user):
        return True
    return otp_service.legacy_password_hash(email) is not None


def _user_body(user, **extra):
    """`user` object of sign-in responses (apps show full_name right away)."""
    from .models import Profile
    full_name = Profile.objects.filter(id=user).values_list("full_name", flat=True).first()
    return {"id": str(user.id), "email": user.email, "full_name": full_name or "", **extra}


def _revoke_all_sessions(user):
    """Blacklist every outstanding refresh token of the user (sign out everywhere)."""
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    for tok in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=tok)


class SignupStartView(APIView):
    """Step 1 of sign-up: details + password, then a code is emailed to verify the address."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    @extend_schema(
        tags=["auth"],
        request=SignupStartSerializer,
        responses={
            200: OpenApiResponse(response=OTPSentResponseSerializer, description="A 6-digit code was emailed. Finish at /signup/verify/."),
            400: _error("Email already registered, password too weak, or a field is invalid (field errors are keyed by field)."),
            **CODE_SEND_RESPONSES,
        },
        summary="Sign up: send email verification code",
        auth=[],
    )
    def post(self, request):
        ser = SignupStartSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        data = ser.validated_data
        email = data['email'].strip().lower()
        if _account_exists(email):
            return Response({"error": "An account with this email already exists. Please sign in."}, status=status.HTTP_400_BAD_REQUEST)
        existing = otp_service.find_user(email)
        if existing is not None and not existing.is_active:
            return Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
        problem = _password_problem(data['password'], email)
        if problem:
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)

        from django.contrib.auth.hashers import make_password
        payload = {
            "password_hash": make_password(data['password']),
            "full_name": data['full_name'].strip(),
            "phone_number": (data.get('phone_number') or '').strip(),
        }
        err = _send_code(email, "signup", payload)
        if err:
            return err
        logger.info("signup_code_sent")
        return Response({"message": f"We sent a 6-digit code to {email}."}, status=status.HTTP_200_OK)


class SignupVerifyView(APIView):
    """Step 2 of sign-up: the emailed code creates the account and signs the user in."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    @extend_schema(
        tags=["auth"],
        request=EmailCodeSerializer,
        responses={
            201: OpenApiResponse(response=TokensWithUserSerializer, description="Account created and signed in."),
            400: _error("Wrong/expired code, or the email was registered meanwhile."),
            403: _error("The account is disabled."),
        },
        summary="Sign up: verify code and create the account",
        auth=[],
    )
    def post(self, request):
        ser = EmailCodeSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        email = ser.validated_data['email'].strip().lower()
        otp, msg = otp_service.verify(email, ser.validated_data['code'], "signup")
        if otp is None:
            return Response({"error": msg}, status=status.HTTP_400_BAD_REQUEST)
        payload = otp.payload or {}
        if not payload.get("password_hash"):
            return Response({"error": "Invalid or expired code."}, status=status.HTTP_400_BAD_REQUEST)

        from .models import Profile
        with transaction.atomic():
            if _account_exists(email):
                return Response({"error": "An account with this email already exists. Please sign in."}, status=status.HTTP_400_BAD_REQUEST)
            user = otp_service.get_or_create_user(email)
            if not user.is_active:
                return Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
            user.password = payload["password_hash"]
            user.save(update_fields=["password"])
            Profile.objects.update_or_create(id=user, defaults={
                "full_name": payload.get("full_name") or "",
                "phone_number": payload.get("phone_number") or "",
            })
        otp_service.reconcile_staff(user)
        logger.info("user_signed_up", user_id=str(user.id))
        return Response({
            "message": "Account created.",
            "user": _user_body(user),
            **otp_service.issue_tokens(user),
        }, status=status.HTTP_201_CREATED)


class AdminMeView(APIView):
    """GET: the signed-in admin's admin_users profile. PATCH: update own full_name."""
    permission_classes = [permissions.IsAuthenticated]

    def _admin_or_403(self, request):
        admin = otp_service.find_active_admin(request.user.email)
        if admin is None:
            return None, Response({"error": "Admin privileges required."}, status=status.HTTP_403_FORBIDDEN)
        return admin, None

    def _body(self, request, admin):
        return {
            "admin_profile": otp_service.admin_profile(admin),
            "user": {"id": str(request.user.id), "email": request.user.email},
        }

    @extend_schema(
        responses={200: OpenApiResponse(description="Admin profile."), 403: _error("Not an active admin.")},
        summary="Current admin profile",
    )
    def get(self, request):
        admin, err = self._admin_or_403(request)
        if err:
            return err
        return Response(self._body(request, admin))

    @extend_schema(
        request=inline_serializer("AdminMeUpdate", {"full_name": serializers.CharField(max_length=255)}),
        responses={200: OpenApiResponse(description="Updated admin profile."), 400: _error("full_name missing."),
                   403: _error("Not an active admin.")},
        summary="Update my admin profile",
    )
    def patch(self, request):
        admin, err = self._admin_or_403(request)
        if err:
            return err
        full_name = (request.data.get("full_name") or "").strip()
        if not full_name:
            return Response({"error": "Full name is required."}, status=status.HTTP_400_BAD_REQUEST)
        admin.full_name = full_name[:255]
        admin.save(update_fields=["full_name", "updated_at"])
        return Response(self._body(request, admin))


class AdminMePhotoView(APIView):
    """POST multipart `image`: set my admin profile photo. DELETE: remove it."""
    permission_classes = [permissions.IsAuthenticated]
    from rest_framework.parsers import MultiPartParser, FormParser
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        request=inline_serializer("AdminMePhotoUpload", {"image": serializers.ImageField()}),
        responses={200: OpenApiResponse(description="Updated admin profile."), 400: _error("Invalid image."),
                   403: _error("Not an active admin.")},
        summary="Upload my admin profile photo",
    )
    def post(self, request):
        from admin_api.media import _check_file, delete_media, save_media
        admin = otp_service.find_active_admin(request.user.email)
        if admin is None:
            return Response({"error": "Admin privileges required."}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get("image")
        if not upload:
            return Response({"error": "No image provided."}, status=status.HTTP_400_BAD_REQUEST)
        problem = _check_file(upload, "admin-profiles")
        if problem:
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)
        old_url = admin.profile_image_url
        admin.profile_image_url = save_media(upload, "admin-profiles", stem=f"admin-{admin.id}")
        admin.save(update_fields=["profile_image_url", "updated_at"])
        delete_media(old_url)
        return Response({"admin_profile": otp_service.admin_profile(admin), "image_url": admin.profile_image_url})

    @extend_schema(responses={200: OpenApiResponse(description="Photo removed.")}, summary="Remove my admin profile photo")
    def delete(self, request):
        from admin_api.media import delete_media
        admin = otp_service.find_active_admin(request.user.email)
        if admin is None:
            return Response({"error": "Admin privileges required."}, status=status.HTTP_403_FORBIDDEN)
        old_url = admin.profile_image_url
        admin.profile_image_url = None
        admin.save(update_fields=["profile_image_url", "updated_at"])
        delete_media(old_url)
        return Response({"admin_profile": otp_service.admin_profile(admin)})


class RegisterView(APIView):
    """
    Legacy one-step registration, kept so app builds already in the stores can
    still sign up (they can't enter a code). Creates the account directly; new
    clients use /signup/ + /signup/verify/, which verify the email first.
    """
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = RegisterSerializer

    @extend_schema(
        tags=["auth"],
        summary="Register (legacy, no email verification)",
        description="Kept for older app builds. New clients: `POST /signup/` then `POST /signup/verify/`.",
        request=RegisterSerializer,
        responses={201: RegisterResponseSerializer, 400: _error("Email already registered, or password too weak.")},
        auth=[],
    )
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data
        email = data['email'].strip().lower()
        full_name = data.get('full_name') or data.get('first_name') or ''
        phone_number = data.get('phone_number') or ''

        if _account_exists(email):
            return Response({"error": "A user with this email already exists."}, status=status.HTTP_400_BAD_REQUEST)
        existing = otp_service.find_user(email)
        if existing is not None and not existing.is_active:
            return Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
        problem = _password_problem(data['password'], email)
        if problem:
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)

        from .models import Profile
        with transaction.atomic():
            user = otp_service.get_or_create_user(email)
            user.set_password(data['password'])
            user.save(update_fields=["password"])
            Profile.objects.update_or_create(id=user, defaults={'full_name': full_name, 'phone_number': phone_number})
        logger.info("user_registered_legacy", user_id=str(user.id))
        return Response({
            "message": "Registration successful. You can now sign in.",
            "user": _user_body(user),
            "email_confirmation_required": False,
            **otp_service.issue_tokens(user),
        }, status=status.HTTP_201_CREATED)


class LoginView(APIView):
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = LoginSerializer

    @extend_schema(
        tags=["auth"],
        summary="Sign in with email + password",
        description=(
            "Checks the password in Django and returns a Django JWT pair. Accounts from before the migration "
            "sign in with their existing password (imported from Supabase on first sign-in). Use `access_token` "
            "as `Authorization: Bearer <token>`; refresh at `/jwt/refresh/` (or legacy `/token/refresh/`)."
        ),
        request=LoginSerializer,
        responses={200: LoginResponseSerializer, **LOGIN_ERROR_RESPONSES, 403: _error("The account is disabled.")},
        auth=[],
    )
    def post(self, request):
        user, err = _password_sign_in(request, "user_login")
        if err:
            return err
        logger.info("user_login_success", user_id=str(user.id))
        return Response({
            "message": "Login successful.",
            "user": _user_body(user),
            **otp_service.issue_tokens(user),
        }, status=status.HTTP_200_OK)


class VendorLoginView(APIView):
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = LoginSerializer

    @extend_schema(
        tags=["auth"],
        summary="Vendor sign in (email + password)",
        description="Same as `/login/`, but 403 unless the account has a vendor application.",
        request=LoginSerializer,
        responses={200: VendorLoginResponseSerializer, **LOGIN_ERROR_RESPONSES,
                   403: _error("Not a vendor account, or the account is disabled.")},
        auth=[],
    )
    def post(self, request):
        user, err = _password_sign_in(request, "vendor_login")
        if err:
            return err
        from vendors.models import Vendor
        vendor = Vendor.objects.filter(user=user).first()
        if not vendor:
            logger.warning("vendor_login_failed", user_id=str(user.id), reason="not_a_vendor")
            return Response({"error": "This account is not registered as a vendor."}, status=status.HTTP_403_FORBIDDEN)
        logger.info("vendor_login_success", user_id=str(user.id), vendor_id=str(vendor.id))
        return Response({
            "message": "Vendor login successful.",
            "user": _user_body(user, vendor_id=str(vendor.id), vendor_status=vendor.status),
            **otp_service.issue_tokens(user),
        }, status=status.HTTP_200_OK)


class AdminLoginView(APIView):
    """Admin sign-in step 1: email + password. On success a code is emailed (step 2: /admin-login/verify/)."""
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = LoginSerializer

    @extend_schema(
        tags=["auth"],
        summary="Admin sign in, step 1 (password)",
        request=LoginSerializer,
        responses={
            200: OpenApiResponse(response=AdminLoginStartResponseSerializer, description="Password OK; a code was emailed."),
            **LOGIN_ERROR_RESPONSES,
            403: _error("Not an active admin, or the account is disabled."),
            **CODE_SEND_RESPONSES,
        },
        auth=[],
    )
    def post(self, request):
        user, err = _password_sign_in(request, "admin_login")
        if err:
            return err
        if otp_service.find_active_admin(user.email) is None:
            logger.warning("admin_login_failed", user_id=str(user.id), reason="not_an_admin")
            return Response({"error": "Access denied. Admin privileges required."}, status=status.HTTP_403_FORBIDDEN)
        err = _send_code(user.email, "admin_login")
        if err:
            return err
        logger.info("admin_login_code_sent", user_id=str(user.id))
        return Response({"otp_required": True, "message": f"We sent a 6-digit code to {user.email}."}, status=status.HTTP_200_OK)


class AdminLoginVerifyView(APIView):
    """Admin sign-in step 2: the emailed code. The session then lasts ADMIN_SESSION_DAYS on this device."""
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()

    @extend_schema(
        tags=["auth"],
        summary="Admin sign in, step 2 (email code)",
        request=EmailCodeSerializer,
        responses={
            200: OpenApiResponse(description="Signed in. Tokens + `admin_profile`. The refresh token stops working after ADMIN_SESSION_DAYS."),
            401: _error("Wrong/expired code (or step 1 wasn't done)."),
            403: _error("Not an active admin, or the account is disabled."),
        },
        auth=[],
    )
    def post(self, request):
        ser = EmailCodeSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        email = ser.validated_data['email'].strip().lower()
        otp, msg = otp_service.verify(email, ser.validated_data['code'], "admin_login")
        if otp is None:
            return Response({"error": msg}, status=status.HTTP_401_UNAUTHORIZED)
        user = otp_service.find_user(email)
        admin = otp_service.find_active_admin(email)
        if user is None or admin is None:
            return Response({"error": "Access denied. Admin privileges required."}, status=status.HTTP_403_FORBIDDEN)
        if not user.is_active:
            return Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
        otp_service.reconcile_staff(user)
        otp_service.link_admin_login(user, admin)
        admin.refresh_from_db()
        logger.info("admin_login_success", user_id=str(user.id))
        return Response({
            "message": "Admin login successful.",
            "user": {"id": str(user.id), "email": user.email, "is_staff": user.is_staff, "is_superuser": user.is_superuser},
            "admin_profile": otp_service.admin_profile(admin),
            "session_days": settings.ADMIN_SESSION_DAYS,
            **otp_service.issue_tokens(user, absolute_days=settings.ADMIN_SESSION_DAYS),
        }, status=status.HTTP_200_OK)


class TokenRefreshView(APIView):
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = TokenRefreshSerializer

    @extend_schema(
        tags=["auth"],
        summary="Refresh session (legacy path)",
        description=(
            "Exchanges a refresh token for a new pair. Django JWTs are rotated natively; opaque Supabase refresh "
            "tokens (app builds signed in before the migration) are still forwarded to Supabase while it exists. "
            "Returns `access_token`/`refresh_token` plus `access`/`refresh` aliases."
        ),
        request=TokenRefreshSerializer,
        responses={
            200: TokenRefreshResponseSerializer,
            400: _error("No refresh token supplied."),
            401: _error("Refresh token is invalid, expired or already used."),
            403: _error("The account has been suspended or deleted."),
        },
        auth=[],
    )
    def post(self, request):
        serializer = TokenRefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        refresh_token = serializer.validated_data.get('refresh_token') or serializer.validated_data.get('refresh')
        if not refresh_token:
            return Response({"error": "refresh_token is required."}, status=status.HTTP_400_BAD_REQUEST)

        if otp_service.looks_like_django_jwt(refresh_token):
            body, code = otp_service.refresh_django_tokens(refresh_token)
            return Response(body, status=code)

        auth_response = call_supabase(
            "token_refresh", lambda supabase: supabase.auth.refresh_session(refresh_token)
        )
        if not auth_response.session:
            raise SupabaseAuthError("Session expired. Please log in again.", 401)
        if auth_response.user:
            user = _sync_user("token_refresh", auth_response.user)
            if not user.is_active:
                logger.warning("token_refresh_failed", user_id=str(user.id), reason="inactive_user")
                raise SupabaseAuthError("This account has been disabled.", 403)

        tokens = _session_tokens(auth_response.session)
        return Response({**tokens, "access": tokens["access_token"], "refresh": tokens["refresh_token"]}, status=status.HTTP_200_OK)


class LogoutView(APIView):
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = LogoutSerializer

    @extend_schema(
        tags=["auth"],
        summary="Sign out",
        description=(
            "Revokes the session's refresh token (send it as `refresh`), so it can't be refreshed again. "
            "Idempotent: always 200, so the client can clear its stored tokens afterwards."
        ),
        request=LogoutSerializer,
        responses={200: MessageSerializer},
        auth=[],
    )
    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        refresh = serializer.validated_data.get('refresh') or serializer.validated_data.get('refresh_token')
        if refresh and otp_service.looks_like_django_jwt(refresh):
            from rest_framework_simplejwt.exceptions import TokenError
            from rest_framework_simplejwt.tokens import RefreshToken
            try:
                RefreshToken(refresh).blacklist()
            except TokenError:
                pass
        logger.info("user_logout")
        return Response({"message": "Logged out successfully."}, status=status.HTTP_200_OK)


class PasswordResetView(APIView):
    """Forgot password, step 1: email a reset code (same answer whether or not the account exists)."""
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()
    serializer_class = PasswordResetSerializer

    @extend_schema(
        tags=["auth"],
        summary="Forgot password: send reset code",
        request=PasswordResetSerializer,
        responses={200: MessageSerializer, 400: _field_errors("PasswordResetValidationError", ["email"], "Invalid email."),
                   502: _error("The code could not be emailed.")},
        auth=[],
    )
    def post(self, request):
        serializer = PasswordResetSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        email = serializer.validated_data['email'].strip().lower()
        user = otp_service.find_user(email)
        eligible = (
            (user is not None and user.is_active)
            or otp_service.legacy_auth_user(email) is not None
            or otp_service.find_active_admin(email) is not None   # invited admin setting a first password
        )
        if eligible:
            err = _send_code(email, "reset")
            if err is not None and err.status_code == status.HTTP_502_BAD_GATEWAY:
                return err
            if err is not None:
                logger.info("password_reset_throttled")
        logger.info("password_reset_requested", sent=bool(eligible))
        return Response({"message": "If an account exists for this email, we've sent a 6-digit code."}, status=status.HTTP_200_OK)


class PasswordResetConfirmView(APIView):
    """Forgot password, step 2: code + new password. Signs out every existing session."""
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()

    @extend_schema(
        tags=["auth"],
        summary="Forgot password: set new password with the code",
        request=PasswordResetConfirmSerializer,
        responses={200: MessageSerializer, 400: _error("Wrong/expired code, or the new password is too weak."),
                   403: _error("The account is disabled.")},
        auth=[],
    )
    def post(self, request):
        ser = PasswordResetConfirmSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        email = ser.validated_data['email'].strip().lower()
        password = ser.validated_data['password']
        problem = _password_problem(password, email)
        if problem:  # checked first so a weak password doesn't burn the code
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)
        otp, msg = otp_service.verify(email, ser.validated_data['code'], "reset")
        if otp is None:
            return Response({"error": msg}, status=status.HTTP_400_BAD_REQUEST)

        user = otp_service.find_user(email)
        if user is None:
            if otp_service.legacy_auth_user(email) is None and otp_service.find_active_admin(email) is None:
                return Response({"error": "Invalid or expired code."}, status=status.HTTP_400_BAD_REQUEST)
            user = otp_service.get_or_create_user(email)
        if not user.is_active:
            return Response({"error": "This account has been disabled."}, status=status.HTTP_403_FORBIDDEN)
        user.set_password(password)
        user.save(update_fields=["password"])
        _revoke_all_sessions(user)
        _clear_login_fails(email)
        logger.info("password_reset_completed", user_id=str(user.id))
        return Response({"message": "Password updated. Please sign in with your new password."}, status=status.HTTP_200_OK)


class PasswordChangeView(APIView):
    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = PasswordChangeSerializer

    @extend_schema(
        tags=["auth"],
        summary="Change password (signed in)",
        request=PasswordChangeSerializer,
        responses={200: MessageSerializer, 400: _error("Current password wrong, or new password too weak."),
                   401: _error("Missing/invalid access token.")},
    )
    def post(self, request):
        serializer = PasswordChangeSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        user = request.user
        checked = otp_service.authenticate_password(user.email, serializer.validated_data['current_password'])
        if checked is None or checked.pk != user.pk:
            return Response({"error": "Current password is incorrect."}, status=status.HTTP_400_BAD_REQUEST)
        new_password = serializer.validated_data['password']
        problem = _password_problem(new_password, user.email)
        if problem:
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(new_password)
        user.save(update_fields=["password"])
        logger.info("password_changed", user_id=str(user.id))
        return Response({"message": "Password updated successfully."}, status=status.HTTP_200_OK)


class UserProfileView(generics.RetrieveUpdateAPIView):
    queryset = User.objects.all()
    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user

    def get_serializer_class(self):
        if self.request.method in ['PUT', 'PATCH']:
            return ProfileSerializer # Or a specific update serializer
        return UserSerializer

    @extend_schema(summary="Get current user profile")
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(summary="Update current user profile")
    def patch(self, request, *args, **kwargs):
        logger.info("profile_update_started")
        instance = self.request.user.profile
        serializer = ProfileSerializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        
        logger.info("profile_updated")
        
        user_serializer = UserSerializer(self.request.user)
        return Response(user_serializer.data)


class AccountDeletionEligibilityView(APIView):
    """GET /api/users/account/deletion-eligibility/"""
    permission_classes = (permissions.IsAuthenticated,)

    @extend_schema(
        summary="Check if account can be deleted",
        responses={200: inline_serializer(name="AccountDeletionEligibilityRes", fields={"eligible": serializers.BooleanField(), "message": serializers.CharField(), "is_vendor": serializers.BooleanField(), "error_code": serializers.CharField(required=False)})}
    )
    def get(self, request):
        from vendors.models import Vendor
        vendor = Vendor.objects.filter(user=request.user, status='approved').first()
        if vendor:
            return Response({
                "eligible": False,
                "message": "Cannot delete account while you have an active vendor account. Please contact support.",
                "is_vendor": True,
                "error_code": "vendor_active"
            })
        return Response({
            "eligible": True,
            "message": "Your account is eligible for deletion.",
            "is_vendor": False
        })


class AccountDeleteView(APIView):
    """POST /api/users/account/delete/ — confirmed with the user's password"""
    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = AccountDeleteSerializer

    @extend_schema(
        tags=["auth"],
        summary="Delete Account",
        description=(
            "Deletes the signed-in user's account after checking `password`. The Django user is deactivated and "
            "anonymised (email renamed to `deleted_<id>@deleted.local`, so the address can register again), the "
            "profile is removed and every session is revoked. Order history is kept. A pre-migration Supabase "
            "account, if Supabase is still reachable, is banned too (best effort). Accounts with an approved "
            "vendor cannot be deleted (see `GET /api/auth/account/deletion-eligibility/`)."
        ),
        request=AccountDeleteSerializer,
        responses={
            200: inline_serializer(name="AccountDeleteRes", fields={"success": serializers.BooleanField(), "message": serializers.CharField()}),
            400: OpenApiResponse(
                response=inline_serializer(name="AccountDeleteError", fields={
                    "success": serializers.BooleanField(),
                    "error": serializers.ChoiceField(choices=["invalid_password", "vendor_active"]),
                    "message": serializers.CharField(),
                }),
                description="Password missing or wrong (`invalid_password`), or the user has an approved vendor account (`vendor_active`).",
            ),
            401: OpenApiResponse(description="Missing/invalid access token."),
            500: OpenApiResponse(description="`deletion_failed`: nothing was changed; the user can retry."),
        },
    )
    def post(self, request):
        from vendors.models import Vendor
        password = request.data.get('password') or ''
        logger.info("account_deletion_started")
        user = request.user
        checked = otp_service.authenticate_password(user.email, password) if password else None
        if checked is None or checked.pk != user.pk:
            return Response({"success": False, "error": "invalid_password", "message": "Incorrect password."}, status=status.HTTP_400_BAD_REQUEST)

        vendor = Vendor.objects.filter(user=user, status='approved').first()
        if vendor:
            logger.warning("account_deletion_rejected", reason="vendor_active", vendor_id=vendor.id)
            return Response({"success": False, "error": "vendor_active", "message": "Cannot delete account with active vendor."}, status=status.HTTP_400_BAD_REQUEST)

        deleted_email = f"deleted_{user.id}@deleted.local"
        try:
            with transaction.atomic():
                if hasattr(user, 'profile'):
                    user.profile.delete()
                user.email = deleted_email
                user.username = user.email
                user.is_active = False
                user.set_unusable_password()
                user.save()
                _revoke_all_sessions(user)
            logger.info("account_deleted", user_id=str(user.id))
        except Exception as e:
            logger.error("account_delete_django_failed", user_id=str(user.id), error=str(e))
            return Response({"success": False, "error": "deletion_failed", "message": "Account deletion failed. Please contact support."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Legacy Supabase user, while Supabase still exists: ban it and release
        # the email. Best effort — Django above is authoritative.
        try:
            call_supabase(
                "account_delete",
                lambda supabase: supabase.auth.admin.update_user_by_id(
                    str(user.id), {"email": deleted_email, "email_confirm": True, "ban_duration": "876000h"}
                ),
                admin=True,
                client_error_status=400,
            )
        except Exception as e:
            logger.warning("account_delete_supabase_skipped", user_id=str(user.id), error=str(e))
        return Response({"success": True, "message": "Your account has been successfully deleted."})

class ProfilePhotoUploadView(APIView):
    permission_classes = (permissions.IsAuthenticated,)
    serializer_class = ProfilePhotoUploadSerializer

    @extend_schema(
        summary="Upload User Profile Photo",
        description="Uploads an image file to Cloudflare R2 avatars storage, updates the user's profile image path, and returns the updated profile info.",
        request={
            'multipart/form-data': {
                'type': 'object',
                'properties': {
                    'file': {
                        'type': 'string',
                        'format': 'binary',
                        'description': 'The profile photo image file'
                    }
                },
                'required': ['file']
            }
        },
        responses={
            200: inline_serializer(
                name="ProfilePhotoUploadResponse",
                fields={
                    "message": serializers.CharField(),
                    "image_url": serializers.CharField(),
                    "profile": ProfileSerializer(),
                }
            ),
            400: inline_serializer(
                name="ProfilePhotoUploadError",
                fields={
                    "error": serializers.CharField(),
                }
            )
        }
    )
    def post(self, request):
        logger.info("profile_photo_upload_started")
        serializer = ProfilePhotoUploadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        uploaded_file = serializer.validated_data['file']
        
        # Determine the file extension and validate
        _, ext = os.path.splitext(uploaded_file.name)
        ext = ext.lower()
        if ext not in ['.jpg', '.jpeg', '.png', '.webp', '.gif']:
            return Response({"error": "Unsupported image format. Allowed formats: JPG, JPEG, PNG, WEBP, GIF."}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            # Get avatars storage
            avatar_storage = storages['avatars']
            
            # Generate a unique path/filename under the user's namespace to avoid CDN caching issues
            unique_id = uuid.uuid4().hex[:8]
            file_name = f"{request.user.id}/avatar_{unique_id}{ext}"
            
            # Get or create profile defensively
            from .models import Profile
            profile, created = Profile.objects.get_or_create(id=request.user)
            
            # If the profile already has an image, attempt to delete the old one
            if profile.image_path:
                try:
                    import re
                    # Look for the path after "/avatars/" to match R2 location folder structure
                    match = re.search(r'/avatars/(.+)$', profile.image_path)
                    if match:
                        old_relative_path = match.group(1)
                        if avatar_storage.exists(old_relative_path):
                            avatar_storage.delete(old_relative_path)
                except Exception as ex:
                    # Non-blocking: just log or ignore deletion errors so the upload succeeds
                    logger.warning("avatar_deletion_failed", image_path=profile.image_path, error=str(ex))
            
            # Save the file to storage (Cloudflare R2)
            saved_name = avatar_storage.save(file_name, uploaded_file)
            
            # Generate public URL
            file_url = avatar_storage.url(saved_name)
            
            # Update user's profile image path
            profile.image_path = file_url
            profile.save(update_fields=['image_path', 'updated_at'])
            
            logger.info("profile_photo_uploaded", file_url=file_url)
            
            # Return response
            profile_serializer = ProfileSerializer(profile)
            return Response({
                "message": "Profile photo uploaded successfully.",
                "image_url": file_url,
                "profile": profile_serializer.data
            }, status=status.HTTP_200_OK)
            
        except Exception as e:
            return Response({"error": f"Failed to upload profile photo: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

