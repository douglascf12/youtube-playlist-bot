"""
tests/test_processor.py
========================
Testes unitários para youtube_bot.processor.

Cobertura:
  - is_recent: vídeos dentro e fora da janela de dias
  - process_channel: todos os critérios de filtragem
    - vídeo já processado → skip silencioso
    - vídeo já em playlist → ignorado + marcado
    - vídeo antigo        → ignorado + marcado
    - vídeo curtido       → ignorado + marcado
    - vídeo elegível      → inserido + marcado + added++
    - limite MAX_VIDEOS_PER_CHANNEL → para após N inserções
    - 403 de quota        → QuotaExceededError
    - 403 sem quota / 500 → propaga HttpError
  - run: isolamento de falhas por canal e parada total por quota
  - find_misplaced / relocate_misplaced: vídeos na playlist de outro tema
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from youtube_bot.processor import (
    ALREADY_PROCESSED,
    ChannelResult,
    Relocation,
    RelocationReport,
    RunReport,
    find_misplaced,
    is_recent,
    main,
    process_channel,
    process_source_playlist,
    relocate_misplaced,
    run,
)
from youtube_bot.state import is_processed
from youtube_bot.youtube_api import PlaylistEntry, QuotaExceededError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_iso(days_ago: int) -> str:
    """Retorna ISO 8601 UTC de N dias atrás."""
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_playlist_item(video_id: str, days_ago: int) -> dict:
    """Cria um item de playlistItems.list() com o formato real da API."""
    return {
        "snippet": {
            "resourceId": {"videoId": video_id},
            "publishedAt": make_iso(days_ago),
        }
    }


def make_http_error(status: int, reason: str = "backendError") -> HttpError:
    """Cria um HttpError com status e `reason` no formato real da API."""
    resp = MagicMock()
    resp.status = status
    content = json.dumps({"error": {"code": status, "errors": [{"reason": reason}]}})
    return HttpError(resp=resp, content=content.encode())


# ---------------------------------------------------------------------------
# is_recent
# ---------------------------------------------------------------------------

class TestIsRecent:
    def test_video_published_today_is_recent(self):
        assert is_recent(make_iso(0)) is True

    def test_video_published_within_window_is_recent(self):
        assert is_recent(make_iso(100)) is True

    def test_video_published_at_boundary_is_recent(self):
        """Exatamente no limite (149 dias) deve ser recente."""
        assert is_recent(make_iso(149)) is True

    def test_video_published_beyond_window_is_not_recent(self):
        assert is_recent(make_iso(151)) is False

    def test_video_published_very_old_is_not_recent(self):
        assert is_recent(make_iso(365)) is False

    def test_handles_z_suffix_in_iso_string(self):
        """A API do YouTube usa 'Z' no final — deve ser tratado corretamente."""
        iso = "2020-01-01T00:00:00Z"
        assert is_recent(iso) is False


# ---------------------------------------------------------------------------
# process_channel — setup
# ---------------------------------------------------------------------------

CHANNEL = "UC" + "a" * 22
PLAYLIST = "PLtest_playlist"


def videos_list_response(status: dict[str, str] | None = None):
    """
    side_effect para youtube.videos().list(id=...): devolve os IDs pedidos como
    disponíveis ("none"), exceto os sobrescritos em `status`. Um valor None em
    `status` simula vídeo indisponível (fora da resposta).
    """
    status = status or {}

    def _list(**kwargs):
        ids = kwargs["id"].split(",")
        request = MagicMock()
        request.execute.return_value = {
            "items": [
                {"id": i, "snippet": {"liveBroadcastContent": status.get(i, "none")}}
                for i in ids
                if not (i in status and status[i] is None)
            ]
        }
        return request

    return _list


@pytest.fixture
def youtube_mock():
    """Mock do cliente YouTube (a playlist de uploads é derivada, sem API)."""
    yt = MagicMock()
    yt.videos().list.side_effect = videos_list_response()
    return yt


# ---------------------------------------------------------------------------
# process_channel — testes
# ---------------------------------------------------------------------------

class TestProcessChannel:
    def _run(
        self,
        youtube_mock,
        items: list[dict],
        state: dict | None = None,
        liked: set[str] | None = None,
        existing: set[str] | None = None,
    ) -> dict:
        """Helper: configura uploads e executa process_channel."""
        youtube_mock.playlistItems().list().execute.return_value = {"items": items}
        s = state if state is not None else {}
        # Usar "if ... is not None" em vez de "or set()" para não descartar
        # sets vazios (set() é falsy, então "existing or set()" criaria um
        # set anônimo novo quando existing=set(), quebrando a referência)
        liked_set = liked if liked is not None else set()
        existing_set = existing if existing is not None else set()
        process_channel(
            youtube=youtube_mock,
            channel_id=CHANNEL,
            playlist_id=PLAYLIST,
            state=s,
            liked_videos=liked_set,
            existing_playlist_videos=existing_set,
        )
        return s

    # --- vídeo já processado ---

    def test_skips_already_processed_video(self, youtube_mock):
        """Vídeo no state não deve chamar add_video_to_playlist."""
        state = {CHANNEL: {"processed": {"vid_001"}}}
        items = [make_playlist_item("vid_001", 10)]

        self._run(youtube_mock, items, state=state)

        youtube_mock.playlistItems().insert.assert_not_called()

    # --- vídeo já em playlist ---

    def test_skips_video_already_in_playlist(self, youtube_mock):
        """Vídeo já em playlist é ignorado e marcado como processado."""
        items = [make_playlist_item("vid_001", 10)]
        state = self._run(youtube_mock, items, existing={"vid_001"})

        youtube_mock.playlistItems().insert.assert_not_called()
        assert "vid_001" in state[CHANNEL]["processed"]

    # --- vídeo antigo ---

    def test_skips_old_video(self, youtube_mock):
        """Vídeo publicado há mais de MAX_VIDEO_AGE_DAYS dias é ignorado."""
        items = [make_playlist_item("vid_old", 200)]
        state = self._run(youtube_mock, items)

        youtube_mock.playlistItems().insert.assert_not_called()
        assert "vid_old" in state[CHANNEL]["processed"]

    # --- vídeo curtido ---

    def test_skips_liked_video(self, youtube_mock):
        """Vídeo curtido pelo usuário é ignorado."""
        items = [make_playlist_item("vid_liked", 10)]
        state = self._run(youtube_mock, items, liked={"vid_liked"})

        youtube_mock.playlistItems().insert.assert_not_called()
        assert "vid_liked" in state[CHANNEL]["processed"]

    # --- vídeo elegível ---

    def test_adds_eligible_video_to_playlist(self, youtube_mock):
        """Vídeo elegível é inserido na playlist."""
        items = [make_playlist_item("vid_new", 10)]
        state = self._run(youtube_mock, items)

        youtube_mock.playlistItems().insert.assert_called_once()
        assert "vid_new" in state[CHANNEL]["processed"]

    def test_eligible_video_added_to_existing_set(self, youtube_mock):
        """Após inserção, o video_id é adicionado ao set de existing para dedup."""
        existing: set[str] = set()
        items = [make_playlist_item("vid_new", 10)]
        self._run(youtube_mock, items, existing=existing)

        assert "vid_new" in existing

    # --- limite MAX_VIDEOS_PER_CHANNEL ---

    @patch("youtube_bot.config.MAX_VIDEOS_PER_CHANNEL", 2)
    def test_respects_max_videos_per_channel(self, youtube_mock):
        """Insere no máximo MAX_VIDEOS_PER_CHANNEL vídeos por execução."""
        items = [
            make_playlist_item("vid_a", 5),
            make_playlist_item("vid_b", 6),
            make_playlist_item("vid_c", 7),
        ]
        self._run(youtube_mock, items)

        # insert deve ter sido chamado exatamente 2 vezes
        assert youtube_mock.playlistItems().insert.call_count == 2

    # --- tratamento de erros ---

    def test_quota_error_propagates_as_quota_exceeded(self, youtube_mock):
        """403 de quota vira QuotaExceededError para o orquestrador parar tudo."""
        youtube_mock.playlistItems().insert().execute.side_effect = make_http_error(
            403, reason="quotaExceeded"
        )
        items = [make_playlist_item("vid_new", 10)]

        with pytest.raises(QuotaExceededError):
            self._run(youtube_mock, items)

    def test_forbidden_403_is_not_treated_as_quota(self, youtube_mock):
        """403 sem motivo de quota (ex.: sem permissão) propaga como HttpError."""
        youtube_mock.playlistItems().insert().execute.side_effect = make_http_error(
            403, reason="forbidden"
        )
        items = [make_playlist_item("vid_new", 10)]

        with pytest.raises(HttpError):
            self._run(youtube_mock, items)

    def test_raises_on_non_403_http_error(self, youtube_mock):
        """Erros HTTP diferentes de 403 devem ser propagados."""
        youtube_mock.playlistItems().insert().execute.side_effect = make_http_error(500)
        items = [make_playlist_item("vid_new", 10)]

        with pytest.raises(HttpError):
            self._run(youtube_mock, items)

    def test_failed_insert_does_not_mark_processed(self, youtube_mock):
        """Se a inserção falhar, o vídeo deve ser tentado de novo na próxima execução."""
        youtube_mock.playlistItems().insert().execute.side_effect = make_http_error(500)
        state: dict = {}
        with pytest.raises(HttpError):
            self._run(youtube_mock, [make_playlist_item("vid_new", 10)], state=state)

        assert not is_processed(state, CHANNEL, "vid_new")

    def test_uses_video_published_at_from_content_details(self, youtube_mock):
        """videoPublishedAt (data real) tem prioridade sobre snippet.publishedAt."""
        item = make_playlist_item("vid_old_reupload", 1)
        item["contentDetails"] = {"videoPublishedAt": make_iso(400)}
        self._run(youtube_mock, [item])

        youtube_mock.playlistItems().insert.assert_not_called()

    def test_does_not_call_channels_list(self, youtube_mock):
        """A playlist de uploads é derivada do channel_id, sem gastar quota."""
        self._run(youtube_mock, [make_playlist_item("vid_new", 10)])
        youtube_mock.channels.assert_not_called()
        _, kwargs = youtube_mock.playlistItems().list.call_args
        assert kwargs["playlistId"] == "UU" + CHANNEL[2:]

    # --- canal sem vídeos ---

    def test_handles_empty_uploads(self, youtube_mock):
        """Canal sem uploads recentes não deve causar erro."""
        self._run(youtube_mock, items=[])
        youtube_mock.playlistItems().insert.assert_not_called()

    # --- múltiplos vídeos mistos ---

    @patch("youtube_bot.config.MAX_VIDEOS_PER_CHANNEL", 5)
    def test_mixed_videos_only_eligible_are_inserted(self, youtube_mock):
        """Em uma lista mista, apenas os elegíveis são inseridos."""
        items = [
            make_playlist_item("vid_liked", 10),    # curtido → ignorar
            make_playlist_item("vid_old", 200),     # antigo → ignorar
            make_playlist_item("vid_eligible", 5),  # elegível → inserir
        ]
        state = self._run(youtube_mock, items, liked={"vid_liked"})

        assert youtube_mock.playlistItems().insert.call_count == 1
        assert "vid_eligible" in state[CHANNEL]["processed"]
        assert "vid_liked" in state[CHANNEL]["processed"]
        assert "vid_old" in state[CHANNEL]["processed"]


# ---------------------------------------------------------------------------
# run — orquestração
# ---------------------------------------------------------------------------

CH_A = "UC" + "a" * 22
CH_B = "UC" + "b" * 22


class TestRun:
    def _patch_reads(self, monkeypatch):
        monkeypatch.setattr("youtube_bot.processor.get_liked_videos", lambda yt, st: set())
        monkeypatch.setattr(
            "youtube_bot.processor.list_playlist_entries", lambda yt, ids: []
        )

    def test_error_in_one_channel_does_not_stop_others(self, monkeypatch):
        self._patch_reads(monkeypatch)
        calls = []

        def fake_process(youtube, channel_id, *args):
            calls.append(channel_id)
            if channel_id == CH_A:
                raise RuntimeError("boom")
            from youtube_bot.processor import ChannelResult
            return ChannelResult(channel_id, "PL" + "x" * 16, added=["v1"])

        monkeypatch.setattr("youtube_bot.processor.process_channel", fake_process)
        report = run(MagicMock(), {CH_A: "PL1", CH_B: "PL2"}, {})

        assert calls == [CH_A, CH_B]
        assert [c.channel_id for c in report.failed] == [CH_A]
        assert report.total_added == 1

    def test_quota_exceeded_stops_all_channels(self, monkeypatch):
        self._patch_reads(monkeypatch)
        calls = []

        def fake_process(youtube, channel_id, *args):
            calls.append(channel_id)
            raise QuotaExceededError("quota")

        monkeypatch.setattr("youtube_bot.processor.process_channel", fake_process)
        report = run(MagicMock(), {CH_A: "PL1", CH_B: "PL2"}, {})

        assert calls == [CH_A]
        assert report.quota_exceeded is True
        assert report.failed == []

    def test_quota_exceeded_during_initial_reads(self, monkeypatch):
        def raise_quota(*_):
            raise QuotaExceededError("quota")

        monkeypatch.setattr("youtube_bot.processor.get_liked_videos", raise_quota)
        report = run(MagicMock(), {CH_A: "PL1"}, {})

        assert report.quota_exceeded is True
        assert report.channels == []


# ---------------------------------------------------------------------------
# main — entrypoint
# ---------------------------------------------------------------------------

class TestMain:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("YT_CHANNEL_PLAYLIST_MAP", json.dumps({CH_A: "PL" + "x" * 16}))
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        monkeypatch.setattr("youtube_bot.processor.load_creds", lambda state: MagicMock())
        monkeypatch.setattr("youtube_bot.processor.build", lambda *a, **k: MagicMock())
        return tmp_path, summary

    def _fake_run(self, monkeypatch, report_factory):
        monkeypatch.setattr("youtube_bot.processor.run", lambda yt, m, st, *a: report_factory())

    def test_success_returns_zero_and_writes_summary(self, env, monkeypatch):
        from youtube_bot.processor import ChannelResult, RunReport, main

        tmp_path, summary = env
        self._fake_run(
            monkeypatch,
            lambda: RunReport(channels=[ChannelResult(CH_A, "PL", added=["v1"])]),
        )

        assert main() == 0
        assert "Vídeos adicionados: **1**" in summary.read_text()
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["_last_run"]["added"] == 1

    def test_failed_channel_returns_one(self, env, monkeypatch):
        from youtube_bot.processor import ChannelResult, RunReport, main

        self._fake_run(
            monkeypatch, lambda: RunReport(channels=[ChannelResult(CH_A, "PL", error="x")])
        )
        assert main() == 1

    def test_state_saved_even_when_auth_fails(self, env, monkeypatch):
        from youtube_bot.processor import main

        tmp_path, _ = env

        def boom(state):
            raise RuntimeError("auth")

        monkeypatch.setattr("youtube_bot.processor.load_creds", boom)
        with pytest.raises(RuntimeError):
            main()
        assert (tmp_path / "state.json").exists()

    def test_summary_shows_processed_and_relocations(self, env, monkeypatch):
        _, summary = env
        report = RunReport(
            channels=[ChannelResult(CH_A, "PL", skipped={ALREADY_PROCESSED: 4})],
            relocation=RelocationReport(
                moved=[Relocation("v9", CH_A, "PL_old", "PL_new")], pending=7
            ),
        )
        self._fake_run(monkeypatch, lambda: report)

        assert main() == 0
        text = summary.read_text()
        assert "Vídeos já processados (sem ação): **4**" in text
        assert "realocados para a playlist certa: **1** (pendentes: 7)" in text
        assert "| `v9` |" in text

    def test_relocation_error_returns_one(self, env, monkeypatch):
        self._fake_run(
            monkeypatch, lambda: RunReport(relocation=RelocationReport(errors=["v1: 404"]))
        )
        assert main() == 1

    def test_summary_shows_theme(self, env, monkeypatch):
        from youtube_bot.processor import ChannelResult, RunReport, main

        _, summary = env
        pl = "PL" + "t" * 16
        monkeypatch.setenv(
            "YT_CHANNEL_PLAYLIST_MAP",
            json.dumps({"Tecnologia": {"playlist": pl, "channels": [CH_A]}}),
        )
        self._fake_run(
            monkeypatch,
            lambda: RunReport(channels=[ChannelResult(CH_A, pl, added=["v1"])]),
        )

        assert main() == 0
        assert "| Tecnologia |" in summary.read_text()


# ---------------------------------------------------------------------------
# Contagem de "já processados"
# ---------------------------------------------------------------------------

class TestAlreadyProcessedCount:
    def test_counts_already_processed(self, youtube_mock):
        youtube_mock.playlistItems().list().execute.return_value = {
            "items": [make_playlist_item("v1", 1), make_playlist_item("v2", 1)]
        }
        state = {CHANNEL: {"processed": ["v1", "v2"]}}
        result = process_channel(youtube_mock, CHANNEL, PLAYLIST, state, set(), set())
        assert result.skipped == {ALREADY_PROCESSED: 2}
        assert result.added == []

    def test_report_total(self):
        report = RunReport(
            channels=[
                ChannelResult(CH_A, "PL1", skipped={ALREADY_PROCESSED: 3}),
                ChannelResult(CH_B, "PL2", skipped={ALREADY_PROCESSED: 2, "antigo": 1}),
            ]
        )
        assert report.total_already_processed == 5


# ---------------------------------------------------------------------------
# Realocação de vídeos em playlist errada
# ---------------------------------------------------------------------------

PL_NEWS = "PL" + "n" * 16
PL_HIST = "PL" + "h" * 16


def entry(video: str, playlist: str, owner: str | None, item: str | None = None):
    return PlaylistEntry(playlist, item or f"item_{video}_{playlist}", video, owner)


class TestFindMisplaced:
    MAP = {CH_A: PL_NEWS, CH_B: PL_HIST}

    def test_detects_video_in_other_theme_playlist(self):
        e = entry("v1", PL_NEWS, CH_B)
        assert find_misplaced([e], self.MAP) == [(e, PL_HIST)]

    def test_ignores_correctly_placed_video(self):
        assert find_misplaced([entry("v1", PL_HIST, CH_B)], self.MAP) == []

    def test_ignores_unmonitored_channel_and_unknown_owner(self):
        entries = [entry("v1", PL_NEWS, "UC_manual"), entry("v2", PL_NEWS, None)]
        assert find_misplaced(entries, self.MAP) == []


class TestRelocateMisplaced:
    def _relocate(self, yt, entries, limit=10):
        result = RelocationReport()
        misplaced = find_misplaced(entries, {CH_A: PL_NEWS, CH_B: PL_HIST})
        relocate_misplaced(yt, misplaced, entries, result, limit)
        return result

    def test_inserts_in_target_and_removes_from_wrong(self):
        yt = MagicMock()
        e = entry("v1", PL_NEWS, CH_B, item="itemX")
        result = self._relocate(yt, [e])

        body = yt.playlistItems().insert.call_args.kwargs["body"]
        assert body["snippet"]["playlistId"] == PL_HIST
        assert body["snippet"]["resourceId"]["videoId"] == "v1"
        yt.playlistItems().delete.assert_called_with(id="itemX")
        assert [(m.video_id, m.from_playlist, m.to_playlist) for m in result.moved] == [
            ("v1", PL_NEWS, PL_HIST)
        ]

    def test_only_removes_when_already_in_target(self):
        yt = MagicMock()
        entries = [entry("v1", PL_NEWS, CH_B, item="wrong"), entry("v1", PL_HIST, CH_B)]
        result = self._relocate(yt, entries)

        yt.playlistItems().insert.assert_not_called()
        yt.playlistItems().delete.assert_called_with(id="wrong")
        assert len(result.moved) == 1

    def test_respects_limit_and_reports_pending(self):
        yt = MagicMock()
        entries = [entry(f"v{i}", PL_NEWS, CH_B) for i in range(5)]
        result = self._relocate(yt, entries, limit=2)
        assert len(result.moved) == 2
        assert result.pending == 3

    def test_limit_zero_disables(self):
        yt = MagicMock()
        result = self._relocate(yt, [entry("v1", PL_NEWS, CH_B)], limit=0)
        yt.playlistItems().insert.assert_not_called()
        assert result.moved == [] and result.pending == 1

    def test_http_error_is_recorded_and_continues(self):
        yt = MagicMock()
        yt.playlistItems().delete().execute.side_effect = [make_http_error(404), None]
        entries = [entry("v1", PL_NEWS, CH_B), entry("v2", PL_NEWS, CH_B)]
        result = self._relocate(yt, entries)
        assert [m.video_id for m in result.moved] == ["v2"]
        assert len(result.errors) == 1 and "v1" in result.errors[0]

    def test_quota_error_propagates_and_keeps_progress(self):
        yt = MagicMock()
        yt.playlistItems().delete().execute.side_effect = [
            None,
            make_http_error(403, "quotaExceeded"),
        ]
        entries = [entry(f"v{i}", PL_NEWS, CH_B) for i in range(3)]
        result = RelocationReport()
        misplaced = find_misplaced(entries, {CH_B: PL_HIST})
        with pytest.raises(QuotaExceededError):
            relocate_misplaced(yt, misplaced, entries, result, 10)
        assert [m.video_id for m in result.moved] == ["v0"]
        assert result.pending == 2


class TestRunRelocation:
    def _setup(self, monkeypatch, entries):
        monkeypatch.setattr("youtube_bot.processor.get_liked_videos", lambda yt, st: set())
        monkeypatch.setattr("youtube_bot.processor.list_playlist_entries", lambda yt, ids: entries)
        monkeypatch.setattr(
            "youtube_bot.processor.process_channel", lambda yt, ch, pl, *a: ChannelResult(ch, pl)
        )

    def test_run_relocates_after_channels(self, monkeypatch):
        self._setup(monkeypatch, [entry("v1", PL_NEWS, CH_B)])
        yt = MagicMock()
        report = run(yt, {CH_A: PL_NEWS, CH_B: PL_HIST}, {})
        assert [m.video_id for m in report.relocation.moved] == ["v1"]

    def test_run_skips_relocation_when_quota_already_exceeded(self, monkeypatch):
        self._setup(monkeypatch, [entry("v1", PL_NEWS, CH_B)])

        def quota(*_):
            raise QuotaExceededError("q")

        monkeypatch.setattr("youtube_bot.processor.process_channel", quota)
        yt = MagicMock()
        report = run(yt, {CH_A: PL_NEWS, CH_B: PL_HIST}, {})
        assert report.quota_exceeded
        yt.playlistItems().delete.assert_not_called()

    def test_quota_during_relocation_sets_flag(self, monkeypatch):
        self._setup(monkeypatch, [entry("v1", PL_NEWS, CH_B)])
        yt = MagicMock()
        yt.playlistItems().delete().execute.side_effect = make_http_error(403, "quotaExceeded")
        report = run(yt, {CH_A: PL_NEWS, CH_B: PL_HIST}, {})
        assert report.quota_exceeded
        assert report.relocation.pending == 1


# ---------------------------------------------------------------------------
# Playlists de programa como fonte
# ---------------------------------------------------------------------------

SHOW = "PL" + "w" * 32


class TestProcessSourcePlaylist:
    def test_adds_recent_and_uses_playlist_as_state_key(self, youtube_mock):
        item = make_playlist_item("ep1", 1)
        youtube_mock.playlistItems().list().execute.return_value = {"items": [item]}
        state: dict = {}

        result = process_source_playlist(youtube_mock, SHOW, PLAYLIST, state, set(), set())

        assert result.added == ["ep1"]
        assert result.channel_id == SHOW
        assert is_processed(state, SHOW, "ep1")

    def test_skips_episode_already_in_playlist(self, youtube_mock):
        youtube_mock.playlistItems().list().execute.return_value = {
            "items": [make_playlist_item("ep1", 1)]
        }
        result = process_source_playlist(youtube_mock, SHOW, PLAYLIST, {}, set(), {"ep1"})
        assert result.added == []
        assert result.skipped == {"já em playlist": 1}


class TestRunWithPlaylistSources:
    def test_processes_channels_then_playlists(self, monkeypatch):
        monkeypatch.setattr("youtube_bot.processor.get_liked_videos", lambda yt, st: set())
        monkeypatch.setattr("youtube_bot.processor.list_playlist_entries", lambda yt, ids: [])
        calls = []

        def fake_channel(yt, ch, pl, *a):
            calls.append(("canal", ch))
            return ChannelResult(ch, pl)

        def fake_playlist(yt, src, pl, *a):
            calls.append(("playlist", src))
            return ChannelResult(src, pl)

        monkeypatch.setattr("youtube_bot.processor.process_channel", fake_channel)
        monkeypatch.setattr("youtube_bot.processor.process_source_playlist", fake_playlist)

        run(MagicMock(), {CH_A: "PL1"}, {}, {SHOW: "PL1"})
        assert calls == [("canal", CH_A), ("playlist", SHOW)]

    def test_error_in_playlist_source_is_isolated(self, monkeypatch):
        monkeypatch.setattr("youtube_bot.processor.get_liked_videos", lambda yt, st: set())
        monkeypatch.setattr("youtube_bot.processor.list_playlist_entries", lambda yt, ids: [])
        monkeypatch.setattr(
            "youtube_bot.processor.process_channel", lambda yt, ch, pl, *a: ChannelResult(ch, pl)
        )

        def boom(*a):
            raise RuntimeError("playlist removida")

        monkeypatch.setattr("youtube_bot.processor.process_source_playlist", boom)
        report = run(MagicMock(), {CH_A: "PL1"}, {}, {SHOW: "PL1"})
        assert [c.channel_id for c in report.failed] == [SHOW]


# ---------------------------------------------------------------------------
# Lives/estreias agendadas, vídeos indisponíveis e recusados
# ---------------------------------------------------------------------------

class TestBroadcastAndUnaddable:
    def _process(self, yt, items, state=None):
        yt.playlistItems().list().execute.return_value = {"items": items}
        s = state if state is not None else {}
        return process_channel(yt, CHANNEL, PLAYLIST, s, set(), set()), s

    def test_upcoming_is_skipped_without_marking(self, youtube_mock):
        youtube_mock.videos().list.side_effect = videos_list_response({"live1": "upcoming"})
        result, state = self._process(
            youtube_mock, [make_playlist_item("live1", 0), make_playlist_item("ep1", 1)]
        )
        assert result.added == ["ep1"]
        assert result.skipped == {"agendado": 1}
        assert not is_processed(state, CHANNEL, "live1")

    def test_live_now_is_added(self, youtube_mock):
        youtube_mock.videos().list.side_effect = videos_list_response({"live1": "live"})
        result, _ = self._process(youtube_mock, [make_playlist_item("live1", 0)])
        assert result.added == ["live1"]

    def test_unavailable_video_is_skipped_and_marked(self, youtube_mock):
        youtube_mock.videos().list.side_effect = videos_list_response({"gone": None})
        result, state = self._process(youtube_mock, [make_playlist_item("gone", 1)])
        assert result.added == []
        assert result.skipped == {"indisponível": 1}
        assert is_processed(state, CHANNEL, "gone")

    def test_no_status_call_when_everything_processed(self, youtube_mock):
        state = {CHANNEL: {"processed": ["v1"]}}
        self._process(youtube_mock, [make_playlist_item("v1", 1)], state)
        youtube_mock.videos().list.assert_not_called()

    @pytest.mark.parametrize(
        "status,reason", [(400, "failedPrecondition"), (404, "videoNotFound")]
    )
    def test_refused_video_does_not_break_source(self, youtube_mock, status, reason):
        youtube_mock.playlistItems().insert().execute.side_effect = [
            make_http_error(status, reason),
            None,
        ]
        result, state = self._process(
            youtube_mock, [make_playlist_item("bad", 0), make_playlist_item("ok", 1)]
        )
        assert result.added == ["ok"]
        assert result.skipped == {"recusado pelo YouTube": 1}
        assert is_processed(state, CHANNEL, "bad")

    def test_other_400_still_propagates(self, youtube_mock):
        youtube_mock.playlistItems().insert().execute.side_effect = make_http_error(
            400, "invalidValue"
        )
        with pytest.raises(HttpError):
            self._process(youtube_mock, [make_playlist_item("v", 0)])
