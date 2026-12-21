"""HTML has no nested forms: a browser drops the inner <form> tag and lets its
</form> end the outer one, so a Save button after it submits nothing."""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

COMMENT = re.compile(r"{% comment.*?endcomment %}|{#.*?#}|<!--.*?-->", re.S)


class NoNestedFormsTests(SimpleTestCase):
    def test_no_template_puts_a_form_inside_a_form(self):
        nested = []
        for path in Path(settings.BASE_DIR).glob("**/templates/**/*.html"):
            depth = 0
            for closing in re.findall(r"<(/?)form\b", COMMENT.sub("", path.read_text())):
                depth += -1 if closing else 1
                if depth > 1:
                    nested.append(path.name)
        self.assertEqual(nested, [])
