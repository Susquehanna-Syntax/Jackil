from django.dispatch import Signal

# Emitted after a ticket is first created. kwargs: ticket
ticket_created = Signal()

# Emitted after a public reply/incoming email is posted.
# kwargs: ticket, author, message, kind
ticket_replied = Signal()

# Emitted after a ticket's status changes.
# kwargs: ticket, actor, old_status, new_status, automated (True when a rule
# made the change; actor is then whoever set the rule off)
ticket_status_changed = Signal()

# Emitted after a ticket's priority changes.
# kwargs: ticket, actor, old_priority, new_priority
ticket_priority_changed = Signal()

# Emitted after a ticket moves to another department (or to none).
# kwargs: ticket, actor
ticket_department_changed = Signal()
