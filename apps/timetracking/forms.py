from django import forms

from .models import TimeEntry

INPUT = {"class": "form-input"}


class TimeEntryForm(forms.ModelForm):
    class Meta:
        model = TimeEntry
        fields = ["entry_date", "minutes", "billable", "note"]
        widgets = {
            "entry_date": forms.DateInput(attrs={**INPUT, "type": "date"}),
            "minutes": forms.NumberInput(attrs=INPUT),
            "note": forms.TextInput(attrs=INPUT),
        }
