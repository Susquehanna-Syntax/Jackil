from django.urls import path

from apps.licensing import views as licensing_views
from apps.portals import views as portal_views
from apps.saml import views as saml_views
from apps.vigil import views as vigil_views
from config.features import feature_enabled

from . import views

app_name = "console"

urlpatterns = [
    path("", views.settings_home, name="settings_home"),
    path("email/", views.inbox_list, name="inbox_list"),
    path("email/new/", views.inbox_create, name="inbox_create"),
    path("email/<int:pk>/", views.inbox_edit, name="inbox_edit"),
    path("email/<int:pk>/delete/", views.inbox_delete, name="inbox_delete"),
    path("approvers/", views.approver_list, name="approver_list"),
    path("approvers/<int:pk>/", views.approver_set, name="approver_set"),
    path("portals/", portal_views.portal_list, name="portal_list"),
    path("portals/new/", portal_views.portal_create, name="portal_create"),
    path("portals/<int:pk>/", portal_views.portal_edit, name="portal_edit"),
    path("portals/<int:pk>/arrange/", portal_views.portal_arrange, name="portal_arrange"),
    path("portals/<int:pk>/delete/", portal_views.portal_delete, name="portal_delete"),
    path("portals/<int:pk>/publish/", portal_views.portal_publish, name="portal_publish"),
    path("portals/<int:pk>/default/", portal_views.portal_make_default, name="portal_make_default"),
    path("vigil/", vigil_views.vigil_settings, name="vigil_settings"),
    path(
        "vigil/move-devices/",
        vigil_views.vigil_move_devices,
        name="vigil_move_devices",
    ),
    path("edition/", licensing_views.edition_settings, name="edition_settings"),
    path("saml/", saml_views.saml_settings, name="saml_settings"),
]

if feature_enabled("sla"):
    urlpatterns += [
        path("sla/", views.sla_settings, name="sla_settings"),
        path("sla/policies/", views.sla_policy_list, name="sla_policy_list"),
        path("sla/schedules/", views.sla_schedule_list, name="sla_schedule_list"),
        path("sla/schedules/new/", views.sla_schedule_create, name="sla_schedule_create"),
        path(
            "sla/schedules/<int:pk>/",
            views.sla_schedule_edit,
            name="sla_schedule_edit",
        ),
        path(
            "sla/schedules/<int:pk>/delete/",
            views.sla_schedule_delete,
            name="sla_schedule_delete",
        ),
        path("sla/policies/new/", views.sla_policy_create, name="sla_policy_create"),
        path("sla/policies/<int:pk>/", views.sla_policy_edit, name="sla_policy_edit"),
        path("sla/policies/<int:pk>/delete/", views.sla_policy_delete, name="sla_policy_delete"),
        path(
            "sla/policies/<int:pk>/targets/",
            views.sla_settings,
            name="sla_policy_targets",
        ),
    ]

if feature_enabled("automation"):
    urlpatterns += [
        path("automation/", views.automation_home, name="automation_home"),
        path("automation/macros/new/", views.macro_create, name="macro_create"),
        path("automation/macros/<int:pk>/", views.macro_edit, name="macro_edit"),
        path("automation/macros/<int:pk>/delete/", views.macro_delete, name="macro_delete"),
        path("automation/rules/new/", views.rule_create, name="rule_create"),
        path("automation/rules/<int:pk>/", views.rule_edit, name="rule_edit"),
        path("automation/rules/<int:pk>/delete/", views.rule_delete, name="rule_delete"),
        path("automation/groups/new/", views.group_create, name="group_create"),
        path("automation/groups/<int:pk>/", views.group_edit, name="group_edit"),
    ]

if feature_enabled("api"):
    urlpatterns += [
        path("api/", views.api_home, name="api_home"),
        path("api/keys/new/", views.key_create, name="key_create"),
        path("api/keys/<int:pk>/delete/", views.key_delete, name="key_delete"),
        path("api/webhooks/new/", views.webhook_create, name="webhook_create"),
        path("api/webhooks/<int:pk>/", views.webhook_edit, name="webhook_edit"),
        path(
            "api/webhooks/<int:pk>/rotate-secret/",
            views.webhook_rotate_secret,
            name="webhook_rotate_secret",
        ),
        path("api/webhooks/<int:pk>/delete/", views.webhook_delete, name="webhook_delete"),
    ]

if feature_enabled("customfields"):
    urlpatterns += [
        path("forms/", views.field_list, name="field_list"),
        path("forms/fields/new/", views.field_create, name="field_create"),
        path("forms/fields/<int:pk>/", views.field_edit, name="field_edit"),
        path("forms/fields/<int:pk>/delete/", views.field_delete, name="field_delete"),
        path("forms/requests/new/", views.reqform_create, name="reqform_create"),
        path("forms/requests/<int:pk>/", views.reqform_edit, name="reqform_edit"),
        path("forms/requests/<int:pk>/delete/", views.reqform_delete, name="reqform_delete"),
    ]
