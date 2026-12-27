from fastapi import APIRouter, Depends, HTTPException
from database import get_db, log_timing
from auth import get_current_user
from models.lesson import AnswerSubmit, AnswerResult
from pydantic import BaseModel, Field
from services.grading import grade_lesson
from services.reviews import sm2, today_eat
from services.streaks import effective_streak, next_streak
from services.subscriptions import (
    is_premium,
    require_lesson_access,
    unit_requires_subscription,
)
from typing import List, Optional
from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError
import datetime

router = APIRouter(prefix="/api", tags=["lessons"])

_PUBLISHED_FILTER = {"$nin": ["draft", "rejected", "pending_review"]}


# ── Languages ──────────────────────────────────────────────────────────────────

@router.get("/languages")
async def list_languages():
    db = get_db()
    with log_timing("list_languages query"):
        languages = await db.languages.find().to_list(100)
    for lang in languages:
        lang["_id"] = str(lang["_id"])
    return languages


@router.get("/languages/{language_id}")
async def get_language(language_id: str):
    db = get_db()
    lang = await db.languages.find_one({"id": language_id})
    if not lang:
        raise HTTPException(status_code=404, detail="Language not found")
    lang["_id"] = str(lang["_id"])
    return lang


# ── Cultural Notes ─────────────────────────────────────────────────────────────

@router.get("/languages/{language_id}/cultural-notes")
async def list_cultural_notes(language_id: str):
    db = get_db()
    notes = await db.cultural_notes.find({"language_id": language_id}).sort("_id", 1).to_list(200)
    for note in notes:
        note["_id"] = str(note["_id"])
    return notes


# ── Leaderboard ────────────────────────────────────────────────────────────────

@router.get("/leaderboard/{language_id}")
async def get_leaderboard(language_id: str):
    """Top 20 users sorted by language-specific XP."""
    db = get_db()
    lang_xp_field = f"language_xp.{language_id}"
    users = await db.users.find(
        {
            "$and": [
                {lang_xp_field: {"$exists": True}},
                {lang_xp_field: {"$gt": 0}},
                {"role": {"$nin": ["admin", "tutor"]}},
            ]
        },
        {"name": 1, "language_xp": 1, "streak": 1, "avatar_url": 1, "last_activity_date": 1}
    ).sort(lang_xp_field, -1).to_list(20)
    return [
        {
            "id": str(u["_id"]),
            "name": u.get("name", "Learner"),
            "xp": u.get("language_xp", {}).get(language_id, 0),
            "streak": effective_streak(u),
            "avatar_url": u.get("avatar_url"),
        }
        for u in users
    ]


# ── Units (with embedded lessons for dashboard) ────────────────────────────────

@router.get("/languages/{language_id}/units")
async def list_units(language_id: str, current_user=Depends(get_current_user)):
    db = get_db()
    with log_timing(f"list_units[{language_id}] total"):
        with log_timing(f"list_units[{language_id}] units query"):
            units = await db.units.find({"language_id": language_id}).sort("order", 1).to_list(50)

        # With PAYWALL_ENABLED off, every unit comes back unlocked with its
        # lessons attached.
        subscribed = is_premium(current_user)
        unlocked_unit_ids = []
        for unit in units:
            unit["_id"] = str(unit["_id"])
            unit["locked"] = unit_requires_subscription(unit) and not subscribed
            if not unit["locked"]:
                unlocked_unit_ids.append(unit["id"])

        # Fetch the lessons for every unlocked unit in a single aggregation
        # round trip (previously one query per unit).
        lessons_by_unit = {}
        if unlocked_unit_ids:
            pipeline = [
                {"$match": {"unit_id": {"$in": unlocked_unit_ids}, "status": _PUBLISHED_FILTER}},
                {"$sort": {"order": 1}},
                {"$project": {"questions": 0, "_id": 0}},
                {"$group": {"_id": "$unit_id", "lessons": {"$push": "$$ROOT"}}},
                {"$project": {"lessons": {"$slice": ["$lessons", 50]}}},
            ]
            with log_timing(f"list_units[{language_id}] lessons aggregation"):
                grouped = await db.lessons.aggregate(pipeline).to_list(50)
            lessons_by_unit = {g["_id"]: g["lessons"] for g in grouped}

        for unit in units:
            unit["lessons"] = [] if unit["locked"] else lessons_by_unit.get(unit["id"], [])
    return units


