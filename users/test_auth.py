"""
Email + password auth with email codes for signup / forgot-password / admin 2-step.
Replaces the earlier passwordless OTP-login tests.
"""
import re
import uuid
from datetime import timedelta
from unittest.mock import patch

import bcrypt
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import EmailOTP, Profile
from .supabase_gateway import SupabaseAuthError

User = get_user_model()
CODE_RE = re.compile(r"\b(\d{6})\b")
PW = "Correct-Horse-42"

TEST_SETTINGS = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="Be Smart <no-reply@test.local>",
    OTP_LENGTH=6,
    OTP_EXP_MINUTES=10,
    ADMIN_SESSION_DAYS=30,
)


def make_user(email, password=PW, **extra):
    u = User.objects.create(email=email, username=email, **extra)
    u.set_password(password)
    u.save()
    Profile.objects.get_or_create(id=u, defaults={"role": "customer"})
    return u


@override_settings(**TEST_SETTINGS)
class AuthTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        mail.outbox = []
        cache.clear()

    def code(self):
        self.assertTrue(mail.outbox, "expected an email with a code")
        c = CODE_RE.search(mail.outbox[-1].body).group(1)
        mail.outbox = []
        return c

    def clear_cooldown(self, email):
        EmailOTP.objects.filter(email=email).update(created_at=timezone.now() - timedelta(hours=2))

    def login(self, email, password=PW, url="auth_login"):
        return self.client.post(reverse(url), {"email": email, "password": password}, format="json")

    def authed(self, access):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return c


