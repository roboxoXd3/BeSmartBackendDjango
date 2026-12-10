from django.db import migrations

ALLOW_UNLISTED = """
ALTER TABLE products DROP CONSTRAINT IF EXISTS products_status_check;
ALTER TABLE products ADD CONSTRAINT products_status_check
    CHECK (status IN ('active', 'inactive', 'draft', 'archived', 'unlisted'));
"""

DISALLOW_UNLISTED = """
ALTER TABLE products DROP CONSTRAINT IF EXISTS products_status_check;
ALTER TABLE products ADD CONSTRAINT products_status_check
    CHECK (status IN ('active', 'inactive', 'draft', 'archived'));
"""


class Migration(migrations.Migration):
    """Let products.status be 'unlisted' (opens by URL, hidden from lists)."""

    dependencies = [
        ('products', '0006_alter_productquestion_status'),
    ]

    operations = [
        migrations.RunSQL(ALLOW_UNLISTED, reverse_sql=DISALLOW_UNLISTED),
    ]
