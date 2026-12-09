"""Representation of the authenticated investor's own Atlas FX rehearsal."""
from django.http import JsonResponse


def customer_snapshot(ctx):
    pool = ctx["pool"]
    payload = {
        "fund": pool.name, "account": pool.execution_account, "period": pool.next_period,
        "balance": str(ctx["wallet"].available_balance), "rate": str(ctx["fee_percent"]),
        "can_subscribe": ctx["subscriptions_open"] and not ctx["contributions_frozen"],
        "immediate": ctx["immediate_contribution"], "error": ctx["error"],
        "public_fee": ctx["fee_version"], "personal_fee": ctx["client_fee"],
        "investor": ctx["wallet"].user.username,
    }
    if ctx["page"] == "inversion":
        payload.update(last=ctx["last"].number if ctx["last"] else None,
                       value=str(ctx["value"]), peak=str(ctx["investor_peak"]), units=str(ctx["units"]),
                       share=str(ctx["closing_share_percent"]) if ctx["closing_share_percent"] is not None else None,
                       receipts=[{"period": n, "fee": r["fee"], "value": r["value"], "peak": r["peak"]}
                                 for n,r in ctx["investor_receipts"]],
                       movements=[{"period": m.period, "kind": m.kind, "value": str(m.value),
                                   "status": "Cancelada" if m.cancelled else "Liquidada" if m.settled else "Pendiente de cierre"}
                                  for m in ctx["movements"][:50]])
    elif "review_amount" in ctx:
        payload.update(amount=str(ctx["review_amount"]), remaining=str(ctx["remaining_balance"]),
                       key=str(ctx["key"]))
    return JsonResponse(payload, status=400 if ctx["error"] else 200)
