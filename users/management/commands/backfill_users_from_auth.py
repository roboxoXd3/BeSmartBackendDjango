"""
Create Django users for every pre-migration Supabase account (auth.users) that
has no users_user row, keeping the SAME id so historical rows keyed by that id
(orders, carts, wishlist, addresses, profiles, loyalty) stay attached.

Dry-run by default; pass --apply to write. Idempotent. Accounts whose email is
already owned by a Django user with a DIFFERENT id are reported, never changed.

    python manage.py backfill_users_from_auth            # report only
    python manage.py backfill_users_from_auth --apply    # create missing users

--sync-passwords (run ONCE, at cutover): copy each confirmed Supabase account's
bcrypt password hash onto its Django user (same id), so customers keep signing
in with their current password. It overwrites whatever Django had (empty, or a
stale hash from the old native register endpoint). Don't re-run it after
cutover: it would undo password changes made in the new system since.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction

from users.models import Profile

User = get_user_model()


class Command(BaseCommand):
    help = "Backfill users_user from auth.users, preserving ids (dry-run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write changes (default: dry run).")
        parser.add_argument(
            "--resolve-empty-conflicts", action="store_true",
            help="For email conflicts where the Django row has NO related data and is not staff, retire that "
                 "row (email -> stale_<id>@deleted.local, inactive) and create the user with the Supabase id.",
        )
        parser.add_argument(
            "--sync-passwords", action="store_true",
            help="ONE-TIME at cutover: set each linked Django user's password to its Supabase bcrypt hash.",
        )

    @staticmethod
    def _has_related_data(user):
        """True if any FK relation points at this user. Each probe runs in a
        savepoint; a missing table means no rows, any other DB error is treated
        as 'has data' so we never retire a row we couldn't verify."""
        from django.core.exceptions import ObjectDoesNotExist
        from django.db import ProgrammingError

        for rel in user._meta.related_objects:
            if rel.one_to_one and rel.related_model is Profile:
                continue  # an (empty) profile row alone doesn't count as data
            try:
                with transaction.atomic():
                    if rel.one_to_one:
                        try:
                            getattr(user, rel.get_accessor_name())
                            return True
                        except ObjectDoesNotExist:
                            continue
                    if rel.related_model._default_manager.filter(**{rel.field.name: user}).exists():
                        return True
            except ProgrammingError:
                continue
            except DatabaseError:
                return True
        return False

    def handle(self, *args, **opts):
        apply = opts["apply"]
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT id, email, created_at FROM auth.users ORDER BY created_at")
                rows = cur.fetchall()
                hashes = {}
                if opts["sync_passwords"]:
                    cur.execute(
                        "SELECT id, encrypted_password FROM auth.users "
                        "WHERE email_confirmed_at IS NOT NULL AND encrypted_password LIKE '$2%%'"
                    )
                    hashes = {r[0]: r[1] for r in cur.fetchall()}
        except DatabaseError as e:
            raise CommandError(f"Could not read auth.users: {e}")

        resolve = opts["resolve_empty_conflicts"]
        created, existing, conflicts, no_email, resolvable = [], 0, [], 0, []
        for auth_id, email, created_at in rows:
            if not email:
                no_email += 1
                continue
            email = email.strip().lower()
            if User.objects.filter(id=auth_id).exists():
                existing += 1
                continue
            other = User.objects.filter(email__iexact=email).first()
            if other is not None:
                if resolve and not (other.is_staff or other.is_superuser) and not self._has_related_data(other):
                    resolvable.append((auth_id, email, created_at, other))
                else:
                    conflicts.append((email, str(auth_id), str(other.id)))
                continue
            created.append((auth_id, email, created_at))

        if apply and (created or resolvable):
            with transaction.atomic():
                for auth_id, email, created_at, stale in resolvable:
                    stale.email = f"stale_{stale.id}@deleted.local"
                    stale.username = stale.email
                    stale.is_active = False
                    stale.save(update_fields=["email", "username", "is_active"])
                    created.append((auth_id, email, created_at))
                for auth_id, email, created_at in created:
                    u = User(id=auth_id, email=email, username=email, is_active=True)
                    if created_at:
                        u.date_joined = created_at
                    u.set_unusable_password()
                    u.save(force_insert=True)
                    Profile.objects.get_or_create(id=u, defaults={"role": "customer"})

        synced = 0
        if hashes:
            linked = User.objects.filter(id__in=list(hashes.keys())).only("id", "password")
            for u in linked:
                target = f"bcrypt${hashes[u.id]}"
                if u.password != target:
                    synced += 1
                    if apply:
                        User.objects.filter(id=u.id).update(password=target)

        mode = "APPLIED" if apply else "DRY RUN"
        self.stdout.write(f"[{mode}] auth.users rows: {len(rows)}")
        self.stdout.write(f"  already linked (same id): {existing}")
        self.stdout.write(f"  {'created' if apply else 'would create'} (same id): {len(created)}")
        self.stdout.write(f"  skipped, no email: {no_email}")
        if opts["sync_passwords"]:
            self.stdout.write(f"  passwords {'synced' if apply else 'would sync'} from Supabase: {synced} "
                              f"(of {len(hashes)} confirmed accounts with a password)")
        if resolve:
            self.stdout.write(f"  {'resolved' if apply else 'would resolve'} empty conflicts (stale Django row retired): {len(resolvable)}")
            for _, email, _, stale in resolvable:
                self.stdout.write(f"    {email}: retire users_user.id={stale.id}")
        self.stdout.write(f"  CONFLICTS (email owned by a different Django id) — review manually: {len(conflicts)}")
        for email, auth_id, django_id in conflicts:
            self.stdout.write(f"    {email}: auth.users.id={auth_id} users_user.id={django_id}")
