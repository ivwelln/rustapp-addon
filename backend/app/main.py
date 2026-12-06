import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from pydantic import Field, ValidationError

from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.health import router as health_router
from app.core.config import DatabaseSettings
from app.db.session import open_database_sessions
from app.services.dashboard.updates import DashboardUpdates


class DashboardSettings(DatabaseSettings):
    rustapp_project_id: int = Field(default=9867, gt=0)
    moderation_server_id: int = Field(default=163, gt=0)
    dashboard_public: bool = False
    dashboard_admin_key_sha256: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.dashboard_sessions = None
    app.state.dashboard_public = False
    app.state.dashboard_admin_key_sha256 = ""
    try:
        settings = DashboardSettings()
    except ValidationError:
        yield
    else:
        app.state.dashboard_project = settings.rustapp_project_id
        app.state.dashboard_server = settings.moderation_server_id
        app.state.dashboard_public = settings.dashboard_public
        app.state.dashboard_admin_key_sha256 = settings.dashboard_admin_key_sha256
        async with open_database_sessions(settings) as sessions:
            app.state.dashboard_sessions = sessions
            app.state.dashboard_updates = DashboardUpdates()
            listener = asyncio.create_task(app.state.dashboard_updates.listen(settings))
            try:
                yield
            finally:
                listener.cancel()
                with suppress(asyncio.CancelledError):
                    await listener


app = FastAPI(title="RustApp Addon", lifespan=lifespan)

app.include_router(health_router)
app.include_router(dashboard_router)
