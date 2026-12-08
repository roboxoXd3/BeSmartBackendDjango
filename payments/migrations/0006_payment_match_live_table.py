"""
Align the Payment model with the live `payments` table.

The model had drifted from the real table (it described order_id / provider /
checkout_url / ... columns that don't exist; the live table has user_email /
payment_type / token / gateway_response and an integer amount in kobo).
This is a STATE-ONLY migration: it changes Django's idea of the table and runs
no SQL, because the database already has the right shape.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0005_alter_refund_initiated_by'),
    ]

    state_operations = [
        migrations.RemoveField(model_name='payment', name='order_id'),
        migrations.RemoveField(model_name='payment', name='provider'),
        migrations.RemoveField(model_name='payment', name='payment_method_id'),
        migrations.RemoveField(model_name='payment', name='provider_response'),
        migrations.RemoveField(model_name='payment', name='checkout_url'),
        migrations.RemoveField(model_name='payment', name='completed_at'),
        migrations.AddField(model_name='payment', name='user_email', field=models.TextField(blank=True, null=True)),
        migrations.AddField(model_name='payment', name='payment_type', field=models.TextField(blank=True, null=True)),
        migrations.AddField(model_name='payment', name='token', field=models.TextField(blank=True, null=True)),
        migrations.AddField(model_name='payment', name='gateway_response', field=models.TextField(blank=True, null=True)),
        migrations.AlterField(model_name='payment', name='amount', field=models.IntegerField()),
        migrations.AlterField(model_name='payment', name='currency', field=models.TextField(default='NGN')),
        migrations.AlterField(model_name='payment', name='transaction_ref', field=models.TextField(blank=True, null=True)),
        migrations.AlterField(
            model_name='payment', name='status',
            field=models.TextField(choices=[('pending', 'Pending'), ('success', 'Success'), ('failed', 'Failed')], default='pending'),
        ),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(state_operations=state_operations, database_operations=[]),
    ]
