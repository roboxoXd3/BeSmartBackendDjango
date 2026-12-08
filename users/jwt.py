"""
simplejwt refresh serializer that honours an absolute session cap.

Admin sign-ins (password + email OTP) put an `abs_exp` unix timestamp in the
refresh token. Rotation copies the claim into every new token, so the session
can be refreshed freely on that device until `abs_exp` and never after it —
the admin must then sign in (and pass the OTP) again. Tokens without the claim
(customers, vendors) behave exactly like stock simplejwt.
"""
from django.utils import timezone
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken


class CappedTokenRefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        try:
            incoming = RefreshToken(attrs["refresh"])
        except TokenError as exc:
            raise InvalidToken(str(exc))
        abs_exp = incoming.get("abs_exp")
        if abs_exp and timezone.now().timestamp() >= int(abs_exp):
            raise InvalidToken("Session expired. Please sign in again.")

        data = super().validate(attrs)
        if not abs_exp:
            return data

        abs_exp = int(abs_exp)
        access = AccessToken(data["access"])
        if int(access["exp"]) > abs_exp:
            access["exp"] = abs_exp
            data["access"] = str(access)
        if data.get("refresh"):
            new_refresh = RefreshToken(data["refresh"])
            if int(new_refresh["exp"]) > abs_exp:
                new_refresh["exp"] = abs_exp
                data["refresh"] = str(new_refresh)
        return data
