"""Worker entry point; run with ``celery -A app.ingestion.tasks worker``."""

import logging
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID

from celery import Celery
from celery.schedules import crontab
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit_usage.service import UsageLimitExceeded
from app.core.config import Settings, drive_sa_enabled_default, get_settings
from app.core.database import build_engine, build_session_factory
from app.core.scoping import OrganizationScope
from app.ingestion.extraction import eligible_mime_types
from app.ingestion.extraction.cache import purge_cache
from app.ingestion.extraction.mime import normalize_mime_type
from app.ingestion.models import ProcessingJob, ProcessingJobStatus
from app.ingestion.service import EMPTY_CONTENT, DiscoveryResult, IngestionService
from app.integrations.errors import SourceRemoteUnauthorized
from app.integrations.google_drive_sa import FolderAccessLost, RobotUnavailable, SaRequestError
from app.integrations.http import RemoteThrottled
from app.integrations.models import DataSource
from app.integrations.registry import IntegrationRegistry
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.questions import (
    EMBEDDING_MODEL,
    AIProviderAuthError,
    AIProviderUnavailable,
    EmbeddingService,
    OpenAIQuestionProvider,
)
from app.library.service import LibraryService
from app.workspaces.models import WorkspaceFolder, WorkspaceFolderSelection

logger = logging.getLogger("document_intelligence.ingestion")
celery_app = Celery(
    "document_intelligence", broker=os.getenv("REDIS_URL", "redis://localhost:6379/0")
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_transport_options={"visibility_timeout": 1800},
)


TERMINAL_ERROR_CODES = frozenset({"file_encrypted", "ocr_document_too_large"})  # file_too_large is retried: the limit is configurable
# Providers whose incremental discovery re-reads a forced ID as is. Catalog files without any
# document are forced through it, so a delta recovers (or prunes) them without a full scan.
ORPHAN_REINGEST_PROVIDERS = frozenset({"google_drive", "onedrive", "sharepoint"})
MAX_ORPHAN_REINGEST = 200


def beat_schedule(interval_minutes: int, sa_enabled: bool = False) -> dict[str, dict[str, object]]:
    schedule = {
        "schedule-connected-source-reconciliation": {
            "task": "document_intelligence.ingestion.schedule",
            "schedule": timedelta(minutes=interval_minutes),
        },
        "purge-extraction-cache": {
            "task": "document_intelligence.ingestion.purge_extraction_cache",
            "schedule": timedelta(days=1),
        },
        "purge-hidden-derived": {
            "task": "document_intelligence.ingestion.purge_hidden_derived",
            "schedule": timedelta(days=1),
        },
        "weekly-what-changed-digest": {
            "task": "document_intelligence.ingestion.weekly_digest",
            "schedule": crontab(day_of_week=1, hour=8, minute=0),
        },
        "automations-tick": {
            "task": "document_intelligence.ingestion.automations_tick",
            "schedule": timedelta(minutes=5),
        },
    }

    if sa_enabled:
        schedule["drive-sa-access-retention"] = {
            "task": "document_intelligence.ingestion.drive_sa_maintenance",
            "schedule": timedelta(hours=1),
        }
        # Warm pool top-up, stale-provisioning sweep and capacity alerts (worker-only IAM).
        schedule["drive-sa-pool-tick"] = {
            "task": "document_intelligence.ingestion.drive_sa_pool_tick",
            "schedule": timedelta(minutes=5),
        }
    return schedule


def _env_flag(name: str) -> bool | None:
    """Same truthiness as pydantic's bool; unset/empty means 'not explicit' (mode default applies)."""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return None
    return raw in {"true", "1", "yes", "on", "t", "y"}


# `celery -A app.ingestion.tasks beat` only imports this module, so the schedule
# must exist here, not only in create_celery_app (which just the API calls).
celery_app.conf.beat_schedule = beat_schedule(
    int(os.getenv("SYNC_SCHEDULER_INTERVAL_MINUTES", "15")),
    drive_sa_enabled_default(_env_flag("GOOGLE_DRIVE_SA_ENABLED"), os.getenv("DEPLOYMENT_MODE", "cloud").strip().lower()),
)


def create_celery_app(settings: Settings) -> Celery:
    celery_app.conf.broker_url = settings.redis_url
    celery_app.conf.beat_schedule = beat_schedule(settings.sync_scheduler_interval_minutes, getattr(settings, "google_drive_sa_enabled", False))
    return celery_app


