from rest_framework import generics, permissions, status, views
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.conf import settings
from .models import PaymentMethod, PaymentWebhook
from .serializers import PaymentMethodSerializer, InitiatePaymentSerializer, VerifyPaymentSerializer
from orders.models import Order
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
import uuid
import requests as http_requests

from besmart_backend.utils.logger import get_logger
from besmart_backend.metrics import payment_attempts_total, payout_transfers_total
logger = get_logger(__name__)
class PaymentMethodListView(generics.ListCreateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PaymentMethodSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return PaymentMethod.objects.none()
        return PaymentMethod.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class PaymentMethodDetailView(generics.RetrieveUpdateDestroyAPIView):
    """GET/PATCH/DELETE /api/payments/methods/{id}/
    Gaps 21+22: updatePaymentMethod + deletePaymentMethod."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PaymentMethodSerializer
    lookup_field = 'pk'

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return PaymentMethod.objects.none()
        return PaymentMethod.objects.filter(user=self.request.user)

    def perform_destroy(self, instance):
        was_default = instance.is_default
        user = instance.user
        instance.delete()
        # If deleted card was default, promote the first remaining
        if was_default:
            first = PaymentMethod.objects.filter(user=user).first()
            if first:
                first.is_default = True
                first.save(update_fields=['is_default'])


class PaymentMethodSetDefaultView(views.APIView):
    """POST /api/payments/methods/{id}/set-default/
    Gap 23: setDefaultPaymentMethod."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=None, responses={200: {'type': 'object'}})
    def post(self, request, pk):
        from django.db import transaction
        method = get_object_or_404(PaymentMethod, pk=pk, user=request.user)
        with transaction.atomic():
            PaymentMethod.objects.filter(user=request.user, is_default=True).update(is_default=False)
            method.is_default = True
            method.save(update_fields=['is_default'])
        return Response({'success': True, 'message': 'Default payment method updated.'})


from .serializers import PaymentSerializer, ChargeSavedCardSerializer
from rest_framework import viewsets
from rest_framework.decorators import action
from drf_spectacular.utils import OpenApiResponse

class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    The signed-in user's standalone /pay payments (newest first).
    ?status=success filters by status; ?saved_cards=true returns one row per
    saved card (the latest successful payment that stored it), which is what
    "charge my saved card" needs.
    """
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PaymentSerializer

    def get_queryset(self):
        from .models import Payment
        if getattr(self, 'swagger_fake_view', False):
            return Payment.objects.none()
        qs = Payment.objects.filter(user=self.request.user).order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs

    def list(self, request, *args, **kwargs):
        if request.query_params.get('saved_cards') in ('1', 'true', 'yes'):
            seen, rows = set(), []
            for p in self.get_queryset().filter(status='success').exclude(token__isnull=True).exclude(token=''):
                if p.token not in seen:
                    seen.add(p.token)
                    rows.append(p)
            return Response(PaymentSerializer(rows, many=True).data)
        return super().list(request, *args, **kwargs)

    @extend_schema(
        summary="Charge a saved card again",
        description=(
            "Charges the card saved by this (successful) payment for a new amount and records the result as a "
            "new `recurring` payment. The card token stays on the server."
        ),
        request=ChargeSavedCardSerializer,
        responses={200: OpenApiResponse(description="Charge attempted; see `status`."),
                   404: OpenApiResponse(description="No saved card on this payment."),
                   502: OpenApiResponse(description="Payment gateway error.")},
    )
    @action(detail=True, methods=['post'], url_path='charge')
    def charge(self, request, pk=None):
        import json
        from .models import Payment
        ser = ChargeSavedCardSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        source = Payment.objects.filter(pk=pk, user=request.user, status='success').exclude(token__isnull=True).exclude(token='').first()
        if source is None:
            return Response({"error": "Saved card not found."}, status=status.HTTP_404_NOT_FOUND)

        amount_kobo = ser.validated_data['amount']
        currency = ser.validated_data.get('currency') or 'NGN'
        email = ser.validated_data.get('email') or request.user.email
        transaction_ref = f"REC_{uuid.uuid4().hex[:16].upper()}"
        try:
            squad_response = SquadPaymentService().charge_card_with_token(
                amount=Decimal(amount_kobo) / Decimal(100), token_id=source.token, transaction_ref=transaction_ref,
            )
        except Exception as e:
            logger.error("saved_card_charge_failed", payment_id=str(source.id), error=str(e))
            return Response({"error": "Payment gateway error. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)

        data = squad_response.get('data') or {}
        succeeded = squad_response.get('status') == 200 and (data.get('transaction_status') or data.get('status')) == 'success'
        payment = Payment.objects.create(
            user=request.user, user_email=email, amount=amount_kobo, currency=currency,
            transaction_ref=transaction_ref, status='success' if succeeded else 'pending',
            payment_type='recurring', token=source.token, gateway_response=json.dumps(squad_response),
        )
        logger.info("saved_card_charged", payment_id=str(payment.id), status=payment.status)
        return Response({
            "success": True,
            "transaction_ref": transaction_ref,
            "status": payment.status,
            "amount": amount_kobo,
            "currency": currency,
            "message": "Recurring payment successful" if succeeded else "Recurring payment initiated",
        })

class InitiatePaymentView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(summary="Initiate Squad Payment", tags=["Payments"], request=InitiatePaymentSerializer, responses={200: None})
    def post(self, request):
        logger.info("payment_initiation_started")
        serializer = InitiatePaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        order_id = serializer.validated_data['order_id']
        currency = serializer.validated_data.get('currency', 'NGN')
        callback_url = serializer.validated_data.get('callback_url')
        is_recurring = serializer.validated_data.get('is_recurring', False)

        # Always derive amount and email from the verified order — never trust client
        order = get_object_or_404(Order, id=order_id, user=request.user)
        amount = float(order.total)
        email = serializer.validated_data.get('email') or request.user.email
        
        logger.info("payment_order_validated", order_id=order.id, amount=amount, email=email)

        # Generate a unique transaction reference
        transaction_ref = f"BESMART-{uuid.uuid4().hex[:16].upper()}"

        # Call Squad API using the service to ensure consistent config and recurring flag
        from .services.squad_service import SquadPaymentService
        squad_service = SquadPaymentService()
        
        try:
            logger.info("payment_gateway_request_started", transaction_ref=transaction_ref)
            # TODO: We originally enforced is_recurring=True so the token is saved for future charges.
            # Since the current Squad merchant account does not support it and returns 400 Bad Request,
            # it has been disabled. Once the account is authorized for recurring billing, you can
            # change the default back to True in the serializer or enforce it here again.
            squad_response = squad_service.initiate_payment(
                amount=Decimal(str(amount)),
                email=email,
                transaction_ref=transaction_ref,
                currency=currency,
                callback_url=callback_url,
                is_recurring=is_recurring
            )

            if squad_response.get('status') == 200:
                checkout_url = squad_response['data']['checkout_url']
                transaction_ref = squad_response['data'].get('transaction_ref', transaction_ref)
                payment_attempts_total.labels(operation="initiate", status="success").inc()
            else:
                logger.error("payment_initiation_failed", order_id=order.id, reason=squad_response.get('message', 'gateway error'))
                payment_attempts_total.labels(operation="initiate", status="failed").inc()
                return Response({
                    'status': 'error',
                    'message': squad_response.get('message', 'Payment gateway error'),
                }, status=status.HTTP_502_BAD_GATEWAY)

        except Exception as e:
            logger.error("payment_initiation_error", order_id=order.id, error=str(e))
            payment_attempts_total.labels(operation="initiate", status="error").inc()
            return Response({
                'status': 'error',
                'message': f'Could not reach payment gateway: {str(e)}',
            }, status=status.HTTP_502_BAD_GATEWAY)


        # Save transaction ref on the order
        order.squad_transaction_ref = transaction_ref
        order.save(update_fields=['squad_transaction_ref'])
        
        logger.info("payment_initiated", order_id=order.id, amount=amount, currency=currency, transaction_ref=transaction_ref)

        return Response({
            "status": "success",
            "message": "Payment initiated",
            "data": {
                "transaction_ref": transaction_ref,
                "checkout_url": checkout_url,
            }
        })

class VerifyPaymentView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: None})
    def get(self, request, ref):
        transaction_ref = ref
        logger.info("payment_verification_started", transaction_ref=transaction_ref)

        squad_secret_key = getattr(settings, 'SQUAD_SECRET_KEY', '')
        squad_base_url = getattr(settings, 'SQUAD_BASE_URL', 'https://api-d.squadco.com')

        try:
            logger.info("payment_gateway_verify_started", transaction_ref=transaction_ref)
            squad_response = http_requests.get(
                f"{squad_base_url}/transaction/verify/{transaction_ref}",
                headers={
                    'Authorization': f'Bearer {squad_secret_key}',
                    'Content-Type': 'application/json',
                },
                timeout=15,
            )
            squad_data = squad_response.json()
            payment_status = squad_data.get('data', {}).get('transaction_status', '')
            gateway_ref = squad_data.get('data', {}).get('gateway_transaction_ref', '')
            is_successful = payment_status.lower() == 'success'
            logger.info("payment_gateway_verify_completed", transaction_ref=transaction_ref, payment_status=payment_status, is_successful=is_successful)
        except Exception as e:
            logger.error("payment_verification_error", transaction_ref=transaction_ref, error=str(e))
            payment_attempts_total.labels(operation="verify", status="error").inc()
            return Response({
                'status': 'error',
                'message': f'Could not reach payment gateway: {str(e)}',
            }, status=status.HTTP_502_BAD_GATEWAY)

        if is_successful:
            try:
                order = Order.objects.get(squad_transaction_ref=transaction_ref)
                if order.payment_status != 'paid':
                    order.payment_status = 'paid'
                    order.status = 'confirmed'
                    if gateway_ref:
                        order.squad_gateway_ref = gateway_ref
                    order.save()
                    logger.info("payment_verified", order_id=order.id, transaction_ref=transaction_ref)
                payment_attempts_total.labels(operation="verify", status="success").inc()
                return Response({
                    "status": "success",
                    "message": "Payment verified and order confirmed",
                    "gateway_ref": gateway_ref,
                })
            except Order.DoesNotExist:
                logger.warning("payment_verification_order_not_found", transaction_ref=transaction_ref)
                payment_attempts_total.labels(operation="verify", status="failed").inc()
                return Response(
                    {"status": "error", "message": "Order not found for this reference"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        logger.error("payment_verification_failed", transaction_ref=transaction_ref, payment_status=payment_status)
        payment_attempts_total.labels(operation="verify", status="failed").inc()
        return Response(
            {"status": "error", "message": f"Payment not successful. Status: {payment_status}"},
            status=status.HTTP_400_BAD_REQUEST,
        )

from .services.squad_service import SquadPaymentService
from decimal import Decimal

def _save_card_from_webhook(user, token_id, body):
    """
    Save the card Squad tokenised during a checkout as one of the user's
    payment methods, so it can be charged again (ChargeTokenView).
    payment_methods requires holder/number/type/expiry columns: they're filled
    from Squad's payment_information where present, and only the last four
    digits of the card number are ever stored. Never raises: the order is
    already marked paid by the time this runs, and a card-save problem must
    not turn the webhook into a 500 (Squad would retry it).
    """
    from django.db import transaction
    from .models import PaymentMethod
    try:
        if PaymentMethod.objects.filter(user=user, squad_token=token_id).exists():
            return
        info = body.get('payment_information') or {}
        digits = ''.join(ch for ch in str(info.get('pan') or info.get('card_number') or info.get('last4') or '') if ch.isdigit())
        holder = (body.get('customer_name') or info.get('card_holder_name') or user.get_full_name() or user.email or 'Card holder')
        with transaction.atomic():  # savepoint: a failure can't poison the webhook's transaction
            PaymentMethod.objects.create(
                user=user,
                squad_token=token_id,
                card_holder_name=str(holder)[:255],
                card_number=f"**** {digits[-4:]}" if digits else "****",
                card_type=str(info.get('card_type') or info.get('payment_type') or 'card'),
                expiry_month=str(info.get('expiry_month') or info.get('card_expiry_month') or ''),
                expiry_year=str(info.get('expiry_year') or info.get('card_expiry_year') or ''),
                is_default=not PaymentMethod.objects.filter(user=user, is_default=True).exists(),
            )
        logger.info("payment_card_saved", user_id=str(user.id))
    except Exception as exc:
        logger.error("payment_card_save_failed", user_id=str(user.id), error=str(exc))


class PaymentWebhookView(views.APIView):
    permission_classes = [permissions.AllowAny]

    @extend_schema(
        summary="Squad payment/transfer webhook",
        description=(
            "Receives Squad webhook events, validated via the `x-squad-encrypted-body` "
            "HMAC signature header. Handles `charge_successful` (marks the matching "
            "order paid) and `transfer_successful` / `transfer_failed` (settles the "
            "matching vendor payout). Unrecognized events are stored and ignored. "
            "Always returns 200 once the signature is valid, so Squad does not retry."
        ),
        request=inline_serializer("SquadWebhookRequest", fields={
            "Event": serializers.CharField(),
            "TransactionRef": serializers.CharField(required=False),
            "Body": serializers.DictField(required=False),
        }),
        responses={
            200: inline_serializer("SquadWebhookResponse", fields={"status": serializers.CharField()}),
            400: inline_serializer("SquadWebhookInvalidSignature", fields={"error": serializers.CharField()}),
        },
    )
    def post(self, request):
        squad_service = SquadPaymentService()
        signature = request.headers.get('x-squad-encrypted-body')
        
        # Validate signature
        if not signature or not squad_service.validate_webhook_signature(request.body, signature):
            return Response({"error": "Invalid signature"}, status=status.HTTP_400_BAD_REQUEST)

        event = request.data.get('Event', '')
        body = request.data.get('Body', {}) or {}

        if event == 'charge_successful':
            transaction_ref = body.get('transaction_ref')
            token_id = body.get('payment_information', {}).get('token_id')

            logger.info("payment_webhook_received", transaction_ref=transaction_ref)
            PaymentWebhook.objects.create(transaction_ref=transaction_ref or '', webhook_data=request.data)

            # Standalone /pay payments live in the `payments` table, not on an order.
            standalone = None
            if transaction_ref:
                import json
                from .models import Payment
                standalone = Payment.objects.filter(transaction_ref=transaction_ref).first()
                if standalone is not None:
                    standalone.status = 'success'
                    standalone.gateway_response = json.dumps(request.data)
                    if token_id:
                        standalone.token = token_id
                    standalone.save(update_fields=['status', 'gateway_response', 'token', 'updated_at'])

            if transaction_ref and standalone is None:
                try:
                    order = Order.objects.get(squad_transaction_ref=transaction_ref)
                    if order.payment_status != 'paid':
                        order.payment_status = 'paid'
                        order.status = 'confirmed'
                        order.squad_gateway_ref = body.get('gateway_transaction_ref', '')
                        order.save()

                    if token_id:
                        _save_card_from_webhook(order.user, token_id, body)
                    payment_attempts_total.labels(operation="webhook_charge", status="success").inc()
                except Order.DoesNotExist:
                    # A charge_successful webhook for a transaction_ref we have no
                    # matching order for is a genuine reconciliation problem (money
                    # moved on Squad's side with nothing to mark paid on ours) --
                    # was previously silent.
                    payment_attempts_total.labels(operation="webhook_charge", status="failed").inc()
                    logger.warning("payment_webhook_order_not_found", transaction_ref=transaction_ref)

        elif event in ('transfer_successful', 'transfer_failed'):
            from django.utils import timezone
            from django.db import transaction as db_transaction
            from django.db.models import F
            from vendors.models import VendorPayout, PayoutTransaction, Vendor

            transaction_ref = (
                body.get('transaction_reference')
                or body.get('transaction_ref')
                or request.data.get('transaction_reference')
            )
            logger.info("transfer_webhook_received", webhook_event=event, transaction_ref=transaction_ref)
            PaymentWebhook.objects.create(transaction_ref=transaction_ref or '', webhook_data=request.data)

            # A malformed/unrecognized transfer webhook should be recorded and
            # dropped, never turned into a 500 that makes Squad retry forever.
            try:
                if transaction_ref:
                    with db_transaction.atomic():
                        payout = (
                            VendorPayout.objects.select_for_update()
                            .filter(squad_transaction_ref=transaction_ref)
                            .select_related('vendor')
                            .first()
                        )
                        if not payout:
                            txn = (
                                PayoutTransaction.objects.filter(reference_id=transaction_ref)
                                .select_related('payout', 'payout__vendor')
                                .first()
                            )
                            if txn and txn.payout_id:
                                payout = (
                                    VendorPayout.objects.select_for_update()
                                    .filter(pk=txn.payout_id)
                                    .select_related('vendor')
                                    .first()
                                )

                        if not payout:
                            pass
                        elif event == 'transfer_successful':
                            # Only complete from processing; ignore retries / late events
                            if payout.status == 'processing':
                                payout.status = 'completed'
                                payout.completed_at = timezone.now()
                                payout.failure_reason = None
                                payout.save(update_fields=['status', 'completed_at', 'failure_reason'])
                                Vendor.objects.filter(id=payout.vendor_id).update(
                                    total_paid_out=F('total_paid_out') + payout.amount
                                )
                                PayoutTransaction.objects.create(
                                    payout=payout,
                                    amount=-payout.amount,
                                    transaction_type='withdrawal',
                                    reference_id=transaction_ref,
                                    description=f'Payout completed - {payout.vendor.business_name}',
                                )
                                payout_transfers_total.labels(status="completed").inc()
                        else:
                            # Failure: only from processing. Do not bump pending_payouts —
                            # process_transfer never decremented it on initiate.
                            if payout.status == 'processing':
                                reason = body.get('reason') or body.get('message') or 'Transfer failed'
                                payout.status = 'failed'
                                payout.failure_reason = reason
                                payout.completed_at = timezone.now()
                                payout.save(update_fields=['status', 'failure_reason', 'completed_at'])
                                payout_transfers_total.labels(status="failed").inc()
            except Exception as exc:
                logger.error(
                    "transfer_webhook_processing_failed",
                    webhook_event=event,
                    transaction_ref=transaction_ref,
                    error=str(exc),
                )
                payout_transfers_total.labels(status="error").inc()

        return Response({"status": "received"}, status=status.HTTP_200_OK)

from drf_spectacular.utils import inline_serializer
from rest_framework import serializers

class ChargeTokenView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(request=inline_serializer("ChargeTokenReq", fields={"order_id": serializers.UUIDField(), "payment_method_id": serializers.UUIDField()}), responses={200: None})
    def post(self, request):
        order_id = request.data.get('order_id')
        payment_method_id = request.data.get('payment_method_id')
        
        if not order_id or not payment_method_id:
            return Response({"error": "Missing order_id or payment_method_id"}, status=status.HTTP_400_BAD_REQUEST)

        order = get_object_or_404(Order, id=order_id, user=request.user)
        payment_method = get_object_or_404(PaymentMethod, id=payment_method_id, user=request.user)
        
        if not payment_method.squad_token:
            return Response({"error": "Payment method does not have a valid token"}, status=status.HTTP_400_BAD_REQUEST)

        amount = float(order.total)
        transaction_ref = f"BESMART-REC-{uuid.uuid4().hex[:12].upper()}"

        squad_service = SquadPaymentService()
        try:
            squad_response = squad_service.charge_card_with_token(
                amount=Decimal(str(amount)),
                token_id=payment_method.squad_token,
                transaction_ref=transaction_ref
            )
            
            if squad_response.get('status') == 200 and squad_response.get('data', {}).get('transaction_status') == 'success':
                order.payment_status = 'paid'
                order.status = 'confirmed'
                order.squad_transaction_ref = transaction_ref
                order.squad_gateway_ref = squad_response['data'].get('gateway_transaction_ref', '')
                order.save()
                return Response({"status": "success", "message": "Charge successful"})
            else:
                return Response({"error": "Charge failed", "details": squad_response}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error("token_charge_failed", order_id=order.id, error=str(e))
            return Response({"error": f"Charge failed: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)
