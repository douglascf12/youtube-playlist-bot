"""
tests/test_youtube_api.py
=========================
Testes da camada de acesso à YouTube Data API (com cliente mockado).
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

from youtube_bot.youtube_api import (
    PlaylistEntry,
    QuotaExceededError,
    add_video_to_playlist,
    get_broadcast_status,
    get_liked_videos,
    get_uploads_playlist_id,
    is_quota_error,
    is_unaddable_video_error,
    list_playlist_entries,
    list_recent_playlist_videos,
    remove_playlist_item,
)


def http_error(status: int, reason: str | None = None) -> HttpError:
    resp = MagicMock()
    resp.status = status
    body = {"error": {"errors": [{"reason": reason}]}} if reason else {}
    return HttpError(resp=resp, content=json.dumps(body).encode())


class TestIsQuotaError:
    @pytest.mark.parametrize("reason", ["quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"])
    def test_quota_reasons(self, reason):
        assert is_quota_error(http_error(403, reason)) is True

    def test_429_is_quota(self):
        assert is_quota_error(http_error(429)) is True

    def test_forbidden_is_not_quota(self):
        assert is_quota_error(http_error(403, "forbidden")) is False

    def test_500_is_not_quota(self):
        assert is_quota_error(http_error(500, "backendError")) is False

    def test_unparseable_body_is_not_quota(self):
        resp = MagicMock()
        resp.status = 403
        assert is_quota_error(HttpError(resp=resp, content=b"<html>")) is False


class TestUploadsPlaylistId:
    def test_derives_uu_prefix(self):
        assert get_uploads_playlist_id("UCabc") == "UUabc"

    def test_rejects_non_channel_id(self):
        with pytest.raises(ValueError):
            get_uploads_playlist_id("@handle")


def playlist_item(item_id: str, video_id: str, owner: str | None) -> dict:
    snippet: dict = {"resourceId": {"videoId": video_id}}
    if owner:
        snippet["videoOwnerChannelId"] = owner
    return {"id": item_id, "snippet": snippet}


class TestListPlaylistEntries:
    def test_collects_all_pages_with_owner(self):
        yt = MagicMock()
        yt.playlistItems().list().execute.side_effect = [
            {"items": [playlist_item("i1", "a", "UC1")], "nextPageToken": "p2"},
            {"items": [playlist_item("i2", "b", None)]},
        ]
        assert list_playlist_entries(yt, {"PL1"}) == [
            PlaylistEntry("PL1", "i1", "a", "UC1"),
            PlaylistEntry("PL1", "i2", "b", None),
        ]

    def test_uses_snippet_part(self):
        yt = MagicMock()
        yt.playlistItems().list().execute.return_value = {"items": []}
        list_playlist_entries(yt, {"PL1"})
        assert yt.playlistItems().list.call_args.kwargs["part"] == "snippet"


class TestRemovePlaylistItem:
    def test_deletes_by_item_id(self):
        yt = MagicMock()
        remove_playlist_item(yt, "item123")
        yt.playlistItems().delete.assert_called_with(id="item123")

    def test_converts_quota_error(self):
        yt = MagicMock()
        yt.playlistItems().delete().execute.side_effect = http_error(403, "quotaExceeded")
        with pytest.raises(QuotaExceededError):
            remove_playlist_item(yt, "item123")


class TestLikedVideosCache:
    def test_uses_fresh_cache_without_api_call(self):
        yt = MagicMock()
        state = {
            "_liked_videos_cache": {
                "ids": ["v1"],
                "cached_at": datetime.now(timezone.utc).isoformat(),
            }
        }
        assert get_liked_videos(yt, state) == {"v1"}
        yt.videos.assert_not_called()

    def test_refreshes_stale_cache(self):
        yt = MagicMock()
        yt.videos().list().execute.return_value = {"items": [{"id": "v2"}]}
        old = datetime.now(timezone.utc) - timedelta(hours=48)
        state = {"_liked_videos_cache": {"ids": ["v1"], "cached_at": old.isoformat()}}

        assert get_liked_videos(yt, state) == {"v2"}
        assert state["_liked_videos_cache"]["ids"] == ["v2"]


class TestExecute:
    def test_uses_retries(self):
        yt = MagicMock()
        add_video_to_playlist(yt, "PL1", "vid")
        _, kwargs = yt.playlistItems().insert().execute.call_args
        assert kwargs["num_retries"] >= 1

    def test_converts_quota_error(self):
        yt = MagicMock()
        yt.playlistItems().insert().execute.side_effect = http_error(403, "quotaExceeded")
        with pytest.raises(QuotaExceededError):
            add_video_to_playlist(yt, "PL1", "vid")


def source_item(video_id: str, published: str, live_added: str | None = None) -> dict:
    """Item de playlistItems.list com snippet + contentDetails."""
    item: dict = {
        "snippet": {"resourceId": {"videoId": video_id}, "publishedAt": live_added or published},
        "contentDetails": {},
    }
    if not live_added:
        item["contentDetails"]["videoPublishedAt"] = published
    return item


class TestListRecentPlaylistVideos:
    def test_reads_all_pages_and_sorts_newest_first(self):
        """Playlists de programa podem ter os vídeos novos no fim."""
        yt = MagicMock()
        yt.playlistItems().list().execute.side_effect = [
            {
                "items": [source_item("old", "2026-01-01T00:00:00Z")],
                "nextPageToken": "p2",
            },
            {
                "items": [
                    source_item("mid", "2026-06-01T00:00:00Z"),
                    source_item("new", "2026-12-05T00:00:00Z"),
                ]
            },
        ]
        result = list_recent_playlist_videos(yt, "PLshow", limit=2)
        assert [i["snippet"]["resourceId"]["videoId"] for i in result] == ["new", "mid"]

    def test_scheduled_live_uses_added_date(self):
        """Live agendada não tem videoPublishedAt; usa a data em que entrou na playlist."""
        yt = MagicMock()
        yt.playlistItems().list().execute.return_value = {
            "items": [
                source_item("ep", "2026-12-05T00:00:00Z"),
                source_item("live", "", live_added="2026-12-06T00:00:00Z"),
            ]
        }
        result = list_recent_playlist_videos(yt, "PLshow", limit=1)
        assert result[0]["snippet"]["resourceId"]["videoId"] == "live"


class TestBroadcastStatus:
    def test_maps_status_and_omits_unavailable(self):
        yt = MagicMock()
        yt.videos().list().execute.return_value = {
            "items": [
                {"id": "a", "snippet": {"liveBroadcastContent": "upcoming"}},
                {"id": "b", "snippet": {"liveBroadcastContent": "none"}},
            ]
        }
        assert get_broadcast_status(yt, ["a", "b", "c"]) == {"a": "upcoming", "b": "none"}

    def test_batches_of_50(self):
        yt = MagicMock()
        yt.videos().list().execute.return_value = {"items": []}
        yt.videos().list.reset_mock()
        get_broadcast_status(yt, [f"v{i}" for i in range(120)])
        assert yt.videos().list.call_count == 3


class TestIsUnaddableVideoError:
    def test_failed_precondition(self):
        assert is_unaddable_video_error(http_error(400, "failedPrecondition"))

    def test_video_not_found(self):
        assert is_unaddable_video_error(http_error(404, "videoNotFound"))

    @pytest.mark.parametrize(
        "status,reason",
        [(404, "playlistNotFound"), (403, "forbidden"), (400, "invalidValue"), (500, None)],
    )
    def test_playlist_or_server_errors_are_not_video_errors(self, status, reason):
        assert not is_unaddable_video_error(http_error(status, reason))