# ── Lessons ────────────────────────────────────────────────────────────────────

@router.get("/units/{unit_id}/lessons")
async def list_lessons(unit_id: str, current_user=Depends(get_current_user)):
    db = get_db()
    await require_lesson_access(db, {'unit_id': unit_id}, current_user)
    lessons = await db.lessons.find(
        {"unit_id": unit_id, "status": _PUBLISHED_FILTER},
        {"questions": 0}
    ).sort("order", 1).to_list(50)
    for lesson in lessons:
        lesson["_id"] = str(lesson["_id"])
    return lessons


@router.get("/lessons/{lesson_id}")
async def get_lesson(lesson_id: str, current_user=Depends(get_current_user)):
    db = get_db()
    lesson = await db.lessons.find_one({"id": lesson_id})
    await require_lesson_access(db, lesson, current_user)
    if not lesson or lesson.get("status") in ("draft", "rejected", "pending_review"):
        raise HTTPException(status_code=404, detail="Lesson not found")
    lesson["_id"] = str(lesson["_id"])
    for q in lesson.get("questions", []):
        q.pop("correct_answer_id", None)
    # Inject language_code (e.g. "yo") so the frontend TTS system has the right BCP-47 code.
    # Lessons store unit_id, not language_id directly, so we walk unit → language.
    if lesson.get("unit_id"):
        unit = await db.units.find_one({"id": lesson["unit_id"]}, {"language_id": 1})
        if unit:
            lang = await db.languages.find_one(
                {"id": unit["language_id"]}, {"code": 1, "id": 1}
            )
            if lang:
                lesson["language_code"] = lang.get("code")
                lesson["language_id"] = unit["language_id"]
    return lesson


# ── Answer Submission ──────────────────────────────────────────────────────────

@router.post("/lessons/answer", response_model=AnswerResult)
async def submit_answer(body: AnswerSubmit, current_user=Depends(get_current_user)):
    db = get_db()

    lesson = await db.lessons.find_one({"id": body.lesson_id})
    await require_lesson_access(db, lesson, current_user)
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")

    question = next((q for q in lesson["questions"] if q["id"] == body.question_id), None)
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")

    correct = question["correct_answer_id"] == body.answer_id
    # XP is NOT awarded here. It used to be granted per correct answer, which
    # meant an answer could be resubmitted for more XP. All XP now comes from
    # the one-shot lesson completion below.
    xp_earned = 0

    await db.progress.update_one(
        {"user_id": str(current_user["_id"]), "lesson_id": body.lesson_id},
        {
            "$inc": {"attempts": 1},
            "$set": {"last_attempted": datetime.datetime.utcnow()},
            "$setOnInsert": {"completed": False, "score": 0},
        },
        upsert=True
    )

    return AnswerResult(
        correct=correct,
        correct_answer_id=question["correct_answer_id"],
        xp_earned=xp_earned,
    )


# ── Lesson Completion (Gap 3 + Gap 5) ─────────────────────────────────────────

class QuestionResult(BaseModel):
    question_id: str
    correct: bool
    answer_given: str
    correct_answer: Optional[str] = None


class SubmittedAnswer(BaseModel):
    question_id: str
    answer_id: Optional[str] = None
    answer_text: Optional[str] = None


class LessonCompleteBody(BaseModel):
    # `answers` is the current path: the client posts everything at the end and
    # the server grades. `score` / `questions_attempted` remain for reading
    # lessons (no questions) and for older clients.
    answers: List[SubmittedAnswer] = []
    score: Optional[int] = Field(default=None, ge=0, le=100)
    questions_attempted: List[QuestionResult] = []


