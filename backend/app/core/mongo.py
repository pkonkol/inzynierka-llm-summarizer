import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import structlog
from bson import ObjectId
from pymongo import AsyncMongoClient
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import AutoReconnect

from .config import RATE_LIMIT_RETENTION_SECONDS, settings

log = structlog.get_logger(__name__)

DATABASE_RETRY_INTERVAL_SECONDS = 15
DATABASE_OUTAGE_WAIT_SECONDS = 900  # the outages seen during evaluation runs in Dec 2026 (Firestore DNS, network drops) lasted 1-10 minutes.

_mongo_client: AsyncMongoClient | None = None


async def init_mongo() -> None:
    global _mongo_client

    _mongo_client = AsyncMongoClient(
        settings.mongodb_uri,
        tz_aware=True,
        retryWrites=False,
        retryReads=True,
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=10000,
        socketTimeoutMS=30000,
        maxIdleTimeMS=50000,
        maxPoolSize=10,
    )

    await _mongo_client.admin.command("ping")

    jobs_collection = get_jobs_collection()
    evaluation_sets_collection = get_evaluation_sets_collection()
    evaluation_runs_collection = get_evaluation_runs_collection()

    await ensure_jobs_indexes(jobs_collection)
    await ensure_rate_limit_indexes(get_rate_limits_collection())
    await ensure_evaluation_sets_indexes(evaluation_sets_collection)
    await ensure_evaluation_runs_indexes(evaluation_runs_collection)

    log.info("mongodb initialised")


async def close_mongo() -> None:
    global _mongo_client
    if _mongo_client is not None:
        await _mongo_client.close()
    _mongo_client = None


def get_mongo_client() -> AsyncMongoClient:
    if _mongo_client is None:
        raise RuntimeError("MongoDB client not initialized")
    return _mongo_client


def get_database() -> AsyncDatabase:
    client = get_mongo_client()
    return client[settings.mongodb_db_name]


def get_jobs_collection() -> AsyncCollection:
    return get_database()[settings.mongodb_jobs_collection]


def get_rate_limits_collection() -> AsyncCollection:
    return get_database()["rate_limits"]


def get_evaluation_sets_collection() -> AsyncCollection:
    return get_database()["evaluation_sets"]


def get_evaluation_runs_collection() -> AsyncCollection:
    return get_database()["evaluation_runs"]


async def ensure_jobs_indexes(collection: AsyncCollection) -> None:
    await collection.create_index("job_id", unique=True)
    await collection.create_index([("status", 1), ("heartbeat_at", 1)])
    await collection.create_index("source_url")
    await collection.create_index([("created_at", -1)])
    await collection.create_index([("updated_at", -1)])
    await collection.create_index([("origin", 1), ("created_at", -1)])


async def ensure_rate_limit_indexes(collection: AsyncCollection) -> None:
    await collection.create_index([("key", 1), ("at", -1)])
    # Fixed retention: changing an existing TTL index's expiry means dropping it, so the window
    # setting is bounded by this constant instead (see Settings).
    await collection.create_index("at", expireAfterSeconds=RATE_LIMIT_RETENTION_SECONDS)


async def ensure_evaluation_sets_indexes(collection: AsyncCollection) -> None:
    await collection.create_index("name")
    await collection.create_index([("created_at", -1)])
    await collection.create_index(
        [("golden_metrics_pass.status", 1), ("golden_metrics_pass.heartbeat_at", 1)]
    )


async def ensure_evaluation_runs_indexes(collection: AsyncCollection) -> None:
    await collection.create_index("evaluation_set_id")
    await collection.create_index([("status", 1), ("heartbeat_at", 1)])
    await collection.create_index([("created_at", -1)])


async def _find_entry(collection: AsyncCollection, document_id: str, entry_id: str) -> dict | None:
    """One entry per round-trip; the whole entries array can be large (every input_text, every verdict)."""
    document = await collection.find_one(
        {"_id": ObjectId(document_id), "entries.entry_id": entry_id},
        {"entries.$": 1},
    )
    if document is None or not document.get("entries"):
        return None
    return document["entries"][0]


async def find_evaluation_set_entry(set_id: str, entry_id: str) -> dict | None:
    return await _find_entry(get_evaluation_sets_collection(), set_id, entry_id)


async def find_evaluation_set_entry_or_raise(set_id: str, entry_id: str) -> dict:
    entry = await find_evaluation_set_entry(set_id, entry_id)
    if entry is None:
        raise ValueError(f"evaluation set {set_id} has no entry {entry_id}")
    return entry


async def find_evaluation_run_entry_or_raise(run_id: str, entry_id: str) -> dict:
    entry = await _find_entry(get_evaluation_runs_collection(), run_id, entry_id)
    if entry is None:
        raise ValueError(f"evaluation run {run_id} has no entry {entry_id}")
    return entry


def stale_work_cutoff() -> datetime:
    """Work whose heartbeat is older than this is treated as belonging to a dead process.

    The bound being cleared is the longest gap between two heartbeats, which is the time one
    entry takes, so this is sized against a slow entry rather than against a whole run. Erring
    long is deliberate: killing a live run costs the whole run, while leaving a dead one costs
    the delay before it is reported.
    """
    return datetime.now(UTC) - timedelta(minutes=settings.stale_work_timeout_minutes)


async def retry_while_database_unreachable[**P, T](
    operation: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
) -> T:
    """The operation's result, retried while the database is unreachable; the last error once the outage window has passed.

    Background work owns its progress in the database, so a write lost to a short outage would
    otherwise end the task and leave its status `running` until a restart. The window opens at the
    first error, so a long operation keeps its full window. The operation runs again from the
    start, so it must be safe to repeat: a write that raised may already have been applied.
    """
    deadline: float | None = None
    while True:
        try:
            return await operation(*args, **kwargs)
        except AutoReconnect as error:
            if deadline is None:
                deadline = time.monotonic() + DATABASE_OUTAGE_WAIT_SECONDS
            elif time.monotonic() > deadline:
                raise
            log.warning("database unreachable, retrying", error=str(error))
        await asyncio.sleep(DATABASE_RETRY_INTERVAL_SECONDS)
