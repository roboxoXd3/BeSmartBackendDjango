from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from unittest.mock import patch
from orders.models import Order
import uuid

User = get_user_model()

class PaymentAPITests(APITestCase):
    def setUp(self):
        # Create a test user
        self.user = User.objects.create_user(
            username="testuser",
            email="testuser@example.com",
            password="testpassword"
        )
        self.client.force_authenticate(user=self.user)

        # Create a test order
        self.order = Order.objects.create(
            user=self.user,
            subtotal=100.00,
            shipping_fee=10.00,
            total=110.00,
            status='pending',
            payment_status='pending'
        )

    @patch('requests.post')
    def test_initiate_payment_success(self, mock_post):
        # Mock successful Squad API response
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'status': 200,
            'message': 'Success',
            'data': {
                'checkout_url': 'https://checkout.squadco.com/pay/test_ref',
                'transaction_ref': 'BESMART-TEST12345'
            }
        }

        url = reverse('initiate-payment')
        data = {
            'order_id': str(self.order.id),
            'currency': 'NGN',
            'email': 'testuser@example.com'
        }

        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'success')
        self.assertEqual(response.data['data']['transaction_ref'], 'BESMART-TEST12345')
        self.assertEqual(response.data['data']['checkout_url'], 'https://checkout.squadco.com/pay/test_ref')

        # Check if the order is updated with the transaction reference
        self.order.refresh_from_db()
        self.assertEqual(self.order.squad_transaction_ref, 'BESMART-TEST12345')

    @patch('requests.post')
    def test_initiate_payment_api_failure(self, mock_post):
        # Mock Squad API failure response
        mock_post.return_value.status_code = 400
        mock_post.return_value.json.return_value = {
            'status': 400,
            'message': 'Invalid transaction parameters'
        }

        url = reverse('initiate-payment')
        data = {
            'order_id': str(self.order.id)
        }

        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.data['status'], 'error')
        self.assertEqual(response.data['message'], 'Invalid transaction parameters')

    @patch('requests.get')
    def test_verify_payment_success(self, mock_get):
        self.order.squad_transaction_ref = 'BESMART-TESTVERIFY'
        self.order.save()

        # Mock successful Squad verification API response
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'status': 200,
            'message': 'Success',
            'data': {
                'transaction_status': 'success',
                'gateway_transaction_ref': 'SQUAD-GWAY-12345'
            }
        }

        url = reverse('verify-payment', kwargs={'ref': 'BESMART-TESTVERIFY'})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'success')
        self.assertEqual(response.data['gateway_ref'], 'SQUAD-GWAY-12345')

        # Check if order is marked as paid and confirmed
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, 'paid')
        self.assertEqual(self.order.status, 'confirmed')
        self.assertEqual(self.order.squad_gateway_ref, 'SQUAD-GWAY-12345')

    @patch('requests.get')
    def test_verify_payment_not_successful(self, mock_get):
        self.order.squad_transaction_ref = 'BESMART-TESTFAIL'
        self.order.save()

        # Mock failed Squad verification API response
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'status': 200,
            'message': 'Success',
            'data': {
                'transaction_status': 'failed'
            }
        }

        url = reverse('verify-payment', kwargs={'ref': 'BESMART-TESTFAIL'})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['status'], 'error')

        # Check order payment status did not change
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, 'pending')


class OrderWebhookCardSaveTests(APITestCase):
    """charge_successful for an order saves the tokenised card (was broken: invalid fields)."""

    def setUp(self):
        self.user = User.objects.create_user(username="buyer", email="buyer@example.com", password="x-Pass-12345")
        self.order = Order.objects.create(user=self.user, subtotal=100.00, shipping_fee=10.00, total=110.00,
                                          status='pending', payment_status='pending',
                                          squad_transaction_ref='BESMART-ORDER-1')

    def post_webhook(self, info):
        body = {"Event": "charge_successful",
                "Body": {"transaction_ref": "BESMART-ORDER-1", "gateway_transaction_ref": "GW1",
                         "customer_name": "Ada Buyer", "payment_information": info}}
        with patch('payments.services.squad_service.SquadPaymentService.validate_webhook_signature', return_value=True):
            return self.client.post('/api/payments/webhook/', body, format='json', HTTP_X_SQUAD_ENCRYPTED_BODY='sig')

    def test_card_saved_with_last4_only_and_order_paid(self):
        from payments.models import PaymentMethod
        r = self.post_webhook({"token_id": "tok_1", "pan": "539983******1234", "card_type": "mastercard",
                               "expiry_month": "09", "expiry_year": "29"})
        self.assertEqual(r.status_code, 200, r.content)
        self.order.refresh_from_db()
        self.assertEqual((self.order.payment_status, self.order.status), ('paid', 'confirmed'))
        pm = PaymentMethod.objects.get(user=self.user, squad_token="tok_1")
        self.assertEqual((pm.card_number, pm.card_type, pm.card_holder_name, pm.expiry_month, pm.expiry_year, pm.is_default),
                         ("**** 1234", "mastercard", "Ada Buyer", "09", "29", True))
        # a repeated webhook doesn't duplicate the card
        self.post_webhook({"token_id": "tok_1"})
        self.assertEqual(PaymentMethod.objects.filter(user=self.user, squad_token="tok_1").count(), 1)

    def test_card_save_failure_does_not_break_webhook(self):
        with patch('payments.models.PaymentMethod.objects.create', side_effect=RuntimeError("db down")):
            r = self.post_webhook({"token_id": "tok_2"})
        self.assertEqual(r.status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, 'paid')
