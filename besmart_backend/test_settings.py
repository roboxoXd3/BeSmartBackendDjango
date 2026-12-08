"""
Test-only settings. The project's historical migration chain has drifted from
the live schema (some tables were created via Supabase SQL), so applying all
migrations onto a fresh DB fails. For tests we disable migrations and let Django
build the schema directly from the current model state (run_syncdb), which is
consistent. Import everything else from the real settings.
"""
from besmart_backend.settings import *  # noqa: F401,F403


class _DisableMigrations:
    def __contains__(self, item):
        return True

    def __getitem__(self, item):
        return None


MIGRATION_MODULES = _DisableMigrations()

# Keep email in-memory during tests regardless of env.
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
