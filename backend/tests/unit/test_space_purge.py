"""T-H6: real impact numbers and the 24 h purge job for derived content."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.models import Base
from app.ingestion.tasks import beat_schedule, celery_app
from app.knowledge.derived import (
    derived_impact,
    purge_derived_for_folder,
    purge_derived_for_user,
    purge_hidden_derived,
)
from app.knowledge.derived_visibility import HIDDEN_NOTICE
from app.knowledge.models import Conversation, ConversationMessage
from app.spaces.models import SpaceFolderGrant, SpaceMember
from tests.spaces_helpers import seed_world


@pytest.fixture()
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        yield db


def derived_content(session, world, who="bruno"):
    """Bruno has answers derived from RH and from Geral."""
    user = world.users[who]
    conversation = Conversation(organization_id=world.organization_id, user_id=user, title="c")
    session.add(conversation)
    session.flush()
    for position, key in enumerate(("rh", "politicas"), start=1):
        session.add(ConversationMessage(conversation_id=conversation.id, position=position * 2 - 1, role="user", content="pergunta"))
        session.add(ConversationMessage(
            conversation_id=conversation.id, position=position * 2, role="assistant", content=f"resposta {key}",
            context={}, response={"answer": f"resposta {key}", "citations": [{"document_id": str(world.documents[key])}]}))
    session.flush()
    return conversation


def leave_rh(session, world, hours_ago):
    member = session.query(SpaceMember).filter_by(space_id=world.spaces["rh"], user_id=world.users["bruno"], removed_at=None).one()
    member.removed_at = datetime.now(UTC) - timedelta(hours=hours_ago)
    session.flush()


def test_impact_counts_only_what_disappears(session):
    world = seed_world(session)
    derived_content(session, world)
    impact = derived_impact(session, world.organization_id, world.users["bruno"], lost_folder_ids={world.folders["rh"]})
    assert impact == {"conversations_hidden": 1}
    none = derived_impact(session, world.organization_id, world.users["bruno"], lost_folder_ids=set())
    assert none == {"conversations_hidden": 0}


def test_impact_ignores_a_loss_that_another_space_still_covers(session):
    world = seed_world(session)
    derived_content(session, world)
    # carla is in RH and Diretoria: leaving Diretoria costs her nothing derived from RH
    impact = derived_impact(session, world.organization_id, world.users["carla"], lost_folder_ids={world.folders["diretoria"]})
    assert impact == {"conversations_hidden": 0}


def test_nothing_is_purged_before_24_hours(session):
    world = seed_world(session)
    conversation = derived_content(session, world)
    leave_rh(session, world, hours_ago=1)
    counts = purge_hidden_derived(session)
    assert sum(counts.values()) == 0
    assert session.query(ConversationMessage).filter_by(conversation_id=conversation.id, position=2).one().content == "resposta rh"


def test_purge_after_24_hours_tombstones_and_is_idempotent(session):
    world = seed_world(session)
    conversation = derived_content(session, world)
    leave_rh(session, world, hours_ago=25)
    counts = purge_hidden_derived(session)
    assert counts == {"messages": 1}
    messages = {m.position: m for m in session.query(ConversationMessage).filter_by(conversation_id=conversation.id)}
    assert messages[2].content == HIDDEN_NOTICE and messages[2].response == {"hidden": True, "reason": "access_changed"}
    assert messages[1].content == "pergunta" and messages[4].content == "resposta politicas"  # the question and visible answers stay
    assert sum(purge_hidden_derived(session).values()) == 0  # idempotent


def test_folder_revocation_purges_for_every_member_that_depended_on_it(session):
    world = seed_world(session)
    ana = derived_content(session, world, "ana")  # ana manages RH
    bruno = derived_content(session, world, "bruno")
    grant = session.query(SpaceFolderGrant).filter_by(space_id=world.spaces["rh"], workspace_folder_id=world.folders["rh"]).one()
    grant.revoked_at = datetime.now(UTC) - timedelta(hours=30)
    session.flush()
    counts = purge_derived_for_folder(session, world.organization_id, world.folders["rh"])
    assert counts["messages"] == 2
    for conversation in (ana, bruno):
        by_position = {m.position: m.content for m in session.query(ConversationMessage).filter_by(conversation_id=conversation.id)}
        assert by_position[2] == HIDDEN_NOTICE and by_position[4] == "resposta politicas"


def test_user_purge_is_a_noop_for_someone_who_lost_nothing(session):
    world = seed_world(session)
    derived_content(session, world, "carla")
    assert sum(purge_derived_for_user(session, world.organization_id, world.users["carla"]).values()) == 0


def test_the_job_is_scheduled_daily():
    entry = beat_schedule(15)["purge-hidden-derived"]
    assert entry["schedule"] == timedelta(days=1)
    assert entry["task"] in celery_app.tasks


def test_beat_keeps_only_sync_and_the_two_purges():
    assert set(beat_schedule(15)) == {"schedule-connected-source-reconciliation", "purge-extraction-cache", "purge-hidden-derived"}
