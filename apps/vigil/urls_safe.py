"""One rule for a href Vigil hands us.

Vigil's URLs and widget payloads are remote data, so an href taken from them
is used only when it is an ``http``/``https`` URL or a path into this app. The
same test lives in JavaScript, as the pattern named SAFE_HREF in
``static/js/jackil-links.js`` and ``static/js/jackil-widgets.js``.
"""

import re

#: An http(s) URL, or a path with exactly one leading slash — "//host" would be
#: an absolute URL to someone else's host.
_SAFE_HREF = re.compile(r"^(https?://|/(?!/))", re.I)


def safe_href(url: str) -> str:
    """The href to use for *url*: itself, or "" when it isn't a link shape."""
    candidate = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return ""
    return candidate if _SAFE_HREF.match(candidate) else ""
