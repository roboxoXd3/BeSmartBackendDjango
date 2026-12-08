from django.urls import path
from rest_framework_simplejwt.views import (
    TokenRefreshView as JWTTokenRefreshView,
    TokenBlacklistView as JWTTokenBlacklistView,
)
from .views import (
    RegisterView, LoginView, TokenRefreshView, VendorLoginView, AdminLoginView, UserProfileView, LogoutView,
    PasswordResetView, PasswordChangeView,
    AccountDeletionEligibilityView, AccountDeleteView,
    ProfilePhotoUploadView,
    RequestOTPView, VerifyOTPView, AdminMeView,
)

urlpatterns = [
    path('request-otp/', RequestOTPView.as_view(), name='auth_request_otp'),
    path('verify-otp/', VerifyOTPView.as_view(), name='auth_verify_otp'),
    # Native Django-JWT refresh (simplejwt). The legacy token/refresh/ below is
    # still Supabase-backed and kept for parity during the cutover.
    path('jwt/refresh/', JWTTokenRefreshView.as_view(), name='jwt_refresh'),
    path('jwt/blacklist/', JWTTokenBlacklistView.as_view(), name='jwt_blacklist'),
    path('admin-me/', AdminMeView.as_view(), name='auth_admin_me'),
    path('register/', RegisterView.as_view(), name='auth_register'),
    path('login/', LoginView.as_view(), name='auth_login'),
    path('vendor-login/', VendorLoginView.as_view(), name='auth_vendor_login'),
    path('admin-login/', AdminLoginView.as_view(), name='auth_admin_login'),
    path('logout/', LogoutView.as_view(), name='auth_logout'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('password/reset/', PasswordResetView.as_view(), name='auth_password_reset'),
    path('password/change/', PasswordChangeView.as_view(), name='auth_password_change'),
    path('me/', UserProfileView.as_view(), name='user_profile'),
    path('profile/', UserProfileView.as_view(), name='user_profile_alias'),
    path('profile/photo/', ProfilePhotoUploadView.as_view(), name='user_profile_photo_upload'),
    path('account/deletion-eligibility/', AccountDeletionEligibilityView.as_view(), name='account-deletion-eligibility'),
    path('account/delete/', AccountDeleteView.as_view(), name='account-delete'),
]
