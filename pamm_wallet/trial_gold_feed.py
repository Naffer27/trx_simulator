"""Read the sandbox gold replay published to the private trial feed directory."""
import hashlib
import json
from .gold_replay import GoldVenue
from .margin_feed import FEED_DIR, TrialMarginFeed


class TrialGoldVenue(GoldVenue):
    def __init__(self, account, book):
        if book["account"] != account or book["environment"] != "sandbox" or book["schema"] != 1:
            raise ValueError("Cuenta o entorno del proveedor de oro inesperados.")
        self.account, self.cuts = account, book["periods"]


def connect(account):
    name = hashlib.sha256(account.encode()).hexdigest() + "-oro.json"
    try:
        book = json.loads((FEED_DIR / name).read_text())
    except FileNotFoundError:
        return TrialMarginFeed(account)
    return TrialGoldVenue(account, book)