def maintain_drive_sa(*, session, settings, service=None, now=None):
    """Confirm revocation hourly; recheck recovery before deleting retained knowledge."""
    from app.integrations.google_drive_sa_service import DriveSaConnectionService
    counts = {"checked": 0, "purged": 0, "errors": 0}
    if not settings.google_drive_sa_enabled:
        return counts
    from app.integrations.google_sa_models import GoogleSaIdentity
    free_count = session.scalar(select(func.count()).select_from(GoogleSaIdentity).where(GoogleSaIdentity.status == "free"))
    if free_count < 10:
        logger.warning("robot pool low", extra={"event": "drive_sa.pool_low", "free_count": free_count})
    from sqlalchemy import or_
    overdue_count = session.scalar(select(func.count()).select_from(GoogleSaIdentity).where(
        GoogleSaIdentity.status == "assigned",
        or_(GoogleSaIdentity.rotated_at <= (now or datetime.now(UTC)) - timedelta(days=90),
            GoogleSaIdentity.rotated_at.is_(None) & (GoogleSaIdentity.created_at <= (now or datetime.now(UTC)) - timedelta(days=90)))))
    if overdue_count:
        logger.warning("robot key rotation overdue", extra={"event": "drive_sa.rotation_overdue", "count": overdue_count})
    connection = service or DriveSaConnectionService(session, settings)
    sources = list(session.scalars(select(DataSource).where(DataSource.provider == "google_drive_sa",
        DataSource.status.not_in(("disconnected", "provisioning", "provisioning_failed")))))
    for source in sources:
        if not settings.google_sa_enabled_for(source.organization_id):
            continue
        try:
            connection.recheck(source, now=now)
            counts["checked"] += 1
        except RobotUnavailable:
            source.status = "provider_error"
            counts["errors"] += 1
            logger.error("robot token unavailable", extra={"event": "drive_sa.robot_unavailable"})
        except (RemoteThrottled, SaRequestError):
            counts["errors"] += 1
        session.commit()
    counts["purged"] = connection.purge_due(now=now)
    session.commit()
    logger.info("robot retention check", extra={"event": "drive_sa.maintenance", **counts})
    return counts


@celery_app.task(name="document_intelligence.ingestion.drive_sa_maintenance")
def drive_sa_maintenance_task():
    settings = get_settings()
    if not settings.google_drive_sa_enabled:
        return {"checked": 0, "purged": 0, "errors": 0}
    engine = build_engine(settings)
    try:
        with build_session_factory(engine)() as session:
            return maintain_drive_sa(session=session, settings=settings)
    finally:
        engine.dispose()


def build_robot_provisioner(session, settings):
    """Worker-only: needs the provisioner credential, which the API process never receives."""
    from app.integrations.google_drive_sa_service import key_cipher
    from app.integrations.google_sa_provisioner import (
        IamProvisionerClient,
        ProvisionerFatal,
        RobotProvisioner,
    )

    if not settings.google_sa_provisioner_key_b64:
        raise ProvisionerFatal("provisioner_credential_missing")
    iam = IamProvisionerClient(settings.google_sa_provisioner_key_b64.get_secret_value())
    return RobotProvisioner(session, settings, iam, key_cipher(settings))


def backoff_seconds(retries: int, floor: int = 15) -> int:
    return min(max(floor, 15 * 2 ** retries), 180)


def run_provisioning(session, settings, source_id, *, provisioner=None):
    """Returns ('ready'|'gone') or raises ProvisionerRetry; fatal errors fail the source."""
    from app.integrations.google_sa_provisioner import PROVISIONING_FAILED, ProvisionerFatal

    try:
        provisioner = provisioner or build_robot_provisioner(session, settings)
        return provisioner.provision_source(source_id)
    except ProvisionerFatal as error:
        session.rollback()
        source = session.get(DataSource, source_id)
        if source and source.status == "provisioning":
            source.status = PROVISIONING_FAILED
            session.commit()
        logger.error("robot provisioning failed", extra={"event": "drive_sa.provisioning_failed", "code": error.code})
        return "failed"


@celery_app.task(bind=True, name="document_intelligence.ingestion.provision_drive_sa_robot", max_retries=14)
def provision_drive_sa_robot_task(self, source_id: str):
    from app.integrations.google_sa_provisioner import ProvisionerRetry

    settings = get_settings()
    if not settings.google_drive_sa_enabled:
        return "disabled"
    engine = build_engine(settings)
    try:
        with build_session_factory(engine)() as session:
            try:
                return run_provisioning(session, settings, UUID(source_id))
            except ProvisionerRetry as retry:
                session.rollback()
                if self.request.retries >= self.max_retries:
                    return run_provisioning_failure(session, UUID(source_id))
                raise self.retry(countdown=max(retry.countdown, backoff_seconds(self.request.retries, 15))) from None
    finally:
        engine.dispose()


def run_provisioning_failure(session, source_id):
    from app.integrations.google_sa_provisioner import PROVISIONING_FAILED

    source = session.get(DataSource, source_id)
    if source and source.status == "provisioning":
        source.status = PROVISIONING_FAILED
        session.commit()
    logger.error("robot provisioning exhausted retries", extra={"event": "drive_sa.provisioning_failed", "code": "retries_exhausted"})
    return "failed"


@celery_app.task(name="document_intelligence.ingestion.label_drive_sa_robot")
def label_drive_sa_robot_task(identity_id: str):
    settings = get_settings()
    engine = build_engine(settings)
    try:
        with build_session_factory(engine)() as session:
            try:
                build_robot_provisioner(session, settings).label_robot(UUID(identity_id))
            except Exception:  # noqa: BLE001 - cosmetic IAM display name; never fail the flow
                logger.warning("robot label skipped", extra={"event": "drive_sa.label_skipped"})
    finally:
        engine.dispose()


def drive_sa_pool_tick(*, session, settings, send_task, provisioner=None, now=None):
    """Warm-pool top-up, capacity alerts and re-queue of provisioning rows whose task was lost."""
    from app.integrations.google_sa_provisioner import PROVISIONING

    current = now or datetime.now(UTC)
    stale = list(session.scalars(select(DataSource).where(
        DataSource.provider == "google_drive_sa", DataSource.status == PROVISIONING,
        DataSource.sa_identity_id.is_(None), DataSource.created_at <= current - timedelta(minutes=10))))
    for source in stale:
        send_task("document_intelligence.ingestion.provision_drive_sa_robot", args=[str(source.id)])
    result = {"requeued": len(stale), "warmed": 0, "remaining": None}
    if not settings.google_sa_pool_project_list:
        return result
    try:
        provisioner = provisioner or build_robot_provisioner(session, settings)
        result["warmed"] = provisioner.top_up_warm()
        result["remaining"] = provisioner.check_capacity()
    except Exception as error:  # noqa: BLE001 - alert without leaking credentials
        session.rollback()
        logger.error("robot pool tick failed", extra={"event": "drive_sa.pool_tick_failed", "error": type(error).__name__})
    return result


