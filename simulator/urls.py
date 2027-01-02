# simulator/urls.py
from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy
from .chart_accounts import chart_accounts
from .crm_views import crm_metrics_view
from . import statements, owner_finance, partner_center
from .ops_account_view import ops_account_detail_view
from .trader_analysis_view import trader_analysis_view
from . import pamm_customer_pilot
from . import pamm_staff_portal
from . import pamm_catalog_web
from . import investor_review_views, pamm_demo_views, pamm_owner_trials
from .market_session_stats import market_session_stats
from .login_2fa import login_2fa_view
from .charts_login import login_dispatch  # CHARTS-LOGIN DIC-2026
from . import session_security, passkey_login
from .trading_lock import require_trading_unlock, trading_unlock_view  # TRADING-LOCK NOV-2026 (Owner)
from .auth_password_views import (
    AuditedPasswordChangeView,
    AuditedPasswordResetConfirmView,
    AuditedPasswordResetView,
)
from .secure_media import (
    secure_broker_document_view,
    secure_kyc_media_view,
    secure_treasury_evidence_view,
)
from .support_panel_views import (
    support_panel_queue_view,
    support_panel_ticket_detail_view,
    support_panel_reply_view,
    support_panel_note_view,
    support_panel_assign_view,
    support_panel_status_view,
    support_panel_escalate_view,
)
from .views import (
    login_view,
    logout_view,
    register_view,
    trading_dashboard,
    trading_dashboard_v2,
    api_orden,
    landing_view,
    home_view,
    switch_account_view,
    history_view,
    deposit_view,
    deposit_callback,
    deposit_status_view,
    deposit_status_json,
    deposit_history_view,
    wallet_balance_json,
    np_diagnostics_view,
    np_supported_currencies_view,
    health_check,
    health_detail_view,
    metrics_view,
    broker_monitoring_view,
    snapshots_view,
    # Withdrawals
    withdraw_view,
    withdraw_otp_verify_view,
    withdraw_history_view,
    withdraw_payout_callback,
    withdrawal_wallets_view,
    withdrawal_wallet_register_view,
    withdrawal_wallet_otp_verify_view,
    # Capital flow
    accounts_view,
    create_account_view,
    fund_account_view,
    withdraw_account_view,
    transfer_funds_view,
    # Staff operational panel
    ops_panel_view,
    # 2FA
    totp_setup_view,
    totp_verify_view,
    totp_disable_view,
    # Email verification
    verify_email_view,
    resend_verification_view,
    # Legal acceptance
    accept_terms_view,
    # Broker ecosystem modules
    calendar_view,
    associates_view,
    associates_clients_view,
    associates_program_view,
    owner_broker_adjustment_view,
    owner_broker_adjustment_confirm_view,
    referral_click_view,
    bonuses_view,
    documents_view,
    experts_view,
    # Challenge purchase
    challenge_catalog_view,
    challenge_purchase_view,
    challenge_wallet_purchase_view,
    # External webhook + status API
    external_challenge_activate,
    challenge_status_view,
    # Account catalog
    account_open_view,
    # KYC
    kyc_view,
    # Profile
    profile_view,
    # Support
    support_view,
    support_ticket_detail_view,
    support_ticket_reply_view,
    support_ticket_close_view,
    support_ticket_reopen_view,
    support_widget_view,
    support_widget_ticket_view,
    support_widget_conversations_view,
    support_widget_reply_view,
    support_widget_close_view,
    support_widget_new_view,
    support_widget_knowledge_view,
    support_widget_knowledge_answer_view,
    # Funded payout (H.1)
    funded_payout_request_view,
)

app_name = 'simulator'

from .observer_quotes import observer_quotes

from . import pamm_account_detail, pamm_offer_web
from pamm_config import distribution_views
from . import copy_views

from .geography import declaration as geography_declaration

