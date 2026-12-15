"""Brute-force guard on the office login (and the admin login that redirects to it)."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from office import views


class LoginThrottleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(
            "throttle_staff", password="correct-horse", is_staff=True
        )

    def setUp(self):
        cache.clear()
        self.url = reverse("login_page")

    def attempt(self, password, username="throttle_staff", ip="203.0.113.7"):
        return self.client.post(
            self.url,
            {"username": username, "password": password},
            HTTP_X_FORWARDED_FOR=ip,
        )

    def test_user_is_locked_after_repeated_failures(self):
        for _ in range(views.LOGIN_MAX_FAILURES_PER_USER):
            self.assertEqual(self.attempt("wrong").status_code, 200)
        # Even the right password is refused while locked.
        response = self.attempt("correct-horse")
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_lock_is_per_ip(self):
        for _ in range(views.LOGIN_MAX_FAILURES_PER_USER):
            self.attempt("wrong", ip="203.0.113.7")
        response = self.attempt("correct-horse", ip="198.51.100.9")
        self.assertRedirects(response, reverse("dashboard"), fetch_redirect_response=False)

    def test_ip_is_locked_across_usernames(self):
        for index in range(views.LOGIN_MAX_FAILURES_PER_IP):
            self.attempt("wrong", username=f"guess{index}")
        self.assertEqual(self.attempt("correct-horse").status_code, 429)

    def test_forged_leading_forwarded_for_entries_are_ignored(self):
        # The proxy appends the real address last; spoofed prefixes must not
        # give an attacker a fresh counter on every request.
        for index in range(views.LOGIN_MAX_FAILURES_PER_USER):
            self.attempt("wrong", ip=f"10.0.0.{index}, 203.0.113.7")
        self.assertEqual(self.attempt("correct-horse", ip="10.9.9.9, 203.0.113.7").status_code, 429)

    def test_success_resets_the_user_counter(self):
        for _ in range(views.LOGIN_MAX_FAILURES_PER_USER - 1):
            self.attempt("wrong")
        self.assertEqual(self.attempt("correct-horse").status_code, 302)
        self.client.logout()
        for _ in range(views.LOGIN_MAX_FAILURES_PER_USER - 1):
            self.attempt("wrong")
        self.assertEqual(self.attempt("correct-horse").status_code, 302)

    def test_admin_login_redirects_to_the_guarded_office_login(self):
        response = self.client.get("/admin/login/?next=/admin/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(self.url))
        self.assertIn("next=/admin/", response["Location"])
