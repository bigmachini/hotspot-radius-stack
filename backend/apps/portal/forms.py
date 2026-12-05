from django import forms

from apps.customers.phone import normalize_msisdn
from apps.plans.models import Plan


class BuyForm(forms.Form):
    plan = forms.ModelChoiceField(queryset=Plan.objects.filter(is_active=True), widget=forms.RadioSelect,
                                  empty_label=None)
    phone = forms.CharField(max_length=16, label="M-Pesa number",
                            widget=forms.TextInput(attrs={"inputmode": "tel", "placeholder": "07XX XXX XXX"}))

    def clean_phone(self):
        msisdn = normalize_msisdn(self.cleaned_data["phone"])
        if not msisdn:
            raise forms.ValidationError("Enter a Safaricom number like 0712 345 678")
        return msisdn


class ReloginForm(forms.Form):
    phone = forms.CharField(max_length=16, label="Phone number")
    pin = forms.CharField(max_length=6, label="PIN from your SMS")

    def clean_phone(self):
        msisdn = normalize_msisdn(self.cleaned_data["phone"])
        if not msisdn:
            raise forms.ValidationError("Enter a valid phone number")
        return msisdn
