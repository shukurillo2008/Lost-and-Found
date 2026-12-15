"""Unit tests for the matching engine and the duplicate-suggestion guard.

Locked behaviors (course §5 Tests + README milestone 6): identical category
required (score 0 otherwise), color exactly +3, temporal window (found no
earlier than the loss, at most 14 days later) worth +2, same building +2
with +1 more for the same area, word overlap over title+description
lower-cased with stop words removed and capped at +4, the score >= 5
worker threshold, and the DB-level rule that a lost+stored pair can never
hold more than one suggestion (``unique_lost_item_suggestion``) — the
guarantee the worker leans on for restart-safety.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bot_app.models import TelegramUser
from catalog.models import Category, Color, Location
from catalog.translation import disabled
from matching.engine import (
    MIN_SYSTEM_SCORE,
    match_score,
    score_breakdown,
    score_from_breakdown,
    strong_enough,
    tokenize,
)
from matching.models import MatchSuggestion
from matching.services import (
    OUTCOME_CONFIRMED,
    OUTCOME_ITEM_UNAVAILABLE,
    OUTCOME_NOOP,
    OUTCOME_REJECTED,
    OUTCOME_REPORT_CLOSED,
    OUTCOME_SOURCE_UNAVAILABLE,
    apply_decision,
    suggestion_sources,
)
from reports.models import FoundReport, LostReport
from storage.models import StoredItem
from storage.retention import close_expired_lost_reports


def day(delta: int):
    return timezone.localdate() + timedelta(days=delta)


class MatchingTestBase(TestCase):
    """Shared reference data, all under EngineTest-prefixed natural keys."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        with disabled():
            cls.staff = User.objects.create_user("engine_staff", password="pw", is_staff=True)
            cls.reporter = TelegramUser.objects.create(
                telegram_id=900001, display_name="Engine Reporter", language="en"
            )
            cls.cat_electronics = Category.objects.create(
                name_uz="EngineTest Electronics", emoji="?", retention_days=90
            )
            cls.cat_clothing = Category.objects.create(
                name_uz="EngineTest Clothing", emoji="?", retention_days=30
            )
            cls.color_black = Color.objects.create(name_uz="EngineTest Black")
            cls.color_red = Color.objects.create(name_uz="EngineTest Red")
            cls.loc_main_study = Location.objects.create(
                building_uz="EngineTest Main", area_uz="EngineTest Study"
            )
            cls.loc_main_cafe = Location.objects.create(
                building_uz="EngineTest Main", area_uz="EngineTest Canteen"
            )
            cls.loc_sport = Location.objects.create(
                building_uz="EngineTest Sport", area_uz="EngineTest Pitch"
            )

    def make_lost(
        self, *, category=None, color=None, location=None, days_ago=3,
        title="black wallet", description="brown leather wallet",
    ):
        with disabled():
            return LostReport.objects.create(
                reporter=self.reporter, category=category or self.cat_electronics,
                title=title, description=description,
                color=color or self.color_black, location=location,
                date_lost=day(-days_ago), status="open",
            )

    def make_found(
        self, *, category=None, color=None, location=None, days_ago=1,
        title="gold bracelet", description="thin golden chain",
    ):
        with disabled():
            return FoundReport.objects.create(
                reporter=self.reporter, category=category or self.cat_electronics,
                title=title, description=description,
                color=color or self.color_red, location=location,
                date_found=day(-days_ago), custody="handed_to_office", status="open",
            )

    def make_stored(
        self, *, found=None, category=None, color=None,
        title="gold bracelet", description="thin golden chain",
    ):
        with disabled():
            return StoredItem.objects.create(
                found_report=found, category=category or self.cat_electronics,
                title=title, description=description,
                color=color or self.color_red, received_by=self.staff,
                # A fresh slot per item: in-storage shelf codes are unique.
                shelf_code=f"TST-{StoredItem.objects.count() + 1:02d}",
            )


