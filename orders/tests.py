from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import ShippingAddress


class ShippingAddressListTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(
            email="addr.owner@example.com", username="addr.owner@example.com"
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _add(self, **extra):
        fields = dict(
            user=self.user, name="A", phone="080", address_line1="1 Road",
            city="Lagos", state="Lagos", zip="100001",
        )
        fields.update(extra)
        return ShippingAddress.objects.create(**fields)

    def test_missing_country_is_sent_as_empty_string(self):
        # Website-saved addresses have no country; app builds need a string.
        self._add(country=None)
        self._add(country="Nigeria")
        res = self.client.get("/api/shipping-addresses/")
        self.assertEqual(res.status_code, 200)
        rows = res.json()["results"]
        self.assertEqual(sorted(r["country"] for r in rows), ["", "Nigeria"])
