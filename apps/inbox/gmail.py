"""Sending through Gmail with an access token where the password would go."""

import smtplib

from django.core.mail.backends.smtp import EmailBackend

from .oauth import xoauth2_string

#: Fixed, so a token never goes to a server typed in for a password.
HOST, PORT = "smtp.gmail.com", 587


class TokenSMTP(smtplib.SMTP):
    """An SMTP connection whose "password" is an OAuth access token."""

    def login(self, user, password, *, initial_response_ok=True):
        def respond(challenge=None):
            # The first call has no challenge and gives the token. A challenge means
            # Google refused it: answer with nothing, and it says why.
            return "" if challenge else xoauth2_string(user, password)

        self.ehlo_or_helo_if_needed()
        return self.auth("XOAUTH2", respond)


class GmailBackend(EmailBackend):
    def __init__(self, **options):
        super().__init__(**{**options, "host": HOST, "port": PORT, "use_tls": True})

    @property
    def connection_class(self):
        return TokenSMTP
