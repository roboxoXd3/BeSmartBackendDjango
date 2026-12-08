from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0004_emailotp'),
    ]

    operations = [
        migrations.AddField(
            model_name='emailotp',
            name='payload',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='emailotp',
            name='purpose',
            field=models.CharField(
                choices=[('login', 'login'), ('signup', 'signup'), ('reset', 'reset'), ('admin_login', 'admin_login')],
                default='login', max_length=20,
            ),
        ),
    ]
