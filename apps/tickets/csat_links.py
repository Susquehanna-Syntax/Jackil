"""The links in the resolved email that rate a ticket without signing in."""

from django.core import signing

from apps.tenancy.addresses import mailed_url

SALT = "jackil.csat"
MAX_AGE = 30 * 24 * 3600
SCORES = range(1, 6)


def make_rating_token(ticket, score):
    if score not in SCORES:
        raise ValueError("A rating is 1 to 5.")
    return signing.dumps({"t": ticket.pk, "s": score}, salt=SALT)


def read_rating_token(token):
    """The ticket's id and the score. BadSignature if it is not ours or too old."""
    data = signing.loads(token, salt=SALT, max_age=MAX_AGE)
    return data["t"], data["s"]


def rating_links(ticket):
    """``(score, address)`` for each score."""
    organization = ticket.organization
    return [
        (score, mailed_url(organization, "tickets:ticket_rate_link", token=token))
        for score in SCORES
        for token in [make_rating_token(ticket, score)]
    ]
