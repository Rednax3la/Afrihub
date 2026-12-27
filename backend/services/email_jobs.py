"""Durable, encrypted email jobs backed by MongoDB."""
import base64
import hashlib
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pymongo import ReturnDocument
from starlette.concurrency import run_in_threadpool

from auth import SECRET_KEY
from services.password_reset import token_hash
from services.reset_email import email_config, send_reset_email

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
RETRY_DELAYS_SECONDS = (15, 60, 300, 900)
JOB_TTL_DAYS = 7
JOB_LOCK_SECONDS = 60

_ENCRYPTION_KEY = hashlib.sha256(
    b'vernaculearn-email-jobs-v1:' + SECRET_KEY.encode('utf-8')
).digest()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _encrypt_payload(job_id, payload):
    nonce = os.urandom(12)
    plaintext = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    ciphertext = AESGCM(_ENCRYPTION_KEY).encrypt(nonce, plaintext, job_id.encode('ascii'))
    return base64.urlsafe_b64encode(nonce + ciphertext).decode('ascii')


def _decrypt_payload(job_id, value):
    encrypted = base64.urlsafe_b64decode(value.encode('ascii'))
    plaintext = AESGCM(_ENCRYPTION_KEY).decrypt(
        encrypted[:12], encrypted[12:], job_id.encode('ascii'))
    return json.loads(plaintext.decode('utf-8'))


async def ensure_email_job_indexes(db):
    await db.email_jobs.create_index(
        [('status', 1), ('next_attempt_at', 1)])
    await db.email_jobs.create_index(
        [('status', 1), ('locked_until', 1)])
    await db.email_jobs.create_index('expires_at', expireAfterSeconds=0)


async def enqueue_password_reset(db, email):
    now = utcnow()
    job_id = secrets.token_hex(16)
    await db.email_jobs.insert_one({
        '_id': job_id,
        'kind': 'password_reset',
        'payload': _encrypt_payload(job_id, {'email': email}),
        'status': 'pending',
        'attempts': 0,
        'next_attempt_at': now,
        'created_at': now,
        'expires_at': now + timedelta(days=JOB_TTL_DAYS),
    })


async def _issue_reset_token(db, job, payload, user, now):
    token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(minutes=30)
    digest = token_hash(token)
    await db.password_reset_tokens.insert_one({
        '_id': digest,
        'user_id': user['_id'],
        'session_version': user.get('session_version', 0),
        'expires_at': expires_at,
    })
    payload.update({
        'email': user['email'],
        'token': token,
        'user_id': str(user['_id']),
        'session_version': user.get('session_version', 0),
    })
    updated = await db.email_jobs.update_one(
        {'_id': job['_id'], 'status': 'processing', 'claim_id': job['claim_id']},
        {'$set': {'payload': _encrypt_payload(job['_id'], payload)}})
    if updated.matched_count != 1:
        await db.password_reset_tokens.delete_one({'_id': digest})
        raise RuntimeError('Email job claim expired before token persistence')
    return payload, expires_at


async def _complete_job(db, job, now, status='sent'):
    await db.email_jobs.update_one(
        {'_id': job['_id'], 'status': 'processing', 'claim_id': job['claim_id']},
        {
            '$set': {
                'status': status,
                'completed_at': now,
                'expires_at': now + timedelta(days=JOB_TTL_DAYS),
            },
            '$unset': {'payload': '', 'locked_until': '', 'claim_id': ''},
        })


async def _prepare_reset(db, job, payload, now):
    if 'token' not in payload:
        user = await db.users.find_one({'email': payload['email']})
        if not user or not user.get('password_hash'):
            return None, None, None
        payload, expires_at = await _issue_reset_token(db, job, payload, user, now)
        return payload, user, expires_at

    user = await db.users.find_one({'_id': ObjectId(payload['user_id'])})
    digest = token_hash(payload['token'])
    record = await db.password_reset_tokens.find_one({'_id': digest})
    if (not user or not user.get('password_hash') or not record
            or user.get('session_version', 0) != payload['session_version']):
        await db.password_reset_tokens.delete_one({'_id': digest})
        return None, None, None

    if record['expires_at'] <= now:
        await db.password_reset_tokens.delete_one({'_id': digest})
        payload.pop('token', None)
        payload.pop('user_id', None)
        payload.pop('session_version', None)
        payload, expires_at = await _issue_reset_token(db, job, payload, user, now)
        return payload, user, expires_at

    return payload, user, record['expires_at']


async def _process_job(db, job, now):
    if job.get('kind') != 'password_reset':
        raise ValueError('Unsupported email job kind')

    payload = _decrypt_payload(job['_id'], job['payload'])
    payload, user, token_expires_at = await _prepare_reset(db, job, payload, now)
    if not user:
        await _complete_job(db, job, now, status='discarded')
        return

    if token_expires_at <= now:
        raise RuntimeError('Reset token expired before delivery')

    await run_in_threadpool(
        send_reset_email, email_config(), user['email'], payload['token'])
    await _complete_job(db, job, now)


async def _retry_or_fail(db, job, error, now):
    try:
        payload = _decrypt_payload(job['_id'], job['payload'])
    except Exception:
        payload = {}

    if job['attempts'] >= MAX_ATTEMPTS or not payload:
        try:
            if payload.get('token'):
                await db.password_reset_tokens.delete_one(
                    {'_id': token_hash(payload['token'])})
            await db.email_jobs.update_one(
                {'_id': job['_id'], 'status': 'processing', 'claim_id': job['claim_id']},
                {
                    '$set': {
                        'status': 'failed',
                        'completed_at': now,
                        'expires_at': now + timedelta(days=JOB_TTL_DAYS),
                    },
                    '$unset': {'payload': '', 'locked_until': '', 'claim_id': ''},
                })
        except Exception:
            logger.warning('Could not mark email job failed; its claim will expire')
    else:
        try:
            retry_at = now + timedelta(
                seconds=RETRY_DELAYS_SECONDS[job['attempts'] - 1])
            await db.email_jobs.update_one(
                {'_id': job['_id'], 'status': 'processing', 'claim_id': job['claim_id']},
                {
                    '$set': {'status': 'pending', 'next_attempt_at': retry_at},
                    '$unset': {'locked_until': '', 'claim_id': ''},
                })
        except Exception:
            logger.warning('Could not reschedule email job; its claim will expire')
    logger.warning(
        'Email job delivery failed on attempt %s of %s (%s)',
        job['attempts'], MAX_ATTEMPTS, type(error).__name__)


async def process_email_jobs(db, batch_size=10):
    """Claim and process due jobs; atomic claims coordinate multiple workers."""
    now = utcnow()
    processed = 0
    for _ in range(batch_size):
        claim_id = secrets.token_hex(16)
        job = await db.email_jobs.find_one_and_update(
            {
                'expires_at': {'$gt': now},
                '$or': [
                    {'status': 'pending', 'next_attempt_at': {'$lte': now}},
                    {'status': 'processing', 'locked_until': {'$lte': now}},
                ],
            },
            {
                '$set': {
                    'status': 'processing',
                    'locked_until': now + timedelta(seconds=JOB_LOCK_SECONDS),
                    'claim_id': claim_id,
                },
                '$inc': {'attempts': 1},
            },
            sort=[('next_attempt_at', 1)],
            return_document=ReturnDocument.AFTER,
        )
        if not job:
            break
        processed += 1
        try:
            await _process_job(db, job, now)
        except Exception as exc:
            await _retry_or_fail(db, job, exc, now)
    return processed