class EngineScoringTests(MatchingTestBase):
    def test_category_mismatch_scores_exactly_zero(self):
        lost = self.make_lost(category=self.cat_clothing, color=self.color_red)
        item = self.make_stored()
        breakdown = score_breakdown(lost, item)
        self.assertEqual(match_score(lost, item), 0)
        self.assertEqual(set(breakdown), {"category_match"})
        self.assertIs(breakdown["category_match"], False)

    def test_color_is_exactly_three_points(self):
        lost = self.make_lost(location=self.loc_main_study)
        found = self.make_found(color=self.color_black, location=self.loc_sport, days_ago=10)
        breakdown = score_breakdown(lost, found)
        self.assertEqual(breakdown["color"], 3)
        self.assertEqual(match_score(lost, found), 3)  # nothing else fires

    def test_temporal_only_when_found_at_or_after_loss_within_days(self):
        lost = self.make_lost(days_ago=20, color=self.color_black)
        for found_ago, expected in ((20, True), (6, True), (5, False), (21, False)):
            with self.subTest(found_ago=found_ago):
                found = self.make_found(
                    days_ago=found_ago, color=self.color_red, location=self.loc_sport
                )
                breakdown = score_breakdown(lost, found)
                self.assertIs("temporal" in breakdown, expected)
                self.assertNotIn("color", breakdown)
                self.assertEqual(match_score(lost, found), 2 if expected else 0)

    def test_location_bonus_stack(self):
        lost = self.make_lost(color=self.color_black, location=self.loc_main_study)
        same_row = self.make_found(location=self.loc_main_study, color=self.color_red, days_ago=10)
        breakdown = score_breakdown(lost, same_row)
        self.assertEqual(breakdown["building"], 2)
        self.assertEqual(breakdown["area"], 1)
        self.assertEqual(match_score(lost, same_row), 3)

        other_area = self.make_found(location=self.loc_main_cafe, color=self.color_red, days_ago=10)
        breakdown = score_breakdown(lost, other_area)
        self.assertEqual(breakdown["building"], 2)
        self.assertNotIn("area", breakdown)
        self.assertEqual(match_score(lost, other_area), 2)

        other_building = self.make_found(location=self.loc_sport, color=self.color_red, days_ago=10)
        breakdown = score_breakdown(lost, other_building)
        self.assertNotIn("building", breakdown)
        self.assertNotIn("area", breakdown)
        self.assertEqual(match_score(lost, other_building), 0)

    def test_word_overlap_capped_at_four(self):
        lost = self.make_lost(
            title="red umbrella long handle", description="wooden automatic fold",
            color=self.color_black, days_ago=5,
        )
        found = self.make_found(
            title="red umbrella long handle wooden", description="automatic fold spare",
            color=self.color_red, location=self.loc_sport, days_ago=2,
        )
        breakdown = score_breakdown(lost, found)
        # Seven shared tokens on one side -> still just +4.
        self.assertEqual(breakdown["words"], 4)
        self.assertEqual(match_score(lost, found), 6)  # words 4 + temporal 2

    def test_tokenizer_lowercases_dedups_and_skips_stop_words(self):
        # yo'q and yoq both normalize to "yoq" — which is a stop word,
        # so both spellings are dropped; "va"/"the" likewise.
        self.assertEqual(tokenize("Yo'q yoq VA The charger!"), {"charger"})
        self.assertEqual(tokenize("Black BLACK black"), {"black"})
        self.assertEqual(tokenize(None), set())

    def test_worker_threshold_includes_five(self):
        # Course brief §4.3: "Suggestions with score >= 5".
        self.assertEqual(MIN_SYSTEM_SCORE, 5)
        self.assertFalse(strong_enough(4))
        self.assertTrue(strong_enough(5))
        self.assertTrue(strong_enough(6))

    def test_found_report_and_linked_item_score_identically(self):
        lost = self.make_lost(
            title="black power bank", description="20000 mah charger",
            color=self.color_black, location=self.loc_main_study, days_ago=5,
        )
        found = self.make_found(
            title="black power bank", description="charger included",
            color=self.color_black, location=self.loc_main_study, days_ago=3,
        )
        with disabled():
            item = StoredItem.objects.create(
                found_report=found, category=self.cat_electronics,
                title="black power bank", description="charger included",
                color=self.color_black, shelf_code="TST-02", received_by=self.staff,
            )
        score_item = match_score(lost, item)
        self.assertEqual(score_item, match_score(lost, found))
        self.assertGreater(score_item, MIN_SYSTEM_SCORE)

    def test_only_score_keys_are_summed(self):
        # Diagnostics must never leak into the score, whatever their values.
        self.assertEqual(
            score_from_breakdown(
                {"color": 3, "temporal": 2, "building": 2, "area": 1, "words": 4,
                 "shared_words": ["lots", "of", "junk"], "lost_date": "2026-01-01"}
            ),
            12,
        )


