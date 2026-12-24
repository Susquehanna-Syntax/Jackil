"""Issue #19: sign-in guesses are counted in the database, per account and per
address, on both steps of a staff sign-in. The counter cannot live in the
cache — the default is a per-process LocMem and gunicorn runs three workers."""

import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import LoginAttempt
from apps.accounts.throttle import (
    MAX_FAILURES_PER_IP,
    MAX_FAILURES_PER_USERNAME,
    WINDOW,
    clear_username_failures,
    client_ip,
    is_blocked,
    record_failure,
)
from apps.mfa.tests import SECRET, enroll
from apps.mfa.totp import generate_totp

STRONG = "correct-horse-battery-9"
BAD = "not-the-password-1"
#: What a wrong password answers with. A locked account answers the same way.
WRONG = "Invalid username or password."
TOO_MANY = "Too many wrong codes"
IP = "10.0.0.9"
OTHER_IP = "10.0.0.10"


def make(username, role="customer"):
    return get_user_model().objects.create_user(username, password=STRONG, role=role)


def page_of(resp):
    """The rendered page with its CSRF token cut out: the only thing that
    differs between two answers of the same kind."""
    page = re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", resp.content.decode())
    page = re.sub(r'<meta name="csrf-token" content="[^"]*">', "", page)
    return re.sub(r'<script nonce="[^"]*">', "<script>", page)


def flash(resp):
    """The flash messages a response carries. The sign-in page has nowhere to
    render one — ``base.html`` shows them inside the app shell only — so they
    are read off the context rather than out of the HTML."""
    return [str(m) for m in resp.context["messages"]]


class ThrottleTestCase(TestCase):
    def _post(self, username, password=BAD, **meta):
        return self.client.post(
            reverse("accounts:login"), {"username": username, "password": password}, **meta
        )

    def _rejected(self, resp):
        """The one answer a refused sign-in is ever allowed to look like."""
        self.assertEqual(resp.status_code, 200)
        self.assertIn(WRONG, flash(resp))
        return resp

    def _fail(self, username, times, **meta):
        for _ in range(times):
            self._rejected(self._post(username, **meta))

    def _signs_in(self):
        return "_auth_user_id" in self.client.session


