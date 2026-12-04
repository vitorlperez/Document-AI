"""Simultaneous first sign-ins of the configured admin produce one admin and one marker (advisory lock, real Postgres)."""

import threading

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core.models import Base
from app.identity.bootstrap import bootstrap_completed, bootstrap_first_admin
from app.identity.models import InstanceSetting, User
from app.organizations.models import PlatformStaff

pytestmark = pytest.mark.postgres
ADMIN = "admin@example.com"


def test_concurrent_first_signins_create_one_admin_and_one_marker(test_database_url):
    engine = create_engine(test_database_url, pool_size=8)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        user = User(email=ADMIN)
        session.add(user)
        session.flush()
        user_id = user.id
    count = 6
    barrier = threading.Barrier(count)
    wins: list[bool] = []
    errors: list[BaseException] = []

    def attempt():
        try:
            with factory() as session:
                user = session.get(User, user_id)
                barrier.wait()
                won = bootstrap_first_admin(session, user, ADMIN)
                session.commit()
                wins.append(won)
        except BaseException as error:  # noqa: BLE001 -- surfaced below
            errors.append(error)

    threads = [threading.Thread(target=attempt) for _ in range(count)]
    [t.start() for t in threads]
    [t.join(timeout=30) for t in threads]
    assert not errors
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(PlatformStaff).where(PlatformStaff.role == "admin")) == 1
        assert session.scalar(select(func.count()).select_from(InstanceSetting)) == 1
        assert bootstrap_completed(session)
    assert sorted(wins) == [False] * (count - 1) + [True]
    Base.metadata.drop_all(engine)
    engine.dispose()
