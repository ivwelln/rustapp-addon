import pytest

from app.crud.telegram_access import PERMISSIONS, activate, issue


@pytest.fixture
def authorize():
    async def grant(db, project, chat, permissions=None):
        key = await issue(db, project, str(10**17 + chat), permissions or list(PERMISSIONS))
        row = await activate(db, project, chat, key)
        assert row is not None
        return row

    return grant
