"""Civil's hybrid post-quantum signature on sign-in tokens (pq.1).

Civil signs each token's header and payload a second time with ML-DSA-65 and
sends that signature as the redirect's ``pq`` parameter. Once Jackil has
stored Civil's ML-DSA key, a token without a valid ``pq`` is refused.
"""

import base64
import builtins
import io
import json
import uuid
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.civilsso import client
from apps.civilsso.models import CachedCivilKey
from apps.civilsso.tests import PUBLIC_PEM, forge

PQ_KEY = MLDSA65PrivateKey.from_seed_bytes(bytes(range(32)))
PQ_PUBLIC = base64.b64encode(PQ_KEY.public_key().public_bytes_raw()).decode()


def pq_sign(token, context=b"civil-sso-v1", key=PQ_KEY):
    signature = key.sign(token.rsplit(".", 1)[0].encode("ascii"), context)
    return base64.urlsafe_b64encode(signature).decode().rstrip("=")


def token():
    return forge(sub=str(uuid.uuid4()), jti=str(uuid.uuid4()))


@override_settings(CIVIL_URL="https://civil.test", CIVIL_APP_SLUG="jackil")
class PqVerifyTests(TestCase):
    def setUp(self):
        CachedCivilKey.store(PUBLIC_PEM, "https://civil.test/api/v1/pubkey/", PQ_PUBLIC)

    def test_a_token_with_a_valid_pq_signature_is_accepted(self):
        t = token()
        self.assertIsNotNone(client.verify_sso_token(t, "", pq_sign(t)))

    def test_a_token_without_one_is_refused_once_the_key_is_stored(self):
        self.assertIsNone(client.verify_sso_token(token(), "", ""))

    def test_a_signature_over_another_token_is_refused(self):
        self.assertIsNone(client.verify_sso_token(token(), "", pq_sign(token())))

    def test_a_signature_under_another_context_is_refused(self):
        t = token()
        self.assertIsNone(client.verify_sso_token(t, "", pq_sign(t, context=b"other")))

    def test_a_signature_from_another_key_is_refused(self):
        t = token()
        other = MLDSA65PrivateKey.from_seed_bytes(bytes(32))
        self.assertIsNone(client.verify_sso_token(t, "", pq_sign(t, key=other)))

    def test_garbage_in_the_pq_parameter_is_refused(self):
        self.assertIsNone(client.verify_sso_token(token(), "", "not*base64"))

    def test_a_refused_pq_signature_does_not_use_up_the_token(self):
        t = token()
        self.assertIsNone(client.verify_sso_token(t, "", ""))
        self.assertIsNotNone(client.verify_sso_token(t, "", pq_sign(t)))

    def test_without_ml_dsa_a_stored_key_fails_closed(self):
        t = token()
        real_import = builtins.__import__

        def no_mldsa(name, *args, **kwargs):
            if name.endswith("asymmetric.mldsa"):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=no_mldsa):
            self.assertIsNone(client.verify_sso_token(t, "", pq_sign(t)))

    def test_the_callback_passes_the_pq_parameter(self):
        session = self.client.session
        session["civilsso_state"] = "st4te"
        session.save()
        t = token()
        resp = self.client.get(
            "/accounts/civil/callback", {"token": t, "state": "st4te", "pq": pq_sign(t)}
        )
        self.assertEqual(resp["Location"], "/")


@override_settings(CIVIL_URL="https://civil.test", CIVIL_APP_SLUG="jackil")
class NoPqKeyTests(TestCase):
    def setUp(self):
        CachedCivilKey.store(PUBLIC_PEM, "https://civil.test/api/v1/pubkey/")

    def test_without_a_stored_key_pq_is_ignored(self):
        self.assertIsNotNone(client.verify_sso_token(token(), "", ""))
        self.assertIsNotNone(client.verify_sso_token(token(), "", "anything"))

    @override_settings(CIVIL_REQUIRE_PQ=True)
    def test_require_pq_refuses_until_a_key_is_stored(self):
        t = token()
        self.assertIsNone(client.verify_sso_token(t, "", pq_sign(t)))


def _pubkey_response(body):
    resp = mock.MagicMock()
    resp.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
    return resp


@override_settings(CIVIL_URL="https://civil.test", CIVIL_APP_SLUG="jackil")
class FetchTests(TestCase):
    def _refresh(self, body):
        with mock.patch.object(client.urllib.request, "urlopen") as urlopen:
            urlopen.return_value = _pubkey_response(body)
            call_command("civil_refresh_key", stdout=io.StringIO())

    def test_the_fetch_stores_the_pq_key_with_the_pem(self):
        self._refresh(
            {
                "public_key_pem": PUBLIC_PEM,
                "pq_algorithm": "ML-DSA-65",
                "pq_public_key": PQ_PUBLIC,
            }
        )
        self.assertEqual(CachedCivilKey.current(), PUBLIC_PEM)
        self.assertEqual(CachedCivilKey.current_pq(), PQ_PUBLIC)

    def test_an_old_civil_stores_no_pq_key(self):
        self._refresh({"public_key_pem": PUBLIC_PEM})
        self.assertEqual(CachedCivilKey.current(), PUBLIC_PEM)
        self.assertEqual(CachedCivilKey.current_pq(), "")

    def test_a_malformed_pq_key_fails_the_fetch_and_keeps_the_old_keys(self):
        CachedCivilKey.store(PUBLIC_PEM, "https://civil.test/api/v1/pubkey/", PQ_PUBLIC)
        with mock.patch.object(client.urllib.request, "urlopen") as urlopen:
            urlopen.return_value = _pubkey_response(
                {
                    "public_key_pem": "other",
                    "pq_algorithm": "ML-DSA-65",
                    "pq_public_key": base64.b64encode(b"short").decode(),
                }
            )
            self.assertEqual(client.get_public_key(force_fetch=True), PUBLIC_PEM)
        self.assertEqual(CachedCivilKey.current_pq(), PQ_PUBLIC)
