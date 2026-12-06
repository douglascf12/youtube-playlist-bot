"""
youtube_bot.processor
=====================
Lógica de negócio do bot: filtragem de vídeos e orquestração do fluxo principal.

Responsabilidades:
  - is_recent          → regra de negócio: filtro por data de publicação
  - process_channel    → processa um canal e insere vídeos elegíveis
  - process_source_playlist → idem para a playlist de um programa
  - find_misplaced     → acha vídeos de canais monitorados na playlist errada
  - relocate_misplaced → move esses vídeos para a playlist do tema do canal
  - run                → orquestra a execução e devolve um RunReport
  - main               → entrypoint: executa, persiste state e define exit code
"""

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from youtube_bot import config
from youtube_bot.auth import load_creds
from youtube_bot.state import is_processed, load_state, mark_processed, save_state
from youtube_bot.youtube_api import (
    PlaylistEntry,
    QuotaExceededError,
    add_video_to_playlist,
    get_broadcast_status,
    get_liked_videos,
    get_uploads_playlist_id,
    is_unaddable_video_error,
    list_latest_uploads,
    list_playlist_entries,
    list_recent_playlist_videos,
    remove_playlist_item,
    video_published_at,
)

# Motivo de "skip" para vídeos já tratados em execuções anteriores
ALREADY_PROCESSED = "já processado"

logger = logging.getLogger(__name__)


# ============================================================
# Modelos
# ============================================================

@dataclass
class ChannelResult:
    """Resultado do processamento de um canal."""

    channel_id: str
    playlist_id: str
    added: list[str] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    error: str | None = None

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


@dataclass(frozen=True)
class Relocation:
    """Um vídeo movido da playlist errada para a do tema do seu canal."""

    video_id: str
    channel_id: str
    from_playlist: str
    to_playlist: str


@dataclass
class RelocationReport:
    """Resultado da realocação de vídeos em playlists erradas."""

    moved: list[Relocation] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    pending: int = 0  # ficaram para as próximas execuções (limite por execução)


@dataclass
class RunReport:
    """Resumo de uma execução completa do bot."""

    channels: list[ChannelResult] = field(default_factory=list)
    relocation: RelocationReport = field(default_factory=RelocationReport)
    quota_exceeded: bool = False

    @property
    def total_added(self) -> int:
        return sum(len(c.added) for c in self.channels)

    @property
    def total_already_processed(self) -> int:
        return sum(c.skipped.get(ALREADY_PROCESSED, 0) for c in self.channels)

    @property
    def has_errors(self) -> bool:
        return bool(self.failed or self.relocation.errors)

    @property
    def failed(self) -> list[ChannelResult]:
        return [c for c in self.channels if c.error]


# ============================================================
# Regras de negócio
# ============================================================

def is_recent(published_at_iso: str, now: datetime | None = None) -> bool:
    """Retorna True se o vídeo foi publicado dentro da janela configurada."""
    published = datetime.fromisoformat(published_at_iso.replace("Z", "+00:00"))
    now = now or datetime.now(timezone.utc)
    return now - published <= timedelta(days=config.MAX_VIDEO_AGE_DAYS)


