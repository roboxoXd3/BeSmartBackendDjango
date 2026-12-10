from django.test import TestCase
from rest_framework.test import APIClient

from .models import Product


class UnlistedProductTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.listed = Product.objects.create(name="Listed shoe", price=500, stock_quantity=3)
        self.unlisted = Product.objects.create(
            name="Hidden test shoe", price=100, stock_quantity=3, status="unlisted"
        )
        self.inactive = Product.objects.create(
            name="Inactive shoe", price=100, stock_quantity=3, status="inactive"
        )

    def _ids(self, res):
        body = res.json()
        rows = body["results"] if isinstance(body, dict) else body
        return {r["id"] for r in rows}

    def test_unlisted_product_opens_by_url(self):
        self.assertEqual(self.client.get(f"/api/products/{self.unlisted.id}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/products/{self.inactive.id}/").status_code, 404)

    def test_unlisted_product_is_left_out_of_lists_and_search(self):
        ids = self._ids(self.client.get("/api/products/"))
        self.assertIn(str(self.listed.id), ids)
        self.assertNotIn(str(self.unlisted.id), ids)
        ids = self._ids(self.client.get("/api/products/", {"search": "shoe"}))
        self.assertNotIn(str(self.unlisted.id), ids)
        ids = self._ids(self.client.get("/api/products/", {"ordering": "price"}))
        self.assertNotIn(str(self.unlisted.id), ids)