class PasswordStepThrottleTests(ThrottleTestCase):
    def test_username_locked_after_five_failures(self):
        make("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME)

        resp = self._post("aria", STRONG)

        self._rejected(resp)
        self.assertFalse(self._signs_in())

    def test_locked_response_matches_bad_password(self):
        make("aria")
        bad = self._post("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME - 1)

        locked = self._post("aria", STRONG)

        self.assertEqual(locked.status_code, bad.status_code)
        self.assertIn(WRONG, flash(locked))
        self.assertEqual(flash(locked)[-1], flash(bad)[-1])
        self.assertEqual(page_of(locked), page_of(bad))

    def test_guesses_in_flight_at_once_share_the_limit(self):
        """Each guess counts before its password is checked, so guesses sent
        together cannot all pass the check before any of them is recorded."""
        make("aria")
        tried = []

        def slow_wrong_guess(request, **credentials):
            tried.append(1)
            if len(tried) < MAX_FAILURES_PER_USERNAME + 3:
                self._post("aria")  # the next guess arrives while this one is checked
            return None

        with mock.patch("apps.accounts.views.authenticate", side_effect=slow_wrong_guess):
            self._post("aria")
        self.assertEqual(len(tried), MAX_FAILURES_PER_USERNAME)

    def test_authenticate_not_called_when_blocked(self):
        make("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME)

        with mock.patch("apps.accounts.views.authenticate") as authenticate:
            authenticate.return_value = make("someone-else")
            resp = self._post("aria", STRONG)

        authenticate.assert_not_called()
        self.assertFalse(self._signs_in())
        self._rejected(resp)

    def test_a_blocked_attempt_records_nothing(self):
        """Otherwise every locked guess would push the lock-out further out."""
        make("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME)
        before = LoginAttempt.objects.count()

        self._post("aria", STRONG)

        self.assertEqual(LoginAttempt.objects.count(), before)

    def test_ip_limit_blocks_across_usernames(self):
        for n in range(MAX_FAILURES_PER_IP):
            make(f"person{n}")
            self._fail(f"person{n}", 1, REMOTE_ADDR=IP)

        make("fresh")
        with mock.patch("apps.accounts.views.authenticate") as authenticate:
            authenticate.return_value = make("someone-else")
            resp = self._post("fresh", STRONG, REMOTE_ADDR=IP)

        authenticate.assert_not_called()
        self._rejected(resp)

        # Another address is unaffected: the limit is per address, not global.
        with mock.patch("apps.accounts.views.authenticate") as elsewhere:
            elsewhere.return_value = None
            self._post("fresh", REMOTE_ADDR=OTHER_IP)
        elsewhere.assert_called_once()

    def test_success_clears_username_failures(self):
        make("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME - 2)
        # Someone else's guesses from this same address stay on the books.
        record_failure("brian", "127.0.0.1")

        resp = self._post("aria", STRONG)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self._signs_in())
        self.assertFalse(LoginAttempt.objects.filter(username__iexact="aria").exists())
        self.assertTrue(LoginAttempt.objects.filter(username="brian").exists())

    def test_window_expires(self):
        make("aria")
        self._fail("aria", MAX_FAILURES_PER_USERNAME)
        LoginAttempt.objects.update(created_at=timezone.now() - (WINDOW + timedelta(minutes=1)))

        resp = self._post("aria", STRONG)

        self.assertEqual(resp.status_code, 302)
        self.assertTrue(self._signs_in())

    def test_forwarded_header_is_ignored(self):
        for n in range(MAX_FAILURES_PER_IP):
            make(f"person{n}")
            self._fail(f"person{n}", 1, REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR=f"203.0.113.{n}")

        self.assertEqual(LoginAttempt.objects.filter(ip=IP).count(), MAX_FAILURES_PER_IP)
        self.assertFalse(LoginAttempt.objects.exclude(ip=IP).exists())

        # A fresh forged header cannot reset the counter it is trying to dodge.
        make("fresh")
        with mock.patch("apps.accounts.views.authenticate") as authenticate:
            authenticate.return_value = make("someone-else")
            resp = self._post("fresh", STRONG, REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR="198.51.100.7")

        authenticate.assert_not_called()
        self._rejected(resp)

    @override_settings(BEHIND_A_PROXY=True)
    def test_behind_a_proxy_a_stranger_cannot_lock_everyone_out(self):
        for n in range(MAX_FAILURES_PER_IP + 5):
            make(f"person{n}")
            self._fail(f"person{n}", 1, REMOTE_ADDR=IP)
        make("colleague")
        resp = self._post("colleague", STRONG, REMOTE_ADDR=IP)
        self.assertEqual(resp.status_code, 302)

    @override_settings(TRUST_X_FORWARDED_FOR=True, BEHIND_A_PROXY=True)
    def test_the_proxy_written_address_is_the_one_counted(self):
        forged = "203.0.113.9, 198.51.100.20"
        request = RequestFactory().get("/", REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR=forged)
        self.assertEqual(client_ip(request), "198.51.100.20")
        for n in range(MAX_FAILURES_PER_IP):
            make(f"person{n}")
            # The client changes what it writes; the proxy's entry stays.
            self._fail(
                f"person{n}", 1, REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR=f"10.9.9.{n}, 198.51.100.20"
            )
        make("fresh")
        resp = self._post("fresh", STRONG, REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR="198.51.100.20")
        self._rejected(resp)

    def test_client_ip_is_the_connecting_address(self):
        request = RequestFactory().get("/", REMOTE_ADDR=IP, HTTP_X_FORWARDED_FOR="203.0.113.5")
        self.assertEqual(client_ip(request), IP)
        # Nothing to go on is nothing, not one shared address for everyone.
        self.assertIsNone(client_ip(RequestFactory().get("/", REMOTE_ADDR="")))

    def test_a_refused_attempt_is_said_on_the_sign_in_page(self):
        """The answer has to reach the page: a refused sign-in that renders
        nothing is indistinguishable from a form that never answered."""
        make("aria")
        bad = self._post("aria")
        self.assertIn(WRONG, page_of(bad))
        self._fail("aria", MAX_FAILURES_PER_USERNAME - 1)

        locked = self._post("aria", STRONG)
        self.assertIn(WRONG, page_of(locked))
        self.assertEqual(page_of(locked), page_of(bad))

    def test_a_refused_attempt_is_not_held_over_to_a_later_page(self):
        """A refused guess is said once, here. Left in the flash queue it would
        surface on the next page that renders one — the dashboard, right after
        the account's next successful sign-in."""
        make("aria")
        self._post("aria")
        signed_in = self._post("aria", STRONG)

        home = self.client.get(signed_in["Location"], follow=True)
        self.assertTrue(self._signs_in())
        self.assertNotIn(WRONG, home.content.decode())

    def test_username_match_case_insensitive(self):
        make("aria")
        self._fail("ARIA", MAX_FAILURES_PER_USERNAME)

        with mock.patch("apps.accounts.views.authenticate") as authenticate:
            authenticate.return_value = make("someone-else")
            resp = self._post("Aria", STRONG)

        authenticate.assert_not_called()
        self._rejected(resp)

        clear_username_failures("aria")
        self.assertFalse(LoginAttempt.objects.exists())


class AttemptTableTests(TestCase):
    def test_prune_removes_rows_older_than_a_day(self):
        stale = LoginAttempt.objects.create(
            username="aria", ip=IP, created_at=timezone.now() - timedelta(days=1, minutes=1)
        )

        record_failure("aria", IP)

        self.assertFalse(LoginAttempt.objects.filter(pk=stale.pk).exists())
        self.assertEqual(LoginAttempt.objects.count(), 1)

    def test_thresholds_are_counted_in_the_window(self):
        for _ in range(MAX_FAILURES_PER_USERNAME - 1):
            LoginAttempt.objects.create(username="aria", ip=IP)
        self.assertFalse(is_blocked("aria", IP))

        record_failure("aria", IP)
        self.assertTrue(is_blocked("aria", IP))
        self.assertFalse(is_blocked("brian", IP))

        for n in range(MAX_FAILURES_PER_IP - 1):
            LoginAttempt.objects.create(username=f"person{n}", ip=OTHER_IP)
        self.assertFalse(is_blocked("newcomer", OTHER_IP))

        record_failure("newcomer", OTHER_IP)
        self.assertTrue(is_blocked("newcomer", OTHER_IP))

        LoginAttempt.objects.update(created_at=timezone.now() - (WINDOW + timedelta(seconds=1)))
        self.assertFalse(is_blocked("aria", IP))
        self.assertFalse(is_blocked("newcomer", OTHER_IP))

    def test_an_address_the_server_cannot_name_is_recorded_as_none(self):
        """The column holds addresses. A server that hands back a word instead
        of one has to be recorded as no address at all: a word written into an
        address column is a failed write, and a failed write is a sign-in page
        that answers nothing."""
        anonymous = RequestFactory().get("/", REMOTE_ADDR="unknown")
        self.assertIsNone(client_ip(anonymous))
        odd = RequestFactory().get("/", REMOTE_ADDR=" localhost ")
        self.assertIsNone(client_ip(odd))

        record_failure("aria", client_ip(anonymous))
        self.assertIsNone(LoginAttempt.objects.get().ip)

        # A real address is kept, and kept in one shape, so every guess from
        # one peer lands in one bucket.
        plain = RequestFactory().get("/", REMOTE_ADDR=IP)
        self.assertEqual(client_ip(plain), IP)
        scoped = RequestFactory().get("/", REMOTE_ADDR="2001:db8::42%eth0")
        self.assertEqual(client_ip(scoped), "2001:db8::42")

    def test_the_counter_key_matches_how_it_is_written(self):
        """What the write trims, the read has to trim too, or a name that
        arrives with padding around it never matches its own rows."""
        for _ in range(MAX_FAILURES_PER_USERNAME):
            record_failure(f"  aria{'x' * 200}  ", IP)

        self.assertTrue(is_blocked("aria" + "x" * 200, IP))
        self.assertTrue(is_blocked("  ARIA" + "x" * 200, IP))

        clear_username_failures("aria" + "x" * 200)
        self.assertFalse(LoginAttempt.objects.exists())

    def test_rows_with_no_address_are_not_pooled(self):
        """Unknown addresses must not add up into one shared bucket."""
        for _ in range(MAX_FAILURES_PER_IP):
            LoginAttempt.objects.create(username="aria", ip=None)

        self.assertTrue(is_blocked("aria", None))
        self.assertFalse(is_blocked("brian", None))


class SecondFactorThrottleTests(ThrottleTestCase):
    def _start(self, username="agent"):
        resp = self._post(username, STRONG)
        self.assertRedirects(resp, reverse("mfa:verify"), fetch_redirect_response=False)

    def _code(self, code):
        return self.client.post(reverse("mfa:verify"), {"code": code})

    def _locked_out(self):
        """The second step answers a lock with the message it already uses for
        a spent code, and it is the same page, so the two are one page."""
        resp = self._code(generate_totp(SECRET))
        self.assertEqual(resp.status_code, 400)
        self.assertContains(resp, TOO_MANY, status_code=400)
        self.assertNotIn("_auth_user_id", self.client.session)
        return resp

    def test_totp_step_is_throttled(self):
        agent = make("agent", "agent")
        enroll(agent)
        self._start()

        for _ in range(MAX_FAILURES_PER_USERNAME):
            self.assertEqual(self._code("000000").status_code, 400)

        self.assertEqual(LoginAttempt.objects.filter(username="agent").count(), 5)

        # Locked now: a live code no longer gets in, and the locked answer
        # writes nothing of its own, so the lock always expires.
        self._locked_out()
        self.assertEqual(LoginAttempt.objects.filter(username="agent").count(), 5)

    def test_recovery_code_guesses_are_counted(self):
        agent = make("agent", "agent")
        enroll(agent)
        self._start()

        for _ in range(MAX_FAILURES_PER_USERNAME):
            self.assertEqual(self._code("qqqq-qqqqqq").status_code, 400)

        self.assertEqual(LoginAttempt.objects.filter(username="agent").count(), 5)
        self._locked_out()
        self.assertEqual(LoginAttempt.objects.filter(username="agent").count(), 5)

    def test_second_step_refuses_the_code_before_reading_it(self):
        """Once the count is spent the code is never looked at, so a lock cannot
        be told apart from a wrong code and cannot be probed for one."""
        agent = make("agent", "agent")
        enroll(agent)
        self._start()
        for _ in range(MAX_FAILURES_PER_USERNAME):
            self.assertEqual(self._code("000000").status_code, 400)

        with mock.patch("apps.mfa.views.consume_totp") as consume:
            consume.return_value = (True, None)
            live = self._code(generate_totp(SECRET))

        consume.assert_not_called()
        self.assertEqual(live.status_code, 400)
        self._locked_out()

    def test_the_address_limit_applies_to_the_second_step_too(self):
        """Twenty guesses from one address are twenty, whichever step they
        were aimed at."""
        for n in range(MAX_FAILURES_PER_IP):
            record_failure(f"person{n}", IP)
        agent = make("agent", "agent")
        enroll(agent)
        self._start()

        from_here = self.client.post(
            reverse("mfa:verify"), {"code": generate_totp(SECRET)}, REMOTE_ADDR=IP
        )
        self.assertEqual(from_here.status_code, 400)
        self.assertContains(from_here, TOO_MANY, status_code=400)
        self.assertFalse(self._signs_in())

    def test_second_factor_failures_lock_the_password_step(self):
        """One shared threshold: five bad codes are five bad sign-ins."""
        agent = make("agent", "agent")
        enroll(agent)
        self._start()
        for _ in range(MAX_FAILURES_PER_USERNAME):
            self.assertEqual(self._code("000000").status_code, 400)

        self.client.post(reverse("accounts:logout"))
        with mock.patch("apps.accounts.views.authenticate") as authenticate:
            authenticate.return_value = agent
            resp = self._post("agent", STRONG)

        authenticate.assert_not_called()
        self._rejected(resp)