@celery_app.task(name="document_intelligence.ingestion.drive_sa_pool_tick")
def drive_sa_pool_tick_task():
    settings = get_settings()
    if not settings.google_drive_sa_enabled:
        return {}
    engine = build_engine(settings)
    try:
        with build_session_factory(engine)() as session:
            return drive_sa_pool_tick(session=session, settings=settings, send_task=celery_app.send_task)
    finally:
        engine.dispose()


def require_active_sa_scope(session, source, folder, settings):
    """Serialize publication with unlink/recheck so revoked content cannot reappear."""
    if getattr(source, "provider", "google_drive") != "google_drive_sa":
        return
    from app.integrations.google_sa_models import DriveFolderLink
    if not settings.google_sa_enabled_for(source.organization_id):
        raise SaRequestError("disabled",404)
    session.scalar(select(DataSource).where(DataSource.id == source.id).with_for_update())
    selected = list(session.scalars(select(WorkspaceFolderSelection).where(
        WorkspaceFolderSelection.workspace_folder_id == folder.id)))
    links = {x.external_folder_id: x.status for x in session.scalars(select(DriveFolderLink).where(
        DriveFolderLink.organization_id == source.organization_id, DriveFolderLink.data_source_id == source.id)
        .execution_options(populate_existing=True))}
    for item in selected:
        if item.kind != "folder" or links.get(item.external_folder_id) != "verified":
            raise FolderAccessLost(item.external_folder_id)


def schedule_connected_source_reconciliations(
    *,
    session: Session,
    settings: Settings,
    send_task: Callable[..., object],
    now: datetime | None = None,
) -> dict[str, int]:
    """Queue stale connected sources while preserving the normal job lifecycle."""
    current_time = now or datetime.now(UTC)
    freshness_cutoff = current_time - timedelta(hours=settings.sync_freshness_hours)
    failure_cutoff = current_time - timedelta(
        minutes=settings.sync_scheduler_failure_cooldown_minutes
    )
    slo_cutoff = freshness_cutoff - timedelta(hours=settings.sync_scheduler_slo_grace_hours)
    sources = list(
        session.scalars(
            select(DataSource)
            .where(DataSource.status == "connected")
            .order_by(DataSource.organization_id, DataSource.id)
        )
    )
    sources_by_id = {source.id: source for source in sources}
    folders = list(
        session.scalars(
            select(WorkspaceFolder)
            .join(DataSource, WorkspaceFolder.source_id == DataSource.id)
            .where(DataSource.status == "connected")
            .order_by(WorkspaceFolder.organization_id, WorkspaceFolder.source_id, WorkspaceFolder.id)
        )
    )
    counts = {"considered": len(folders), "enqueued": 0, "skipped": 0}
    enqueued_per_organization: dict[UUID, int] = {}
    jobs_to_dispatch: list[UUID] = []

    for source in sources:
        last_synced_at = _as_utc(source.last_synced_at)
        if last_synced_at is None or last_synced_at < slo_cutoff:
            logger.warning(
                "connected source exceeds sync freshness SLO",
                extra={
                    "event": "ingestion_scheduler_slo_exceeded",
                    "source_id": str(source.id),
                    "organization_id": str(source.organization_id),
                    "last_synced_at": source.last_synced_at.isoformat()
                    if source.last_synced_at
                    else None,
                },
            )

    ocr_backlog = set(
        session.scalars(
            select(Document.workspace_folder_id)
            .where(Document.index_status == "failed", Document.error_code == "ocr_budget_exceeded")
            .distinct()
        )
    )
    for folder in folders:
        source = sources_by_id[folder.source_id]
        if getattr(source, "provider", None) == "google_drive_sa" and not settings.google_sa_enabled_for(folder.organization_id):
            counts["skipped"] += 1
            continue
        is_robot = getattr(source, "provider", None) == "google_drive_sa"
        if is_robot and folder.status == "access_lost":
            counts["skipped"] += 1
            continue
        last_synced_at = _as_utc(folder.last_synced_at if is_robot else source.last_synced_at)
        provider_cutoff = current_time - timedelta(minutes=settings.sync_scheduler_interval_minutes) if is_robot else freshness_cutoff
        if (
            last_synced_at is not None
            and last_synced_at >= provider_cutoff
            and folder.id not in ocr_backlog
        ):
            counts["skipped"] += 1
            continue
        if (
            enqueued_per_organization.get(folder.organization_id, 0)
            >= settings.sync_scheduler_max_concurrent_per_org
        ):
            counts["skipped"] += 1
            continue
        active_job = session.scalar(
            select(ProcessingJob.id).where(
                ProcessingJob.organization_id == folder.organization_id,
                ProcessingJob.workspace_folder_id == folder.id,
                ProcessingJob.status.in_(
                    [ProcessingJobStatus.QUEUED, ProcessingJobStatus.SYNCING]
                ),
            )
        )
        if active_job is not None:
            counts["skipped"] += 1
            continue
        latest_failure = session.scalar(
            select(ProcessingJob)
            .where(
                ProcessingJob.organization_id == folder.organization_id,
                ProcessingJob.workspace_folder_id == folder.id,
                ProcessingJob.status == ProcessingJobStatus.FAILED,
            )
            .order_by(ProcessingJob.completed_at.desc(), ProcessingJob.created_at.desc())
            .limit(1)
        )
        failure_at = (
            _as_utc(latest_failure.completed_at or latest_failure.created_at)
            if latest_failure
            else None
        )
        if failure_at is not None and failure_at >= failure_cutoff:
            counts["skipped"] += 1
            continue
        job = IngestionService(session).enqueue_system(
            scope=OrganizationScope(folder.organization_id),
            workspace_folder_id=folder.id,
        )
        jobs_to_dispatch.append(job.id)
        enqueued_per_organization[folder.organization_id] = (
            enqueued_per_organization.get(folder.organization_id, 0) + 1
        )
        counts["enqueued"] += 1

    session.commit()
    for position, job_id in enumerate(jobs_to_dispatch):
        send_task(
            "document_intelligence.ingestion.reconcile",
            args=[str(job_id)],
            countdown=position * 5,
        )
    logger.info(
        "periodic ingestion scheduling complete",
        extra={"event": "ingestion_scheduler", **counts},
    )
    return counts


