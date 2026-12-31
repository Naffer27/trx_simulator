"""Synthetic policy and acceptance records, test databases only."""
from datetime import timedelta
from unittest.mock import patch
from .fee_contracts import seal, acknowledge
from .models import FeePolicy, FeeDecision
from .performance import terms


def register(plan, rows, *, rule=None):
    first = plan.first_cut-timedelta(days=plan.interval_days+2)
    with patch("django.utils.timezone.now", return_value=first):
        for r in rows:
            config = rule or terms(r["rate"], r["manager"], basis="member", mode="share",
                                   every=1, mixed="review", own=0)
            policy, _ = FeePolicy.objects.get_or_create(plan=plan, reference=r["contract"],
                defaults=dict(terms=config, digest=seal(plan, r["contract"], config), author=1,
                              staff_revision=1, note="Ejemplo firmado"))
            decision, _ = FeeDecision.objects.get_or_create(policy=policy,
                defaults=dict(accepted=True, reviewer=2, digest=policy.digest))
            acknowledge(decision, lot=r["lot"], member=r["member"], amount=r["capital"],
                        digest=policy.digest, evidence="fixture-"+r["lot"], accepted_at=first)
