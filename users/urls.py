from django.urls import path
from rest_framework_simplejwt.views import (
    TokenRefreshView as JWTTokenRefreshView,
    TokenBlacklistView as JWTTokenBlacklistView,
)
from .notifications import NotificationListView, NotificationMarkReadView, NotificationDetailView
from .views import (
    RegisterView, LoginView, TokenRefreshView, VendorLoginView, AdminLoginView, UserProfileView, LogoutView,
    PasswordResetView, PasswordChangeView,
    AccountDeletionEligibilityView, AccountDeleteView,
    ProfilePhotoUploadView,
    AdminMeView, AdminMePhotoView, SignupStartView, SignupVerifyView, AdminLoginVerifyView, PasswordResetConfirmView,
)

urlpatterns = [
    # Sign-up: details + password -> emailed code -> account created.
    path('signup/', SignupStartView.as_view(), name='auth_signup'),
    path('signup/verify/', SignupVerifyView.as_view(), name='auth_signup_verify'),
    # Admin sign-in: password, then emailed code (session lasts ADMIN_SESSION_DAYS).
    path('admin-login/verify/', AdminLoginVerifyView.as_view(), name='auth_admin_login_verify'),
    # Forgot password: emailed code + new password.
    path('password/reset/confirm/', PasswordResetConfirmView.as_view(), name='auth_password_reset_confirm'),
    # Native Django-JWT refresh (simplejwt, capped for admin sessions). The legacy
    # token/refresh/ below also rotates Django JWTs (older app builds call it).
    path('jwt/refresh/', JWTTokenRefreshView.as_view(), name='jwt_refresh'),
    path('jwt/blacklist/', JWTTokenBlacklistView.as_view(), name='jwt_blacklist'),
    path('admin-me/', AdminMeView.as_view(), name='auth_admin_me'),
    path('admin-me/photo/', AdminMePhotoView.as_view(), name='auth_admin_me_photo'),
    path('register/', RegisterView.as_view(), name='auth_register'),
    path('login/', LoginView.as_view(), name='auth_login'),
    path('vendor-login/', VendorLoginView.as_view(), name='auth_vendor_login'),
    path('admin-login/', AdminLoginView.as_view(), name='auth_admin_login'),
    path('logout/', LogoutView.as_view(), name='auth_logout'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('password/reset/', PasswordResetView.as_view(), name='auth_password_reset'),
    path('password/change/', PasswordChangeView.as_view(), name='auth_password_change'),
    path('notifications/', NotificationListView.as_view(), name='notifications'),
    path('notifications/mark-read/', NotificationMarkReadView.as_view(), name='notifications_mark_read'),
    path('notifications/<uuid:pk>/', NotificationDetailView.as_view(), name='notification_detail'),
    path('me/', UserProfileView.as_view(), name='user_profile'),
    path('profile/', UserProfileView.as_view(), name='user_profile_alias'),
    path('profile/photo/', ProfilePhotoUploadView.as_view(), name='user_profile_photo_upload'),
    path('account/deletion-eligibility/', AccountDeletionEligibilityView.as_view(), name='account-deletion-eligibility'),
    path('account/delete/', AccountDeleteView.as_view(), name='account-delete'),
]