def _process_items(
    youtube: Any,
    source_id: str,
    playlist_id: str,
    items: list[dict[str, Any]],
    state: dict[str, Any],
    liked_videos: set[str],
    existing_playlist_videos: set[str],
) -> ChannelResult:
    """
    Aplica os critérios de elegibilidade aos vídeos de uma fonte e insere os
    elegíveis na playlist de destino.

    Critérios (todos devem ser verdadeiros):
    - Não foi processado anteriormente (state)
    - Está disponível e não é uma live/estreia agendada (esta fica para depois)
    - Não está em nenhuma playlist monitorada
    - Foi publicado há menos de MAX_VIDEO_AGE_DAYS dias
    - Não foi curtido pelo usuário autenticado

    Limita inserções a MAX_VIDEOS_PER_CHANNEL por execução (proteção de quota).
    """
    result = ChannelResult(channel_id=source_id, playlist_id=playlist_id)

    def video_id_of(item: dict[str, Any]) -> str:
        return item["snippet"]["resourceId"]["videoId"]

    # Uma única chamada (1 unidade) diz quais candidatos estão disponíveis
    # e quais são lives/estreias que ainda não foram ao ar.
    candidates = [
        video_id_of(i) for i in items if not is_processed(state, source_id, video_id_of(i))
    ]
    broadcast = get_broadcast_status(youtube, candidates) if candidates else {}

    for item in items:
        video_id = video_id_of(item)

        if is_processed(state, source_id, video_id):
            result.skip(ALREADY_PROCESSED)
            continue

        if broadcast.get(video_id) == "upcoming":
            # Não marca como processado: entra quando a live/estreia acontecer
            logger.info("[%s] Agendado, fica para depois: %s", source_id, video_id)
            result.skip("agendado")
            continue

        skip_reason = None
        if video_id not in broadcast:
            skip_reason = "indisponível"
        elif video_id in existing_playlist_videos:
            skip_reason = "já em playlist"
        elif not is_recent(video_published_at(item)):
            skip_reason = "antigo"
        elif video_id in liked_videos:
            skip_reason = "curtido"

        if skip_reason:
            logger.info("[%s] Ignorado (%s): %s", source_id, skip_reason, video_id)
            result.skip(skip_reason)
            mark_processed(state, source_id, video_id)
            continue

        try:
            add_video_to_playlist(youtube, playlist_id, video_id)
        except HttpError as exc:
            if not is_unaddable_video_error(exc):
                raise
            # O problema é deste vídeo: pula só ele, sem derrubar a fonte
            logger.warning("[%s] YouTube recusou o vídeo %s: %s", source_id, video_id, exc)
            result.skip("recusado pelo YouTube")
            mark_processed(state, source_id, video_id)
            continue
        logger.info("[%s] Adicionado em %s: %s", source_id, playlist_id, video_id)
        mark_processed(state, source_id, video_id)
        existing_playlist_videos.add(video_id)
        result.added.append(video_id)

        if len(result.added) >= config.MAX_VIDEOS_PER_CHANNEL:
            break

    logger.info(
        "[%s] %d vídeo(s) adicionado(s), %d já processado(s)",
        source_id,
        len(result.added),
        result.skipped.get(ALREADY_PROCESSED, 0),
    )
    return result


def process_channel(
    youtube: Any,
    channel_id: str,
    playlist_id: str,
    state: dict[str, Any],
    liked_videos: set[str],
    existing_playlist_videos: set[str],
) -> ChannelResult:
    """
    Processa um canal: lê os uploads recentes e adiciona os elegíveis à playlist.

    Raises
    ------
    QuotaExceededError
        Propagada para que o orquestrador interrompa TODAS as fontes.
    """
    items = list_latest_uploads(youtube, get_uploads_playlist_id(channel_id))
    return _process_items(
        youtube, channel_id, playlist_id, items, state, liked_videos, existing_playlist_videos
    )


def process_source_playlist(
    youtube: Any,
    source_playlist_id: str,
    playlist_id: str,
    state: dict[str, Any],
    liked_videos: set[str],
    existing_playlist_videos: set[str],
) -> ChannelResult:
    """
    Processa a playlist de um programa (dentro de um canal que não é monitorado
    por inteiro): lê os vídeos mais recentes dela e adiciona os elegíveis.

    Raises
    ------
    QuotaExceededError
        Propagada para que o orquestrador interrompa TODAS as fontes.
    """
    items = list_recent_playlist_videos(youtube, source_playlist_id)
    return _process_items(
        youtube,
        source_playlist_id,
        playlist_id,
        items,
        state,
        liked_videos,
        existing_playlist_videos,
    )


def find_misplaced(
    entries: list[PlaylistEntry], channel_playlist_map: dict[str, str]
) -> list[tuple[PlaylistEntry, str]]:
    """
    Retorna os vídeos de canais monitorados que estão numa playlist monitorada
    diferente da playlist do tema do canal, junto com a playlist correta.

    Vídeos de canais não monitorados (adicionados à mão) e vídeos sem dono
    conhecido (privados/removidos) são ignorados.
    """
    misplaced: list[tuple[PlaylistEntry, str]] = []
    for entry in entries:
        target = channel_playlist_map.get(entry.owner_channel_id or "")
        if target and target != entry.playlist_id:
            misplaced.append((entry, target))
    return misplaced