def _as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@celery_app.task(name="document_intelligence.ingestion.schedule")
def schedule_periodic_reconciliation() -> dict[str, int]:
    settings = get_settings()
    session_factory = build_session_factory(build_engine(settings))
    with session_factory() as session:
        return schedule_connected_source_reconciliations(
            session=session,
            settings=settings,
            send_task=celery_app.send_task,
        )


@celery_app.task(name="document_intelligence.ingestion.purge_extraction_cache")
def purge_extraction_cache_task() -> int:
    session_factory = build_session_factory(build_engine(get_settings()))
    with session_factory() as session:
        removed = purge_cache(session)
        session.commit()
        return removed


@celery_app.task(name="document_intelligence.ingestion.purge_hidden_derived")
def purge_hidden_derived_task() -> dict[str, int]:
    """Replace derived content hidden by an access loss ≥ 24 h ago with tombstones (ADR-0021 §8.4)."""
    from app.knowledge.derived import purge_hidden_derived

    session_factory = build_session_factory(build_engine(get_settings()))
    with session_factory() as session:
        counts = purge_hidden_derived(session)
        session.commit()
        return counts


def _semantic_provider(settings: Settings) -> OpenAIQuestionProvider | None:
    key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
    return OpenAIQuestionProvider(key) if key else None


def refresh_followed_after_sync(session: Session, settings: Settings, workspace_folder_id: UUID) -> None:
    """Re-ask followed saved queries of a synced folder; never allowed to fail the sync."""
    try:
        provider = _semantic_provider(settings)
        if provider is None:
            return
        from app.notifications.followed import refresh_followed_queries
        from app.organizations.delivery import email_delivery_from_settings

        refresh_followed_queries(
            session, workspace_folder_id=workspace_folder_id, provider=provider,
            email=email_delivery_from_settings(settings), app_url=settings.public_app_url,
        )
        session.commit()
    except Exception:
        # Notifications are best effort after a completed sync; the sync itself must stay successful.
        logger.exception("followed query refresh failed")
        session.rollback()


def trigger_automations_after_sync(session: Session, settings: Settings, workspace_folder_id: UUID) -> None:
    """Queue folder_changed automations of a synced folder; never allowed to fail the sync."""
    try:
        if _semantic_provider(settings) is None:
            return  # without an AI key no automation can run
        from app.automations.triggers import enqueue_folder_changed

        enqueue_folder_changed(session, workspace_folder_id=workspace_folder_id, send_task=celery_app.send_task)
    except Exception:
        logger.exception("automation trigger after sync failed")
        session.rollback()


@celery_app.task(name="document_intelligence.ingestion.automations_tick")
def automations_tick_task() -> dict[str, int]:
    """Every 5 minutes: queue the schedule automations that are due."""
    from app.automations.triggers import enqueue_due_schedules

    session_factory = build_session_factory(build_engine(get_settings()))
    with session_factory() as session:
        return enqueue_due_schedules(session, send_task=celery_app.send_task)


@celery_app.task(name="document_intelligence.ingestion.run_automation")
def run_automation_task(run_id: str) -> str | None:
    from app.automations.executor import execute_run
    from app.organizations.delivery import email_delivery_from_settings

    settings = get_settings()
    session_factory = build_session_factory(build_engine(settings))
    with session_factory() as session:
        return execute_run(session, UUID(run_id), provider=_semantic_provider(settings),
                           email=email_delivery_from_settings(settings), app_url=settings.public_app_url,
                           send_task=celery_app.send_task)


@celery_app.task(bind=True, name="document_intelligence.ingestion.deliver_webhook", max_retries=4)
def deliver_webhook_task(self, delivery_id: str) -> str:  # type: ignore[no-untyped-def]
    """Send one signed ``automation.completed`` webhook; exponential backoff (30s, 60s, 120s, 240s) on retryable failures."""
    from app.automations.webhooks import attempt_delivery, retry_delay

    session_factory = build_session_factory(build_engine(get_settings()))
    with session_factory() as session:
        outcome = attempt_delivery(session, UUID(delivery_id))
        if outcome == "retry":
            from app.automations.models import WebhookDelivery
            delivery = session.get(WebhookDelivery, UUID(delivery_id))
            raise self.retry(countdown=retry_delay(delivery.attempts if delivery else 1))
        return outcome


