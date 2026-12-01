from django import template
from simulator.permission_levels import is_owner_root

register = template.Library()


@register.simple_tag
def can_view_crm(user):
    return bool(getattr(user, 'is_active', False) and is_owner_root(user))


@register.filter
def crm_number(value, places=0):
    if value is None:
        return '—'
    return f'{value:,.{int(places)}f}'
