"""Content-Security-Policy with a per-request nonce (issue #28).

Enforced, not report-only. Scripts load only from this origin or with the
request's nonce — the inline theme script in base.html is the only inline
script, and it carries the nonce. Styles keep 'unsafe-inline' until the
style= attributes are gone (follow-up); CSP_ENABLED=False is the escape
hatch if a deployment must switch it off wholesale.
"""

import secrets

from django.conf import settings


def _policy(nonce: str) -> str:
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src 'self' 'nonce-{nonce}'",
            "style-src 'self' 'unsafe-inline'",
            # Wiki pages and portal logos may show pictures from other sites.
            "img-src 'self' data: https:",
            "font-src 'self' data:",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'self'",
            # Browsers apply this to redirects after a form post too: a view that
            # sends people to another site has to be reached by a link.
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


class ContentSecurityPolicyMiddleware:
    """One fresh nonce per request, stamped on every response on the way out."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not settings.CSP_ENABLED:
            return self.get_response(request)
        request.csp_nonce = secrets.token_urlsafe(16)
        response = self.get_response(request)
        # setdefault, not set: a view that already carries a stricter
        # policy of its own (wiki attachments, default-src 'none') keeps it.
        response.setdefault("Content-Security-Policy", _policy(request.csp_nonce))
        return response