class LoginTests(AuthTestBase):
    def test_login_with_password_returns_tokens_and_sends_no_email(self):
        make_user("a@example.com")
        r = self.login("a@example.com")
        self.assertEqual(r.status_code, 200, r.content)
        for k in ("access_token", "refresh_token", "access", "refresh", "expires_in", "expires_at"):
            self.assertIn(k, r.json())
        self.assertEqual(len(mail.outbox), 0, "a normal sign-in must not send an OTP")
        self.assertEqual(self.authed(r.json()["access_token"]).get(reverse("user_profile")).status_code, 200)

    def test_wrong_password_401(self):
        make_user("b@example.com")
        self.assertEqual(self.login("b@example.com", "nope-nope-1").status_code, 401)
        self.assertEqual(self.login("nobody@example.com").status_code, 401)

    def test_email_case_insensitive(self):
        make_user("mixed@example.com")
        self.assertEqual(self.login("Mixed@Example.COM").status_code, 200)

    def test_inactive_user_403(self):
        make_user("off@example.com", is_active=False)
        self.assertEqual(self.login("off@example.com").status_code, 403)

    def test_lockout_after_repeated_failures(self):
        make_user("brute@example.com")
        for _ in range(10):
            self.login("brute@example.com", "wrong-wrong-1")
        r = self.login("brute@example.com")  # even the right password is refused while locked
        self.assertEqual(r.status_code, 429)

    def test_vendor_login_requires_vendor(self):
        make_user("shop@example.com")
        self.assertEqual(self.login("shop@example.com", url="auth_vendor_login").status_code, 403)

    def test_logout_blacklists_refresh(self):
        make_user("out@example.com")
        tokens = self.login("out@example.com").json()
        self.assertEqual(self.client.post(reverse("auth_logout"), {"refresh": tokens["refresh_token"]}, format="json").status_code, 200)
        r = self.client.post(reverse("jwt_refresh"), {"refresh": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_password_change(self):
        u = make_user("chg@example.com")
        c = self.authed(self.login("chg@example.com").json()["access_token"])
        r = c.post(reverse("auth_password_change"), {"current_password": "bad-bad-bad-1", "password": "Another-Pass-77"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = c.post(reverse("auth_password_change"), {"current_password": PW, "password": "Another-Pass-77"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u.refresh_from_db()
        self.assertTrue(u.check_password("Another-Pass-77"))


class SignupTests(AuthTestBase):
    def start(self, email="new@example.com", password=PW, name="New Person"):
        return self.client.post(reverse("auth_signup"), {"email": email, "password": password, "full_name": name}, format="json")

    def test_signup_flow_creates_account_only_after_code(self):
        r = self.start()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        r = self.client.post(reverse("auth_signup_verify"), {"email": "new@example.com", "code": self.code()}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIn("access_token", r.json())
        self.assertEqual(r.json()["user"]["full_name"], "New Person")
        u = User.objects.get(email="new@example.com")
        self.assertTrue(u.check_password(PW))
        self.assertEqual(u.profile.full_name, "New Person")
        self.assertEqual(self.login("new@example.com").status_code, 200)

    def test_signup_wrong_code(self):
        self.start()
        self.code()
        r = self.client.post(reverse("auth_signup_verify"), {"email": "new@example.com", "code": "000000"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

    def test_signup_rejects_existing_account_and_weak_password(self):
        make_user("taken@example.com")
        self.assertEqual(self.start("taken@example.com").status_code, 400)
        self.assertEqual(self.start("weak@example.com", password="123").status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_signup_code_cannot_reset_password(self):
        make_user("x@example.com")
        self.client.post(reverse("auth_password_reset"), {"email": "x@example.com"}, format="json")
        reset_code = self.code()
        # a reset code is not accepted by signup/verify
        r = self.client.post(reverse("auth_signup_verify"), {"email": "x@example.com", "code": reset_code}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_legacy_register_still_works_for_old_app_builds(self):
        r = self.client.post(reverse("auth_register"), {"email": "old@example.com", "password": PW, "first_name": "Old App"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(User.objects.get(email="old@example.com").profile.full_name, "Old App")
        self.assertEqual(self.login("old@example.com").status_code, 200)


class PasswordResetTests(AuthTestBase):
    def test_forgot_password_flow(self):
        u = make_user("forgot@example.com")
        old = self.login("forgot@example.com").json()
        r = self.client.post(reverse("auth_password_reset"), {"email": "forgot@example.com"}, format="json")
        self.assertEqual(r.status_code, 200)
        code = self.code()
        r = self.client.post(reverse("auth_password_reset_confirm"),
                             {"email": "forgot@example.com", "code": code, "password": "Brand-New-Pass-9"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u.refresh_from_db()
        self.assertTrue(u.check_password("Brand-New-Pass-9"))
        # every old session is revoked
        self.assertEqual(self.client.post(reverse("jwt_refresh"), {"refresh": old["refresh_token"]}, format="json").status_code, 401)

    def test_unknown_email_gets_same_answer_and_no_email(self):
        r = self.client.post(reverse("auth_password_reset"), {"email": "ghost@example.com"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_weak_new_password_does_not_burn_code(self):
        make_user("keep@example.com")
        self.client.post(reverse("auth_password_reset"), {"email": "keep@example.com"}, format="json")
        code = self.code()
        url = reverse("auth_password_reset_confirm")
        self.assertEqual(self.client.post(url, {"email": "keep@example.com", "code": code, "password": "123"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"email": "keep@example.com", "code": code, "password": "Good-Pass-123"}, format="json").status_code, 200)


class AdminTwoStepTests(AuthTestBase):
    def make_admin(self, email="boss@example.com", active=True, role="super_admin"):
        from admin_api.models import AdminUser
        make_user(email)
        return AdminUser.objects.create(email=email, full_name="Boss", role=role, is_active=active)

    def admin_login(self, email="boss@example.com", password=PW):
        r = self.login(email, password, url="auth_admin_login")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["otp_required"])
        self.assertNotIn("access_token", r.json(), "no tokens before the code")
        return self.client.post(reverse("auth_admin_login_verify"), {"email": email, "code": self.code()}, format="json")

    def test_password_then_code_issues_30_day_capped_session(self):
        a = self.make_admin()
        r = self.admin_login()
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["admin_profile"]["role"], "super_admin")
        u = User.objects.get(email="boss@example.com")
        self.assertTrue(u.is_staff)
        a.refresh_from_db()
        self.assertEqual(a.user_id, u.id)
        refresh = RefreshToken(body["refresh_token"])
        days = (refresh["abs_exp"] - timezone.now().timestamp()) / 86400
        self.assertAlmostEqual(days, 30, delta=0.01)
        self.assertLessEqual(refresh["exp"], refresh["abs_exp"])
        me = self.authed(body["access_token"]).get(reverse("auth_admin_me"))
        self.assertEqual(me.status_code, 200)

    def test_refresh_keeps_the_cap_and_stops_after_it(self):
        self.make_admin()
        body = self.admin_login().json()
        original_cap = RefreshToken(body["refresh_token"])["abs_exp"]
        r = self.client.post(reverse("jwt_refresh"), {"refresh": body["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        rotated = RefreshToken(r.json()["refresh"])
        self.assertEqual(rotated["abs_exp"], original_cap)
        self.assertLessEqual(rotated["exp"], rotated["abs_exp"])
        # 31 days later the session is over even though the token itself would still be valid
        future = timezone.now() + timedelta(days=31)
        with patch("users.jwt.timezone.now", return_value=future):
            r2 = self.client.post(reverse("jwt_refresh"), {"refresh": r.json()["refresh"]}, format="json")
        self.assertEqual(r2.status_code, 401)

    def test_customer_tokens_have_no_cap(self):
        make_user("cust@example.com")
        body = self.login("cust@example.com").json()
        self.assertNotIn("abs_exp", RefreshToken(body["refresh_token"]).payload)

    def test_wrong_password_sends_no_code(self):
        self.make_admin()
        self.assertEqual(self.login("boss@example.com", "wrong-wrong-1", url="auth_admin_login").status_code, 401)
        self.assertEqual(len(mail.outbox), 0)

    def test_non_admin_and_inactive_admin_denied(self):
        make_user("plain@example.com")
        self.assertEqual(self.login("plain@example.com", url="auth_admin_login").status_code, 403)
        self.make_admin("old@example.com", active=False)
        self.assertEqual(self.login("old@example.com", url="auth_admin_login").status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_code_alone_is_not_enough(self):
        """Without passing the password step there is no admin_login code to verify."""
        self.make_admin()
        # a reset code for the same email must not work as an admin sign-in code
        self.client.post(reverse("auth_password_reset"), {"email": "boss@example.com"}, format="json")
        r = self.client.post(reverse("auth_admin_login_verify"), {"email": "boss@example.com", "code": self.code()}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_admin_deactivated_between_steps(self):
        a = self.make_admin()
        self.login("boss@example.com", url="auth_admin_login")
        code = self.code()
        a.is_active = False
        a.save()
        r = self.client.post(reverse("auth_admin_login_verify"), {"email": "boss@example.com", "code": code}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_invited_admin_sets_first_password_via_reset(self):
        from admin_api.models import AdminUser
        AdminUser.objects.create(email="invited@example.com", full_name="New Admin", role="admin", is_active=True)
        self.client.post(reverse("auth_password_reset"), {"email": "invited@example.com"}, format="json")
        r = self.client.post(reverse("auth_password_reset_confirm"),
                             {"email": "invited@example.com", "code": self.code(), "password": "First-Pass-55"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.clear_cooldown("invited@example.com")
        self.assertEqual(self.admin_login("invited@example.com", "First-Pass-55").status_code, 200)


class LegacySupabasePasswordTests(AuthTestBase):
    """Customers from before the migration sign in with their existing Supabase password."""

    def setUp(self):
        super().setUp()
        with connection.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS auth")
            cur.execute("DROP TABLE IF EXISTS auth.users")
            cur.execute("CREATE TABLE auth.users (id uuid PRIMARY KEY, email text, created_at timestamptz, "
                        "encrypted_password text, email_confirmed_at timestamptz)")

    def legacy(self, email, password=PW, confirmed=True):
        uid = uuid.uuid4()
        h = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4, prefix=b"2a")).decode()
        with connection.cursor() as cur:
            cur.execute("INSERT INTO auth.users VALUES (%s, %s, now() - interval '300 days', %s, %s)",
                        [uid, email, h, timezone.now() if confirmed else None])
        return uid

    def test_existing_password_works_and_keeps_legacy_id(self):
        uid = self.legacy("old@example.com")
        r = self.login("old@example.com")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["user"]["id"], str(uid))
        u = User.objects.get(id=uid)
        self.assertTrue(u.password.startswith("pbkdf2_"), "imported hash is upgraded")
        # second sign-in uses the Django hash
        self.assertEqual(self.login("old@example.com").status_code, 200)

    def test_backfilled_user_without_password_imports_on_first_login(self):
        uid = self.legacy("filled@example.com")
        # like the 63 production rows created by the Supabase sync: password = ""
        User.objects.create(id=uid, email="filled@example.com", username="filled@example.com")
        self.assertEqual(User.objects.get(id=uid).password, "")
        self.assertEqual(self.login("filled@example.com").status_code, 200)

    def test_backfill_sync_passwords_overwrites_stale_django_hash(self):
        from io import StringIO
        from django.core.management import call_command
        uid = self.legacy("stale@example.com", password="Supabase-Pass-1")
        u = User.objects.create(id=uid, email="stale@example.com", username="stale@example.com")
        u.set_password("Old-Django-Pass-1")  # stale hash from the old native register endpoint
        u.save()
        out = StringIO()
        call_command("backfill_users_from_auth", "--sync-passwords", stdout=out)  # dry run
        self.assertIn("would sync from Supabase: 1", out.getvalue())
        self.assertEqual(self.login("stale@example.com", "Supabase-Pass-1").status_code, 401)
        call_command("backfill_users_from_auth", "--apply", "--sync-passwords", stdout=StringIO())
        self.assertEqual(self.login("stale@example.com", "Old-Django-Pass-1").status_code, 401)
        self.assertEqual(self.login("stale@example.com", "Supabase-Pass-1").status_code, 200)
        self.assertTrue(User.objects.get(id=uid).password.startswith("pbkdf2_"), "upgraded on first sign-in")

    def test_wrong_legacy_password_and_unconfirmed_account(self):
        self.legacy("old2@example.com")
        self.assertEqual(self.login("old2@example.com", "not-it-at-all").status_code, 401)
        self.assertFalse(User.objects.filter(email="old2@example.com").exists())
        self.legacy("unconfirmed@example.com", confirmed=False)
        self.assertEqual(self.login("unconfirmed@example.com").status_code, 401)

    def test_legacy_user_cannot_be_signed_up_over(self):
        self.legacy("mine@example.com")
        r = self.client.post(reverse("auth_signup"), {"email": "mine@example.com", "password": PW, "full_name": "X"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_legacy_user_can_reset_password(self):
        uid = self.legacy("lost@example.com")
        self.client.post(reverse("auth_password_reset"), {"email": "lost@example.com"}, format="json")
        r = self.client.post(reverse("auth_password_reset_confirm"),
                             {"email": "lost@example.com", "code": self.code(), "password": "Recovered-Pass-1"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(User.objects.get(email="lost@example.com").id, uid)
        self.assertEqual(self.login("lost@example.com", "Recovered-Pass-1").status_code, 200)

    @override_settings(WEBSITE_URL="https://shop.example")
    def test_reset_email_links_to_website(self):
        # Old app builds can't take a code, so the email offers the website page.
        make_user("old.app@example.com")
        mail.outbox = []
        self.client.post(reverse("auth_password_reset"), {"email": "old.app@example.com"}, format="json")
        msg = mail.outbox[-1]
        link = "https://shop.example/auth/reset-password?email=old.app%40example.com"
        self.assertIn(link, msg.body)
        self.assertIn(link, msg.alternatives[0][0])
        # Other purposes carry no link.
        mail.outbox = []
        self.client.post(reverse("auth_signup"), {"email": "new@example.com", "password": "Signup-Pass-123",
                                                  "full_name": "N"}, format="json")
        self.assertNotIn("reset-password", mail.outbox[-1].body)


@patch("users.views.call_supabase", side_effect=SupabaseAuthError("Supabase not configured", 503))
class AccountDeleteAndLegacyRefreshTests(AuthTestBase):
    def test_delete_with_password(self, _sb):
        make_user("bye@example.com")
        tokens = self.login("bye@example.com").json()
        c = self.authed(tokens["access_token"])
        self.assertEqual(c.post(reverse("account-delete"), {"password": "wrong-wrong-1"}, format="json").status_code, 400)
        self.assertEqual(c.post(reverse("account-delete"), {}, format="json").status_code, 400)
        r = c.post(reverse("account-delete"), {"password": PW}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u = User.objects.get(username__startswith="deleted_")
        self.assertFalse(u.is_active)
        self.assertFalse(Profile.objects.filter(id=u).exists())
        self.assertEqual(self.client.post(reverse("jwt_refresh"), {"refresh": tokens["refresh_token"]}, format="json").status_code, 401)
        # the address is free again
        r = self.client.post(reverse("auth_signup"), {"email": "bye@example.com", "password": PW, "full_name": "Back"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_legacy_refresh_endpoint_rotates_django_tokens(self, _sb):
        make_user("app@example.com")
        tokens = self.login("app@example.com").json()
        r = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        for k in ("access_token", "refresh_token", "access", "refresh", "expires_in"):
            self.assertIn(k, body)
        self.assertNotEqual(body["refresh_token"], tokens["refresh_token"])
        again = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertEqual(again.status_code, 401)

    def test_legacy_refresh_rejects_inactive_user(self, _sb):
        make_user("gone@example.com")
        tokens = self.login("gone@example.com").json()
        User.objects.filter(email="gone@example.com").update(is_active=False)
        r = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertIn(r.status_code, (401, 403))