class DuplicateSuggestionGuardsTests(MatchingTestBase):
    def test_same_lost_stored_pair_cannot_be_suggested_twice(self):
        lost = self.make_lost()
        stored = self.make_stored()
        with disabled():
            MatchSuggestion.objects.create(
                lost_report=lost, stored_item=stored, created_by="system",
                score=12, score_breakdown={"color": 3},
            )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MatchSuggestion.objects.create(
                    lost_report=lost, stored_item=stored, created_by="user",
                    score=0, score_breakdown={},
                )
        self.assertEqual(MatchSuggestion.objects.filter(lost_report=lost).count(), 1)

    def test_get_or_create_is_restart_safe_idempotent(self):
        # The worker's restart-safe pattern: get_or_create must reuse the row.
        lost = self.make_lost()
        stored = self.make_stored()
        expectation = {1: True, 2: False}  # first call creates, second reuses
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                suggestion, created = MatchSuggestion.objects.get_or_create(
                    lost_report=lost, stored_item=stored,
                    defaults={"created_by": "system", "score": 7, "score_breakdown": {}},
                )
                self.assertIs(created, expectation[attempt])
        self.assertEqual(
            MatchSuggestion.objects.filter(lost_report=lost, stored_item=stored).count(),
            1,
        )


class SharedDecisionServiceTests(MatchingTestBase):
    """``matching.services.apply_decision`` powers BOTH the office UI and the
    Telegram Yes/No answer, so its state machine is locked here."""

    def make_suggestion(self, lost, stored, *, status="suggested"):
        with disabled():
            return MatchSuggestion.objects.create(
                lost_report=lost, stored_item=stored, created_by="system",
                score=9, score_breakdown={"color": 3}, status=status,
            )

    def test_staff_confirm_sets_reviewer_and_matches_the_report(self):
        lost = self.make_lost()
        suggestion = self.make_suggestion(lost, self.make_stored())
        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_CONFIRMED,
        )
        suggestion.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual(suggestion.status, "confirmed")
        self.assertEqual(suggestion.reviewed_by, self.staff)
        self.assertIsNotNone(suggestion.reviewed_at)
        self.assertEqual(lost.status, "matched")

    def test_reporter_confirm_without_a_staff_reviewer(self):
        # The bot passes reviewer=None; the timestamp is still recorded.
        lost = self.make_lost()
        suggestion = self.make_suggestion(lost, self.make_stored())
        apply_decision(suggestion, "confirm")
        suggestion.refresh_from_db()
        lost.refresh_from_db()
        self.assertIsNone(suggestion.reviewed_by)
        self.assertIsNotNone(suggestion.reviewed_at)
        self.assertEqual(lost.status, "matched")

    def test_confirming_twice_is_a_noop(self):
        lost = self.make_lost()
        suggestion = self.make_suggestion(lost, self.make_stored())
        apply_decision(suggestion, "confirm", reviewer=self.staff)
        suggestion.refresh_from_db()
        first_review = suggestion.reviewed_at
        self.assertEqual(apply_decision(suggestion, "confirm"), OUTCOME_NOOP)
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.reviewed_at, first_review)
        self.assertEqual(suggestion.status, "confirmed")

    def test_reject_undoes_a_confirmation_and_reopens_the_report(self):
        lost = self.make_lost()
        suggestion = self.make_suggestion(lost, self.make_stored())
        apply_decision(suggestion, "confirm", reviewer=self.staff)
        self.assertEqual(
            apply_decision(suggestion, "reject", reviewer=self.staff),
            OUTCOME_REJECTED,
        )
        suggestion.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual(suggestion.status, "rejected")
        self.assertEqual(lost.status, "open")

    def test_rejecting_one_confirmation_keeps_the_report_matched(self):
        lost = self.make_lost()
        first = self.make_suggestion(lost, self.make_stored(title="first item"))
        second = self.make_suggestion(lost, self.make_stored(title="second item"))
        apply_decision(first, "confirm", reviewer=self.staff)
        apply_decision(second, "confirm", reviewer=self.staff)
        apply_decision(first, "reject", reviewer=self.staff)
        lost.refresh_from_db()
        self.assertEqual(lost.status, "matched")

    def test_rejecting_an_already_rejected_row_is_a_noop(self):
        lost = self.make_lost()
        suggestion = self.make_suggestion(lost, self.make_stored())
        apply_decision(suggestion, "reject", reviewer=self.staff)
        self.assertEqual(apply_decision(suggestion, "reject"), OUTCOME_NOOP)

    def test_confirming_a_second_match_auto_rejects_the_first(self):
        lost = self.make_lost()
        first = self.make_suggestion(lost, self.make_stored(title="first item"))
        second = self.make_suggestion(lost, self.make_stored(title="second item"))
        self.assertEqual(
            apply_decision(first, "confirm", reviewer=self.staff), OUTCOME_CONFIRMED
        )
        self.assertEqual(
            apply_decision(second, "confirm", reviewer=self.staff), OUTCOME_CONFIRMED
        )
        first.refresh_from_db()
        second.refresh_from_db()
        lost.refresh_from_db()
        self.assertEqual(first.status, "rejected")
        self.assertEqual(second.status, "confirmed")
        self.assertEqual(lost.status, "matched")

    def test_closed_report_blocks_any_decision(self):
        for status in ("returned", "cancelled", "expired"):
            with self.subTest(status=status):
                lost = self.make_lost()
                LostReport.objects.filter(pk=lost.pk).update(status=status)
                lost.refresh_from_db()
                suggestion = self.make_suggestion(
                    lost, self.make_stored(title=f"{status} item")
                )
                self.assertEqual(
                    apply_decision(suggestion, "confirm", reviewer=self.staff),
                    OUTCOME_REPORT_CLOSED,
                )
                self.assertEqual(
                    apply_decision(suggestion, "reject", reviewer=self.staff),
                    OUTCOME_REPORT_CLOSED,
                )
                suggestion.refresh_from_db()
                self.assertEqual(suggestion.status, "suggested")

    def test_confirm_refuses_an_item_no_longer_in_storage(self):
        lost = self.make_lost()
        item = self.make_stored()
        suggestion = self.make_suggestion(lost, item)
        StoredItem.objects.filter(pk=item.pk).update(status="returned")
        suggestion = MatchSuggestion.objects.get(pk=suggestion.pk)
        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_ITEM_UNAVAILABLE,
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "suggested")

    def test_confirm_refuses_a_closed_found_report_source(self):
        lost = self.make_lost()
        found = self.make_found(location=self.loc_sport)
        with disabled():
            suggestion = MatchSuggestion.objects.create(
                lost_report=lost, stored_item=None, found_report=found,
                created_by="system", score=8, score_breakdown={"color": 3},
            )
        FoundReport.objects.filter(pk=found.pk).update(status="cancelled")
        suggestion = MatchSuggestion.objects.get(pk=suggestion.pk)
        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_SOURCE_UNAVAILABLE,
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "suggested")

    def test_two_confirmed_rows_are_blocked_at_the_database_level(self):
        lost = self.make_lost()
        first = self.make_suggestion(lost, self.make_stored(title="first item"))
        second = self.make_suggestion(lost, self.make_stored(title="second item"))
        with disabled():
            MatchSuggestion.objects.filter(pk=first.pk).update(status="confirmed")
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    MatchSuggestion.objects.filter(pk=second.pk).update(
                        status="confirmed"
                    )


