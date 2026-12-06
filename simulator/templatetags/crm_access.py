from django import template
from simulator.permission_levels import is_ops_admin, is_owner_root

register = template.Library()


@register.simple_tag
def can_view_crm(user):
    return bool(getattr(user, 'is_active', False) and is_owner_root(user))


@register.simple_tag
def can_view_support_admin(user):
    # Solo Owner y Ops admin ven el enlace al panel de soporte interno (/staff/support/).
    # is_staff primero: evita consultas a la BD para clientes normales en cada pagina.
    return bool(getattr(user, 'is_active', False) and getattr(user, 'is_staff', False) and is_ops_admin(user))


@register.filter
def crm_number(value, places=0):
    if value is None:
        return '—'
    return f'{value:,.{int(places)}f}'
