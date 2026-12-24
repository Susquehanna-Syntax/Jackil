from django import template

from apps.tickets.views import page_link

register = template.Library()

# A pager link that keeps the list's current filters: the querystring for one
# page number of a paginated page object.
register.simple_tag(page_link)