class FoundSourceDecisionTests(MatchingTestBase):
    """A suggestion that only points at a found report must resolve the
    physical item when the finder already handed it in, so the handover can
    find the confirmed claim."""

    def make_found_suggestion(self, lost, found):
        with disabled():
            return MatchSuggestion.objects.create(
                lost_report=lost, found_report=found, created_by="user",
                score=5, score_breakdown={"source": "user_button"},
            )

    def registered_found(self):
        found = self.make_found(location=self.loc_sport)
        FoundReport.objects.filter(pk=found.pk).update(status="registered")
        return found

    def test_confirm_attaches_the_registered_item(self):
        lost = self.make_lost()
        found = self.registered_found()
        item = self.make_stored(found=found)
        suggestion = self.make_found_suggestion(lost, found)

        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_CONFIRMED,
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.stored_item_id, item.pk)
        self.assertEqual(suggestion.found_report_id, found.pk)

    def test_confirm_refuses_when_the_linked_item_left_storage(self):
        lost = self.make_lost()
        found = self.registered_found()
        item = self.make_stored(found=found)
        StoredItem.objects.filter(pk=item.pk).update(status="returned")

        suggestion = self.make_found_suggestion(lost, found)
        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_ITEM_UNAVAILABLE,
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, "suggested")
        self.assertIsNone(suggestion.stored_item_id)

    def test_confirm_merges_a_duplicate_item_pair_suggestion(self):
        lost = self.make_lost()
        found = self.registered_found()
        item = self.make_stored(found=found)
        with disabled():
            duplicate = MatchSuggestion.objects.create(
                lost_report=lost, stored_item=item, created_by="system",
                score=9, score_breakdown={"color": 3},
            )
        suggestion = self.make_found_suggestion(lost, found)

        self.assertEqual(
            apply_decision(suggestion, "confirm", reviewer=self.staff),
            OUTCOME_CONFIRMED,
        )
        suggestion.refresh_from_db()
        self.assertEqual(suggestion.stored_item_id, item.pk)
        self.assertFalse(MatchSuggestion.objects.filter(pk=duplicate.pk).exists())


