"""Representation of the authenticated investor's own Atlas FX rehearsal."""
from zoneinfo import ZoneInfo

from django.http import JsonResponse
from django.utils import timezone


def investor_movement(m, ctx):
    closed = ctx["cutoff"] and m.period == ctx["pool"].next_period
    expired = m.cutoff_at and m.cutoff_at <= ctx["now"]
    zone = ZoneInfo(m.calendar_zone) if m.cutoff_at else timezone.get_current_timezone()
    def stamp(value):
        return timezone.localtime(value, zone).strftime("%d/%m/%Y %H:%M:%S %Z") if value else ""
    if m.cancelled:
        status = "Cancelada"
    elif m.settled:
        status = "Invertido" if m.kind == "aporte" and hasattr(ctx["pool"], "offer") else "Liquidada"
    elif closed:
        status = "En revisión"
    elif m.redemption_quote:
        status = "Precio fijado · pendiente de pago"
    else:
        status = "Pendiente de cierre"
    return {
        "id": m.pk, "period": m.period, "kind": m.kind, "value": str(m.value),
        "rate": str(m.accepted_percent) if m.kind == "aporte" else None,
        "quote": str(m.redemption_quote["net"]) if m.redemption_quote else None,
        "accepted": stamp(m.accepted_at), "cutoff": stamp(m.cutoff_at),
        "status": status, "cancel": status == "Pendiente de cierre" and not expired,
    }


def customer_snapshot(ctx):
    pool = ctx["pool"]
    payload = {
        "fund": pool.name, "account": pool.execution_account, "period": pool.next_period,
        "balance": str(ctx["wallet"].available_balance), "rate": str(ctx["fee_percent"]),
        "can_subscribe": ctx["subscriptions_open"] and not ctx["contributions_frozen"],
        "immediate": ctx["immediate_contribution"], "error": ctx["error"],
        "total_gain_split": ctx["total_gain_split"], "gain_percentages": ctx["gain_percentages"], "public_fee": ctx["fee_version"], "personal_fee": ctx["client_fee"],
        "investor": ctx["wallet"].user.username,
    }
    if ctx["page"] == "inversion":
        receipts = []
        for period, record in ctx["investor_receipts"]:
            item = {key: record[key] for key in ("gross", "opening_peak", "value", "peak", "fee")}
            if "wallet_profit" in record:
                item["wallet_profit"] = record["wallet_profit"]
            item.update(period=period, estimated_net=record.get("estimated_net"),
                        parts=[{k: p[k] for k in ("rate", "base", "fee")} for p in record.get("parts", [])])
            receipts.append(item)
        payload.update(
            last=ctx["last"].number if ctx["last"] else None,
            value=str(ctx["value"]) if ctx["value"] is not None else None, peak=str(ctx["investor_peak"]), units=str(ctx["units"]),
            share=str(ctx["closing_share_percent"]) if ctx["closing_share_percent"] is not None else None,
            unique_peak=ctx["investor_hwm"], recovery=str(ctx["recovery"]) if ctx["recovery"] is not None else None,
            posted=str(ctx["posted_contributions"]) if ctx.get("posted_contributions") else None,
            receipts=receipts, practice=[list(row) for row in ctx["practice_receipts"]],
            movements=[investor_movement(m, ctx) for m in ctx["movements"]],
            entries=list(ctx["entries"].values("note", "amount", "balance_after")),
            receiving=ctx["receiving"], deadline=ctx["receiving_deadline"], period_deadline=ctx["period_deadline"],
            redemption_mode=ctx["redemption_mode"], can_redeem=not ctx["cutoff"] or bool(ctx["receiving_deadline"]),
        )
    elif "review_amount" in ctx:
        payload.update(amount=str(ctx["review_amount"]), remaining=str(ctx["remaining_balance"]),
                       key=str(ctx["key"]))
    return JsonResponse(payload, status=400 if ctx["error"] else 200)
