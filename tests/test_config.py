"""
tests/test_config.py
====================
Testes de leitura/validação de configuração via variáveis de ambiente.
"""

import json

import pytest

from youtube_bot.config import (
    _int_env,
    get_required_env,
    load_channel_config,
    load_channel_playlist_map,
)

CH = "UC" + "a" * 22
CH2 = "UC" + "c" * 22
PL = "PL" + "b" * 32
PL2 = "PL" + "d" * 32


class TestGetRequiredEnv:
    def test_returns_value(self, monkeypatch):
        monkeypatch.setenv("FOO", "bar")
        assert get_required_env("FOO") == "bar"

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_raises_when_missing_or_blank(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("FOO", raising=False)
        else:
            monkeypatch.setenv("FOO", value)
        with pytest.raises(EnvironmentError):
            get_required_env("FOO")


class TestIntEnv:
    def test_default_when_missing(self, monkeypatch):
        monkeypatch.delenv("N", raising=False)
        assert _int_env("N", 7) == 7

    def test_default_when_blank(self, monkeypatch):
        """GitHub passa string vazia quando a Variable não está definida."""
        monkeypatch.setenv("N", "")
        assert _int_env("N", 7) == 7

    def test_reads_value(self, monkeypatch):
        monkeypatch.setenv("N", "3")
        assert _int_env("N", 7) == 3

    def test_allows_zero_when_minimum_is_zero(self, monkeypatch):
        monkeypatch.setenv("N", "0")
        assert _int_env("N", 7, minimum=0) == 0

    @pytest.mark.parametrize("value", ["abc", "0", "-1"])
    def test_rejects_invalid(self, monkeypatch, value):
        monkeypatch.setenv("N", value)
        with pytest.raises(ValueError):
            _int_env("N", 7)


class TestLoadChannelPlaylistMap:
    def test_valid_map(self, monkeypatch):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", json.dumps({CH: PL}))
        assert load_channel_playlist_map() == {CH: PL}

    def test_invalid_json_does_not_leak_content(self, monkeypatch):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", '{"segredo": ')
        with pytest.raises(ValueError) as exc:
            load_channel_playlist_map()
        assert "segredo" not in str(exc.value)

    @pytest.mark.parametrize("payload", ["{}", "[]", '"texto"'])
    def test_rejects_empty_or_non_object(self, monkeypatch, payload):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", payload)
        with pytest.raises(ValueError):
            load_channel_playlist_map()

    def test_rejects_invalid_ids(self, monkeypatch):
        monkeypatch.setenv(
            "YT_CHANNEL_PLAYLIST_MAP", json.dumps({"@meucanal": PL, CH: "x"})
        )
        with pytest.raises(ValueError) as exc:
            load_channel_playlist_map()
        assert "channel_id inválido" in str(exc.value)
        assert "playlist inválida" in str(exc.value)


class TestLoadChannelConfigThemed:
    def _set(self, monkeypatch, data):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", json.dumps(data))

    def test_valid_themed_map(self, monkeypatch):
        self._set(
            monkeypatch,
            {
                "Tecnologia": {"playlist": PL, "channels": [CH]},
                "Games": {"playlist": PL2, "channels": [CH2]},
            },
        )
        cfg = load_channel_config()
        assert cfg.channel_playlist == {CH: PL, CH2: PL2}
        assert cfg.playlist_theme == {PL: "Tecnologia", PL2: "Games"}

    def test_flat_map_has_no_themes(self, monkeypatch):
        self._set(monkeypatch, {CH: PL})
        assert load_channel_config().playlist_theme == {}

    def test_rejects_channel_in_two_themes(self, monkeypatch):
        self._set(
            monkeypatch,
            {
                "A": {"playlist": PL, "channels": [CH]},
                "B": {"playlist": PL2, "channels": [CH]},
            },
        )
        with pytest.raises(ValueError, match="mais de um tema"):
            load_channel_config()

    def test_rejects_playlist_reused_across_themes(self, monkeypatch):
        self._set(
            monkeypatch,
            {
                "A": {"playlist": PL, "channels": [CH]},
                "B": {"playlist": PL, "channels": [CH2]},
            },
        )
        with pytest.raises(ValueError, match="já usada"):
            load_channel_config()

    @pytest.mark.parametrize(
        "group",
        [
            {"playlist": "x", "channels": [CH]},
            {"playlist": PL, "channels": []},
            {"playlist": PL, "channels": ["@canal"]},
            {"playlist": PL},
        ],
    )
    def test_rejects_invalid_groups(self, monkeypatch, group):
        self._set(monkeypatch, {"Tema": group})
        with pytest.raises(ValueError):
            load_channel_config()

    def test_rejects_mixed_non_object_group(self, monkeypatch):
        self._set(monkeypatch, {"A": {"playlist": PL, "channels": [CH]}, "B": "texto"})
        with pytest.raises(ValueError, match="esperado objeto"):
            load_channel_config()


class TestSpecialPlaylists:
    @pytest.mark.parametrize("pid", ["WL", "LL"])
    def test_flat_rejects_special_playlist_with_clear_message(self, monkeypatch, pid):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", json.dumps({CH: pid}))
        with pytest.raises(ValueError, match="não pode receber vídeos"):
            load_channel_config()

    def test_themed_rejects_watch_later(self, monkeypatch):
        monkeypatch.setenv(
            "YT_CHANNEL_PLAYLIST_MAP",
            json.dumps({"Depois": {"playlist": "WL", "channels": [CH]}}),
        )
        with pytest.raises(ValueError, match="Assistir mais tarde"):
            load_channel_config()


class TestPlaylistSources:
    SRC = "PL" + "s" * 32
    SRC2 = "PL" + "t" * 32

    def _set(self, monkeypatch, data):
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", json.dumps(data))

    def test_channels_and_playlists(self, monkeypatch):
        self._set(
            monkeypatch,
            {"Política": {"playlist": PL, "channels": [CH], "playlists": [self.SRC]}},
        )
        cfg = load_channel_config()
        assert cfg.channel_playlist == {CH: PL}
        assert cfg.playlist_sources == {self.SRC: PL}

    def test_only_playlists_is_valid(self, monkeypatch):
        self._set(monkeypatch, {"Programas": {"playlist": PL, "playlists": [self.SRC]}})
        cfg = load_channel_config()
        assert cfg.channel_playlist == {}
        assert cfg.playlist_sources == {self.SRC: PL}

    def test_requires_channels_or_playlists(self, monkeypatch):
        self._set(monkeypatch, {"Vazio": {"playlist": PL, "channels": [], "playlists": []}})
        with pytest.raises(ValueError, match="ao menos um item"):
            load_channel_config()

    def test_rejects_source_in_two_themes(self, monkeypatch):
        self._set(
            monkeypatch,
            {
                "A": {"playlist": PL, "playlists": [self.SRC]},
                "B": {"playlist": PL2, "playlists": [self.SRC]},
            },
        )
        with pytest.raises(ValueError, match="mais de um tema"):
            load_channel_config()

    def test_rejects_target_used_as_source(self, monkeypatch):
        self._set(
            monkeypatch,
            {
                "A": {"playlist": PL, "channels": [CH]},
                "B": {"playlist": PL2, "playlists": [PL]},
            },
        )
        with pytest.raises(ValueError, match="destino de um tema e origem"):
            load_channel_config()

    def test_rejects_invalid_source_and_non_list(self, monkeypatch):
        self._set(monkeypatch, {"A": {"playlist": PL, "playlists": ["WL"]}})
        with pytest.raises(ValueError, match="playlist de origem"):
            load_channel_config()
        self._set(monkeypatch, {"A": {"playlist": PL, "playlists": self.SRC}})
        with pytest.raises(ValueError, match="devem ser listas"):
            load_channel_config()
