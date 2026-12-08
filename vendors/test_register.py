from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from .models import Vendor

User = get_user_model()

PAYLOAD = {
    "business_name": "Ada Shop", "business_email": "ada@shop.test", "business_phone": "123",
    "business_address": "1 Road, Lagos", "business_type": "individual",
    "business_description": "Shoes", "business_registration_number": "RC1", "tax_id": "TIN1",
    "payment_method_preference": "bank_transfer", "bank_account_info": {"bank": "X", "number": "1"},
    "status": "approved",  # must be ignored
}


class VendorRegisterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="ada@example.com", username="ada@example.com")
        self.c = APIClient()
        self.c.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.user).access_token}")

    def test_register_creates_pending_inactive_application_with_all_fields(self):
        r = self.c.post(reverse("vendor-register"), PAYLOAD, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        v = Vendor.objects.get(user=self.user)
        self.assertEqual((v.status, v.verification_status, v.is_active), ("pending", "unverified", False))
        self.assertEqual((v.tax_id, v.business_registration_number), ("TIN1", "RC1"))
        self.assertEqual(v.bank_account_info, {"bank": "X", "number": "1"})

    def test_duplicate_application_is_400_not_500(self):
        self.c.post(reverse("vendor-register"), PAYLOAD, format="json")
        r = self.c.post(reverse("vendor-register"), PAYLOAD, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("already have a vendor application", r.json()["error"])

    def test_profile_404_without_application(self):
        self.assertEqual(self.c.get(reverse("vendor-profile")).status_code, 404)
