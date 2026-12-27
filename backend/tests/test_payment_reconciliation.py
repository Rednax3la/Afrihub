from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from routes import payments
from services.subscriptions import has_active_subscription


@pytest.fixture
async def reconciliation_context(monkeypatch):
    monkeypatch.setenv('STRIPE_SECRET_KEY', 'sk_live_test-only')
    db = AsyncMongoMockClient().payment_reconciliation_tests
    user = {
        '_id': ObjectId(),
        'name': 'Learner',
        'email': 'learner@example.com',
        'role': 'student',
    }
    await db.users.insert_one(user)
    now = datetime.now(timezone.utc)
    payment = {
        '_id': 'google-payment-hash',
        'user_id': str(user['_id']),
        'provider': 'google-pay',
        'tier': 'monthly',
        'amount': payments.PRICES['monthly'],
        'currency': 'KES',
        'environment': 'PRODUCTION',
        'status': 'pending',
        'created_at': now,
        'expires_at': now + timedelta(days=payments.DAYS['monthly']),
    }
    await db.payments.insert_one(payment)
    yield db, user, payment


def successful_intent(payment):
    return {
        'id': 'pi_verified',
        'status': 'succeeded',
        'amount': payment['amount'] * 100,
        'amount_received': payment['amount'] * 100,
        'currency': 'kes',
        'livemode': True,
        'metadata': {'vernaculearn_payment_id': payment['_id']},
    }


async def test_scheduler_reconciles_stripe_success(reconciliation_context, monkeypatch):
    db, user, payment = reconciliation_context
    lookup = AsyncMock(return_value=(successful_intent(payment), False))
    monkeypatch.setattr(payments, '_stripe_intent_for_payment', lookup)

    result = await payments.reconcile_pending_payments(db)

    assert result == {'checked': 1}
    lookup.assert_awaited_once()
    stored = await db.payments.find_one({'_id': payment['_id']})
    assert stored['status'] == 'completed'
    assert stored['processor_id'] == 'pi_verified'
    assert has_active_subscription(await db.users.find_one({'_id': user['_id']}))


async def test_stripe_amount_mismatch_requires_manual_review(reconciliation_context, monkeypatch):
    db, user, payment = reconciliation_context
    intent = successful_intent(payment)
    intent['amount_received'] -= 1
    monkeypatch.setattr(
        payments, '_stripe_intent_for_payment',
        AsyncMock(return_value=(intent, False)))

    result = await payments.reconcile_google_payment(db, payment)

    assert result == 'reconciliation_required'
    stored = await db.payments.find_one({'_id': payment['_id']})
    assert stored['reconciliation_reason'] == 'provider_details_mismatch'
    assert not has_active_subscription(await db.users.find_one({'_id': user['_id']}))


async def test_missing_stripe_intent_is_retried_without_activation(reconciliation_context, monkeypatch):
    db, user, payment = reconciliation_context
    monkeypatch.setattr(
        payments, '_stripe_intent_for_payment',
        AsyncMock(return_value=(None, False)))

    result = await payments.reconcile_google_payment(db, payment)

    assert result == 'pending'
    stored = await db.payments.find_one({'_id': payment['_id']})
    assert stored['status'] == 'pending'
    assert stored['reconciliation_attempts'] == 1
    assert stored['next_reconcile_at'] > datetime.now(timezone.utc)
    assert not has_active_subscription(await db.users.find_one({'_id': user['_id']}))


async def test_multiple_stripe_intents_require_manual_review(reconciliation_context, monkeypatch):
    db, user, payment = reconciliation_context
    monkeypatch.setattr(
        payments, '_stripe_intent_for_payment',
        AsyncMock(return_value=(None, True)))

    result = await payments.reconcile_google_payment(db, payment)

    assert result == 'reconciliation_required'
    stored = await db.payments.find_one({'_id': payment['_id']})
    assert stored['reconciliation_reason'] == 'multiple_provider_intents'
    assert not has_active_subscription(await db.users.find_one({'_id': user['_id']}))
