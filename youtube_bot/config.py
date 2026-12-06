"""
youtube_bot.config
==================
Configuração do bot: constantes (sobrescrevíveis por env var) e leitura
validada das variáveis de ambiente obrigatórias.
"""

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

# Escopo OAuth2 necessário para leitura e escrita em playlists
SCOPES: list[str] = ["https://www.googleapis.com/auth/youtube"]


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    """Lê um inteiro (>= minimum) de env var, caindo no default se ausente."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"'{name}' deve ser um inteiro, recebido: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"'{name}' deve ser no mínimo {minimum}, recebido: {value}")
    return value


# Arquivo de state persistido entre execuções
STATE_FILE: str = os.environ.get("STATE_FILE", "state.json")

# Proteção de quota: máximo de vídeos inseridos por canal por execução
MAX_VIDEOS_PER_CHANNEL: int = _int_env("MAX_VIDEOS_PER_CHANNEL", 2)

# Filtro de idade: vídeos mais antigos que isso são ignorados
MAX_VIDEO_AGE_DAYS: int = _int_env("MAX_VIDEO_AGE_DAYS", 150)

# TTL do cache de liked videos no state (em horas)
LIKED_CACHE_TTL_HOURS: int = _int_env("LIKED_CACHE_TTL_HOURS", 6)

# Quantidade de uploads recentes lidos por canal a cada execução
UPLOADS_LOOKBACK: int = _int_env("UPLOADS_LOOKBACK", 10)

# Máximo de IDs processados guardados por canal no state
MAX_PROCESSED_PER_CHANNEL: int = _int_env("MAX_PROCESSED_PER_CHANNEL", 300)

# Máximo de vídeos movidos de playlist errada para a certa por execução.
# Cada movimentação custa até 100 unidades de quota (insert + delete). 0 desliga.
MAX_RELOCATIONS_PER_RUN: int = _int_env("MAX_RELOCATIONS_PER_RUN", 5, minimum=0)

# Tentativas automáticas do googleapiclient em erros 5xx/429 (backoff exponencial)
API_NUM_RETRIES: int = _int_env("API_NUM_RETRIES", 3)

# IDs de canal do YouTube: "UC" + 22 caracteres base64-url
_CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
# IDs de playlist: letras, números, "_" e "-"
_PLAYLIST_ID_RE = re.compile(r"^[\w-]{10,}$")

# Playlists especiais da conta que a API não deixa gravar
_SPECIAL_PLAYLISTS = {"WL": "Assistir mais tarde", "LL": "Vídeos curtidos"}


def _playlist_error(playlist_id: Any) -> str | None:
    """Mensagem de erro para um playlist_id inválido, ou None se for válido."""
    if playlist_id in _SPECIAL_PLAYLISTS:
        return (
            f"{playlist_id!r} ({_SPECIAL_PLAYLISTS[playlist_id]}) não pode receber vídeos "
            "pela API; use uma playlist comum"
        )
    if not isinstance(playlist_id, str) or not _PLAYLIST_ID_RE.match(playlist_id):
        return f"playlist inválida: {playlist_id!r}"
    return None


def get_required_env(name: str) -> str:
    """
    Retorna o valor de uma variável de ambiente obrigatória.

    Raises
    ------
    EnvironmentError
        Se a variável não estiver definida ou estiver vazia.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        raise EnvironmentError(
            f"Variável de ambiente obrigatória não definida: '{name}'. "
            "Configure o Secret no GitHub Actions ou em arquivo .env local."
        )
    return value


@dataclass(frozen=True)
class ChannelConfig:
    """Configuração de canais já validada."""

    # channel_id → playlist_id (um canal alimenta exatamente uma playlist)
    channel_playlist: dict[str, str]
    # playlist_id → nome do tema (vazio no formato simples)
    playlist_theme: dict[str, str] = field(default_factory=dict)
    # playlist de origem (ex.: um programa de um canal grande) → playlist de destino
    playlist_sources: dict[str, str] = field(default_factory=dict)


def _parse_flat(data: dict[str, Any], errors: list[str]) -> ChannelConfig:
    """Formato simples: {"UC...": "PL..."}."""
    for channel_id, playlist_id in data.items():
        if not isinstance(channel_id, str) or not _CHANNEL_ID_RE.match(channel_id):
            errors.append(f"channel_id inválido: {channel_id!r}")
        if err := _playlist_error(playlist_id):
            errors.append(f"canal {channel_id!r}: {err}")
    return ChannelConfig(channel_playlist=dict(data))