class SuggestionSourceTests(MatchingTestBase):
    """The worker dedupes on both the stored item and its found report."""

    def test_found_report_ids_are_reported(self):
        lost = self.make_lost()
        found = self.make_found(location=self.loc_sport)
        self.make_stored(found=found)
        with disabled():
            MatchSuggestion.objects.create(
                lost_report=lost, found_report=found, created_by="user", score=5,
            )
        item_ids, found_ids = suggestion_sources(lost)
        self.assertEqual(item_ids, set())
        self.assertEqual(found_ids, {found.pk})

    def test_relinked_rows_report_both_ids(self):
        lost = self.make_lost()
        found = self.make_found(location=self.loc_sport)
        item = self.make_stored(found=found)
        with disabled():
            MatchSuggestion.objects.create(
                lost_report=lost, stored_item=item, found_report=found,
                created_by="user", score=5,
            )
        item_ids, found_ids = suggestion_sources(lost)
        self.assertEqual(item_ids, {item.pk})
        self.assertEqual(found_ids, {found.pk})


class ExpiredReportSuggestionTests(MatchingTestBase):
    def test_expiring_a_report_rejects_its_pending_suggestions(self):
        lost = self.make_lost(days_ago=120)
        item = self.make_stored()
        with disabled():
            suggestion = MatchSuggestion.objects.create(
                lost_report=lost, stored_item=item, created_by="system", score=9,
            )

        expired, closed = close_expired_lost_reports()

        self.assertEqual([report.pk for report in expired], [lost.pk])
        self.assertEqual(closed, 1)
        lost.refresh_from_db()
        suggestion.refresh_from_db()
        self.assertEqual(lost.status, "expired")
        self.assertEqual(suggestion.status, "rejected")
        self.assertIsNotNone(suggestion.reviewed_at)

    def test_recent_reports_are_untouched(self):
        lost = self.make_lost(days_ago=3)
        with disabled():
            suggestion = MatchSuggestion.objects.create(
                lost_report=lost, stored_item=self.make_stored(),
                created_by="system", score=9,
            )
        expired, closed = close_expired_lost_reports()
        self.assertEqual(expired, [])
        self.assertEqual(closed, 0)
        lost.refresh_from_db()
        suggestion.refresh_from_db()
        self.assertEqual(lost.status, "open")
        self.assertEqual(suggestion.status, "suggested")