def relocate_misplaced(
    youtube: Any,
    misplaced: list[tuple[PlaylistEntry, str]],
    entries: list[PlaylistEntry],
    result: RelocationReport,
    limit: int,
) -> None:
    """
    Move até `limit` vídeos para a playlist correta: insere na playlist do tema
    (se ainda não estiver lá) e remove da playlist errada.

    Preenche `result` à medida que avança, para que uma QuotaExceededError
    no meio do caminho não perca o registro do que já foi movido.

    Raises
    ------
    QuotaExceededError
        Propagada para que o orquestrador interrompa a execução.
    """
    in_playlist = {(e.video_id, e.playlist_id) for e in entries}

    for index, (entry, target) in enumerate(misplaced):
        if index >= limit:
            result.pending = len(misplaced) - index
            break
        try:
            if (entry.video_id, target) not in in_playlist:
                add_video_to_playlist(youtube, target, entry.video_id)
                in_playlist.add((entry.video_id, target))
            remove_playlist_item(youtube, entry.item_id)
        except QuotaExceededError:
            result.pending = len(misplaced) - index
            raise
        except HttpError as exc:
            logger.warning("Falha ao realocar %s: %s", entry.video_id, exc)
            result.errors.append(f"{entry.video_id}: HttpError {exc.status_code}")
            continue

        result.moved.append(
            Relocation(
                video_id=entry.video_id,
                channel_id=entry.owner_channel_id or "",
                from_playlist=entry.playlist_id,
                to_playlist=target,
            )
        )
        logger.info(
            "[%s] Realocado %s: %s → %s",
            entry.owner_channel_id,
            entry.video_id,
            entry.playlist_id,
            target,
        )


# ============================================================
# Orquestração
# ============================================================

def run(
    youtube: Any,
    channel_playlist_map: dict[str, str],
    state: dict[str, Any],
    playlist_sources: dict[str, str] | None = None,
) -> RunReport:
    """
    Executa o bot sobre todas as fontes: canais e playlists de programas.

    Um erro em um canal (canal removido, playlist sem permissão, 5xx após
    retries) é registrado e NÃO impede os demais. Falta de quota interrompe
    a execução inteira, pois todas as chamadas seguintes falhariam também.
    """
    report = RunReport()

    try:
        liked_videos = get_liked_videos(youtube, state)
        entries = list_playlist_entries(youtube, set(channel_playlist_map.values()))
    except QuotaExceededError:
        logger.warning("Quota da API esgotada antes de processar os canais.")
        report.quota_exceeded = True
        return report
    existing = {e.video_id for e in entries}
    logger.info("Vídeos já presentes nas playlists: %d", len(existing))

    sources = [(ch, pl, process_channel) for ch, pl in channel_playlist_map.items()]
    sources += [(src, pl, process_source_playlist) for src, pl in (playlist_sources or {}).items()]

    for channel_id, playlist_id, process in sources:
        logger.info("Processando fonte: %s → playlist: %s", channel_id, playlist_id)
        try:
            report.channels.append(
                process(youtube, channel_id, playlist_id, state, liked_videos, existing)
            )
        except QuotaExceededError:
            logger.warning("Quota da API esgotada — interrompendo a execução.")
            report.quota_exceeded = True
            break
        except Exception as exc:  # noqa: BLE001 — isolamento por canal é intencional
            logger.exception("[%s] Falha ao processar canal", channel_id)
            report.channels.append(
                ChannelResult(channel_id, playlist_id, error=f"{type(exc).__name__}: {exc}")
            )

    if report.quota_exceeded:
        return report

    # Depois dos vídeos novos (prioridade), usa o que sobra de quota para
    # corrigir vídeos que estão na playlist de outro tema.
    misplaced = find_misplaced(entries, channel_playlist_map)
    if misplaced:
        logger.info("Vídeos em playlist errada: %d", len(misplaced))
    try:
        relocate_misplaced(
            youtube, misplaced, entries, report.relocation, config.MAX_RELOCATIONS_PER_RUN
        )
    except QuotaExceededError:
        logger.warning("Quota da API esgotada durante a realocação.")
        report.quota_exceeded = True

    return report


