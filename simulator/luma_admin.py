from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from .luma_controls import LumaPolicy, LumaCase, ceiling


class Restricted(admin.ModelAdmin):
    actions = None
    def has_module_permission(self,request):
        return request.user.is_active and request.user.is_superuser
    def has_change_permission(self,request,obj=None):
        return self.has_module_permission(request)
    has_view_permission = has_change_permission
    def has_delete_permission(self,request,obj=None):
        return False


@admin.register(LumaPolicy)
class PolicyAdmin(Restricted):
    list_display=('__str__','deposit','withdraw','recover','updated')
    readonly_fields=('bounds','since','updated')
    fields=('bounds','deposit','withdraw','recover','since','reason','updated')
    @admin.display(description='Topes del servidor')
    def bounds(self,obj):
        return (f"Depósito hasta {ceiling('deposit')}. Retiro desde 20 hasta {ceiling('withdraw')}. "
                "Se mantienen los permisos del piloto, las restricciones de Luma y la tarifa del 1,5 %. "
                "La recuperación solo incluye nuevas cotizaciones desde su activación.")
    def has_add_permission(self,request):
        return self.has_module_permission(request) and not LumaPolicy.objects.exists()
    def get_changeform_initial_data(self,request):
        return {k:ceiling(k) for k in ('deposit','withdraw')}
    def save_model(self,request,obj,form,change):
        previous=LumaPolicy.objects.select_for_update().filter(pk=1).first()
        if bool(previous)!=change:
            raise PermissionDenied
        obj.full_clean()
        obj.since=((previous.since if previous and previous.recover else timezone.now())
                   if obj.recover else None)
        obj.save(force_insert=not change,force_update=change)


@admin.register(LumaCase)
class CaseAdmin(Restricted):
    list_display=('reference','reason','owner','closed','updated')
    list_filter=('closed',)
    search_fields=('reference','owner')
    readonly_fields=('reference','reason','created','updated','owner')
    fields=('reference','reason','owner','note','closed','created','updated')
    def has_add_permission(self,request):
        return False
    def save_model(self,request,obj,form,change):
        if not change:
            raise PermissionDenied
        obj.owner=request.user.get_username()
        obj.save(update_fields=['owner','note','closed','updated'])
