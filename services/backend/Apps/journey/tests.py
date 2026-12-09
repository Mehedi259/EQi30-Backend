from datetime import timedelta

from django.core.management import call_command
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from Apps.abilities.models import Ability

from .models import AnonymousOnboardingSession, AssessmentResult

PASSWORD = "Sup3r-secret-pass!"

# Codes in seed order; the AI recommendation used in tests reverses nothing,
# while the custom order puts STRESS_MANAGEMENT first.
CODES = [
    "SELF_MANAGEMENT",
    "INTERPERSONAL_MANAGEMENT",
    "STRESS_MANAGEMENT",
    "SPIRIT_MANAGEMENT",
    "EXECUTIVE_FUNCTION",
    "DECISION_MAKING",
]
AI_PRIORITIES = {code: i + 1 for i, code in enumerate(CODES)}
CUSTOM_ORDER = [
    "STRESS_MANAGEMENT",
    "SELF_MANAGEMENT",
    "INTERPERSONAL_MANAGEMENT",
    "SPIRIT_MANAGEMENT",
    "EXECUTIVE_FUNCTION",
    "DECISION_MAKING",
]


class OnboardingToJourneyFlowTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_eqi30", "--demo-content")

    def create_session(self):
        response = self.client.post("/api/v1/onboarding/session/")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return response.data["session_uuid"]

    def submit_assessment(self, session_uuid):
        payload = {
            "results": [
                {"competency": code, "score": 50 + i, "ai_priority": AI_PRIORITIES[code]}
                for i, code in enumerate(CODES)
            ]
        }
        return self.client.post(
            f"/api/v1/onboarding/{session_uuid}/assessment/", payload, format="json"
        )

    def test_full_flow_assessment_to_dashboard(self):
        session_uuid = self.create_session()

        # --- AI assessment ---
        response = self.submit_assessment(session_uuid)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["results"]), 6)

        # Duplicate priorities are rejected.
        bad = self.client.patch(
            f"/api/v1/onboarding/{session_uuid}/priorities/",
            {
                "journey_type": "CUSTOM",
                "priorities": [
                    {"competency": code, "priority": 1} for code in CODES
                ],
            },
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        # --- Custom priorities (ai_priority must survive untouched) ---
        response = self.client.patch(
            f"/api/v1/onboarding/{session_uuid}/priorities/",
            {
                "journey_type": "CUSTOM",
                "priorities": [
                    {"competency": code, "priority": i + 1}
                    for i, code in enumerate(CUSTOM_ORDER)
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for entry in response.data["results"]:
            self.assertEqual(entry["ai_priority"], AI_PRIORITIES[entry["competency"]])

        # --- Growth pace + practice time ---
        response = self.client.put(
            f"/api/v1/onboarding/{session_uuid}/growth-plan/",
            {"growth_plan": "MEDIUM"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.put(
            f"/api/v1/onboarding/{session_uuid}/practice-time/",
            {"practice_time": "MORNING"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # --- Registration claims the session; tokens come after email verification ---
        reg_response = self.client.post(
            "/api/v1/auth/register/",
            {
                "email": "journey@example.com",
                "password": PASSWORD,
                "full_name": "Journey Tester",
                "session_uuid": session_uuid,
            },
            format="json",
        )
        self.assertEqual(reg_response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(reg_response.data["onboarding_claimed"])

        # Verify email OTP to activate the account and receive tokens.
        from Apps.users.models import EmailVerificationOTP
        from django.contrib.auth import get_user_model
        _User = get_user_model()
        _user = _User.objects.get(email="journey@example.com")
        email_otp = EmailVerificationOTP.objects.get(user=_user)
        verify_response = self.client.post(
            "/api/v1/auth/verify-email/",
            {"email": "journey@example.com", "otp": email_otp.code},
            format="json",
        )
        self.assertEqual(verify_response.status_code, status.HTTP_200_OK)
        access = verify_response.data["tokens"]["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

        session = AnonymousOnboardingSession.objects.get(session_uuid=session_uuid)
        self.assertEqual(session.status, AnonymousOnboardingSession.Status.CLAIMED)
        self.assertEqual(AssessmentResult.objects.filter(session=session).count(), 0)
        self.assertEqual(
            AssessmentResult.objects.filter(user__email="journey@example.com").count(), 6
        )

        # --- Personalized journey follows the custom order ---
        response = self.client.get("/api/v1/journey/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["journey"]["journey_type"], "CUSTOM")
        section_codes = [s["competency"]["code"] for s in response.data["sections"]]
        self.assertEqual(section_codes, CUSTOM_ORDER)
        self.assertTrue(all(len(s["abilities"]) == 5 for s in response.data["sections"]))

        # --- Today: MEDIUM pace → 2 sessions on day 1, from priority-1 competency ---
        response = self.client.get("/api/v1/journey/today/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["journey"]["current_day"], 1)
        self.assertEqual(len(response.data["sessions"]), 2)
        self.assertEqual(
            {s["competency"]["code"] for s in response.data["sessions"]},
            {"STRESS_MANAGEMENT"},
        )
        self.assertTrue(all(s["has_content"] for s in response.data["sessions"]))
        first = response.data["sessions"][0]

        # --- Learning content is served from the backend ---
        response = self.client.get(
            f"/api/v1/abilities/{first['ability']['id']}/days/{first['content_day']}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("teaching_content", response.data)

        # --- Completing a session updates progress and awards First Step ---
        response = self.client.post(f"/api/v1/sessions/{first['session_id']}/complete/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["session"]["status"], "COMPLETED")
        self.assertIn("First Step", [b["name"] for b in response.data["new_badges"]])

        # Completing again is idempotent (no duplicate badges).
        response = self.client.post(f"/api/v1/sessions/{first['session_id']}/complete/")
        self.assertEqual(response.data["new_badges"], [])

        # --- Reflection ---
        response = self.client.post(
            f"/api/v1/sessions/{first['session_id']}/reflection/",
            {"response": "Calmer", "reflection_text": "Felt easier than expected."},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # --- Weekly check-in ---
        response = self.client.post(
            "/api/v1/check-ins/weekly/",
            {"week_number": 1, "answers": {"mood": "good"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # --- Dashboard + tracker reflect real completion records ---
        response = self.client.get("/api/v1/home/dashboard/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["user"]["name"], "Journey Tester")
        self.assertEqual(response.data["completed_activities"], 1)
        self.assertEqual(response.data["streak_days"], 1)
        self.assertEqual(response.data["badges"], 1)
        self.assertEqual(response.data["today"]["sessions_remaining"], 1)

        response = self.client.get("/api/v1/progress/tracker/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["overall"]["completed_abilities"], 1)
        self.assertEqual(response.data["competencies"][0]["competency"]["code"], "STRESS_MANAGEMENT")
        self.assertEqual(response.data["competencies"][0]["completed_abilities"], 1)
        self.assertEqual(len(response.data["badges"]["earned"]), 1)

        # --- History ---
        response = self.client.get("/api/v1/journey/history/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["status"], "IN_PROGRESS")

    def test_expired_session_returns_410_and_data_is_deleted(self):
        session_uuid = self.create_session()
        self.submit_assessment(session_uuid)
        AnonymousOnboardingSession.objects.filter(session_uuid=session_uuid).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.submit_assessment(session_uuid)
        self.assertEqual(response.status_code, status.HTTP_410_GONE)
        self.assertFalse(
            AnonymousOnboardingSession.objects.filter(session_uuid=session_uuid).exists()
        )
        self.assertEqual(AssessmentResult.objects.count(), 0)

    def test_expired_session_claim_fails_but_registration_succeeds(self):
        session_uuid = self.create_session()
        self.submit_assessment(session_uuid)
        AnonymousOnboardingSession.objects.filter(session_uuid=session_uuid).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self.client.post(
            "/api/v1/auth/register/",
            {"email": "late@example.com", "password": PASSWORD, "session_uuid": session_uuid},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.data["onboarding_claimed"])

    def test_assessment_requires_all_competencies(self):
        session_uuid = self.create_session()
        response = self.client.post(
            f"/api/v1/onboarding/{session_uuid}/assessment/",
            {"results": [{"competency": "SELF_MANAGEMENT", "score": 50, "ai_priority": 1}]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_assessment_submission_with_raw_answers(self):
        session_uuid = self.create_session()
        payload = {
            "mode": "long",
            "answers": [
                {"item_id": i, "value": 8.0}
                for i in range(1, 103)
            ],
        }
        response = self.client.post(
            f"/api/v1/onboarding/{session_uuid}/assessment/", payload, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["results"]), 6)
        priorities = {r["ai_priority"] for r in response.data["results"]}
        self.assertEqual(priorities, {1, 2, 3, 4, 5, 6})

    def test_assessment_submission_with_short_raw_answers(self):
        session_uuid = self.create_session()
        payload = {
            "mode": "short",
            "answers": [
                {"item_id": i, "value": 6.0 if i <= 8 else 8.0}
                for i in range(1, 49)
            ],
        }
        response = self.client.post(
            f"/api/v1/onboarding/{session_uuid}/assessment/", payload, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(response.data["results"]), 6)
        by_code = {r["competency"]: r for r in response.data["results"]}
        self.assertEqual(by_code["SELF_MANAGEMENT"]["ai_priority"], 1)

    def test_ability_order_onboarding_claim_and_live_reordering(self):
        session_uuid = self.create_session()
        self.submit_assessment(session_uuid)
        self.client.put(
            f"/api/v1/onboarding/{session_uuid}/growth-plan/",
            {"growth_plan": "MEDIUM"},
            format="json",
        )

        # Pick cross-competency abilities: Planning (Executive) + Emotional Awareness (Self-Mgmt)
        planning = Ability.objects.get(name="Planning")
        em_awareness = Ability.objects.get(name="Emotional Awareness")
        empathy = Ability.objects.get(name="Empathy")

        get_res = self.client.get(
            f"/api/v1/onboarding/{session_uuid}/abilities/?view=recommended"
        )
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(get_res.data["abilities"]), 30)
        self.assertEqual(get_res.data["abilities_per_day"], 2)

        put_res = self.client.put(
            f"/api/v1/onboarding/{session_uuid}/abilities/",
            {"ability_ids": [planning.id, em_awareness.id]},
            format="json",
        )
        self.assertEqual(put_res.status_code, status.HTTP_200_OK)
        self.assertEqual(put_res.data["ability_order"], [planning.id, em_awareness.id])

        # Register & verify
        reg_res = self.client.post(
            "/api/v1/auth/register/",
            {"email": "stack@example.com", "password": PASSWORD, "session_uuid": session_uuid},
            format="json",
        )
        self.assertEqual(reg_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(reg_res.data["onboarding_claimed"])

        from django.contrib.auth import get_user_model
        user = get_user_model().objects.get(email="stack@example.com")
        user.is_active = True
        user.save(update_fields=["is_active"])
        self.client.force_authenticate(user=user)

        today_res = self.client.get("/api/v1/journey/today/")
        self.assertEqual(today_res.status_code, status.HTTP_200_OK)
        today_ids = [s["ability"]["id"] for s in today_res.data["sessions"]]
        self.assertEqual(today_ids, [planning.id, em_awareness.id])

        # Complete first session (Planning), then reorder pending ability slot to Empathy
        first_session_id = today_res.data["sessions"][0]["session_id"]
        self.client.post(
            f"/api/v1/sessions/{first_session_id}/complete/", {}, format="json"
        )

        reorder_res = self.client.put(
            "/api/v1/journey/abilities/order/",
            {"ability_ids": [planning.id, empathy.id]},
            format="json",
        )
        self.assertEqual(reorder_res.status_code, status.HTTP_200_OK)
        new_today_ids = [s["ability"]["id"] for s in reorder_res.data["today"]["sessions"]]
        self.assertIn(planning.id, new_today_ids)
        self.assertIn(empathy.id, new_today_ids)
        self.assertNotIn(em_awareness.id, new_today_ids)

    def test_day_slots_continue_picked_abilities_across_days(self):
        from Apps.journey.models import GrowthPlan, JourneyType, UserJourney
        from Apps.journey.services import build_today_sessions, day_slots
        from Apps.learning.models import AbilityDayContent, UserDailySession
        from Apps.profiles.models import UserProfile
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(
            email="persist_test@example.com",
            password=PASSWORD,
            is_active=True,
        )
        first_ab = Ability.objects.get(name="Empathy")
        second_ab = Ability.objects.get(name="Verbal Expression")
        third_ab = Ability.objects.get(name="Planning")
        medium_plan = GrowthPlan.objects.get(code="MEDIUM")
        UserProfile.objects.update_or_create(
            user=user,
            defaults={
                "growth_plan": medium_plan,
                "ability_order": [first_ab.id, second_ab.id, third_ab.id],
            },
        )
        journey = UserJourney.objects.create(
            user=user,
            journey_type=JourneyType.AI_RECOMMENDED,
            status=UserJourney.Status.IN_PROGRESS,
            start_date=timezone.localdate() - timedelta(days=1),
            current_day=2,
        )
        for ab in (first_ab, second_ab):
            AbilityDayContent.objects.get_or_create(
                ability=ab,
                day_number=2,
                defaults={"title": f"{ab.name} Day 2", "estimated_minutes": 5},
            )

        # Complete day 1 of both picked abilities on journey day 1.
        for ab in (first_ab, second_ab):
            UserDailySession.objects.create(
                user=user,
                journey=journey,
                ability=ab,
                day_number=1,
                content_day=1,
                status=UserDailySession.Status.COMPLETED,
            )

        slots = day_slots(journey, 2, [first_ab, second_ab, third_ab], day=2)
        self.assertEqual(slots, [(first_ab, 2), (second_ab, 2)])
        today_sessions = build_today_sessions(user, journey)
        self.assertEqual([s.ability_id for s in today_sessions], [first_ab.id, second_ab.id])
        self.assertEqual([s.content_day for s in today_sessions], [2, 2])