urlpatterns = [
    path("kyc/residencia-declarada/", geography_declaration, name="geo_declaration"),
    path("home/copy/", copy_views.home, name="copy_home"),
    path("home/copy/<int:pk>/", copy_views.home, name="copy_profile"),
    path("staff/ops/copy/", copy_views.watch, name="copy_ops"),
    path("staff/metrics/copy/", copy_views.watch, {"metrics_only": True}, name="copy_metrics"),
    path("home/pamm/comprobantes/", distribution_views.receipts, name="pamm_receipts"),
    path("home/mi-pamm/", pamm_account_detail.owner, name="pamm_manager_dashboard"),
    path("home/mi-pamm/<int:pk>/", pamm_account_detail.owner),
    path("pamm/adelanto/fondos/<int:pk>/detalle/", pamm_account_detail.owner, name="pamm_account_detail"),
    path("home/pamm/accesos/", pamm_offer_web.home_charts, name="pamm_home_charts"),
    path("pamm/adelanto/oferta/<uuid:ref>/mb-charts/", pamm_offer_web.charts, name="pamm_offer_charts"),
    path("pamm/adelanto/oferta/<uuid:ref>/mb-charts/datos/", pamm_offer_web.charts, {"data": True}, name="pamm_offer_chart_data"),
    path("pamm/adelanto/mb-charts/grafico.js", pamm_offer_web.charts_asset, {"asset": "library"}, name="pamm_chart_library"),
    path("pamm/adelanto/mb-charts/terminal.js", pamm_offer_web.charts_asset, {"asset": "adapter"}, name="pamm_chart_adapter"),
    path("pamm/adelanto/oferta/<uuid:key>/", pamm_offer_web.invite, name="pamm_offer_invite"),
    path("pamm/adelanto/", pamm_demo_views.preview, name="pamm_adelanto"),
    path("pamm/adelanto/fondos/", pamm_catalog_web.catalog, name="pamm_fondos_catalogo"),
    path("pamm/adelanto/fondos/<int:manager_id>/clientes/", pamm_catalog_web.catalog, name="pamm_fondo_clientes"),
    path("pamm/adelanto/fondos/crear/", pamm_offer_web.edit, name="pamm_fondo_crear"),
    path("pamm/adelanto/fondos/<int:pool_id>/", pamm_customer_pilot.investment, name="pamm_fondo_inversion"),
    path("pamm/adelanto/inversion/atlas/", pamm_customer_pilot.investment, name="pamm_cliente_piloto"),
    path("pamm/adelanto/inversion/", pamm_demo_views.preview, {"page": "inversion"}, name="pamm_adelanto_inversion"),
    path("pamm/adelanto/master/", pamm_demo_views.preview, {"page": "master"}, name="pamm_adelanto_master"),
    path("pamm/adelanto/ops/", pamm_demo_views.preview, {"page": "ops"}, name="pamm_adelanto_ops_legacy"),
    path("staff/ops/pamm/ensayos/", pamm_owner_trials.owner_trials, name="pamm_ensayos_titular"),
    path("staff/ops/pamm/reparto/", pamm_staff_portal.reports, name="pamm_reparto_cierres"),
    path("staff/ops/pamm/adelanto/", pamm_demo_views.preview, {"page": "ops"}, name="pamm_adelanto_ops"),
    path("pamm/", pamm_demo_views.customer_screen, {"page": "explorar"}, name="pamm_explorar"),
    path("pamm/inversion/", pamm_demo_views.customer_screen, {"page": "inversion"}, name="pamm_inversion"),
    path("pamm/master/", pamm_demo_views.customer_screen, {"page": "master"}, name="pamm_master"),
    path("staff/ops/pamm/", pamm_demo_views.ops_screen, name="pamm_ops"),
    path("api/observer-quotes/", observer_quotes, name="observer_quotes"),
    # Landing pública
    path("", landing_view, name="landing"),

    path("session/activity/", session_security.activity, name="session_activity"),
    path("session/lock/", session_security.lock, name="session_lock"),
    path("profile/passkeys/", passkey_login.manage, name="passkeys"),
    path("passkeys/options/", passkey_login.options, name="passkey_options"),
    path("passkeys/verify/", passkey_login.verify, name="passkey_verify"),
    path("passkeys/revoke/", passkey_login.revoke, name="passkey_revoke"),
    # Autenticación
    path("register/", register_view, name="register"),
    path("login/", login_dispatch, name="login"),
    path("login/2fa/", login_2fa_view, name="login_2fa"),
    path("logout/", logout_view, name="logout"),

    # Home dashboard (after login)
    path("home/", home_view, name="home"),

    # ── My Accounts (capital flow) ──────────────────────────────
    path("accounts/",                               accounts_view,          name="accounts"),
    path("accounts/open/",                          account_open_view,      name="account_open"),
    path("accounts/create/",                        create_account_view,    name="create_account"),
    path("accounts/<int:account_id>/fund/",         fund_account_view,      name="fund_account"),
    path("accounts/<int:account_id>/withdraw/",     withdraw_account_view,  name="withdraw_account"),

    # ── Dashboard ───────────────────────────────────────────────
    # TRADING-LOCK NOV-2026 (autorizado por el Owner) — el panel de trading
    # pide Authy aparte. Apagado salvo TRADING_2FA_REQUIRED=true; las vistas
    # no cambian, solo se envuelven aquí.
    path("dashboard/<int:account_id>/", require_trading_unlock(trading_dashboard), name="dashboard_account"),
    path("dashboard/",                  require_trading_unlock(trading_dashboard), name="dashboard"),
    path("dashboard/alt/",              require_trading_unlock(trading_dashboard), name="dashboard_alt"),
    # DESKTOP-V2 (vista previa) — ruta nueva; /dashboard/ sigue igual
    path("dashboard/v2/cuentas/", chart_accounts, name="chart_accounts"),
    path("dashboard/v2/",                    require_trading_unlock(trading_dashboard_v2), name="dashboard_v2"),
    path("dashboard/v2/<int:account_id>/",   require_trading_unlock(trading_dashboard_v2), name="dashboard_v2_account"),
    path("trading/unlock/",                  trading_unlock_view, name="trading_unlock"),

    # Account switcher (legacy — session-based)
    path("accounts/transfer/",                      transfer_funds_view,    name="transfer_funds"),
    path("accounts/switch/<int:account_id>/", switch_account_view, name="switch_account"),

    # History
    path("history/statement/", statements.download, name="customer_statement"),
    path("associates/statement/", statements.download, {"affiliate": True}, name="ib_statement"),
    path("history/", history_view, name="history"),
    path("analysis/", trader_analysis_view, name="trader_analysis"),

    # Retiros crypto
    path("withdraw/",                 withdraw_view,                       name="withdraw"),
    path("withdraw/otp/",             withdraw_otp_verify_view,            name="withdraw_otp_verify"),
    path("withdraw/callback/",        withdraw_payout_callback,            name="withdraw_payout_callback"),
    path("withdraw/history/",         withdraw_history_view,               name="withdraw_history"),
    path("withdraw/wallets/",         withdrawal_wallets_view,             name="withdraw_wallets"),
    path("withdraw/wallets/register/", withdrawal_wallet_register_view,    name="withdraw_wallet_register"),
    path("withdraw/wallets/otp/",     withdrawal_wallet_otp_verify_view,   name="withdraw_wallet_otp_verify"),

    # Depósitos
    path("deposit/",                              deposit_view,         name="deposit"),
    path("deposit/callback/",                     deposit_callback,     name="deposit_callback"),
    path("deposit/<int:deposit_id>/",             deposit_status_view,  name="deposit_status"),
    path("deposit/<int:deposit_id>/status.json",  deposit_status_json,  name="deposit_status_json"),
    path("deposit/history/",                      deposit_history_view, name="deposit_history"),

    # API
    path("api/market-session-stats/", market_session_stats, name="market_session_stats"),
    path("api/orden/",                    api_orden,                    name="api_orden"),
    path("api/wallet-balance/",           wallet_balance_json,          name="wallet_balance"),
    path("api/np-check/",                 np_diagnostics_view,          name="np_check"),
    path("api/np-supported-currencies/",  np_supported_currencies_view, name="np_supported_currencies"),
    path("api/health/",                   health_check,                 name="health_check"),
    path("api/health/detail/",            health_detail_view,           name="health_detail"),
    path("api/metrics/",                  metrics_view,                 name="metrics"),
    path("api/broker/monitoring/",        broker_monitoring_view,       name="broker_monitoring"),
    path("api/broker/snapshots/",         snapshots_view,               name="broker_snapshots"),

    # ── Staff Operational Panel ──────────────────────────────────────────────
    path("staff/ops/", ops_panel_view, name="ops_panel"),
    path("staff/ops/account/<int:account_id>/", ops_account_detail_view, name="ops_account_detail"),
    path("staff/metrics/", crm_metrics_view, name="crm_metrics"),
    path("review/", investor_review_views.review_dashboard, name="investor_review"),
    path("review/login/", investor_review_views.review_login, name="investor_review_login"),
    path("review/verify/", investor_review_views.review_verify, name="investor_review_verify"),
    path("review/confidentiality/", investor_review_views.review_notice, name="investor_review_notice"),
    path("review/logout/", investor_review_views.review_logout, name="investor_review_logout"),
    path("staff/review-preview/", investor_review_views.owner_review_preview, name="investor_review_preview"),

    path("review/crm/", investor_review_views.full_review_page, {"page": "crm"}, name="review_crm"),
    path("staff/review-preview/crm/", investor_review_views.full_review_page, {"page": "crm", "owner_preview": True}, name="review_crm_preview"),
    path("review/ops/", investor_review_views.full_review_page, {"page": "ops"}, name="review_ops"),
    path("staff/review-preview/ops/", investor_review_views.full_review_page, {"page": "ops", "owner_preview": True}, name="review_ops_preview"),
    path("review/metrics/", investor_review_views.full_review_page, {"page": "metrics"}, name="review_metrics"),
    path("staff/review-preview/metrics/", investor_review_views.full_review_page, {"page": "metrics", "owner_preview": True}, name="review_metrics_preview"),

    # ── CUSTOMER-SUPPORT-01B — dedicated Support Panel, outside /admin/ ──────
    path("staff/support/", support_panel_queue_view, name="support_panel_queue"),
    path("staff/support/tickets/<int:pk>/", support_panel_ticket_detail_view,
         name="support_panel_ticket_detail"),
    path("staff/support/tickets/<int:pk>/reply/", support_panel_reply_view,
         name="support_panel_reply"),
    path("staff/support/tickets/<int:pk>/note/", support_panel_note_view,
         name="support_panel_note"),
    path("staff/support/tickets/<int:pk>/assign/", support_panel_assign_view,
         name="support_panel_assign"),
    path("staff/support/tickets/<int:pk>/status/", support_panel_status_view,
         name="support_panel_status"),
    path("staff/support/tickets/<int:pk>/escalate/", support_panel_escalate_view,
         name="support_panel_escalate"),

    # ── 2FA ─────────────────────────────────────────────────────────────────
    path("account/2fa/setup/",   totp_setup_view,   name="totp_setup"),
    path("account/2fa/verify/",  totp_verify_view,  name="totp_verify"),
    path("account/2fa/disable/", totp_disable_view, name="totp_disable"),

    # ── Email verification ───────────────────────────────────────────────────
    path("verify-email/<str:token>/", verify_email_view,       name="verify_email"),
    path("resend-verification/",      resend_verification_view, name="resend_verification"),

    # ── Legal acceptance ─────────────────────────────────────────────────────
    path("legal/accept/", accept_terms_view, name="accept_terms"),

    # ── Broker Ecosystem Modules ─────────────────────────────────────────────
    path("calendar/",             calendar_view,       name="calendar"),
    path("associates/",           associates_view,         name="associates"),
    path("associates/clients/",   associates_clients_view, name="associates_clients"),
    path("associates/program/",   associates_program_view, name="associates_program"),

    # ── BROKER-ECONOMICS-02C — Owner Control Plane (Owner Root only) ────────
    path("owner/socios/historial/", partner_center.access_history, name="partner_history"),
    path("owner/socios/roles/", partner_center.role_settings, name="partner_roles"),
    path("owner/socios/", partner_center.manage, name="partner_access"),
    path("staff/socios/", partner_center.dashboard, name="partner_dashboard"),
    path("owner/finanzas/", owner_finance.dashboard, name="owner_finance"),
    path("owner/broker-adjustment/",         owner_broker_adjustment_view,         name="owner_broker_adjustment"),
    path("owner/broker-adjustment/confirm/", owner_broker_adjustment_confirm_view, name="owner_broker_adjustment_confirm"),

    path("ref/<str:code>/",       referral_click_view, name="referral_click"),
    path("bonuses/",              bonuses_view,        name="bonuses"),
    path("documents/",            documents_view,      name="documents"),
    path("experts/",              experts_view,        name="experts"),
    path("kyc/",                  kyc_view,            name="kyc"),
    path("profile/",              profile_view,        name="profile"),
    path("support/",              support_view,        name="support"),
    path("support/tickets/<int:pk>/",         support_ticket_detail_view, name="support_ticket_detail"),
    path("support/tickets/<int:pk>/reply/",   support_ticket_reply_view,  name="support_ticket_reply"),
    path("support/tickets/<int:pk>/close/",   support_ticket_close_view,  name="support_ticket_close"),
    path("support/tickets/<int:pk>/reopen/",  support_ticket_reopen_view, name="support_ticket_reopen"),

    # ── CUSTOMER-SUPPORT-01C.1 — floating chat widget fragments ──────────────
    path("support/widget/",                        support_widget_view,        name="support_widget"),
    path("support/widget/conversations/",           support_widget_conversations_view, name="support_widget_conversations"),
    path("support/widget/ticket/<int:pk>/",         support_widget_ticket_view, name="support_widget_ticket"),
    path("support/widget/ticket/<int:pk>/reply/",   support_widget_reply_view,  name="support_widget_reply"),
    path("support/widget/ticket/<int:pk>/close/",   support_widget_close_view,  name="support_widget_close"),
    path("support/widget/new/",                     support_widget_new_view,    name="support_widget_new"),

    # ── CUSTOMER-SUPPORT-01D — deterministic Knowledge Base fragments ────────
    path("support/widget/knowledge/<str:category>/",
         support_widget_knowledge_view, name="support_widget_knowledge"),
    path("support/widget/knowledge/answer/<str:intent>/",
         support_widget_knowledge_answer_view, name="support_widget_knowledge_answer"),

    # ── Secure media serving (O.5e-1) ────────────────────────────────────────
    # Authorized-only file streaming. No route under MEDIA_URL is registered
    # here or anywhere else — see secure_media.py for the authorization
    # matrix. None of these accept a filesystem path from the caller: the
    # int pks resolve a DB row, and <str:field> is checked against a fixed
    # allowlist inside the view.
    path("secure-media/kyc/<int:kyc_id>/<str:field>/", secure_kyc_media_view,
         name="secure_kyc_media"),
    path("secure-media/treasury-evidence/<int:pk>/", secure_treasury_evidence_view,
         name="secure_treasury_evidence"),
    path("secure-media/broker-document/<int:doc_id>/", secure_broker_document_view,
         name="secure_broker_document"),

    # ── Funded payout (H.1) ──────────────────────────────────────────────────
    path("funded/payout/request/", funded_payout_request_view, name="funded_payout_request"),

    # ── Challenge Purchase ────────────────────────────────────────────────────
    path("challenges/",                            challenge_catalog_view,         name="challenge_catalog"),
    path("challenges/<int:product_id>/buy/",       challenge_purchase_view,        name="challenge_purchase"),
    path("challenges/<int:product_id>/wallet-buy/", challenge_wallet_purchase_view, name="challenge_wallet_purchase"),

    # ── External Challenge Activation Webhook ────────────────────────────────
    path("api/internal/challenge/activate/",  external_challenge_activate, name="external_challenge_activate"),

    # ── Internal Challenge Status API (Phase 5G) ──────────────────────────────
    path("api/internal/challenge/status/<str:external_event_id>/", challenge_status_view, name="challenge_status"),

    # ── Password Change (authenticated users) ───────────────────────────────
    # AUDIT-04b — AuditedPasswordChangeView (simulator/auth_password_views.py)
    path("password-change/", AuditedPasswordChangeView.as_view(
        template_name="simulator/password_change_form.html",
        success_url=reverse_lazy("simulator:password_change_done"),
    ), name="password_change"),
    path("password-change/done/", auth_views.PasswordChangeDoneView.as_view(
        template_name="simulator/password_change_done.html",
    ), name="password_change_done"),

    # ── Password Reset ───────────────────────────────────────────────────────
    # AUDIT-04b — Audited* views (simulator/auth_password_views.py). Only
    # the request and confirm steps are audited; the two pure-display
    # "done"/"complete" views below have no logic to observe and stay
    # on Django's stock views.
    path("password-reset/", AuditedPasswordResetView.as_view(
        template_name="simulator/password_reset_form.html",
        email_template_name="simulator/password_reset_email.html",
        subject_template_name="simulator/password_reset_subject.txt",
        success_url=reverse_lazy("simulator:password_reset_done"),
    ), name="password_reset"),
    path("password-reset/done/", auth_views.PasswordResetDoneView.as_view(
        template_name="simulator/password_reset_done.html",
    ), name="password_reset_done"),
    path("password-reset/confirm/<uidb64>/<token>/", AuditedPasswordResetConfirmView.as_view(
        template_name="simulator/password_reset_confirm.html",
        success_url=reverse_lazy("simulator:password_reset_complete"),
    ), name="password_reset_confirm"),
    path("password-reset/complete/", auth_views.PasswordResetCompleteView.as_view(
        template_name="simulator/password_reset_complete.html",
    ), name="password_reset_complete"),
]

# Independent routes; existing deposit/withdrawal paths are unchanged.
from . import luma_views
urlpatterns += [
    path('payments/luma/', luma_views.checkout, name='luma_checkout'),
    path('payments/luma/<uuid:quote_id>/', luma_views.checkout, name='luma_quote'),
    path('payments/luma/notification/', luma_views.callback, name='luma_callback'),
]
