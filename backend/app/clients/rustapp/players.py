from pydantic import ValidationError

from app.clients.rustapp.client import RustAppClient
from app.clients.rustapp.exceptions import RustAppResponseError
from app.schemas.rustapp.players import RustAppPlayersPage


async def fetch_players_page(
    client: RustAppClient,
    *,
    page: int,
    limit: int,
) -> RustAppPlayersPage:
    async with client.checked_get(
        "/players/browse-full",
        params={
            "page": page,
            "limit": limit,
            "offline": False,
            "only_vpn": False,
            "only_report_ignore": False,
            "only_with_comment": False,
            "sort": "created_at",
        },
    ) as response:
        try:
            return RustAppPlayersPage.model_validate_json(response.content)
        except ValidationError:
            raise RustAppResponseError("Некорректный ответ со списком игроков RustApp") from None
