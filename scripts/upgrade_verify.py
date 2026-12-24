#!/usr/bin/env python
"""Check that people's data survives an upgrade (issue #22).

    upgrade_verify.py snapshot FILE   in the old release, before migrating
    upgrade_verify.py verify FILE     in the new one, after migrating

Run it from the root of the release it should look at.
"""

import json
import os
import sys
from pathlib import Path


def snapshot():
    """What must be the same before and after. Only fields every release has."""
    from django.contrib.auth import get_user_model

    from apps.tickets.models import Ticket, TicketMessage

    return {
        "users": list(get_user_model().objects.order_by("pk").values_list("username", "email")),
        "tickets": list(Ticket.objects.order_by("pk").values_list("pk", "title", "status")),
        "messages": list(TicketMessage.objects.order_by("pk").values_list("pk", "ticket_id")),
    }


def differences(before, after):
    """One line for each kind of data that changed. JSON makes lists of tuples."""
    after = json.loads(json.dumps(after))
    return [
        f"{name}: {len(rows)} before, {len(after[name])} after, or their contents changed"
        for name, rows in before.items()
        if rows != after[name]
    ]


def broken_pages():
    """The pages an administrator cannot open after the upgrade."""
    from django.contrib.auth import get_user_model
    from django.test import Client

    from apps.tickets.models import Ticket

    client = Client(headers={"host": "localhost"})
    client.force_login(get_user_model().objects.filter(role="admin").first())
    pages = ["/tickets/", f"/tickets/{Ticket.objects.first().pk}/", "/settings/"]
    return [
        f"{page} answers {status}" for page in pages if (status := _status(client, page)) != 200
    ]


def _status(client, page):
    return client.get(page, secure=True).status_code


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("snapshot", "verify"):
        sys.exit(__doc__)
    file = Path(sys.argv[2])
    # Not this script's own folder: the release under test is the current one.
    sys.path[0] = os.getcwd()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

    import django

    django.setup()
    if sys.argv[1] == "snapshot":
        rows = snapshot()
        if not all(rows.values()):
            sys.exit("There is nothing here to compare: seed the old release first.")
        file.write_text(json.dumps(rows))
        print({name: len(found) for name, found in rows.items()})
        return
    problems = differences(json.loads(file.read_text()), snapshot()) + broken_pages()
    if problems:
        sys.exit("The upgrade lost something:\n  " + "\n  ".join(problems))
    print("Everything is still there.")


if __name__ == "__main__":
    main()
