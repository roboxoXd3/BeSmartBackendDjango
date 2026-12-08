from rest_framework import serializers
from payments.models import Payment, Refund, PaymentMethod
from orders.models import Order


class PaymentMethodSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentMethod
        fields = '__all__'
        read_only_fields = ['user', 'created_at']

class PaymentSerializer(serializers.ModelSerializer):
    """A standalone /pay payment. The card token itself is never returned."""
    has_saved_card = serializers.SerializerMethodField(help_text="True if this payment saved a card that can be charged again.")

    class Meta:
        model = Payment
        fields = [
            'id', 'transaction_ref', 'user_email', 'amount', 'currency',
            'status', 'payment_type', 'has_saved_card', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_has_saved_card(self, obj):
        return bool(obj.token) and obj.status == 'success'


class ChargeSavedCardSerializer(serializers.Serializer):
    amount = serializers.IntegerField(min_value=100, help_text="Amount in kobo (100 = 1 NGN).")
    currency = serializers.CharField(max_length=10, required=False, default='NGN')
    email = serializers.EmailField(required=False, help_text="Receipt email; defaults to the account email.")


class InitiatePaymentSerializer(serializers.Serializer):
    order_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    email = serializers.EmailField(required=False)
    currency = serializers.CharField(max_length=10, required=False, default='NGN')
    callback_url = serializers.URLField(required=False, help_text="Optional callback URL for this specific payment. Overrides the default dashboard URL.")
    
    # TODO: Once the Squad merchant account is authorized for recurring billing,
    # we can change this default back to True or enforce it in the view if auto-tokenization is desired.
    is_recurring = serializers.BooleanField(default=False, help_text="Set to true to tokenize the card. Requires merchant account approval.")

    def validate_order_id(self, value):
        try:
            order = Order.objects.get(id=value)
            if order.payment_status == 'paid':
                raise serializers.ValidationError("Order already paid")
            return value
        except Order.DoesNotExist:
            raise serializers.ValidationError("Order not found")


class VerifyPaymentSerializer(serializers.Serializer):
    transaction_ref = serializers.CharField()


class RefundSerializer(serializers.ModelSerializer):
    class Meta:
        model = Refund
        fields = ['id', 'payment', 'refund_type', 'amount', 'reason', 'status', 'created_at']
