"""Narrow loopback API for the staff website. All statements and edits belong to the rehearsal."""
import json
import secrets
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from .models import Movement, Period
from .profit_admin import editor
from .services import local_only


def require_key(request, role, filename="staff-web.json"):
    local_only()
    if request.META.get("REMOTE_ADDR") != "127.0.0.1":
        raise PermissionDenied
    try:
        keys = json.loads((settings.PAMM_LOCAL_DATABASE_DIR / filename).read_text())
        expected = keys[role]
    except (OSError, ValueError, KeyError, TypeError):
        raise PermissionDenied from None
    actual = request.headers.get("Authorization", "")
    if not isinstance(expected, str) or len(expected) < 40 or not secrets.compare_digest(
            actual.encode(), ("Bearer " + expected).encode()):
        raise PermissionDenied


def wallet_info(wallet):
    if wallet:
        return {"pk": wallet.pk, "user": {"username": wallet.user.username}}


def account_info(pool):
    if pool:
        return {"pk": pool.pk, "name": pool.name, "execution_account": pool.execution_account,
                "master": wallet_info(pool.master)}


def editor_data(context):
    data = {name: converter(context[name]) for name, converter in
            (("client", wallet_info), ("trader", wallet_info), ("pool", account_info))}
    for name, converter in (("accounts", account_info), ("clients", wallet_info), ("traders", wallet_info)):
        data[name] = [converter(item) for item in context[name]]
    rows = [dict(row, pool=account_info(row["pool"]), wallet=wallet_info(row["wallet"])) for row in context["rows"]]
    for key in ("can_set_total_split", "total_split_active", "total_split_revision", "split_values", "split_error"):
        if key in context:
            data[key] = context[key]
    data.update(rows=rows, preview=next((r for r in rows if r["selected"]), None),
                public_rate=context.get("public_rate"), first_open=context.get("first_open"))
    data["contracts"] = [dict(pk=c.pk, from_period=c.from_period, share_percent=c.share_percent,
                              broker_percent=c.broker_percent, reference=c.reference) for c in context.get("contracts", ())]
    data["history"] = [dict(recorded_at=h.recorded_at, author={"username": h.author.username}, percent=h.percent)
                       for h in context.get("history", ())]
    data["forms"] = {}
    for name in ("rate_form", "client_form", "contract_form"):
        if name in context:
            form = context[name]
            data["forms"][name] = {"initial": form.initial, "errors": form.errors.get_json_data()}
    return data


@csrf_exempt
@require_http_methods(["GET", "POST"])
def contracts(request):
    require_key(request, "contracts")
    author = None
    if request.method == "POST":
        # Stable audit identity in the fictional ledger. It cannot sign in.
        author, _ = get_user_model().objects.get_or_create(username="web-ADMIN2",
                defaults={"is_active": False, "password": "!"})
        if author.is_active or author.has_usable_password():
            raise PermissionDenied
    result = editor(request, author, lambda ctx: JsonResponse(editor_data(ctx),
                    status=400 if request.method == "POST" else 200))
    if result.status_code == 302:
        query = dict(parse_qsl(urlsplit(result.url).query))
        return JsonResponse({"selection": {k: v for k, v in query.items() if k in ("trader", "cuenta", "cliente")}})
    return result


def trial_redemption_trace():
    """Combine observed margin rejections with the actual request, draft and wallet posting."""
    trace_path = settings.PAMM_LOCAL_DATABASE_DIR / "traza-rescate-ops.json"
    try:
        trace = json.loads(trace_path.read_text())
    except FileNotFoundError:
        return None
    req = Movement.objects.select_related("pool", "entry").filter(
        pk=trace["movement"], pool__execution_account=trace["account"], period=trace["period"],
        kind="rescate", cancelled=False).first()
    if not req:
        return None
    stages = [dict(label="Bloqueado por margen", free=step["free"], gap=step["gap"],
                   pending=step["pending"], paid=step["paid"], at=step["observed"])
              for step in trace["stages"] if step["blocked"]]
    draft = Period.objects.filter(pool=req.pool, number=req.period, withdrawn_at__isnull=True).first()
    if draft and str(req.pk) in draft.statement.get("payouts", {}):
        amount = Decimal(draft.statement["payouts"][str(req.pk)])
        stages.append(dict(label="Primera firma", free=draft.free_cash, gap=0, pending=amount,
                           paid=0, at=draft.prepared_at.isoformat()))
        if (draft.approved_at and req.settled and req.entry_id and req.entry.wallet_id == req.wallet_id
                and req.entry.amount == amount):
            stages.append(dict(label="Abonado con la segunda firma", free=draft.free_cash,
                               gap=0, pending=0, paid=req.entry.amount, at=draft.approved_at.isoformat()))
    return dict(pool=req.pool.name, period=req.period, stages=stages)


@require_GET
def distributions(request):
    require_key(request, "reports")
    from django.core.paginator import Paginator
    signed = Period.objects.filter(approved_at__isnull=False, withdrawn_at__isnull=True).select_related("pool")
    page = Paginator(signed.order_by("-approved_at", "-pk"), 50).get_page(request.GET.get("pagina"))
    rows = []
    for period in page:
        report = period.statement
        rows.append(dict(account=period.pool.execution_account, pool=period.pool.name, period=period.number,
                         signed=period.approved_at, fee=report["fee"], trader=report.get("master_fee", report["fee"]),
                         broker=report.get("broker_fee", "0.00"), share=report.get("master_share", "100"),
                         client_gain=Decimal(report["gross"])-Decimal(report["opening"])-Decimal(report["fee"]),
                         direct=report.get("total_gain_split"), contract=report.get("contract")))
    data = {"rows": rows, "page": page.number, "pages": page.paginator.num_pages}
    if request.GET.get("liquidez") == "1":
        data["liquidez"] = trial_redemption_trace()
    return JsonResponse(data)