@celery_app.task(name="document_intelligence.ingestion.weekly_digest")
def weekly_digest_task() -> dict[str, int]:
    """Monday "what changed" digest per organization; silent when nothing changed."""
    settings = get_settings()
    provider = _semantic_provider(settings)
    if provider is None:
        return {"organizations": 0, "notified": 0}
    from app.notifications.digest import send_weekly_digests
    from app.organizations.delivery import email_delivery_from_settings

    session_factory = build_session_factory(build_engine(settings))
    with session_factory() as session:
        return send_weekly_digests(
            session, provider=provider, email=email_delivery_from_settings(settings), app_url=settings.public_app_url,
        )


def _fail(service: IngestionService, session: Session, job_id: UUID, run_token: str, code: str) -> None:
    """Mark the job failed with ``code`` and commit (the pair every failure path repeats)."""
    service.fail(job_id=job_id, error_code=code, expected_run_token=run_token)
    session.commit()


def _load_reconcile_inputs(
    service: IngestionService, session: Session, job: ProcessingJob, run_token: str
) -> tuple[WorkspaceFolder, DataSource] | None:
    """Load the folder and its connected source; fail the job and return None when either is gone."""
    folder = session.scalar(
        select(WorkspaceFolder).where(
            WorkspaceFolder.id == job.workspace_folder_id,
            WorkspaceFolder.organization_id == job.organization_id,
        )
    )
    if folder is None:
        _fail(service, session, job.id, run_token, "workspace_folder_not_found")
        return None
    source = session.scalar(
        select(DataSource).where(
            DataSource.id == folder.source_id,
            DataSource.organization_id == job.organization_id,
            DataSource.status == "connected",
        )
    )
    if source is None:
        _fail(service, session, job.id, run_token, "source_not_connected")
        return None
    return folder, source


def _load_selections(
    service: IngestionService, session: Session, job: ProcessingJob, run_token: str, folder: WorkspaceFolder
) -> list[WorkspaceFolderSelection] | None:
    """Load the folder selections; fail the job and return None when there are none."""
    selections = list(
        session.scalars(
            select(WorkspaceFolderSelection)
            .where(WorkspaceFolderSelection.workspace_folder_id == folder.id)
            .order_by(
                WorkspaceFolderSelection.kind, WorkspaceFolderSelection.external_folder_id
            )
        )
    )
    if not selections:
        _fail(service, session, job.id, run_token, "workspace_scope_not_found")
        return None
    return selections


def _discover_kwargs(
    session: Session,
    settings: Settings,
    job: ProcessingJob,
    source: DataSource,
    source_provider: str,
    selections: list[WorkspaceFolderSelection],
) -> dict[str, object]:
    """Build the keyword arguments of ``provider.discover`` (what to force, whether to walk the whole tree)."""
    known_rows = list(
        session.scalars(
            select(Document).where(
                Document.organization_id == job.organization_id,
                Document.workspace_folder_id == job.workspace_folder_id,
            )
        )
    )
    force_file_ids = {
        document.external_file_id
        for document in known_rows
        if (document.index_status == "failed" and getattr(document, "error_code", None) not in TERMINAL_ERROR_CODES)
        or (document.index_status == "indexed" and document.content_hash == "")
        or (document.index_status == "ignored"
            and document.error_code == "unsupported_file_type"
            and normalize_mime_type(document.name, document.mime_type) in eligible_mime_types(settings))
    }
    discover_kwargs = {
        "encrypted_credentials": source.encrypted_credentials,
        "selections": selections,
        "force_file_ids": force_file_ids,
    }
    discover_kwargs["known_documents"] = {
        document.external_file_id: (document.modified_at, document.index_status)
        for document in known_rows
    }
    if source_provider in {"notion", "clickup"}:
        from app.integrations.clickup import CLICKUP_PROCESSING_VERSION
        from app.integrations.notion import NOTION_PROCESSING_VERSION
        expected_version = (NOTION_PROCESSING_VERSION if source_provider == "notion"
                            else CLICKUP_PROCESSING_VERSION)
        if any(document.index_status == "indexed" and
               document.processing_version != expected_version
               for document in known_rows):
            # Each space owns its index. Another space may already have
            # repaired the shared library node while this body is legacy.
            discover_kwargs["force_full"] = True
    # A space without data (new, emptied or cleared) must walk its whole
    # tree: a cursor saved by an earlier empty run would return nothing.
    has_data = any(document.index_status != "removed" for document in known_rows)
    manual = getattr(job, "manual_run_id", None)
    if not has_data:
        discover_kwargs["force_full"] = True
    elif manual:
        from app.library.manual_sync import run_mode
        # Incremental runs use the provider delta; only "full" rediscovers.
        if run_mode(session, job) == "full":
            discover_kwargs["force_full"] = True
    if not discover_kwargs.get("force_full") and source_provider in ORPHAN_REINGEST_PROVIDERS:
        # A delta never returns unchanged files: catalog files that no space indexes
        # (left by a removed space) would stay invisible. Re-read them explicitly.
        orphan_ids = LibraryService(session).orphan_file_ids(
            organization_id=job.organization_id, source_id=source.id
        )
        discover_kwargs["force_file_ids"] = force_file_ids | set(
            sorted(orphan_ids)[:MAX_ORPHAN_REINGEST]
        )
    return discover_kwargs


