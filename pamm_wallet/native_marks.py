"""Use the side of the native account's executable quote, including at its daily cutoff."""
from contextlib import closing
from decimal import Decimal
import sqlite3
import time
from django.conf import settings
from .master_market import MarketUnavailable

def sides(account_id,symbol,as_of):
    at=time.time() if as_of is None else as_of
    db=settings.PAMM_LOCAL_DATABASE_DIR/'ecn-marks.sqlite3'
    try:
        with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=1)) as conn:
            row=conn.execute('select bid,ask from marks where account=? and symbol=? and stamp between ? and ? order by stamp desc limit 1',
                             (account_id,symbol,at-15,at)).fetchone()
    except sqlite3.Error as exc:
        raise MarketUnavailable("Falta la cotización ECN de Massive.") from exc
    if row is None:
        raise MarketUnavailable("Falta la cotización ECN de Massive.")
    return Decimal(row[0]),Decimal(row[1])
