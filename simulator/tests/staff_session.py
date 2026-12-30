"""Staff fixtures for Django business tests. Authentication tests use the OTP form."""
from simulator.models import TOTPDevice

from .factories import make_totp_device


def staff_session(client, user, *, verified=True):
    """Start a fresh test session. Never grant a role or modify an existing device."""
    if not (user.is_active and user.is_staff):
        raise ValueError("Expected an active staff fixture")
    if not TOTPDevice.objects.filter(user=user).exists():
        make_totp_device(user)
    if not TOTPDevice.objects.filter(user=user, confirmed=True).exists():
        raise ValueError("Expected a confirmed test device")
    client.logout()
    client.force_login(user)
    if verified:
        confirm_staff_session(client)


def confirm_staff_session(client):
    session = client.session
    session["2fa_verified"] = True
    session.save()
