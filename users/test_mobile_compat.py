"""Mobile/transition compatibility: legacy refresh endpoint + OTP account deletion."""
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from .models import EmailOTP, Profile
from .supabase_gateway import SupabaseAuthError

User = get_user_model()
CODE_RE = re.compile(r"\b(\d{6})\b")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   DEFAULT_FROM_EMAIL="Be Smart <no-reply@test.local>")
class MobileCompatTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        mail.outbox = []

    def _otp_login(self, email):
        self.client.post(reverse("auth_request_otp"), {"email": email}, format="json")
        code = CODE_RE.search(mail.outbox[-1].body).group(1)
        mail.outbox = []
        return self.client.post(reverse("auth_verify_otp"), {"email": email, "code": code}, format="json").json()

    def _send_code(self, email):
        EmailOTP.objects.filter(email=email).delete()  # clear the 60s cooldown
        self.client.post(reverse("auth_request_otp"), {"email": email}, format="json")
        code = CODE_RE.search(mail.outbox[-1].body).group(1)
        mail.outbox = []
        return code

    # ---- legacy /token/refresh/ accepts Django refresh tokens ----
    def test_legacy_refresh_endpoint_rotates_django_token_with_app_keys(self):
        tokens = self._otp_login("app@example.com")
        r = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        for k in ("access_token", "refresh_token", "access", "refresh", "expires_in"):
            self.assertIn(k, body)
        self.assertNotEqual(body["refresh_token"], tokens["refresh_token"])  # rotated
        c = APIClient(); c.credentials(HTTP_AUTHORIZATION=f"Bearer {body['access_token']}")
        self.assertEqual(c.get(reverse("user_profile")).status_code, 200)

    def test_legacy_refresh_rejects_reused_rotated_token(self):
        tokens = self._otp_login("reuse@example.com")
        self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        r = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 401)

    def test_legacy_refresh_rejects_inactive_user(self):
        tokens = self._otp_login("gone@example.com")
        User.objects.filter(email="gone@example.com").update(is_active=False)
        r = self.client.post(reverse("token_refresh"), {"refresh_token": tokens["refresh_token"]}, format="json")
        self.assertEqual(r.status_code, 403)

    # ---- account deletion by OTP code ----
    def _authed(self, email):
        tokens = self._otp_login(email)
        c = APIClient(); c.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access_token']}")
        return c

    @patch("users.views.call_supabase", side_effect=SupabaseAuthError("Supabase not configured", 503))
    def test_delete_account_with_otp_code(self, _sb):
        c = self._authed("bye@example.com")
        code = self._send_code("bye@example.com")
        r = c.post(reverse("account-delete"), {"code": code}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u = User.objects.get(username__startswith="deleted_")
        self.assertFalse(u.is_active)
        self.assertFalse(Profile.objects.filter(id=u).exists())

    @patch("users.views.call_supabase", side_effect=SupabaseAuthError("Supabase not configured", 503))
    def test_delete_account_wrong_code(self, _sb):
        c = self._authed("stay@example.com")
        self._send_code("stay@example.com")
        r = c.post(reverse("account-delete"), {"code": "000000"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "invalid_code")
        self.assertTrue(User.objects.get(email="stay@example.com").is_active)

    def test_delete_account_requires_confirmation(self):
        c = self._authed("noconf@example.com")
        r = c.post(reverse("account-delete"), {}, format="json")
        self.assertEqual(r.status_code, 400)

    @patch("users.views.call_supabase", side_effect=SupabaseAuthError("Supabase not configured", 503))
    def test_deleted_email_can_sign_up_again(self, _sb):
        c = self._authed("again@example.com")
        code = self._send_code("again@example.com")
        self.assertEqual(c.post(reverse("account-delete"), {"code": code}, format="json").status_code, 200)
        EmailOTP.objects.all().delete()
        tokens = self._otp_login("again@example.com")
        self.assertIn("access_token", tokens)
        self.assertEqual(User.objects.filter(email="again@example.com", is_active=True).count(), 1)