def _embedding_service(session: Session, settings: Settings) -> EmbeddingService:
    """Embedding service for the sync. Not ``_semantic_provider``: it builds the provider even without a key."""
    return EmbeddingService(
        session,
        OpenAIQuestionProvider(
            settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        ),
    )


def _index_batch(
    *,
    service: IngestionService,
    session: Session,
    session_factory: Callable[[], Session],
    settings: Settings,
    job: ProcessingJob,
    run_token: str,
    source: DataSource,
    folder: WorkspaceFolder,
    document_results: list,
    source_folders: list,
    outcomes: list[dict],
    start: int,
    batch_size: int,
) -> bool:
    """Index, embed and project one batch of ``document_results`` in its own durable unit.

    Updates ``outcomes`` in place. Returns False when the job lost its lease (the caller stops).
    """
    from app.library.manual_sync import update_progress

    batch = document_results[start:start + batch_size]
    update_progress(session, job, stage="indexing")
    session.commit()
    require_active_sa_scope(session, source, folder, settings)
    projected_job = service.apply_reconciliation(
        job_id=job.id, run_token=run_token,
        documents=DiscoveryResult(documents=batch, full_snapshot=False),
        manual_folders=source_folders, finalize=False,
        remove_missing=False, report_progress=False,
    )
    if projected_job is None:
        session.rollback()
        return False
    # Do not commit an updated document before its vectors are ready.
    # Progress is independent of the atomic document/vector write.
    # PostgreSQL can publish it while the indexing transaction stays
    # open; SQLite permits only one writer (test portability).
    if session.get_bind().dialect.name == "postgresql":
        with session_factory() as progress_session:
            update_progress(progress_session, job, stage="embedding")
            progress_session.commit()
    else:
        update_progress(session, job, stage="embedding")
    _embedding_service(session, settings).embed_workspace(
        scope=OrganizationScope(job.organization_id),
        workspace_folder_id=job.workspace_folder_id,
        external_file_ids=[item.external_file_id for item in batch],
    )
    completed_ids = {item.external_file_id for item in document_results[:start + batch_size]}
    for outcome in outcomes:
        if outcome["external_id"] in completed_ids:
            outcome["processed"] = True
    batch_errors = dict(session.execute(select(Document.external_file_id, Document.error_code).where(
        Document.organization_id == job.organization_id,
        Document.workspace_folder_id == job.workspace_folder_id,
        Document.external_file_id.in_([item.external_file_id for item in batch]),
        Document.index_status == "failed",
    )).all())
    batch_skipped = set(session.scalars(select(Document.external_file_id).where(
        Document.organization_id == job.organization_id,
        Document.workspace_folder_id == job.workspace_folder_id,
        Document.external_file_id.in_([item.external_file_id for item in batch]),
        Document.index_status == "skipped",
    )))
    for outcome in outcomes:
        if outcome["external_id"] in batch_errors:
            outcome["error_code"] = batch_errors[outcome["external_id"]]
        elif outcome["external_id"] in batch_skipped:
            # Empty content is history-only: it advances progress,
            # never counts as a failure.
            outcome.update(status="skipped", reason=EMPTY_CONTENT)
    LibraryService(session).project_successful_sync(
        organization_id=job.organization_id, source=source,
        documents=batch, folders=source_folders,
        workspace_folder_id=job.workspace_folder_id, partial=True,
    )
    update_progress(session, job, stage="embedding", outcomes=outcomes,
                    processed=sum(item["processed"] for item in outcomes),
                    failed=sum(bool(item["error_code"]) for item in outcomes),
                    skipped=sum(item.get("status") == "skipped" for item in outcomes),
                    docs_ready=session.scalar(select(func.count(func.distinct(DocumentChunk.document_id))).join(
                        Document, Document.id == DocumentChunk.document_id,
                    ).where(
                        Document.organization_id == job.organization_id,
                        Document.workspace_folder_id == job.workspace_folder_id,
                        Document.index_status == "indexed",
                        DocumentChunk.embedding.is_not(None),
                        DocumentChunk.embedding_model == EMBEDDING_MODEL,
                    )) or 0)
    projected_job.started_at = datetime.now(UTC)
    session.commit()
    return True


def _store_cursors(
    session: Session,
    source: DataSource,
    provider: object,
    discovery: DiscoveryResult | None,
    selections: list[WorkspaceFolderSelection],
    completed_job: ProcessingJob,
) -> None:
    """Persist provider cursors, refreshed credentials and the sync timestamps; the caller commits."""
    if discovery and discovery.delta_links is not None:
        selections_by_id = {item.id: item for item in selections}
        encrypt_delta_link = getattr(provider, "encrypt_delta_link", None)
        for selection_id, cursor in discovery.delta_links.items():
            selection = selections_by_id.get(selection_id)
            if selection is not None:
                selection.encrypted_delta_link = (
                    encrypt_delta_link(cursor)
                    if cursor and encrypt_delta_link
                    else None
                )
    updated_credentials = getattr(provider, "updated_encrypted_credentials", None)
    if updated_credentials:
        source.encrypted_credentials = updated_credentials
    if getattr(source, "provider", None) == "google_drive_sa" and discovery and discovery.full_snapshot:
        from app.integrations.google_sa_models import DriveFolderLink
        selected_roots = {x.external_folder_id for x in selections}
        for link in session.scalars(select(DriveFolderLink).where(
            DriveFolderLink.organization_id == source.organization_id,
            DriveFolderLink.data_source_id == source.id,
            DriveFolderLink.external_folder_id.in_(selected_roots))):
            link.last_reconciled_at = completed_job.completed_at
    source.last_synced_at = completed_job.completed_at


