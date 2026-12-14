"""Tests for the office Telegram-users directory (users_list)."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bot_app.models import TelegramUser
from catalog.models import Category, Color, Location
from catalog.translation import disabled
from reports.models import FoundReport, LostReport


class UsersListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        with disabled():
            cls.staff = User.objects.create_user(
                "users_staff", password="pw", is_staff=True
            )
            cls.plain = User.objects.create_user(
                "users_plain", password="pw", is_staff=False
            )
            cls.ali = TelegramUser.objects.create(
                telegram_id=930001,
                username="ali_vali",
                phone="+998901112233",
                display_name="Ali Valiyev",
                language="uz",
                student_staff_id="STU-001",
            )
            cls.maria = TelegramUser.objects.create(
                telegram_id=930002,
                username="maria_p",
                phone="+998902223344",
                display_name="Maria Petrova",
                language="ru",
                student_staff_id="EMP-002",
                is_blocked=True,
            )
            cls.john = TelegramUser.objects.create(
                telegram_id=930003,
                display_name="John Smith",
                language="en",
            )
            cls.category = Category.objects.create(
                name_uz="UsersTest Bags", emoji="x", retention_days=30
            )
            cls.color = Color.objects.create(name_uz="UsersTest Black")
            cls.location = Location.objects.create(
                building_uz="UsersTest Main", area_uz="UsersTest Hall"
            )
            for i in range(2):
                FoundReport.objects.create(
                    reporter=cls.ali,
                    category=cls.category,
                    color=cls.color,
                    location=cls.location,
                    title=f"ali found {i}",
                    description="found desc",
                    date_found=timezone.localdate() - timedelta(days=i),
                    custody="handed_to_office",
                )
            LostReport.objects.create(
                reporter=cls.ali,
                category=cls.category,
                color=cls.color,
                location=cls.location,
                title="ali lost",
                description="lost desc",
                date_lost=timezone.localdate(),
            )

    def test_requires_staff_login(self):
        response = self.client.get(reverse("users_list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

        self.client.force_login(self.plain)
        response = self.client.get(reverse("users_list"))
        self.assertEqual(response.status_code, 403)

    def test_lists_every_stored_field(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("users_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ali Valiyev")
        self.assertContains(response, "@ali_vali")
        self.assertContains(response, "930001")
        self.assertContains(response, "+998901112233")
        self.assertContains(response, "STU-001")
        self.assertContains(response, "Maria Petrova")
        self.assertContains(response, "EMP-002")
        self.assertContains(response, "John Smith")
        # Both empty optional fields render as a dash, not "None".
        self.assertNotContains(response, "None")

    def test_report_counts_are_annotated(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("users_list"))
        rows = {
            row["user"].telegram_id: row for row in response.context["rows"]
        }
        self.assertEqual(rows[930001]["lost_count"], 1)
        self.assertEqual(rows[930001]["found_count"], 2)
        self.assertEqual(rows[930002]["lost_count"], 0)
        self.assertEqual(rows[930002]["found_count"], 0)

    def test_search_by_name_username_phone_id_and_student_id(self):
        self.client.force_login(self.staff)
        for term in (
            "Ali Vali",       # display name
            "ali_vali",       # username
            "@ali_vali",      # username typed with a leading @
            "01112233",       # phone fragment
            "930001",         # telegram id
            "STU-001",        # student/staff id
        ):
            with self.subTest(term=term):
                response = self.client.get(reverse("users_list"), {"q": term})
                self.assertContains(response, "Ali Valiyev")
                self.assertNotContains(response, "Maria Petrova")

    def test_language_filter(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("users_list"), {"language": "ru"})
        self.assertContains(response, "Maria Petrova")
        self.assertNotContains(response, "Ali Valiyev")
        self.assertNotContains(response, "John Smith")

    def test_blocked_filter(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("users_list"), {"blocked": "yes"})
        self.assertContains(response, "Maria Petrova")
        self.assertNotContains(response, "Ali Valiyev")

        response = self.client.get(reverse("users_list"), {"blocked": "no"})
        self.assertContains(response, "Ali Valiyev")
        self.assertContains(response, "John Smith")
        self.assertNotContains(response, "Maria Petrova")

    def test_pagination_keeps_active_filters(self):
        for i in range(27):
            TelegramUser.objects.create(
                telegram_id=940000 + i,
                display_name=f"Bulk User {i}",
                language="uz",
            )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse("users_list"), {"language": "uz", "page": 2}
        )
        self.assertEqual(response.status_code, 200)
        # Ali + 27 bulk users are Uzbek; Maria is ru and John is en.
        self.assertEqual(response.context["total_count"], 28)
        self.assertEqual(len(response.context["page_obj"]), 3)
        self.assertContains(response, "?language=uz&amp;page=1")
