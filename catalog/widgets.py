from django import forms


class ProviderPriorityWidget(forms.TextInput):
    template_name = "admin/catalog/widgets/provider_priority.html"

    class Media:
        js = ("catalog/admin/provider_priority.js",)

    def __init__(self, choices, attrs=None):
        super().__init__(attrs)
        self.provider_choices = choices

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        selected = dict.fromkeys(code.strip() for code in (value or "").split(","))
        labels = dict(self.provider_choices)
        # Сначала показываем сохранённый порядок, затем остальные доступные источники.
        # Show providers in their saved order first, followed by the remaining sources.
        codes = dict.fromkeys([*selected, *labels])
        context["providers"] = [
            {"code": code, "label": labels[code]}
            for code in codes
            if code in labels
        ]
        context["widget"]["value"] = ",".join(provider["code"] for provider in context["providers"])
        return context
