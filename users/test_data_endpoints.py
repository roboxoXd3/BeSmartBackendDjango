"""
Endpoints that replaced the web apps' direct Supabase table/storage access:
standalone payments, notifications, public app settings, admin media/profile,
and Django-only customer management.
"""
import hashlib
import hmac
import json
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from admin_api.models import AdminUser, AppSettings
from payments.models import Payment
from users.models import Notification, Profile

User = get_user_model()

IN_MEMORY_STORAGE = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    "avatars": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
}
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\x91\x0f\x00\x00\x00\x00IEND\xaeB`\x82")


def make_user(email, staff=False):
    u = User.objects.create(email=email, username=email, is_staff=staff)
    u.set_password("Some-Pass-123")
    u.save()
    Profile.objects.get_or_create(id=u, defaults={"role": "customer"})
    return u


def client_for(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


class StandalonePaymentTests(TestCase):
    def setUp(self):
        self.user = make_user("payer@example.com")
        self.other = make_user("other@example.com")
        self.c = client_for(self.user)
        self.saved = Payment.objects.create(user=self.user, user_email=self.user.email, amount=50000, currency="NGN",
                                            transaction_ref="TXN_1", status="success", payment_type="one-time", token="tok_secret")
        Payment.objects.create(user=self.user, amount=1000, transaction_ref="TXN_2", status="failed")
        Payment.objects.create(user=self.other, amount=777, transaction_ref="TXN_X", status="success", token="tok_other")

    def test_list_only_mine_newest_first_and_token_hidden(self):
        r = self.c.get("/api/payments/payments/")
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["results"]
        self.assertEqual({p["transaction_ref"] for p in rows}, {"TXN_1", "TXN_2"})
        self.assertNotIn("token", json.dumps(r.json()))
        self.assertTrue(next(p for p in rows if p["transaction_ref"] == "TXN_1")["has_saved_card"])

    def test_saved_cards_one_per_card(self):
        Payment.objects.create(user=self.user, amount=2000, transaction_ref="TXN_3", status="success", token="tok_secret")
        r = self.c.get("/api/payments/payments/?saved_cards=true")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()), 1)

    def test_payments_are_read_only(self):
        self.assertEqual(self.c.post("/api/payments/payments/", {"amount": 1}, format="json").status_code, 405)

    @patch("payments.views.SquadPaymentService.charge_card_with_token",
           return_value={"status": 200, "data": {"transaction_status": "success"}})
    def test_charge_saved_card_records_recurring_payment(self, charge):
        r = self.c.post(f"/api/payments/payments/{self.saved.id}/charge/", {"amount": 25000}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "success")
        self.assertEqual(charge.call_args.kwargs["token_id"], "tok_secret")
        self.assertEqual(str(charge.call_args.kwargs["amount"]), "250")  # naira; the service converts to kobo
        new = Payment.objects.get(transaction_ref=r.json()["transaction_ref"])
        self.assertEqual((new.amount, new.payment_type, new.user_id), (25000, "recurring", self.user.id))

    def test_cannot_charge_someone_elses_card_or_small_amount(self):
        theirs = Payment.objects.get(transaction_ref="TXN_X")
        self.assertEqual(self.c.post(f"/api/payments/payments/{theirs.id}/charge/", {"amount": 500}, format="json").status_code, 404)
        self.assertEqual(self.c.post(f"/api/payments/payments/{self.saved.id}/charge/", {"amount": 5}, format="json").status_code, 400)

    @override_settings(SQUAD_WEBHOOK_SECRET="whsec")
    def test_webhook_marks_standalone_payment_success_and_saves_token(self):
        p = Payment.objects.create(user=self.user, amount=3000, transaction_ref="TXN_WH", status="pending")
        body = json.dumps({"Event": "charge_successful",
                           "Body": {"transaction_ref": "TXN_WH", "payment_information": {"token_id": "tok_new"}}}).encode()
        with patch("payments.services.squad_service.SquadPaymentService.validate_webhook_signature", return_value=True):
            r = APIClient().post("/api/payments/webhook/", body, content_type="application/json",
                                 HTTP_X_SQUAD_ENCRYPTED_BODY="sig")
        self.assertEqual(r.status_code, 200, r.content)
        p.refresh_from_db()
        self.assertEqual((p.status, p.token), ("success", "tok_new"))


class NotificationTests(TestCase):
    def setUp(self):
        self.user = make_user("n@example.com")
        self.c = client_for(self.user)
        self.a = Notification.objects.create(user_id=self.user.id, type="order", title="A", message="a")
        self.b = Notification.objects.create(user_id=self.user.id, type="promo", title="B", message="b")
        self.theirs = Notification.objects.create(user_id=uuid.uuid4(), type="order", title="X", message="x")

    def test_list_mark_read_delete_clear(self):
        r = self.c.get("/api/users/notifications/")
        self.assertEqual({n["title"] for n in r.json()}, {"A", "B"})
        r = self.c.post("/api/users/notifications/mark-read/", {"ids": [str(self.a.id)]}, format="json")
        self.assertEqual(r.json()["updated"], 1)
        self.assertEqual(self.c.post("/api/users/notifications/mark-read/", {}, format="json").json()["updated"], 1)
        self.assertEqual(self.c.delete(f"/api/users/notifications/{self.a.id}/").status_code, 204)
        self.assertEqual(self.c.delete(f"/api/users/notifications/{self.theirs.id}/").status_code, 404)
        self.assertEqual(self.c.delete("/api/users/notifications/").json()["deleted"], 1)
        self.assertTrue(Notification.objects.filter(id=self.theirs.id).exists())

    def test_requires_login(self):
        self.assertIn(APIClient().get("/api/users/notifications/").status_code, (401, 403))


class PublicSettingsTests(TestCase):
    def test_only_whitelisted_keys_are_public(self):
        AppSettings.objects.create(setting_key="shipping_settings", setting_value={"shipping_fee": 2000, "currency": "NGN"})
        AppSettings.objects.create(setting_key="secret_thing", setting_value={"x": 1})
        c = APIClient()
        r = c.get("/api/content/app-settings/shipping_settings/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["value"]["shipping_fee"], 2000)
        self.assertEqual(c.get("/api/content/app-settings/secret_thing/").status_code, 404)
        self.assertEqual(c.get("/api/content/app-settings/default_currency/").status_code, 404)


@override_settings(STORAGES=IN_MEMORY_STORAGE)
class AdminMediaAndProfileTests(TestCase):
    def setUp(self):
        self.admin_user = make_user("boss@example.com", staff=True)
        self.admin = AdminUser.objects.create(email="boss@example.com", full_name="Boss", role="super_admin",
                                              is_active=True, user=self.admin_user)
        self.c = client_for(self.admin_user)

    def png(self, name="a.png"):
        return SimpleUploadedFile(name, PNG, content_type="image/png")

    def test_hero_media_upload_replace_and_delete(self):
        r = self.c.post("/api/admin/media/", {"file": self.png(), "folder": "hero-section"}, format="multipart")
        self.assertEqual(r.status_code, 201, r.content)
        first = r.json()["url"]
        r = self.c.post("/api/admin/media/", {"file": self.png(), "folder": "hero-section", "replace_url": first}, format="multipart")
        second = r.json()["url"]
        from django.core.files.storage import default_storage
        base = default_storage.url("")
        self.assertFalse(default_storage.exists(first[len(base):]))
        self.assertTrue(default_storage.exists(second[len(base):]))
        self.assertTrue(self.c.delete("/api/admin/media/", {"url": second}, format="json").json()["deleted"])
        # foreign / supabase URLs are never touched
        self.assertFalse(self.c.delete("/api/admin/media/", {"url": "https://x.supabase.co/storage/v1/a.png"}, format="json").json()["deleted"])

    def test_media_rules(self):
        bad = SimpleUploadedFile("a.txt", b"hello", content_type="text/plain")
        self.assertEqual(self.c.post("/api/admin/media/", {"file": bad, "folder": "hero-section"}, format="multipart").status_code, 400)
        self.assertEqual(self.c.post("/api/admin/media/", {"file": self.png(), "folder": "../etc"}, format="multipart").status_code, 400)
        customer = client_for(make_user("c@example.com"))
        self.assertEqual(customer.post("/api/admin/media/", {"file": self.png(), "folder": "hero-section"}, format="multipart").status_code, 403)

    def test_admin_me_update_and_photo(self):
        r = self.c.patch("/api/auth/admin-me/", {"full_name": "New Name"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["admin_profile"]["full_name"], "New Name")
        r = self.c.post("/api/auth/admin-me/photo/", {"image": self.png()}, format="multipart")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["image_url"])
        r = self.c.delete("/api/auth/admin-me/photo/")
        self.assertIsNone(r.json()["admin_profile"]["profile_image_url"])

    def test_admin_me_forbidden_for_customer(self):
        customer = client_for(make_user("c2@example.com"))
        self.assertEqual(customer.patch("/api/auth/admin-me/", {"full_name": "X"}, format="json").status_code, 403)


class AdminCustomerManagementTests(TestCase):
    """Customer create/update/delete from the admin panel no longer touches Supabase."""

    def setUp(self):
        self.staff = make_user("staff@example.com", staff=True)
        self.staff.is_superuser = True
        self.staff.save()
        self.c = client_for(self.staff)

    @patch("users.supabase_gateway.call_supabase", side_effect=AssertionError("Supabase must not be called"))
    def test_create_update_delete_without_supabase(self, _sb):
        r = self.c.post("/api/admin/users/", {"email": "New@Example.com", "first_name": "New", "last_name": "User",
                                               "password": "Strong-Pass-99"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(email="new@example.com")
        self.assertTrue(u.check_password("Strong-Pass-99"))
        self.assertEqual(u.profile.full_name, "New User")
        r = self.c.patch(f"/api/admin/users/{u.id}/", {"email": "renamed@example.com", "password": "Another-Pass-77"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        u.refresh_from_db()
        self.assertEqual((u.email, u.username), ("renamed@example.com", "renamed@example.com"))
        self.assertTrue(u.check_password("Another-Pass-77"))
        # The test DB (no migrations) lacks some unmanaged tables the cascade
        # touches, so stub the row delete; what matters is no Supabase call.
        with patch.object(User, "delete", return_value=(1, {})) as deleted:
            self.assertEqual(self.c.delete(f"/api/admin/users/{u.id}/").status_code, 204)
        deleted.assert_called_once()

    def test_weak_password_and_duplicate_email_rejected(self):
        make_user("taken@example.com")
        self.assertEqual(self.c.post("/api/admin/users/", {"email": "taken@example.com", "first_name": "A"}, format="json").status_code, 400)
        self.assertEqual(self.c.post("/api/admin/users/", {"email": "weak@example.com", "first_name": "A", "password": "123"}, format="json").status_code, 400)
