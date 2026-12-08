"""Tests for the Django-native email-OTP auth (users/otp.py + views)."""
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from .models import EmailOTP, Profile
from . import otp as otp_service

User = get_user_model()

CODE_RE = re.compile(r"\b(\d{6})\b")

TEST_EMAIL_SETTINGS = dict(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="Be Smart <no-reply@test.local>",
    OTP_LENGTH=6,
    OTP_EXP_MINUTES=10,
)


@override_settings(**TEST_EMAIL_SETTINGS)
class OTPFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.req_url = reverse("auth_request_otp")
        self.ver_url = reverse("auth_verify_otp")
        mail.outbox = []

    def _code_from_email(self):
        self.assertEqual(len(mail.outbox), 1, "exactly one OTP email should be sent")
        m = CODE_RE.search(mail.outbox[-1].body)
        self.assertIsNotNone(m, "email body should contain a 6-digit code")
        return m.group(1)

    # ---- request-otp ----
    def test_request_otp_creates_row_and_sends_email(self):
        r = self.client.post(self.req_url, {"email": "a@example.com"}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(EmailOTP.objects.filter(email="a@example.com").count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("a@example.com", mail.outbox[0].to)

    def test_request_otp_invalid_email_400(self):
        r = self.client.post(self.req_url, {"email": "not-an-email"}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_request_otp_rate_limited_within_cooldown(self):
        self.assertEqual(self.client.post(self.req_url, {"email": "rl@example.com"}, format="json").status_code, 200)
        r2 = self.client.post(self.req_url, {"email": "rl@example.com"}, format="json")
        self.assertEqual(r2.status_code, 429)

    def test_request_otp_hourly_cap(self):
        email = "cap@example.com"
        # pre-seed MAX_PER_HOUR rows spaced beyond the 60s cooldown
        now = timezone.now()
        for i in range(otp_service.MAX_PER_HOUR):
            EmailOTP.objects.create(
                email=email, code_hash="x", expires_at=now + timedelta(minutes=10),
            )
            EmailOTP.objects.filter(email=email).update(created_at=now - timedelta(minutes=2))
        r = self.client.post(self.req_url, {"email": email}, format="json")
        self.assertEqual(r.status_code, 429)

    # ---- verify-otp ----
    def test_verify_otp_success_issues_tokens_and_creates_user(self):
        self.client.post(self.req_url, {"email": "new@example.com"}, format="json")
        code = self._code_from_email()
        r = self.client.post(self.ver_url, {"email": "new@example.com", "code": code}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        for k in ("access_token", "refresh_token", "access", "refresh", "token_type", "expires_in"):
            self.assertIn(k, body)
        self.assertEqual(body["user"]["email"], "new@example.com")
        self.assertTrue(User.objects.filter(email="new@example.com").exists())
        # user is passwordless
        self.assertFalse(User.objects.get(email="new@example.com").has_usable_password())
        # OTP consumed
        self.assertTrue(EmailOTP.objects.get(email="new@example.com").consumed)

    def test_verify_wrong_code_401_and_counts_attempt(self):
        self.client.post(self.req_url, {"email": "w@example.com"}, format="json")
        self._code_from_email()
        r = self.client.post(self.ver_url, {"email": "w@example.com", "code": "000000"}, format="json")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(EmailOTP.objects.get(email="w@example.com").attempts, 1)

    def test_verify_expired_code_401(self):
        email = "exp@example.com"
        code = "123456"
        EmailOTP.objects.create(
            email=email, code_hash=otp_service._hash_code(email, code),
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        r = self.client.post(self.ver_url, {"email": email, "code": code}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_verify_reused_code_401(self):
        self.client.post(self.req_url, {"email": "re@example.com"}, format="json")
        code = self._code_from_email()
        self.assertEqual(self.client.post(self.ver_url, {"email": "re@example.com", "code": code}, format="json").status_code, 200)
        r2 = self.client.post(self.ver_url, {"email": "re@example.com", "code": code}, format="json")
        self.assertEqual(r2.status_code, 401)

    def test_verify_lockout_after_max_attempts(self):
        email = "lock@example.com"
        code = "654321"
        EmailOTP.objects.create(
            email=email, code_hash=otp_service._hash_code(email, code),
            attempts=otp_service.MAX_ATTEMPTS, expires_at=timezone.now() + timedelta(minutes=10),
        )
        r = self.client.post(self.ver_url, {"email": email, "code": code}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_existing_user_login_no_duplicate(self):
        u = User.objects.create(email="exist@example.com", username="exist@example.com")
        Profile.objects.get_or_create(id=u, defaults={"role": "customer"})
        self.client.post(self.req_url, {"email": "exist@example.com"}, format="json")
        code = self._code_from_email()
        r = self.client.post(self.ver_url, {"email": "exist@example.com", "code": code}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(str(u.id), r.json()["user"]["id"])
        self.assertEqual(User.objects.filter(email="exist@example.com").count(), 1)

    def test_issued_jwt_authenticates_protected_endpoint(self):
        self.client.post(self.req_url, {"email": "auth@example.com"}, format="json")
        code = self._code_from_email()
        token = self.client.post(self.ver_url, {"email": "auth@example.com", "code": code}, format="json").json()["access_token"]
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        r = c.get(reverse("user_profile"))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json().get("email"), "auth@example.com")

    def test_jwt_refresh_rotates_and_authenticates(self):
        self.client.post(self.req_url, {"email": "ref@example.com"}, format="json")
        code = self._code_from_email()
        tokens = self.client.post(self.ver_url, {"email": "ref@example.com", "code": code}, format="json").json()
        r = self.client.post(reverse("jwt_refresh"), {"refresh": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        new_access = r.json().get("access")
        self.assertTrue(new_access)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {new_access}")
        self.assertEqual(c.get(reverse("user_profile")).status_code, 200)

    # ---- admin gating ----
    def _login(self, email, role="customer"):
        self.client.post(self.req_url, {"email": email}, format="json")
        code = self._code_from_email()
        mail.outbox = []
        return self.client.post(self.ver_url, {"email": email, "code": code, "role": role}, format="json")

    def test_admin_login_denied_for_non_admin_and_no_user_created(self):
        r = self._login("notadmin@example.com", role="admin")
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("access_token", r.json())
        self.assertFalse(User.objects.filter(email="notadmin@example.com").exists())

    def test_admin_login_denied_for_inactive_admin(self):
        from admin_api.models import AdminUser
        AdminUser.objects.create(email="old@example.com", full_name="Old", role="admin", is_active=False)
        r = self._login("old@example.com", role="admin")
        self.assertEqual(r.status_code, 403)

    def test_admin_login_success_sets_staff_and_links_admin(self):
        from admin_api.models import AdminUser
        a = AdminUser.objects.create(email="boss@example.com", full_name="Boss", role="super_admin", is_active=True)
        r = self._login("boss@example.com", role="admin")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["admin_profile"]["role"], "super_admin")
        u = User.objects.get(email="boss@example.com")
        self.assertTrue(u.is_staff)
        a.refresh_from_db()
        self.assertEqual(a.user_id, u.id)
        self.assertIsNotNone(a.last_login_at)
        # admin-me works with the issued token
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {body['access_token']}")
        me = c.get(reverse("auth_admin_me"))
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.json()["admin_profile"]["email"], "boss@example.com")

    def test_admin_me_forbidden_for_customer(self):
        token = self._login("cust@example.com").json()["access_token"]
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(c.get(reverse("auth_admin_me")).status_code, 403)

    def test_deactivated_admin_loses_staff_on_next_login(self):
        from admin_api.models import AdminUser
        a = AdminUser.objects.create(email="demote@example.com", full_name="D", role="admin", is_active=True)
        self.assertEqual(self._login("demote@example.com", role="admin").status_code, 200)
        a.is_active = False
        a.save()
        EmailOTP.objects.all().delete()  # clear cooldown for the second request
        self.assertEqual(self._login("demote@example.com").status_code, 200)  # still a valid customer login
        self.assertFalse(User.objects.get(email="demote@example.com").is_staff)

    def test_email_case_insensitive(self):
        self.client.post(self.req_url, {"email": "Mixed@Example.com"}, format="json")
        code = self._code_from_email()
        r = self.client.post(self.ver_url, {"email": "mixed@example.com", "code": code}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
