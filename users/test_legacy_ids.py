"""Returning Supabase customers must keep their original id after the OTP migration."""
import re
import uuid
from io import StringIO

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

User = get_user_model()
CODE_RE = re.compile(r"\b(\d{6})\b")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   DEFAULT_FROM_EMAIL="Be Smart <no-reply@test.local>")
class LegacyIdTests(TestCase):
    def setUp(self):
        with connection.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS auth")
            cur.execute("CREATE TABLE IF NOT EXISTS auth.users (id uuid PRIMARY KEY, email text, created_at timestamptz)")
        self.client = APIClient()
        mail.outbox = []

    def _auth_user(self, email):
        uid = uuid.uuid4()
        with connection.cursor() as cur:
            cur.execute("INSERT INTO auth.users (id, email, created_at) VALUES (%s, %s, now() - interval '200 days')", [uid, email])
        return uid

    def _login(self, email):
        self.client.post(reverse("auth_request_otp"), {"email": email}, format="json")
        code = CODE_RE.search(mail.outbox[-1].body).group(1)
        mail.outbox = []
        return self.client.post(reverse("auth_verify_otp"), {"email": email, "code": code}, format="json")

    def test_returning_supabase_user_keeps_original_id(self):
        legacy_id = self._auth_user("Returning@Example.com")
        r = self._login("returning@example.com")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["user"]["id"], str(legacy_id))
        u = User.objects.get(id=legacy_id)
        self.assertEqual(u.email, "returning@example.com")
        self.assertLess(u.date_joined.year * 1000 + u.date_joined.timetuple().tm_yday,
                        __import__("datetime").date.today().year * 1000 + __import__("datetime").date.today().timetuple().tm_yday)

    def test_brand_new_email_gets_fresh_id(self):
        r = self._login("brandnew@example.com")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(User.objects.filter(email="brandnew@example.com").exists())

    def test_backfill_dry_run_writes_nothing(self):
        self._auth_user("a@example.com")
        out = StringIO()
        call_command("backfill_users_from_auth", stdout=out)
        self.assertIn("would create (same id): 1", out.getvalue())
        self.assertFalse(User.objects.filter(email="a@example.com").exists())

    def test_backfill_apply_creates_same_id_and_is_idempotent(self):
        legacy_id = self._auth_user("b@example.com")
        call_command("backfill_users_from_auth", "--apply", stdout=StringIO())
        u = User.objects.get(id=legacy_id)
        self.assertEqual(u.email, "b@example.com")
        self.assertFalse(u.has_usable_password())
        out = StringIO()
        call_command("backfill_users_from_auth", "--apply", stdout=out)
        self.assertIn("already linked (same id): 1", out.getvalue())
        self.assertEqual(User.objects.filter(email="b@example.com").count(), 1)

    def test_backfill_reports_conflict_without_changing_it(self):
        existing = User.objects.create(email="c@example.com", username="c@example.com")
        legacy_id = self._auth_user("c@example.com")
        out = StringIO()
        call_command("backfill_users_from_auth", "--apply", stdout=out)
        self.assertIn("CONFLICTS", out.getvalue())
        self.assertIn(str(legacy_id), out.getvalue())
        self.assertFalse(User.objects.filter(id=legacy_id).exists())
        self.assertTrue(User.objects.filter(id=existing.id).exists())

    def test_resolve_empty_conflict_rekeys_to_supabase_id(self):
        stale = User.objects.create(email="d@example.com", username="d@example.com")
        legacy_id = self._auth_user("d@example.com")
        call_command("backfill_users_from_auth", "--apply", "--resolve-empty-conflicts", stdout=StringIO())
        self.assertEqual(User.objects.get(email="d@example.com").id, legacy_id)
        stale.refresh_from_db()
        self.assertFalse(stale.is_active)
        self.assertTrue(stale.email.startswith("stale_"))

    def test_resolve_skips_conflict_with_related_data(self):
        from users.models import Notification
        busy = User.objects.create(email="e@example.com", username="e@example.com", is_staff=True)
        legacy_id = self._auth_user("e@example.com")
        out = StringIO()
        call_command("backfill_users_from_auth", "--apply", "--resolve-empty-conflicts", stdout=out)
        self.assertFalse(User.objects.filter(id=legacy_id).exists())
        self.assertTrue(User.objects.get(id=busy.id).is_active)
        self.assertIn("CONFLICTS", out.getvalue())