def _record_run(state: dict[str, Any], report: RunReport) -> None:
    """Guarda um resumo da última execução no state (útil para depuração)."""
    state["_last_run"] = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "added": report.total_added,
        "already_processed": report.total_already_processed,
        "relocated": len(report.relocation.moved),
        "relocation_pending": report.relocation.pending,
        "failed_channels": [c.channel_id for c in report.failed],
        "quota_exceeded": report.quota_exceeded,
    }


def write_github_summary(
    report: RunReport, playlist_theme: dict[str, str] | None = None
) -> None:
    """Escreve um resumo em Markdown na página da execução do GitHub Actions."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    themes = playlist_theme or {}
    reloc = report.relocation
    lines = [
        "## youtube-playlist-bot",
        "",
        f"- Vídeos adicionados: **{report.total_added}**",
        f"- Vídeos já processados (sem ação): **{report.total_already_processed}**",
        f"- Vídeos realocados para a playlist certa: **{len(reloc.moved)}**"
        + (f" (pendentes: {reloc.pending})" if reloc.pending else ""),
        f"- Canais com falha: **{len(report.failed)}**",
        f"- Quota esgotada: **{'sim' if report.quota_exceeded else 'não'}**",
        "",
        "| Tema | Fonte | Adicionados | Já processados | Ignorados | Erro |",
        "|---|---|---|---|---|---|",
    ]
    for c in report.channels:
        processed = c.skipped.get(ALREADY_PROCESSED, 0)
        skipped = (
            ", ".join(f"{k}: {v}" for k, v in c.skipped.items() if k != ALREADY_PROCESSED)
            or "-"
        )
        theme = themes.get(c.playlist_id, "-")
        lines.append(
            f"| {theme} | `{c.channel_id}` | {len(c.added)} | {processed} | {skipped} "
            f"| {c.error or '-'} |"
        )

    if reloc.moved or reloc.errors:
        lines += ["", "### Realocações", "", "| Vídeo | De | Para |", "|---|---|---|"]
        for m in reloc.moved:
            src = themes.get(m.from_playlist, f"`{m.from_playlist}`")
            dst = themes.get(m.to_playlist, f"`{m.to_playlist}`")
            lines.append(f"| `{m.video_id}` | {src} | {dst} |")
        for err in reloc.errors:
            lines.append(f"| ❌ {err} | | |")

    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    """
    Entrypoint principal do bot. Retorna o exit code do processo:
    0 = sucesso (inclusive quota esgotada, que é esperado),
    1 = algum canal ou alguma realocação falhou.
    """
    logger.info("Iniciando youtube-playlist-bot")

    channel_cfg = config.load_channel_config()
    channel_playlist_map = channel_cfg.channel_playlist
    playlist_sources = channel_cfg.playlist_sources
    logger.info(
        "Fontes configuradas: %d canal(is) e %d playlist(s) de programa em %d playlist(s)",
        len(channel_playlist_map),
        len(playlist_sources),
        len(set(channel_playlist_map.values()) | set(playlist_sources.values())),
    )

    state = load_state()
    report = RunReport()
    try:
        creds = load_creds(state)
        youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
        report = run(youtube, channel_playlist_map, state, playlist_sources)
    finally:
        _record_run(state, report)
        save_state(state)
        logger.info("State salvo.")

    write_github_summary(report, channel_cfg.playlist_theme)
    logger.info(
        "Execução concluída: %d adicionado(s), %d já processado(s), %d realocado(s) "
        "(%d pendente(s)), %d canal(is) com falha%s.",
        report.total_added,
        report.total_already_processed,
        len(report.relocation.moved),
        report.relocation.pending,
        len(report.failed),
        ", quota esgotada" if report.quota_exceeded else "",
    )
    return 1 if report.has_errors else 0
