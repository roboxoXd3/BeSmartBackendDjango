"""The legacy admin/vendor session APIs must not be readable without staff auth.

They were AllowAny and exposed session tokens plus the Supabase tokens stored
in device_info. Regression guard for the lock-down.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

User = get_user_model()


class LegacySessionEndpointsLockedTests(TestCase):
    URL_NAMES = ["admin-sessions-list", "vendor-sessions-list"]

    def _client_for(self, user):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
        return c

    def test_anonymous_is_rejected(self):
        for name in self.URL_NAMES:
            r = APIClient().get(reverse(name))
            self.assertIn(r.status_code, (401, 403), f"{name} returned {r.status_code}")

    def test_regular_user_is_forbidden(self):
        u = User.objects.create(email="cust@example.com", username="cust@example.com")
        c = self._client_for(u)
        for name in self.URL_NAMES:
            self.assertEqual(c.get(reverse(name)).status_code, 403, name)

    def test_staff_can_access(self):
        u = User.objects.create(email="staff@example.com", username="staff@example.com", is_staff=True)
        c = self._client_for(u)
        for name in self.URL_NAMES:
            self.assertEqual(c.get(reverse(name)).status_code, 200, name)
