"""Impact preview and purge of derived content after access is withdrawn (ADR-0021 §8.3-§8.4).

Reads hide immediately (``derived_visibility``); this module computes what a removal would hide *before* it
happens and, ≥ 24 h after the loss, physically replaces the hidden content with tombstones. Everything is
idempotent: a second pass over the same data changes nothing.
"""
from collections.abc import Collection, Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.scoping import OrganizationScope
from app.ingestion.service import SyncAccessDenied
from app.knowledge.derived_visibility import (
    HIDDEN_NOTICE,
    answer_provenance,
    build_index,
    hidden_response,
)
from app.knowledge.models import Conversation, ConversationMessage
from app.spaces.access import SpaceAccess, SpaceAccessResolver
from app.spaces.models import Space, SpaceFolderGrant, SpaceMember

PURGE_GRACE = timedelta(hours=24)
PURGE_LOOKBACK = timedelta(days=30)  # losses older than this were purged by an earlier daily pass
MESSAGE_SCAN_LIMIT = 5000
_BATCH = 500
ZERO_PURGE = {"messages": 0}


def lost_node_ids(access: SpaceAccess, space_id: UUID | None) -> set[UUID]:
    """Granted library folders the person reads ONLY through ``space_id`` (their other Spaces do not grant them)."""
    if space_id is None:
        return set()
    return {node for node, spaces in access.node_grants.items() if spaces <= {space_id}}


def _after(access: SpaceAccess, lost: set[UUID], lost_nodes: Collection[UUID] = ()) -> SpaceAccess:
    """What the person still reads once ``lost`` scopes and ``lost_nodes`` granted folders are gone."""
    return SpaceAccess(access.organization_id, access.user_id, {},
                       {folder: frozenset() for folder in access.folder_ids - lost},
                       node_grants={node: spaces for node, spaces in access.node_grants.items()
                                    if node not in set(lost_nodes)})


def _messages(session: Session, organization_id: UUID, user_id: UUID, limit: int | None = None) -> Iterator[list[ConversationMessage]]:
    query = (select(ConversationMessage).join(Conversation, Conversation.id == ConversationMessage.conversation_id)
             .where(Conversation.organization_id == organization_id, Conversation.user_id == user_id,
                    ConversationMessage.role == "assistant").order_by(ConversationMessage.created_at.desc(), ConversationMessage.id))
    if limit:
        query = query.limit(limit)
    rows = list(session.scalars(query))
    for start in range(0, len(rows), _BATCH):
        yield rows[start:start + _BATCH]


def derived_impact(
    session: Session, organization_id: UUID, user_id: UUID, *, lost_folder_ids: set[UUID],
    lost_space_id: UUID | None = None,
) -> dict[str, int]:
    """What losing ``lost_folder_ids`` and the library folders granted only by ``lost_space_id`` (net of the person's
    other Spaces) would hide or stop. Read-only."""
    result = {"conversations_hidden": 0}
    lost = set(lost_folder_ids)
    scope = OrganizationScope(organization_id)
    access = SpaceAccessResolver(session).resolve(scope=scope, user_id=user_id)
    nodes = lost_node_ids(access, lost_space_id)
    if not lost and not nodes:
        return result
    after = _after(access, lost, nodes)
    hidden_conversations: set[UUID] = set()
    for batch in _messages(session, organization_id, user_id, MESSAGE_SCAN_LIMIT):
        provenance = {m.id: answer_provenance(m.response, m.context) for m in batch}
        now_index = build_index(session, access, provenance.values())
        later_index = build_index(session, after, provenance.values())
        hidden_conversations |= {m.conversation_id for m in batch
                                 if now_index.visible(provenance[m.id]) and not later_index.visible(provenance[m.id])}
    result["conversations_hidden"] = len(hidden_conversations)
    return result


def purge_derived_for_user(session: Session, organization_id: UUID, user_id: UUID) -> dict[str, int]:
    """Tombstone everything of this person's that cites content they can no longer read. No grace is applied here."""
    counts = dict(ZERO_PURGE)
    scope = OrganizationScope(organization_id)
    try:
        access = SpaceAccessResolver(session).resolve(scope=scope, user_id=user_id)
    except SyncAccessDenied:
        return counts  # left the organization: the membership check already cuts everything
    for batch in _messages(session, organization_id, user_id):
        provenance = {m.id: answer_provenance(m.response, m.context) for m in batch}
        index = build_index(session, access, provenance.values())
        for message in batch:
            if provenance[message.id] and not index.visible(provenance[message.id]):
                message.content, message.context, message.response = HIDDEN_NOTICE, None, hidden_response()
                counts["messages"] += 1
    session.flush()
    return counts


def _add(total: dict[str, int], part: dict[str, int]) -> None:
    for key, value in part.items():
        total[key] = total.get(key, 0) + value


def purge_derived_for_folder(
    session: Session, organization_id: UUID, workspace_folder_id: UUID, *, now: datetime | None = None,
    grace: timedelta = PURGE_GRACE,
) -> dict[str, int]:
    """Purge for every member of a Space whose grant on this folder was revoked at least ``grace`` ago."""
    cutoff = (now or datetime.now(UTC)) - grace
    spaces = select(SpaceFolderGrant.space_id).where(
        SpaceFolderGrant.organization_id == organization_id, SpaceFolderGrant.workspace_folder_id == workspace_folder_id,
        SpaceFolderGrant.revoked_at.is_not(None), SpaceFolderGrant.revoked_at <= cutoff)
    users = set(session.scalars(select(SpaceMember.user_id).where(
        SpaceMember.organization_id == organization_id, SpaceMember.space_id.in_(spaces))))
    total = dict(ZERO_PURGE)
    for user_id in sorted(users, key=str):
        _add(total, purge_derived_for_user(session, organization_id, user_id))
    return total


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def purge_hidden_derived(
    session: Session, *, now: datetime | None = None, grace: timedelta = PURGE_GRACE,
    lookback: timedelta = PURGE_LOOKBACK,
) -> dict[str, int]:
    """The daily job: purge people who lost a membership, a granted folder or a whole Space ≥ ``grace`` ago."""
    now = now or datetime.now(UTC)
    cutoff, floor = now - grace, now - lookback
    pairs: set[tuple[UUID, UUID]] = set()
    for org, user in session.execute(select(SpaceMember.organization_id, SpaceMember.user_id).where(
            SpaceMember.removed_at.is_not(None), SpaceMember.removed_at <= cutoff, SpaceMember.removed_at >= floor)):
        pairs.add((org, user))
    closed = select(SpaceFolderGrant.space_id).where(
        SpaceFolderGrant.revoked_at.is_not(None), SpaceFolderGrant.revoked_at <= cutoff, SpaceFolderGrant.revoked_at >= floor
    ).union(select(Space.id).where(Space.archived_at.is_not(None), Space.archived_at <= cutoff, Space.archived_at >= floor))
    for org, user in session.execute(select(SpaceMember.organization_id, SpaceMember.user_id).where(
            SpaceMember.space_id.in_(closed))):
        pairs.add((org, user))
    total = dict(ZERO_PURGE)
    for org, user in sorted(pairs, key=lambda pair: (str(pair[0]), str(pair[1]))):
        _add(total, purge_derived_for_user(session, org, user))
    return total
