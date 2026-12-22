"""What a client sees of the CRM: the link in an email, and their own documents."""

from django.urls import path

from . import public

app_name = "quotes"

urlpatterns = [
    path("q/logo.png", public.logo, name="logo"),
    path("q/<str:token>/", public.quote, name="quote"),
    path("q/<str:token>/pdf/", public.quote_file, name="quote_file"),
    path("my/billing/", public.billing, name="billing"),
    path("my/quotes/<int:pk>/", public.my_quote, name="my_quote"),
    path("my/quotes/<int:pk>/pdf/", public.my_quote_file, name="my_quote_file"),
]
