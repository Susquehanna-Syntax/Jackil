"""What a client sees of the CRM: the link in an email, and their own documents."""

from django.urls import path

from . import public

app_name = "quotes"

urlpatterns = [
    path("q/logo.png", public.logo, name="logo"),
    path("q/invoice/<str:token>/", public.invoice, name="invoice"),
    path("q/invoice/<str:token>/pdf/", public.invoice_file, name="invoice_file"),
    path("q/invoice/<str:token>/pay/", public.pay, name="invoice_pay"),
    path("crm/stripe/webhook/", public.stripe_webhook, name="stripe_webhook"),
    path("q/<str:token>/", public.quote, name="quote"),
    path("q/<str:token>/pdf/", public.quote_file, name="quote_file"),
    path("my/billing/", public.billing, name="billing"),
    path("my/invoices/<int:pk>/pdf/", public.my_invoice_file, name="my_invoice_file"),
    path("my/invoices/<int:pk>/pay/", public.my_invoice_pay, name="my_invoice_pay"),
    path("my/quotes/<int:pk>/", public.my_quote, name="my_quote"),
    path("my/quotes/<int:pk>/pdf/", public.my_quote_file, name="my_quote_file"),
]
