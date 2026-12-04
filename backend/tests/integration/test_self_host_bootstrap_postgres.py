"""Two simultaneous first sign-ins must produce exactly one platform admin (advisory lock, real Postgres)."""

import threading

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.api.auth import bootstrap_first_admin
from app.core.models import Base
from app.identity.models import User
from app.organizations.models import PlatformStaff

pytestmark = pytest.mark.postgres


def test_concurrent_first_signins_create_one_admin(test_database_url):
    engine = create_engine(test_database_url, pool_size=8)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        users = [User(email=f"u{i}@example.com") for i in range(6)]
        session.add_all(users)
        session.flush()
        ids = [user.id for user in users]
    barrier = threading.Barrier(len(ids))
    wins: list[bool] = []

    def attempt(user_id):
        with factory() as session:
            user = session.get(User, user_id)
            barrier.wait()
            won = bootstrap_first_admin(session, user)
            session.commit()
            wins.append(won)

    threads = [threading.Thread(target=attempt, args=(uid,)) for uid in ids]
    [t.start() for t in threads]
    [t.join(timeout=30) for t in threads]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(PlatformStaff).where(PlatformStaff.role == "admin")) == 1
    assert sorted(wins) == [False] * (len(ids) - 1) + [True]
    Base.metadata.drop_all(engine)
    engine.dispose()
