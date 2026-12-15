"""Bonus features: QR shelf labels (staff) and the public found-items page."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from bot_app.models import TelegramUser
from catalog.models import Category, Color, Location
from catalog.translation import disabled
from reports.models import FoundReport
from storage.models import StoredItem


class BonusTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        with disabled():
            cls.staff = User.objects.create_user("bonus_staff", password="pw", is_staff=True)
            cls.plain = User.objects.create_user("bonus_plain", password="pw")
            cls.category = Category.objects.create(name_uz="BonusTest Keys", emoji="K", retention_days=30)
            cls.other_category = Category.objects.create(name_uz="BonusTest Bags", emoji="B", retention_days=30)
            cls.color = Color.objects.create(name_uz="BonusTest Blue")
            cls.location = Location.objects.create(building_uz="BonusTest A", area_uz="BonusTest Hall")
            cls.finder = TelegramUser.objects.create(
                telegram_id=940001, display_name="Secret Finder", phone="+998900000001", language="en"
            )
            cls.found = FoundReport.objects.create(
                reporter=cls.finder, category=cls.category, color=cls.color, location=cls.location,
                title="blue key ring", description="three keys, name tag ALIYEV",
                date_found="2026-12-01", custody="handed_to_office", status="registered",
            )
            FoundReport.objects.filter(pk=cls.found.pk).update(
                title_uz="ko'k kalitlar", title_ru="синие ключи", title_en="blue key ring"
            )
            cls.keys = StoredItem.objects.create(
                found_report=cls.found, category=cls.category, color=cls.color,
                title="ko'k kalitlar", description="three keys, name tag ALIYEV",
                shelf_code="K1-07", received_by=cls.staff,
            )
            cls.bag = StoredItem.objects.create(
                category=cls.other_category, color=cls.color, title="black backpack",
                description="laptop inside", shelf_code="B2-03", received_by=cls.staff,
            )
            cls.returned = StoredItem.objects.create(
                category=cls.category, color=cls.color, title="returned umbrella",
                description="x", shelf_code="R1-01", received_by=cls.staff, status="returned",
            )


class QrLabelTests(BonusTestBase):
    def setUp(self):
        self.client.force_login(self.staff)

    def test_label_encodes_the_absolute_item_url(self):
        response = self.client.get(reverse("storage_item_label", args=[self.keys.pk]))
        self.assertEqual(response.status_code, 200)
        label = response.context["labels"][0]
        self.assertEqual(
            label["target"],
            "http://testserver" + reverse("storage_item_detail", args=[self.keys.pk]),
        )
        self.assertIn("<svg", label["qr_svg"])
        self.assertContains(response, "K1-07")

    def test_label_url_follows_the_proxy_scheme(self):
        response = self.client.get(
            reverse("storage_item_label", args=[self.keys.pk]), HTTP_X_FORWARDED_PROTO="https"
        )
        self.assertTrue(response.context["labels"][0]["target"].startswith("https://"))

    def test_bulk_labels_skip_bad_ids_and_follow_shelf_order(self):
        url = reverse("storage_labels") + f"?ids={self.keys.pk},abc,{self.bag.pk},999999"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        codes = [label["item"].shelf_code for label in response.context["labels"]]
        self.assertEqual(codes, ["B2-03", "K1-07"])

    def test_item_list_links_labels_for_in_storage_rows_only(self):
        response = self.client.get(reverse("storage_item_list"), {"status": "all"})
        labels_url = response.context["labels_url"]
        ids = labels_url.split("ids=")[1].replace("%2C", ",").split(",")
        self.assertIn(str(self.keys.pk), ids)
        self.assertNotIn(str(self.returned.pk), ids)

    def test_label_pdf_download(self):
        response = self.client.get(
            reverse("storage_item_label", args=[self.keys.pk]), {"format": "pdf"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn('filename="label-K1-07.pdf"', response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_preview_page_links_to_the_pdf(self):
        response = self.client.get(reverse("storage_labels"), {"ids": f"{self.keys.pk}"})
        self.assertIn("format=pdf", response.context["pdf_url"])
        self.assertIn(f"ids={self.keys.pk}", response.context["pdf_url"])

    def test_bulk_pdf_paginates_21_labels_per_a4_page(self):
        from office.label_pdf import LABELS_PER_PAGE, LabelData, build_labels_pdf

        label = LabelData("https://x/1", "A1-01", "ko‘k soyabon — синий зонт", "Other", 1,
                          "01.12.2026", "Keep until", "01.01.2027")
        pdf = build_labels_pdf([label] * (LABELS_PER_PAGE + 1))
        self.assertEqual(pdf.count(b"/Type /Page\n") + pdf.count(b"/Type /Page "), 2)

    def test_labels_are_staff_only(self):
        anonymous = Client().get(reverse("storage_item_label", args=[self.keys.pk]))
        self.assertEqual(anonymous.status_code, 302)
        plain = Client()
        plain.force_login(self.plain)
        self.assertEqual(plain.get(reverse("storage_labels")).status_code, 403)


class PublicFoundItemsTests(BonusTestBase):
    url = reverse("public_found_items")

    def test_open_without_login_and_lists_only_in_storage_items(self):
        response = Client().get(self.url)
        self.assertEqual(response.status_code, 200)
        titles = [row["title"] for row in response.context["rows"]]
        self.assertCountEqual(titles, ["ko'k kalitlar", "black backpack"])
        self.assertEqual(response.context["total_count"], 2)

    def test_private_details_are_never_rendered(self):
        response = Client().get(self.url)
        body = response.content.decode()
        for secret in ("K1-07", "B2-03", "ALIYEV", "laptop inside", "Secret Finder", "+998900000001", "/media/"):
            self.assertNotIn(secret, body)

    def test_title_follows_the_interface_language(self):
        client = Client()
        client.cookies["office_language"] = "ru"
        response = client.get(self.url)
        self.assertIn("синие ключи", [row["title"] for row in response.context["rows"]])

    def test_search_matches_translated_titles(self):
        response = Client().get(self.url, {"q": "ключи"})
        self.assertEqual([row["title"] for row in response.context["rows"]], ["ko'k kalitlar"])

    def test_category_filter(self):
        response = Client().get(self.url, {"category": str(self.other_category.pk)})
        self.assertEqual([row["title"] for row in response.context["rows"]], ["black backpack"])

    def test_links_to_the_bot(self):
        response = Client().get(self.url)
        self.assertContains(response, "https://t.me/lost_and_found_ttpu_bot")