class ActionableSuggestionsTests(MatchingTestBase):
    """``MatchSuggestion.objects.actionable()`` gates the dashboard, digest and
    review queue, so closed work never shows up as pending."""

    def make_suggestion(self, lost, stored=None, found=None):
        with disabled():
            return MatchSuggestion.objects.create(
                lost_report=lost, stored_item=stored, found_report=found,
                created_by="system", score=9, score_breakdown={"color": 3},
            )

    def test_open_report_with_stored_item_is_actionable(self):
        self.make_suggestion(self.make_lost(), stored=self.make_stored())
        self.assertEqual(MatchSuggestion.objects.actionable().count(), 1)

    def test_closed_report_is_not_actionable(self):
        lost = self.make_lost()
        self.make_suggestion(lost, stored=self.make_stored())
        LostReport.objects.filter(pk=lost.pk).update(status="returned")
        self.assertEqual(MatchSuggestion.objects.actionable().count(), 0)

    def test_disposed_item_is_not_actionable(self):
        item = self.make_stored()
        self.make_suggestion(self.make_lost(), stored=item)
        StoredItem.objects.filter(pk=item.pk).update(status="disposed")
        self.assertEqual(MatchSuggestion.objects.actionable().count(), 0)

    def test_found_report_source_stays_actionable_while_registered(self):
        found = self.make_found(location=self.loc_sport)
        FoundReport.objects.filter(pk=found.pk).update(status="registered")
        self.make_suggestion(self.make_lost(), found=found)
        self.assertEqual(MatchSuggestion.objects.actionable().count(), 1)
        FoundReport.objects.filter(pk=found.pk).update(status="returned")
        self.assertEqual(MatchSuggestion.objects.actionable().count(), 0)


class MatchReviewTemplateTests(MatchingTestBase):
    """The review queue hides the Confirm/Reject buttons once a decision can
    no longer be applied, so rare states do not offer a dead action."""

    def make_suggestion(self, lost, stored):
        with disabled():
            return MatchSuggestion.objects.create(
                lost_report=lost, stored_item=stored, created_by="system",
                score=9, score_breakdown={"color": 3},
            )

    def test_actionable_suggestion_shows_decision_buttons(self):
        self.make_suggestion(self.make_lost(), self.make_stored())
        self.client.force_login(self.staff)
        response = self.client.get(reverse("reports_match_review"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="confirm"')

    def test_closed_report_hides_decision_buttons(self):
        lost = self.make_lost()
        self.make_suggestion(lost, self.make_stored())
        LostReport.objects.filter(pk=lost.pk).update(status="cancelled")
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse("reports_match_review"), {"status": "all"}
        )
        self.assertEqual(response.status_code, 200)
        rows = [row for group in response.context["groups"] for row in group["rows"]]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["can_decide"])
        self.assertNotContains(response, 'value="confirm"')