@celery_app.task(
    bind=True,
    name="document_intelligence.ingestion.reconcile",
    max_retries=3,
    default_retry_delay=10,
)
def reconcile_workspace_folder(self, job_id: str) -> None:  # type: ignore[no-untyped-def]
    settings = get_settings()
    session_factory = build_session_factory(build_engine(settings))
    with session_factory() as session:
        service = IngestionService(session)
        service.settings = settings
        service.eligible_mime_types = eligible_mime_types(settings)
        source_provider = "unknown"
        source: DataSource | None = None
        run_token: str | None = None
        try:
            job = service.claim(job_id=UUID(job_id))
            if job is None:
                return
            run_token = job.run_token
            if run_token is None:
                return
            # Do not retain a database transaction or row lock while reading a
            # remote folder. A duplicate delivery will see the fresh lease.
            session.commit()
            loaded = _load_reconcile_inputs(service, session, job, run_token)
            if loaded is None:
                return
            folder, source = loaded
            source_provider = getattr(source, "provider", "google_drive")
            provider = IntegrationRegistry(settings).get(
                source_provider,
                session=session,
                source_id=source.id,
                organization_id=job.organization_id,
                session_factory=session_factory,
            )
            provider.eligible_mime_types = eligible_mime_types(settings)
            selections = _load_selections(service, session, job, run_token, folder)
            if selections is None:
                return
            discover_kwargs = _discover_kwargs(session, settings, job, source, source_provider, selections)
            from app.library.manual_sync import scoped_documents, update_progress

            last_progress_at = None
            pending_progress = None

            def discovering_progress(processed, total):
                nonlocal last_progress_at, pending_progress
                pending_progress = (processed, total)
                now = monotonic()
                if (last_progress_at is not None and now - last_progress_at < 1.5
                        and not (total > 0 and processed >= total)):
                    return
                update_progress(session, job, stage="discovering", processed=processed, total=total)
                session.commit()
                last_progress_at = now
                pending_progress = None

            update_progress(session, job, stage="discovering", processed=0, total=0, failed=0,
                            skipped=0, outcomes=[])
            session.commit()
            discover_kwargs["progress_callback"] = discovering_progress
            discovered_documents = provider.discover(**discover_kwargs)
            if pending_progress is not None:
                processed, total = pending_progress
                update_progress(session, job, stage="discovering", processed=processed, total=total)
                session.commit()
            discovery = (
                discovered_documents if isinstance(discovered_documents, DiscoveryResult) else None
            )
            document_results = discovery.documents if discovery else discovered_documents
            require_active_sa_scope(session, source, folder, settings)
            # Keep remote metadata and the document snapshot in the same unit
            # of work. A failed projection retries the job and never leaves a
            # ready sync that cannot be browsed from the Company Library.
            folders_for = getattr(provider, "folders_for_selections", None)
            source_folders = (
                folders_for(
                    encrypted_credentials=source.encrypted_credentials, selections=selections
                )
                if folders_for
                else provider.folders(encrypted_credentials=source.encrypted_credentials)
            )
            document_results, source_folders = LibraryService(session).filter_excluded_content(
                organization_id=job.organization_id, source_id=source.id,
                documents=document_results, folders=source_folders,
                workspace_folder_id=job.workspace_folder_id,
            )
            discovered_documents = (
                replace(discovery, documents=document_results) if discovery else document_results
            )
            manual_documents = scoped_documents(session, job, document_results, source_folders)
            outcomes = [{"external_id": item.external_file_id, "name": item.name,
                         "processed": False, "error_code": None} for item in manual_documents]
            update_progress(session, job, total=len(manual_documents), processed=0,
                            failed=0, skipped=0, stage="indexing", outcomes=outcomes)
            session.commit()
            session.refresh(source)
            if source.status != "connected":
                _fail(service, session, job.id, run_token, "source_not_connected")
                return
            # Each batch is an independent durable unit. Full snapshot removals,
            # catalog pruning and provider cursors are applied only after all batches.
            batch_size = 25
            for start in range(0, len(document_results), batch_size):
                if not _index_batch(
                    service=service, session=session, session_factory=session_factory,
                    settings=settings, job=job, run_token=run_token, source=source, folder=folder,
                    document_results=document_results, source_folders=source_folders,
                    outcomes=outcomes, start=start, batch_size=batch_size,
                ):
                    return
            # Incremental discovery can be empty while old/null vectors need
            # repair after a model change. Preserve the workspace-wide backfill.
            update_progress(session, job, stage="embedding")
            session.commit()
            _embedding_service(session, settings).embed_workspace(
                scope=OrganizationScope(job.organization_id),
                workspace_folder_id=job.workspace_folder_id,
            )
            require_active_sa_scope(session, source, folder, settings)
            projected_job = service.apply_reconciliation(
                job_id=job.id, run_token=run_token, documents=discovered_documents,
                manual_folders=source_folders, finalize=False,
                index_documents=False, report_progress=False,
            )
            if projected_job is None:
                session.rollback()
                return
            session.refresh(source)
            if source.status != "connected":
                session.rollback()
                _fail(service, session, job.id, run_token, "source_not_connected")
                return
            completed_job = service.finalize_reconciliation(
                job_id=job.id,
                run_token=run_token,
                partial_failure=service.has_failed_documents(
                    organization_id=job.organization_id,
                    workspace_folder_id=job.workspace_folder_id,
                ),
            )
            if completed_job is None:
                session.rollback()
                return
            LibraryService(session).project_successful_sync(
                organization_id=job.organization_id,
                source=source,
                documents=(discovery.catalog_documents
                           if discovery and discovery.catalog_documents is not None else document_results),
                folders=source_folders,
                workspace_folder_id=job.workspace_folder_id,
                full_snapshot=bool(discovery and discovery.full_snapshot),
                removed_file_ids=discovery.removed_file_ids if discovery else (),
            )
            _store_cursors(session, source, provider, discovery, selections, completed_job)
            session.commit()
            refresh_followed_after_sync(session, settings, job.workspace_folder_id)
            trigger_automations_after_sync(session, settings, job.workspace_folder_id)
            logger.info(
                "workspace reconciliation complete",
                extra={
                    "event": "ingestion_sync",
                    "result": "complete",
                    "provider": source_provider,
                    "action": "reconcile",
                    "job_id": job_id,
                },
            )
        except FolderAccessLost as error:
            session.rollback()
            if source is not None:
                from app.integrations.google_drive_sa_service import DriveSaConnectionService
                DriveSaConnectionService(session, settings).mark_suspect(source, error.folder_id)
            if run_token is not None:
                service.fail(job_id=UUID(job_id), error_code="folder_access_lost", expected_run_token=run_token)
            session.commit()
        except (RobotUnavailable, SaRequestError) as error:
            session.rollback()
            if source is not None and isinstance(error, RobotUnavailable):
                source.status = "provider_error"
                logger.error("robot token unavailable", extra={"event": "drive_sa.robot_unavailable"})
            if run_token is not None:
                service.fail(job_id=UUID(job_id), error_code="robot_unavailable" if isinstance(error, RobotUnavailable) else error.code,
                             expected_run_token=run_token)
            session.commit()
        except SourceRemoteUnauthorized:
            if source is not None:
                source.status = "reauth_required"
            if run_token is not None:
                service.fail(
                    job_id=UUID(job_id),
                    error_code="source_reauth_required",
                    expected_run_token=run_token,
                )
            session.commit()
            logger.warning(
                "workspace reconciliation requires authorization",
                extra={
                    "event": "ingestion_sync",
                    "result": "reauth_required",
                    "reason": "remote_401_or_403",
                    "provider": source_provider,
                    "action": "reconcile",
                    "job_id": job_id,
                },
            )
        except AIProviderUnavailable as error:
            if run_token is None:
                raise
            # Roll back this batch only; prior committed batches remain searchable.
            session.rollback()
            # A rejected API key never heals by waiting: fail now and make it alertable.
            auth_rejected = isinstance(error, AIProviderAuthError)
            if auth_rejected:
                logger.error(
                    "embedding provider rejected the configured credentials",
                    extra={
                        "event": "ingestion_embedding",
                        "result": "provider_auth_failed",
                        "action": "embed",
                        "status": error.status_code,
                        "job_id": job_id,
                    },
                )
            if auth_rejected or self.request.retries >= self.max_retries:
                _fail(service, session, UUID(job_id), run_token, "embedding_failed")
                logger.warning(
                    "workspace embedding failed",
                    extra={
                        "event": "ingestion_embedding",
                        "result": "failed",
                        "action": "embed",
                        "job_id": job_id,
                    },
                )
                return
            service.release_for_retry(job_id=UUID(job_id), expected_run_token=run_token)
            session.commit()
            raise self.retry(countdown=10 * (2**self.request.retries))
        except UsageLimitExceeded:
            if run_token is None:
                raise
            # A limit check may follow a usage-record write. Discard every
            # uncommitted side effect before recording the terminal job state.
            session.rollback()
            _fail(service, session, UUID(job_id), run_token, "usage_limit_exceeded")
            logger.warning(
                "workspace reconciliation exceeded its organization usage limit",
                extra={
                    "event": "ingestion_sync",
                    "result": "usage_limit_exceeded",
                    "provider": source_provider,
                    "action": "reconcile",
                    "job_id": job_id,
                },
            )
        except RemoteThrottled as error:
            session.rollback()
            if run_token is None:
                raise
            exhausted = self.request.retries >= self.max_retries
            if exhausted:
                service.fail(job_id=UUID(job_id), error_code="source_rate_limited", expected_run_token=run_token)
            else:
                service.release_for_retry(job_id=UUID(job_id), expected_run_token=run_token)
            session.commit()
            logger.warning("remote source rate limited", extra={"event": "ingestion_sync", "result": "rate_limited", "provider": source_provider, "job_id": job_id})
            if exhausted:
                return
            raise self.retry(countdown=max(error.retry_after_seconds or 0, 30 * (2 ** self.request.retries)))
        except Exception as error:
            session.rollback()
            if run_token is None:
                raise
            if self.request.retries >= self.max_retries:
                _fail(service, session, UUID(job_id), run_token, "sync_failed")
                logger.warning(
                    "workspace reconciliation failed",
                    extra={
                        "event": "ingestion_sync",
                        "result": "failed",
                        "provider": source_provider,
                        "action": "reconcile",
                        "job_id": job_id,
                    },
                )
                return
            service.release_for_retry(job_id=UUID(job_id), expected_run_token=run_token)
            session.commit()
            raise self.retry(exc=error, countdown=10 * (2**self.request.retries)) from error
