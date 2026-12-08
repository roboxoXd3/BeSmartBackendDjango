from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils.translation import gettext_lazy as _
import uuid

class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_('email address'), unique=True)
    
    # Add other fields if necessary from Supabase auth.users if we want to migrate them directly
    # For now, standard Django User with UUID + Email as username is good practice
    
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    def __str__(self):
        return self.email

class EmailOTP(models.Model):
    """
    A one-time email code. Only the salted hash is stored. `purpose` scopes a
    code to one flow (a signup code can't reset a password, etc.); `payload`
    holds a pending signup's details (password already hashed) until verified.
    """
    PURPOSE_CHOICES = (
        ('login', 'login'),              # legacy passwordless login (no longer issued)
        ('signup', 'signup'),            # verify email before the account is created
        ('reset', 'reset'),              # forgot password
        ('admin_login', 'admin_login'),  # second step of admin sign-in
    )

    id = models.BigAutoField(primary_key=True)
    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES, default='login')
    payload = models.JSONField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        db_table = 'email_otp'
        indexes = [
            models.Index(fields=['email', 'consumed']),
            models.Index(fields=['created_at']),
        ]

    def __str__(self):
        return f"OTP({self.email}, {self.purpose}, consumed={self.consumed})"


class Profile(models.Model):
    id = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True, related_name='profile', db_column='id')
    full_name = models.TextField(null=True, blank=True)
    phone_number = models.TextField(null=True, blank=True)
    image_path = models.TextField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Role enum handled as string/choice in Django usually
    ROLE_CHOICES = (
        ('customer', 'Customer'),
        ('vendor', 'Vendor'),
        ('admin', 'Admin'),
        ('super_admin', 'Super Admin'),
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='customer')
    is_deleted = models.BooleanField(default=False)

    class Meta:
        db_table = 'profiles'  # Map to existing table if we want, but 'public.profiles' might conflict if we let Django manage it.
        # If we want to strictly map to existing 'public.profiles', we can use managed = False
        # But we are migrating away, so managed = True is fine, assuming we handle the data migration.

class Notification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user_id = models.UUIDField()
    type = models.TextField()
    title = models.TextField()
    message = models.TextField()
    read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'notifications'

class ReviewHelpfulness(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    review_id = models.UUIDField()
    user_id = models.UUIDField()
    is_helpful = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'review_helpfulness'

