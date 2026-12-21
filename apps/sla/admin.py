from django.contrib import admin

from .models import BusinessSchedule, SLAPolicy, SLATarget

admin.site.register(BusinessSchedule)
admin.site.register(SLAPolicy)
admin.site.register(SLATarget)
