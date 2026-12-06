"""
youtube_bot.youtube_api
=======================
Todas as operações de I/O com a YouTube Data API v3.

Custo de quota (unidades) por chamada:
  - playlistItems.list / videos.list → 1 (videos.list aceita até 50 IDs por chamada)
  - playlistItems.insert             → 50
  - playlistItems.delete             → 50
Quota padrão do projeto: 10.000 unidades/dia.
"""

import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from googleapiclient.errors import HttpError

from youtube_bot import config

logger = logging.getLogger(__name__)

# Motivos de erro que indicam falta de quota — não adianta continuar a execução
_QUOTA_REASONS = frozenset(
    {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded", "userRateLimitExceeded"}
)


class QuotaExceededError(Exception):
    """A quota da YouTube Data API acabou; a execução deve parar."""


@dataclass(frozen=True)
class PlaylistEntry:
    """Um vídeo dentro de uma playlist monitorada."""

    playlist_id: str
    item_id: str  # ID do playlistItem (necessário para removê-lo)
    video_id: str
    owner_channel_id: str | None  # canal dono do vídeo (None se privado/removido)


def _error_reasons(err: HttpError) -> set[str]:
    """Extrai os campos `reason` do corpo de um erro da API (vazio se ilegível)."""
    try:
        payload = json.loads(err.content.decode("utf-8"))
        return {e.get("reason") for e in payload["error"].get("errors", [])}
    except (ValueError, KeyError, AttributeError, TypeError):
        return set()


def is_quota_error(err: HttpError) -> bool:
    """
    Distingue 403 de quota de outros 403 (ex.: playlist sem permissão).

    O YouTube devolve 403 tanto para quota estourada quanto para acesso
    negado; só o campo `reason` do corpo diferencia os dois casos.
    """
    status = getattr(err.resp, "status", None)
    if status == 429:
        return True
    if status != 403:
        return False
    return bool(_error_reasons(err) & _QUOTA_REASONS)


def is_unaddable_video_error(err: HttpError) -> bool:
    """
    True quando o problema é o VÍDEO, não a playlist: o YouTube recusa inseri-lo
    (400 failedPrecondition — ex.: live agendada, vídeo restrito) ou ele não
    existe mais (404 videoNotFound). Nesses casos só aquele vídeo é pulado.
    """
    status = getattr(err.resp, "status", None)
    reasons = _error_reasons(err)
    return (status == 400 and "failedPrecondition" in reasons) or (
        status == 404 and "videoNotFound" in reasons
    )


def _execute(request: Any) -> dict[str, Any]:
    """
    Executa uma requisição com retry automático (5xx/429, backoff exponencial)
    e converte erros de quota em QuotaExceededError.
    """
    try:
        return request.execute(num_retries=config.API_NUM_RETRIES)
    except HttpError as err:
        if is_quota_error(err):
            raise QuotaExceededError(str(err)) from err
        raise


# ============================================================
# READ
# ============================================================

def get_uploads_playlist_id(channel_id: str) -> str:
    """
    Retorna o ID da playlist de uploads de um canal SEM chamar a API.

    A playlist de uploads de um canal "UCxxxx" é sempre "UUxxxx" — isso
    economiza uma chamada channels.list por canal a cada execução.
    """
    if not channel_id.startswith("UC"):
        raise ValueError(f"channel_id inválido (esperado prefixo 'UC'): {channel_id}")
    return "UU" + channel_id[2:]


def video_published_at(item: dict[str, Any]) -> str:
    """
    Data de publicação do vídeo de um playlistItem (ISO 8601).

    Prefere contentDetails.videoPublishedAt (data real do vídeo); o
    snippet.publishedAt é a data em que o item entrou na playlist (e o único
    disponível para lives agendadas).
    """
    return item.get("contentDetails", {}).get("videoPublishedAt") or item["snippet"][
        "publishedAt"
    ]


def list_recent_playlist_videos(
    youtube: Any,
    playlist_id: str,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """
    Retorna os vídeos mais recentes de uma playlist qualquer (ex.: a playlist
    de um programa dentro de um canal maior).

    Diferente da playlist de uploads, a ordem de uma playlist comum é definida
    pelo dono (os novos podem estar no fim). Por isso lê a playlist inteira
    (1 unidade de quota a cada 50 vídeos) e ordena pela data de publicação.
    """
    items = list(
        _paginate(
            lambda token: youtube.playlistItems().list(
                part="snippet,contentDetails",
                playlistId=playlist_id,
                maxResults=50,
                pageToken=token,
            )
        )
    )
    items.sort(key=video_published_at, reverse=True)
    return items[: limit or config.UPLOADS_LOOKBACK]


def list_latest_uploads(
    youtube: Any,
    uploads_playlist_id: str,
    max_results: int | None = None,
) -> list[dict[str, Any]]:
    """Retorna os vídeos mais recentes de uma playlist de uploads."""
    resp = _execute(
        youtube.playlistItems().list(
            part="snippet,contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=max_results or config.UPLOADS_LOOKBACK,
        )
    )
    return resp.get("items", [])


def _paginate(make_request: Callable[[str | None], Any]) -> Iterator[dict[str, Any]]:
    """Percorre todas as páginas de um endpoint de listagem, item a item."""
    page_token: str | None = None
    while True:
        resp = _execute(make_request(page_token))
        yield from resp.get("items", [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            return


def get_liked_videos(youtube: Any, state: dict[str, Any]) -> set[str]:
    """
    Retorna o conjunto de IDs de todos os vídeos curtidos pelo usuário.

    Usa cache com TTL de LIKED_CACHE_TTL_HOURS armazenado no state.
    """
    cache = state.get("_liked_videos_cache", {})
    cached_at_str: str | None = cache.get("cached_at")

    if cached_at_str:
        try:
            cached_at = datetime.fromisoformat(cached_at_str.replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - cached_at).total_seconds() / 3600
        except ValueError:
            age_hours = float("inf")
        if age_hours < config.LIKED_CACHE_TTL_HOURS:
            cached_ids: list[str] = cache.get("ids", [])
            logger.info(
                "Cache de liked videos válido (%d vídeos, %.1fh atrás).",
                len(cached_ids),
                age_hours,
            )
            return set(cached_ids)

    logger.info("Buscando liked videos da API do YouTube...")
    liked = {
        item["id"]
        for item in _paginate(
            lambda token: youtube.videos().list(
                part="id", myRating="like", maxResults=50, pageToken=token
            )
        )
    }

    state["_liked_videos_cache"] = {
        "ids": sorted(liked),
        "cached_at": datetime.now(timezone.utc).isoformat(),
    }
    logger.info("Liked videos carregados da API: %d", len(liked))
    return liked


def get_broadcast_status(youtube: Any, video_ids: list[str]) -> dict[str, str]:
    """
    Retorna {video_id: liveBroadcastContent} ("none", "live" ou "upcoming").

    Vídeos privados, removidos ou inexistentes não aparecem no resultado.
    Custa 1 unidade a cada 50 vídeos.
    """
    status: dict[str, str] = {}
    for start in range(0, len(video_ids), 50):
        chunk = video_ids[start : start + 50]
        resp = _execute(
            youtube.videos().list(part="snippet", id=",".join(chunk), maxResults=50)
        )
        for item in resp.get("items", []):
            status[item["id"]] = item["snippet"].get("liveBroadcastContent", "none")
    return status


def list_playlist_entries(youtube: Any, playlist_ids: set[str]) -> list[PlaylistEntry]:
    """
    Lista todos os vídeos das playlists monitoradas, com o canal dono de cada um.

    Usa part="snippet" (mesmo custo de "contentDetails": 1 unidade por página),
    que traz o ID do item, o vídeo e o videoOwnerChannelId.
    """
    entries: list[PlaylistEntry] = []
    for playlist_id in sorted(playlist_ids):
        for item in _paginate(
            lambda token, pid=playlist_id: youtube.playlistItems().list(
                part="snippet", playlistId=pid, maxResults=50, pageToken=token
            )
        ):
            snippet = item["snippet"]
            entries.append(
                PlaylistEntry(
                    playlist_id=playlist_id,
                    item_id=item["id"],
                    video_id=snippet["resourceId"]["videoId"],
                    owner_channel_id=snippet.get("videoOwnerChannelId"),
                )
            )
    return entries


# ============================================================
# WRITE
# ============================================================

def add_video_to_playlist(youtube: Any, playlist_id: str, video_id: str) -> None:
    """Insere um vídeo em uma playlist (custa 50 unidades de quota)."""
    _execute(
        youtube.playlistItems().insert(
            part="snippet",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )
    )


def remove_playlist_item(youtube: Any, item_id: str) -> None:
    """Remove um item de uma playlist (custa 50 unidades de quota)."""
    _execute(youtube.playlistItems().delete(id=item_id))
