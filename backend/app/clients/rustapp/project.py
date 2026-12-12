from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppResponseError
from app.schemas.rustapp.project import ProjectCourt, ProjectProfile, ProjectTariff, RustAppCourt


async def fetch_project_profile(client: RustAppClient, project_id: int) -> ProjectProfile:
    async with client.checked_get("/project") as response:
        projects = response.json()
        if isinstance(projects, list):
            for project in projects:
                if isinstance(project, dict) and project.get("id") == project_id:
                    return ProjectProfile.model_validate(project)
        raise RustAppResponseError("В ответе RustApp нет текущего проекта")


async def fetch_project_court(client: RustAppClient, project_id: int) -> ProjectCourt:
    async with client.checked_get("/court") as response:
        court = RustAppCourt.model_validate_json(response.content)
        if court.project_id != project_id:
            raise RustAppResponseError("RustApp вернул сведения другого проекта")
        return ProjectCourt(
            created_at=court.created_at,
            servers=sum(not server.deleted for server in court.servers),
        )


async def fetch_project_tariff(client: RustAppClient) -> ProjectTariff:
    async with client.checked_get("/tariff/") as response:
        return ProjectTariff.model_validate_json(response.content)