async def _next_lesson(db, lesson: dict) -> dict:
    """Where the learner should go next: next lesson, next unit, or done."""
    unit = await db.units.find_one({"id": lesson.get("unit_id")}) if lesson.get("unit_id") else None
    if not unit:
        return {"next_lesson_id": None, "course_complete": False}

    siblings = await db.lessons.find(
        {"unit_id": unit["id"], "status": _PUBLISHED_FILTER},
        {"id": 1, "title": 1, "order": 1, "_id": 0},
    ).sort("order", 1).to_list(200)
    ids = [l["id"] for l in siblings]
    if lesson["id"] in ids:
        index = ids.index(lesson["id"])
        if index + 1 < len(siblings):
            nxt = siblings[index + 1]
            return {
                "next_lesson_id": nxt["id"], "next_lesson_title": nxt.get("title"),
                "next_unit_id": unit["id"], "language_id": unit.get("language_id"),
                "course_complete": False,
            }

    # Last lesson of the unit — fall through to the first lesson of the next.
    later_units = await db.units.find(
        {"language_id": unit.get("language_id"), "order": {"$gt": unit.get("order", 0)}},
        {"id": 1, "order": 1, "_id": 0},
    ).sort("order", 1).to_list(100)
    for candidate in later_units:
        first = await db.lessons.find(
            {"unit_id": candidate["id"], "status": _PUBLISHED_FILTER},
            {"id": 1, "title": 1, "order": 1, "_id": 0},
        ).sort("order", 1).to_list(1)
        if first:
            return {
                "next_lesson_id": first[0]["id"], "next_lesson_title": first[0].get("title"),
                "next_unit_id": candidate["id"], "language_id": unit.get("language_id"),
                "course_complete": False,
            }

    return {
        "next_lesson_id": None, "next_lesson_title": None, "next_unit_id": None,
        "language_id": unit.get("language_id"), "course_complete": True,
    }


async def _run_transaction(db, operation):
    async with await db.client.start_session() as session:
        return await session.with_transaction(operation)


def _session_options(session):
    return {"session": session} if session is not None else {}


async def _ensure_progress_record(db, user_id: str, lesson_id: str):
    try:
        await db.progress.update_one(
            {"user_id": user_id, "lesson_id": lesson_id},
            {"$setOnInsert": {"completed": False, "score": 0}},
            upsert=True,
        )
    except DuplicateKeyError:
        # Another completion request inserted the unique progress record first.
        pass


