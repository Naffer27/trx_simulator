"""The normal Wallet's practice denomination is settled by the same ledger as PAMM."""
from decimal import Decimal, InvalidOperation

import requests
from django.core.exceptions import PermissionDenied
from . import pamm_customer_pilot as pilot


def _amount(value):
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal(".01")):
        raise ValueError("Invalid practice balance")
    return amount


def practice_funds(wallet):
    receipt = wallet.practice_deposits.first()
    if receipt is None:
        return None
    portal = None
    logged_in = False
    try:
        profile = pilot.catalog_profile(wallet.user)
        if profile["user"] != receipt.ledger_user:
            raise pilot.Unavailable
        portal = pilot.TrialPortal(profile)
        logged_in = portal.login(existing_only=True)
        if not logged_in:
            raise pilot.Unavailable
        response = portal.request("/pamm/fondos/?vista=wallet", api=True)
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("application/json"):
            raise pilot.Unavailable
        data = response.json()
        if data["investor"] != receipt.ledger_user:
            raise pilot.Unavailable
        reservations = [{"fund": row["fund"], "amount": _amount(row["amount"])} for row in data["reserved"]]
        return {"available": _amount(data["available"]), "reserved": reservations}
    except (requests.RequestException, PermissionDenied, pilot.Unavailable, InvalidOperation, KeyError, TypeError, ValueError):
        return {"unavailable": True}
    finally:
        if portal:
            try:
                if logged_in:
                    portal.request("/salir/", {})
            except (requests.RequestException, pilot.Unavailable):
                pass
            finally:
                portal.http.close()