def _parse_themes(data: dict[str, Any], errors: list[str]) -> ChannelConfig:
    """
    Formato por tema:
    {"Tema": {"playlist": "PL...", "channels": ["UC...", ...], "playlists": ["PL...", ...]}}

    "channels" monitora todos os uploads de um canal; "playlists" monitora só
    uma playlist de outro canal (ex.: um programa). Pelo menos um é obrigatório.
    """
    channel_playlist: dict[str, str] = {}
    playlist_theme: dict[str, str] = {}
    playlist_sources: dict[str, str] = {}

    for theme, group in data.items():
        if not isinstance(group, dict):
            errors.append(f"tema {theme!r}: esperado objeto com 'playlist' e 'channels'")
            continue
        playlist_id = group.get("playlist")
        channels = group.get("channels", [])
        sources = group.get("playlists", [])
        if err := _playlist_error(playlist_id):
            errors.append(f"tema {theme!r}: {err}")
            continue
        if not isinstance(channels, list) or not isinstance(sources, list):
            errors.append(f"tema {theme!r}: 'channels' e 'playlists' devem ser listas")
            continue
        if not channels and not sources:
            errors.append(f"tema {theme!r}: informe ao menos um item em 'channels' ou 'playlists'")
            continue
        if playlist_id in playlist_theme:
            errors.append(
                f"tema {theme!r}: playlist {playlist_id!r} já usada no tema "
                f"{playlist_theme[playlist_id]!r}"
            )
            continue
        playlist_theme[playlist_id] = theme

        for channel_id in channels:
            if not isinstance(channel_id, str) or not _CHANNEL_ID_RE.match(channel_id):
                errors.append(f"tema {theme!r}: channel_id inválido: {channel_id!r}")
            elif channel_id in channel_playlist:
                errors.append(f"channel_id {channel_id!r} aparece em mais de um tema")
            else:
                channel_playlist[channel_id] = playlist_id

        for source_id in sources:
            if err := _playlist_error(source_id):
                errors.append(f"tema {theme!r}: playlist de origem: {err}")
            elif source_id in playlist_sources:
                errors.append(f"playlist de origem {source_id!r} aparece em mais de um tema")
            else:
                playlist_sources[source_id] = playlist_id

    # Uma playlist de destino não pode ser também origem (o bot leria o que escreve)
    for source_id in playlist_sources.keys() & playlist_theme.keys():
        errors.append(f"playlist {source_id!r} é destino de um tema e origem de outro")

    return ChannelConfig(channel_playlist, playlist_theme, playlist_sources)


def load_channel_config() -> ChannelConfig:
    """
    Lê e valida YT_CHANNEL_PLAYLIST_MAP. Aceita dois formatos:

    - simples:  {"UC...": "PL...", ...}
    - por tema: {"Tecnologia": {"playlist": "PL...", "channels": ["UC..."],
                                "playlists": ["PL..."]}, ...}

    Falha cedo, com mensagem clara, em vez de deixar um JSON malformado ou um
    ID inválido estourar no meio da execução (gastando quota à toa).

    Raises
    ------
    ValueError
        Se o JSON for inválido, vazio ou contiver IDs com formato inválido.
    """
    raw = get_required_env("YT_CHANNEL_PLAYLIST_MAP")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        # Não incluir o conteúdo do secret na mensagem
        raise ValueError(
            f"YT_CHANNEL_PLAYLIST_MAP não é um JSON válido (linha {exc.lineno}, "
            f"coluna {exc.colno})."
        ) from None

    if not isinstance(data, dict) or not data:
        raise ValueError("YT_CHANNEL_PLAYLIST_MAP deve ser um objeto JSON não vazio.")

    errors: list[str] = []
    is_themed = any(isinstance(v, dict) for v in data.values())
    cfg = _parse_themes(data, errors) if is_themed else _parse_flat(data, errors)

    if errors:
        raise ValueError("YT_CHANNEL_PLAYLIST_MAP inválido:\n  - " + "\n  - ".join(errors))

    return cfg


def load_channel_playlist_map() -> dict[str, str]:
    """Atalho: apenas o mapeamento channel_id → playlist_id."""
    return load_channel_config().channel_playlist