@router.post("/lessons/{lesson_id}/complete")
async def complete_lesson(
    lesson_id: str,
    body: LessonCompleteBody,
    current_user=Depends(get_current_user),
):
    db = get_db()
    user_id = str(current_user["_id"])
    user_oid = ObjectId(user_id)
    now = datetime.datetime.utcnow()
    lesson = await db.lessons.find_one({'id': lesson_id})
    await require_lesson_access(db, lesson, current_user)

    # Grade here, never on the client: correct_answer_id is stripped from the
    # lesson payload, so this is the only place the truth lives.
    questions = lesson.get("questions", []) if lesson else []
    results: List[dict] = []
    if body.answers:
        results, score = grade_lesson(questions, body.answers)
    elif body.score is not None:
        score = body.score
    else:
        score = 0

    # Per-question accuracy is still recorded, for the spaced-repetition data.
    attempted = [
        {
            "question_id": r["question_id"],
            "correct": r["correct"],
            "answer_given": r["answer_given"],
            "correct_answer": r["correct_answer_id"],
        }
        for r in results
    ] or [q.model_dump() for q in body.questions_attempted]

    language_id = None
    if lesson and lesson.get("unit_id"):
        unit = await db.units.find_one({"id": lesson["unit_id"]}, {"language_id": 1})
        if unit:
            language_id = unit.get("language_id")

    await _ensure_progress_record(db, user_id, lesson_id)

    async def save_completion(session):
        session_options = _session_options(session)
        previous = await db.progress.find_one(
            {"user_id": user_id, "lesson_id": lesson_id},
            **session_options,
        ) or {}
        schedule = previous.get("review_schedule") or {}
        ease_factor, interval = sm2(
            schedule.get("ease_factor", 2.5),
            schedule.get("interval_days", 0),
            score,
        )

        await db.progress.update_one(
            {"user_id": user_id, "lesson_id": lesson_id},
            {
                "$set": {
                    "completed": True,
                    "score": score,
                    "last_attempted": now,
                    "questions_attempted": attempted,
                    "review_schedule": {
                        "next_review_date": (
                            today_eat() + datetime.timedelta(days=interval)
                        ).isoformat(),
                        "interval_days": interval,
                        "ease_factor": ease_factor,
                    },
                },
                "$inc": {"attempts": 1},
            },
            **session_options,
        )

        # Progress and XP share this transaction so concurrent completions can
        # never award the same lesson bonus twice.
        already_completed = bool(previous.get("completed"))
        bonus_xp = 0 if already_completed else lesson.get("xp_reward", 10)
        if bonus_xp:
            inc_payload = {"xp": bonus_xp}
            if language_id:
                inc_payload[f"language_xp.{language_id}"] = bonus_xp
            await db.users.update_one(
                {"_id": user_oid},
                {"$inc": inc_payload},
                **session_options,
            )

        user = await db.users.find_one({"_id": user_oid}, **session_options)
        if not user:
            raise HTTPException(status_code=401, detail="User not found")

        # Streak changes and badge awards are committed with progress and XP.
        current_streak = effective_streak(user)
        new_streak = next_streak(user)
        await db.users.update_one(
            {"_id": user_oid},
            {"$set": {"streak": new_streak, "last_activity_date": now}},
            **session_options,
        )

        completed_count = await db.progress.count_documents(
            {"user_id": user_id, "completed": True},
            **session_options,
        )
        current_xp = user.get("xp", 0)
        existing_badges = set(user.get("earned_badges", []))
        badges_cursor = db.badges.find({}, **session_options)
        all_badges = await badges_cursor.to_list(50)
        new_badges = []
        for badge in all_badges:
            badge_id = badge.get("id") or str(badge["_id"])
            if badge_id in existing_badges:
                continue
            criteria_type = badge.get("criteria_type", "")
            criteria_value = badge.get("criteria_value", 0)

            qualifies = (
                (criteria_type == "lessons_completed" and completed_count >= criteria_value)
                or (criteria_type == "streak" and new_streak >= criteria_value)
                or (criteria_type == "xp" and current_xp >= criteria_value)
                or (criteria_type == "perfect_lesson" and score == 100)
            )
            if qualifies:
                await db.users.update_one(
                    {"_id": user_oid},
                    {"$addToSet": {"earned_badges": badge_id}},
                    **session_options,
                )
                new_badges.append({
                    "id": badge_id,
                    "name": badge.get("name", "Badge"),
                    "icon": badge.get("icon", "🏆"),
                })

        user["streak"] = new_streak
        user["last_activity_date"] = now
        if bonus_xp:
            user["xp"] = current_xp
        return {
            "already_completed": already_completed,
            "bonus_xp": bonus_xp,
            "current_streak": current_streak,
            "new_streak": new_streak,
            "new_badges": new_badges,
            "user": user,
        }

    try:
        completion = await _run_transaction(db, save_completion)
    except PyMongoError as exc:
        raise HTTPException(
            status_code=503,
            detail="Lesson completion requires an available MongoDB replica-set transaction.",
        ) from exc

    # Push notifications are external side effects and must happen after commit.
    if (
        completion["new_streak"] > 0
        and completion["new_streak"] % 7 == 0
        and completion["new_streak"] != completion["current_streak"]
        and completion["user"].get("push_subscription")
    ):
        from services.notifications import send_push
        await send_push(
            db,
            completion["user"],
            f'\U0001f525 {completion["new_streak"]} day streak! Keep it going.',
        )

    return {
        "message": "Lesson completed!",
        "xp_earned": completion["bonus_xp"],
        "xp_already_awarded": completion["already_completed"],
        "score": score,
        # Correct answers are revealed only now, after the single submit.
        "results": results,
        "streak": completion["new_streak"],
        "new_badges": completion["new_badges"],
        **(await _next_lesson(db, lesson)),
    }


# ── Badges (public list) ────────────────────────────────────────────────────────

@router.get("/badges")
async def list_badges():
    db = get_db()
    badges = await db.badges.find().to_list(50)
    return [
        {
            "id": b.get("id") or str(b["_id"]),
            "name": b.get("name", ""),
            "icon": b.get("icon", "🏆"),
            "criteria_type": b.get("criteria_type", ""),
            "criteria_value": b.get("criteria_value", 0),
        }
        for b in badges
    ]
