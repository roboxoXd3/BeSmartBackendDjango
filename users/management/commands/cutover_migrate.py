"""
Bring the production database's migration history in line and apply the
pending migrations for the auth cutover. Dry run by default.

    python manage.py cutover_migrate            # show what would happen
    python manage.py cutover_migrate --apply    # do it

Why not plain `migrate`: production's token_blacklist tables are already in
their final shape (every change up to simplejwt's 0013 is present), but
django_migrations only records token_blacklist.0001. Plain `migrate` would
re-run 0002.. and fail on 0004 ("constraint ... jti_hex ... already exists").
So those migrations are marked applied (--fake) when — and only when — the
tables are verified to already have the final shape. Same for users.0004/0005
(email_otp) if that table already exists (e.g. a re-run). Everything else is
then applied normally; payments.0006 is state-only and runs no SQL.
Safe to re-run: once everything is applied it does nothing.
"""

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder


def _columns(table):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            [table],
        )
        return {name: (dtype, nullable) for name, dtype, nullable in cur.fetchall()}


def _unique_on(table, column):
    with connection.cursor() as cur:
        cur.execute(
            """
            SELECT 1 FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
            WHERE c.conrelid = %s::regclass AND c.contype = 'u' AND a.attname = %s
            """,
            [table, column],
        )
        return cur.fetchone() is not None


def token_blacklist_is_final_shape():
    """True if the token_blacklist tables already match simplejwt's latest migration."""
    out = _columns("token_blacklist_outstandingtoken")
    bl = _columns("token_blacklist_blacklistedtoken")
    if not out or not bl:
        return False
    return (
        "jti" in out and out["jti"][0] == "character varying" and "jti_hex" not in out
        and out["id"][0] == "bigint" and bl["id"][0] == "bigint" and bl["token_id"][0] == "bigint"
        and out.get("user_id", (None, "NO"))[1] == "YES"
        and out.get("created_at", (None, "NO"))[1] == "YES"
        and _unique_on("token_blacklist_outstandingtoken", "jti")
    )


class Command(BaseCommand):
    help = "Fix migration history (fake already-present schema) and apply pending migrations. Dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Make changes (default: dry run).")

    def _pending(self):
        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        return [m for m, _ in executor.migration_plan(targets)]

    def handle(self, *args, **opts):
        apply = opts["apply"]
        applied = MigrationRecorder(connection).applied_migrations()
        fakes = []  # (app, migration_name or None for "latest")

        tb_latest_applied = any(app == "token_blacklist" and name.startswith("0013") for app, name in applied)
        if ("token_blacklist", "0001_initial") in applied and not tb_latest_applied:
            if token_blacklist_is_final_shape():
                fakes.append(("token_blacklist", None))
            else:
                self.stdout.write("token_blacklist: tables are NOT in final shape -> will be migrated normally.")

        otp_cols = _columns("email_otp")
        if otp_cols and ("users", "0004_emailotp") not in applied:
            fakes.append(("users", "0004_emailotp"))
        if "payload" in otp_cols and ("users", "0005_emailotp_purposes_payload") not in applied:
            fakes.append(("users", "0005_emailotp_purposes_payload"))

        mode = "APPLY" if apply else "DRY RUN"
        self.stdout.write(f"[{mode}] database: {connection.settings_dict.get('HOST')}/{connection.settings_dict.get('NAME')}")
        for app, name in fakes:
            self.stdout.write(f"  fake (schema already present): {app} {name or '-> latest'}")

        if not apply:
            self.stdout.write("  then apply normally:")
            already = set(fakes)
            for m in self._pending():
                if (m.app_label, None) in already or (m.app_label, m.name) in already:
                    continue
                self.stdout.write(f"    {m.app_label}.{m.name}")
            self.stdout.write("Dry run only. Re-run with --apply.")
            return

        for app, name in fakes:
            args = [app] + ([name] if name else [])
            call_command("migrate", *args, fake=True, verbosity=0)
            self.stdout.write(f"  faked {app} {name or '-> latest'}")
        call_command("migrate", verbosity=1, stdout=self.stdout)

        remaining = self._pending()
        if remaining:
            self.stdout.write(self.style.ERROR(f"Still pending: {[f'{m.app_label}.{m.name}' for m in remaining]}"))
        else:
            self.stdout.write(self.style.SUCCESS("All migrations applied."))
