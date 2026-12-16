"""What the ID token and userinfo say about a person: their email, their
employee id, and whether they are an admin of the app asking (`admin`,
from their AppRole for that client; False with none). Nothing else leaves
this system through sign-in."""

import logging

from oauth2_provider.exceptions import InvalidIDTokenError
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.views import RPInitiatedLogoutView

from .models import AppRole

log = logging.getLogger(__name__)


class Validator(OAuth2Validator):
    oidc_claim_scope = None  # every claim below is returned for the openid scope

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        """A refresh token outlives the ten-minute access and ID tokens, so a
        login made inactive (by an HR admin, or by hr_nightly for a leaver)
        must stop it working, as it stops every other way in."""
        if not super().validate_refresh_token(refresh_token, client, request, *args, **kwargs):
            return False
        return bool(request.user and request.user.is_active)

    def get_additional_claims(self, request):
        # request.client is the Application the token is for: set by client
        # authentication at the token endpoint (the ID token), and from the
        # access token's application at the userinfo endpoint.
        user = request.user
        employee = getattr(user, "employee", None)
        admin = AppRole.objects.filter(user=user, application=request.client, is_admin=True).exists()
        return {"email": user.email, "employee_id": employee.pk if employee else None, "admin": admin}


class LogoutView(RPInitiatedLogoutView):
    """Sign-out asked for by an app (/o/logout/), where an ID token that no
    longer counts is not an error.

    A sign-out here revokes every token the person holds, for every app. So
    someone signed in to two apps who signs out of one leaves the other
    holding an ID token that is gone; when that app signs out in turn, its
    id_token_hint names nothing, and django-oauth-toolkit answers with an
    error page ("The ID Token is expired, revoked, malformed, or otherwise
    invalid"), leaving the person stranded on this site.

    Such a hint is treated here as no hint at all, which the library and the
    OIDC specification already provide for: the client and the address to
    return to are checked exactly as before, a person still signed in here
    is asked before their session ends, and one who is not goes straight
    back to the app. Nothing is taken on trust from the token."""

    def validate_logout_request_user(self, id_token_hint, client_id):
        try:
            return super().validate_logout_request_user(id_token_hint, client_id)
        except InvalidIDTokenError:
            log.info("sign-out with an ID token that no longer counts; treated as no hint")
            return None
