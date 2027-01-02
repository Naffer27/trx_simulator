"""Copy discovery, investor consent and oversight. All amounts are virtual USD."""
import re
from datetime import timedelta
from decimal import Decimal as D
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction, IntegrityError
from django.db.models import Sum
from django.http import Http404
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_GET
from . import engine, quotes, settlement
from ..account_analytics import max_drawdown
from .models import CopySource, CopyBook, CopyLink, CopyLeg, CopyRecord, CopyControl
from ..models import Trade, TOTPDevice
from ..permission_levels import is_owner_root, is_ops_admin
from ..two_factor import require_2fa, staff_require_2fa, totp_session_verified


def number(data, key, low, high, fraction=False):
    raw = data.get(key, "")
    if not re.fullmatch(r"[0-9]{1,15}(?:[.,][0-9]{1,4})?" if fraction else r"[0-9]{1,15}", raw):
        raise ValueError("Revisa los números del formulario.")
    n = D(raw.replace(",", ".")) if fraction else int(raw)
    if not low <= n <= high:
        raise ValueError(f"El valor debe estar entre {low} y {high}.")
    return n


def ident(data, key):
    return number(data, key, 1, 10**15)


def metrics(src, period):
    # Do not publish identities, cash balances, tickets or activity before consent.
    account = engine.demo().filter(pk=src.account, user_id=src.owner).first()
    if not account:
        return None
    start = max(src.since, timezone.now() - timedelta(days=period))
    trades = Trade.objects.filter(account=account, account__account_type="DEMO", closed_at__gte=start,
                                 opened_at__gte=src.since, profit_loss__isnull=False).order_by("closed_at","pk")
    rows = list(trades.values_list("profit_loss","symbol"))
    base = account.initial_balance or D(0)
    pnl = [x[0] for x in rows]
    curve = [D(0)]
    for x in pnl:
        curve.append(curve[-1]+x)
    lo, hi = min(curve), max(curve)
    step = max(1, len(curve)//200)
    indexes = list(range(0,len(curve)-1,step))+[len(curve)-1]
    points = " ".join(f"{i*300/max(1,len(pnl)):.1f},{85-75*float((curve[i]-lo)/(hi-lo)) if hi>lo else 50:.1f}" for i in indexes)
    dd = (max_drawdown(base,pnl)["pct"] or D(0)) if base > 0 else D(0)
    risk = min(10, 1+int(dd/2)) if len(rows)>=10 and base>0 else None
    return dict(source=src, pk=src.pk, alias=src.alias, style=src.style, fee=src.fee, count=len(rows),
                result=engine.cash(curve[-1]*100/base) if base and rows else None,
                dd=engine.cash(dd) if rows and base else None, risk=risk, points=points,
                wins=round(100*sum(x>0 for x in pnl)/len(rows)) if rows else None,
                symbols=sorted(set(x[1] for x in rows)), followers=CopyLink.objects.filter(source=src,active=True).count())


def suggest(cards, profile, limit):
    ceiling = min({"prudente":3, "moderado":6, "dinámico":9}.get(profile,3),10)
    eligible = [c for c in cards if c["risk"] and c["risk"]<=ceiling and D(str(c["dd"]))<limit]
    eligible.sort(key=lambda c:(c["risk"], -c["count"]))
    picks, seen = [], set()
    for c in eligible:
        if not seen.intersection(c["symbols"]):
            seen.update(c["symbols"])
            picks.append(c)
        if len(picks)==3:
            break
    return picks


@transaction.atomic
def investor(user, data):
    act = data.get("action")
    cfg = engine.control()
    uid = user.pk
    if act == "create":
        initial = number(data,"capital",1000,100000)
        book = CopyBook.objects.create(owner=uid, initial=initial,balance=initial,leverage=cfg.leverage,
                                       limit=number(data,"limit",1,50))
        engine.record("Cuenta virtual",book=book.pk,user=uid,detail=f"{initial} USD · {book.limit}%")
        return "Cuenta COPY DEMO creada. Sin conexión a cartera."
    if act == "apply":
        alias = data.get("alias","").strip()
        if not re.fullmatch(r"[\w .-]{3,38}",alias) or data.get("consent")!="yes":
            raise ValueError("Usa un alias público válido y acepta publicar las estadísticas DEMO.")
        # Serialize the displayed split with owner updates, including first use.
        CopyControl.objects.select_for_update().get_or_create(pk=1)
        share = settlement.policy()
        if number({"pct": data.get("money_pct", "0")}, "pct", 0, 100) != share:
            raise ValueError("El reparto ha cambiado. Revisa la comisión antes de publicar.")
        account = get_object_or_404(engine.leaders(user), pk=ident(data,"account"))
        if CopySource.objects.filter(alias__iexact=alias).exists():
            raise ValueError("Elige otro alias.")
        src = CopySource.objects.create(owner=uid,account=account.pk,alias=alias,
            fee=number(data,"fee",0,cfg.fee_cap),style=data.get("style","")[:32])
        settlement.set_policy(uid, share, src.pk)
        engine.record("Solicitud de trader",user=uid,source=src.pk,detail=f"{src.fee}%")
        return "Solicitud registrada para revisión en Dirección."
    if act in ("offer","withdraw"):
        src = get_object_or_404(CopySource.objects.select_for_update(), owner=uid, pk=ident(data,"source"))
        if act=="offer":
            src.fee = number(data,"fee",0,cfg.fee_cap)
        src.version += 1
        src.state = "review" if act=="offer" else "retired"
        src.save()
        CopyLink.objects.filter(source=src).update(active=False)
        engine.record("Cambio de oferta" if act=="offer" else "Baja de trader",source=src.pk,user=uid,
                      detail=f"v{src.version} · {src.fee}%")
        return "Nuevas aperturas en pausa. Las posiciones conservan las condiciones aceptadas."
    book = get_object_or_404(CopyBook.objects.select_for_update(),owner=uid)
    if act=="follow":
        src = get_object_or_404(CopySource.objects.select_for_update(),pk=ident(data,"source"),state="active")
        if data.get("accepted")!="yes":
            raise ValueError("Confirma las condiciones de la estrategia.")
        sizes = {symbol:str(number(data,symbol, D(".0001"), cfg.lot_cap, True))
                 for symbol in engine.SYMBOLS if data.get(symbol,"").strip()}
        engine.terms(src,book,cfg,sizes,ident(data,"version"),number(data,"fee",0,100))
        return "Copia confirmada para nuevas operaciones. Se respetará el lotaje elegido."
    if act=="exit":
        leg = get_object_or_404(CopyLeg.objects.filter(link__book=book,state="open"),pk=ident(data,"leg"))
        leg.closing = True
        leg.save(update_fields=["closing"])
        engine.record("Cerrar a próxima cotización",user=uid,leg=leg)
        return "Cierre pendiente de cotización vigente."
    if act in ("pause","detach","liquidate"):
        link = get_object_or_404(CopyLink.objects.filter(book=book),pk=ident(data,"link"))
        link.active = False
        link.save(update_fields=["active"])
        legs = CopyLeg.objects.filter(link=link,state="open")
        if act=="detach":
            legs.update(detached=True)
        if act=="liquidate":
            legs.update(closing=True)
        label = {"pause":"Pausa de aperturas","detach":"Gestión manual","liquidate":"Cierre solicitado"}[act]
        engine.record(label, user=uid,book=book.pk,source=link.source_id)
        return label
    raise Http404


def pulse(config):
    return bool(config.heartbeat and not config.faults and timedelta(0) <= timezone.now()-config.heartbeat < timedelta(seconds=30))


def overview(book):
    if not book:
        return {}
    legs = list(CopyLeg.objects.filter(link__book=book,state="open").select_related("link__source"))
    prices = engine.marks({leg.symbol for leg in legs}) if legs else {}
    risk = engine.risk(book,legs,prices)
    for leg in legs:
        q = engine.quote(prices,leg.symbol)
        leg.floating = engine.cash(engine.pnl(leg,engine.exit_price(leg,q),leg.remaining)) if q else None
    missing = sorted({leg.symbol for leg in legs if leg.floating is None})
    return dict(missing=missing, links=CopyLink.objects.filter(book=book).select_related("source"),legs=legs,
                equity=engine.cash(risk[0]) if risk else None,margin=engine.cash(risk[1]) if risk else None,
                history=CopyRecord.objects.filter(book=book.pk).order_by("-pk")[:35])


@never_cache
@require_2fa
@require_http_methods(["GET","POST"])
def home(request, pk=None):
    if request.method=="POST":
        try:
            messages.success(request,investor(request.user,request.POST))
        except ValueError as e:
            messages.error(request,str(e))
        except IntegrityError:
            messages.error(request,"La cuenta o estrategia ya está registrada.")
        return redirect("simulator:copy_home")
    user = request.user
    cfg = engine.control()
    book = CopyBook.objects.filter(owner=user.pk).first()
    period = request.GET.get("days","90")
    days = int(period) if period in ("30","90","180","365") else 90
    profile = request.GET.get("profile","moderado")
    if profile not in ("prudente","moderado","dinámico"):
        profile = "moderado"
    cards = []
    sources = CopySource.objects.filter(state="active").order_by("alias")
    for src in (sources.filter(pk=pk) if pk else sources):
        c = metrics(src,days)
        if c:
            cards.append(c)
    if pk and not cards:
        raise Http404
    sample = request.GET.get("example")
    if not pk and sample:
        cards = [c for c in examples() if c["example"]==sample]
        if not cards:
            raise Http404
        pk = -1
    if not pk and not sources.exists():
        cards = list(examples())
    market = request.GET.get("market","")
    if not pk and market in ("Cripto","Forex","Oro","Riesgo bajo","Recientes"):
        sym = {"Cripto":{"BTCUSD","ETHUSD"},"Forex":{"EUR/USD","GBP/USD"},"Oro":{"XAU/USD"}}
        if market=="Riesgo bajo":
            cards = [c for c in cards if c["risk"] and c["risk"]<=3]
        elif market=="Recientes":
            cards.sort(key=lambda c:-c["pk"])
        else:
            cards = [c for c in cards if sym[market].intersection(c["symbols"])]
    own = list(CopySource.objects.filter(owner=user.pk))
    for src in own:
        src.earned, src.broker = settlement.totals(src.pk)
        src.share = settlement.policy(src.pk)
    selected = cards[0] if pk else None
    links = CopyLink.objects.filter(book=book,source_id=pk).first() if pk and book else None
    share = settlement.policy()
    if selected and pk > 0:
        selected["share"] = settlement.policy(pk)
    fields = [(s,(links.sizes.get(s,"") if links else ""),str(engine.get_spec(s).lot_step)) for s in engine.SYMBOLS]
    return render(request,"simulator/copy_trading/home.html",dict(active_section="copy",cfg=cfg,live=pulse(cfg),
        money_pct=share,trader_pct=100-share,book=book,cards=cards,selected=selected,days=90 if sample or not sources.exists() else days,periods=[30,90,180,365],fields=fields,own=own,
        mine=engine.leaders(user).exclude(pk__in=[c.account for c in own]),profile=profile,market=market,
        filters=["Cripto","Forex","Oro","Riesgo bajo","Recientes"], picks=suggest(cards,profile,book.limit if book else 15),
        **overview(book)))


def authority(request):
    u = request.user
    return (u.is_active and u.is_staff and totp_session_verified(request)
            and TOTPDevice.objects.filter(user=u,confirmed=True).exists())


@transaction.atomic
def supervise(user,data):
    if not is_owner_root(user):
        raise PermissionDenied
    cfg, _ = CopyControl.objects.select_for_update().get_or_create(pk=1)
    action = data.get("action")
    if action=="share":
        if number(data,"current",0,100) != settlement.policy():
            raise ValueError("El reparto cambió. Recarga antes de volver a guardar.")
        settlement.set_policy(user.pk, number(data, "money_pct", 0, 100))
    elif action=="prices":
        if not quotes.renew(engine.SYMBOLS, probe=True):
            raise ValueError("No se pudo solicitar la comprobación de precios.")
    elif action=="settings":
        cfg.fee_cap = number(data,"fee",0,100)
        cfg.lot_cap = number(data,"lots",D(".01"),D(100),True)
        cfg.leverage = number(data,"leverage",1,500)
        cfg.enabled = data.get("enabled")=="yes"
        cfg.save()
        if not cfg.enabled:
            CopyLink.objects.filter(active=True).update(active=False)
        engine.record("Límites DEMO",user=user.pk,
                      detail=f"{cfg.enabled} · {cfg.fee_cap}% · {cfg.lot_cap} lotes · 1/{cfg.leverage}")
    elif action in ("approve","suspend"):
        src = get_object_or_404(CopySource.objects.select_for_update(),pk=ident(data,"source"))
        if src.version != ident(data,"version") or src.state=="retired":
            raise ValueError("Solicitud desactualizada.")
        if action=="approve" and (src.fee>cfg.fee_cap or not engine.demo().filter(
                pk=src.account,user_id=src.owner,status="Activo",netting_mode=False).exists()):
            raise ValueError("Cuenta DEMO o tarifa no válida.")
        src.state = "active" if action=="approve" else "suspended"
        src.version += 1
        src.save()
        if action=="suspend":
            CopyLink.objects.filter(source=src).update(active=False)
        engine.record("Aprobada" if action=="approve" else "Suspendida",user=user.pk,source=src.pk,
                      detail=f"v{src.version} · {src.fee}%")
    else:
        raise Http404


@never_cache
@staff_require_2fa
@require_GET
def watch(request, metrics_only=False):
    if not authority(request) or not (is_owner_root(request.user) if metrics_only else
              is_ops_admin(request.user) or request.user.has_perm("simulator.can_view_ops")):
        raise PermissionDenied
    return dashboard(request,"Metrics" if metrics_only else "Ops")


def dashboard(request, mode):
    cfg = engine.control()
    legs = CopyLeg.objects.all()
    total = legs.count()
    rejected = legs.filter(state="skipped").count()
    active = CopyLink.objects.filter(active=True)
    ids = active.values("book_id")
    books = CopyBook.objects.filter(pk__in=ids)
    signed = CopyLink.objects.all().aggregate(gross=Sum("gross"),fees=Sum("fees"))
    trader, broker = settlement.totals()
    share = settlement.policy()
    sources = list(CopySource.objects.order_by("-pk")) if mode == "Admin" else []
    for source in sources:
        source.share = settlement.policy(source.pk)
    current = engine.marks(engine.SYMBOLS)
    now = timezone.now().timestamp()
    quotes_status = [(name, max(0, int(now-current[name].at)) if name in current else None)
                     for name in engine.SYMBOLS]
    queue = list(legs.select_related("link__source").order_by("-pk")[:80])
    for leg in queue:
        leg.delay = max(0,round((leg.received-leg.sent).total_seconds()*1000))
    return render(request,"simulator/copy_trading/desk.html",dict(mode=mode,cfg=cfg,live=pulse(cfg),
        money_pct=share,trader_pct=100-share,trader=trader,broker=broker,quotes_status=quotes_status,
        balanced=trader+broker==(signed["fees"] or 0),
        fast=legs.filter(state="skipped",reason__startswith="Cerrada antes").count(),
        followers=active.select_related("source"), count=books.count(),capital=books.aggregate(v=Sum("balance"))["v"] or 0,
        fees=signed["fees"] or 0,profit=(signed["gross"] or 0)-(signed["fees"] or 0),
        lots=legs.exclude(state="skipped").aggregate(v=Sum("lots"))["v"] or 0,
        rejected=rejected,total=total,ratio=round(100*rejected/total,1) if total else 0,
        pending=legs.filter(state="open", closing=True).count(),stale=legs.filter(state="open", reason__startswith="Sin precio vigente").count(),
        queue=queue,sources=sources,events=CopyRecord.objects.order_by("-pk")[:80]))


class CopyAdmin(admin.ModelAdmin):
    def has_module_permission(self,request):
        return authority(request) and is_owner_root(request.user)

    def has_view_permission(self,request,obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self,request):
        return False

    def has_change_permission(self,request,obj=None):
        return False

    def has_delete_permission(self,request,obj=None):
        return False

    def changelist_view(self,request,extra_context=None):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if request.method=="POST":
            try:
                supervise(request.user,request.POST)
                messages.success(request,"Comprobación solicitada por 45 segundos. Actualiza en unos segundos."
                                 if request.POST.get("action") == "prices" else "Control DEMO actualizado.")
            except ValueError as error:
                messages.error(request,str(error))
            return redirect("admin:simulator_copysource_changelist")
        if request.method!="GET":
            raise PermissionDenied
        return dashboard(request,"Admin")


def examples():
    for name, style, result, dd, score, symbol, wins, points in (
        ("Atlas Capital","Cripto · Swing",18.4,6.2,4,"BTCUSD",61,"0,80 24,62 49,69 62,40 85,55 130,31 156,37 178,16 204,26 242,19 258,22 300,6"),
        ("Nova FX","Forex · Intradía",12.9,4.1,3,"EUR/USD",68,"0,82 22,71 45,78 73,65 89,61 96,67 151,33 184,48 225,25 251,34 277,18 300,9"),
        ("Kairos Gold","Oro · Tendencia",22.7,9.8,6,"XAU/USD",54,"0,77 29,68 53,72 75,36 118,45 153,66 172,32 221,15 239,38 279,10 300,6"),
    ):
        yield dict(alias=name,style=style,fee=20,count=36,result=result,dd=dd,risk=score,
                   symbols=[symbol],points=points,wins=wins,example=name.split()[0].lower())
