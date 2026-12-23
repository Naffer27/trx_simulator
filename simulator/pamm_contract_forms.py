from django import forms


class RateForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    percent = forms.DecimalField(min_value=0, max_value=100, max_digits=5, decimal_places=2,
                                 label="Porcentaje", widget=forms.NumberInput(attrs={"step": ".01"}))


class ContractForm(RateForm):
    reference = forms.CharField(max_length=120, label="Referencia del acuerdo interno")


class ClientRateForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    percent = forms.DecimalField(label="Tarifa particular (%)", required=False, min_value=0,
                                 max_value=100, max_digits=5, decimal_places=2,
                                 help_text="Deja el campo vacío para usar la tarifa general en los nuevos aportes.")


class TraderShareForm(ContractForm):
    from_period = forms.IntegerField(label="Desde el período", min_value=1)
