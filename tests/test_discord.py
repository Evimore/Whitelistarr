import json
import logging
from datetime import datetime

import pytest
import requests

from app.clients import discord
from app.clients.notify import Notifier
from app.clients.plex import PlexItem
from app.core.events import ChannelTest, LabelsChanged, Stale, Watched

TOKEN = "made-up-token"
HOOK = f"discord://123456/{TOKEN}"


class FakeItem:
    def __init__(self, title="Some Movie", media_type="movie", poster=b"jpeg", **details):
        self.title = title
        self.media_type = media_type
        self.year = 2021
        self.summary = "A short summary."
        self.content_rating = "PG"
        self.minutes = 95
        self.season_count = 3
        self.web_url = f"https://app.plex.tv/desktop/#!/server/abc/details?key={len(title)}"
        self.added_at = datetime(2026, 1, 1)
        self.poster = lambda: poster
        self.__dict__.update(details)


class FakeResponse:
    def __init__(self, status_code=204, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.ok = status_code < 400


@pytest.fixture
def posts(monkeypatch):
    """Capture posts to Discord; ``posts.replies`` sets the responses in order."""

    class Posts(list):
        replies: list = []

    captured = Posts()
    captured.replies = []

    def post(url, **kwargs):
        captured.append((url, kwargs))
        reply = captured.replies.pop(0) if captured.replies else FakeResponse()
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(discord.time, "sleep", lambda _: None)
    return captured


def _values(embed):
    return {field["name"]: field["value"] for field in embed["fields"]}


# --- Which URLs get an embed ---------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        HOOK,
        f"{HOOK}?format=markdown&avatar=no",
        f"{HOOK}?thread=99",
        f"https://discord.com/api/webhooks/123456/{TOKEN}",
    ],
)
def test_discord_urls_get_an_embed(url):
    assert discord.discord_target(url) is not None


@pytest.mark.parametrize(
    "url",
    [f"{HOOK}?format=text", f"{HOOK}?ping=@here", "json://localhost", "nonsense"],
)
def test_other_urls_stay_with_apprise(url):
    assert discord.discord_target(url) is None


def test_discord_and_other_services_are_all_counted():
    assert Notifier([HOOK, "json://localhost"]).server_count() == 2


# --- What the messages say -----------------------------------------------------


def test_label_added_card():
    payload, files = discord.render(LabelsChanged([(FakeItem(), "kids-allowed")], added=True))
    embed = payload["embeds"][0]
    assert payload["content"] == "✅ Some Movie (2021) is now whitelisted for kids-allowed"
    assert embed["title"] == "Some Movie (2021)"
    assert embed["url"].startswith("https://app.plex.tv/")
    assert embed["description"] == "A short summary."
    assert _values(embed) == {"Label": "`kids-allowed`", "Rated": "PG", "Length": "1h 35m"}
    assert embed["thumbnail"] == {"url": "attachment://poster0.jpg"}
    assert files == {"poster0.jpg": b"jpeg"}


def test_label_removed_card_differs_in_text_and_color():
    changes = [(FakeItem(), "kids-allowed")]
    added, _ = discord.render(LabelsChanged(changes, added=True))
    removed, _ = discord.render(LabelsChanged(changes, added=False))
    assert "no longer whitelisted" in removed["content"]
    assert removed["embeds"][0]["color"] != added["embeds"][0]["color"]


def test_two_labels_on_one_item_share_a_card():
    item = FakeItem(media_type="show")
    payload, _ = discord.render(LabelsChanged([(item, "shared"), (item, "kids")], added=True))
    assert len(payload["embeds"]) == 1
    assert _values(payload["embeds"][0]) == {"Labels": "`kids` `shared`", "Rated": "PG", "Seasons": "3"}


def test_a_few_items_get_a_card_each():
    changes = [(FakeItem(f"Movie {i}"), "kids") for i in range(discord.MAX_CARDS)]
    payload, files = discord.render(LabelsChanged(changes, added=True))
    assert payload["content"].startswith("✅ 4 titles whitelisted: Movie 0 (2021)")
    assert payload["content"].endswith("and 1 more")
    assert len(payload["embeds"]) == len(files) == discord.MAX_CARDS


def test_many_items_become_one_grouped_list_without_posters():
    changes = [(FakeItem(f"Movie {i}"), "kids") for i in range(5)]
    changes.append((FakeItem("Some Show", media_type="show"), "kids"))
    payload, files = discord.render(LabelsChanged(changes, added=True))
    (embed,) = payload["embeds"]
    assert files == {}
    assert embed["title"] == "Label added: 6 titles"
    assert "**Movies** `kids`\n- [Movie 0 (2021)](https://app.plex.tv/" in embed["description"]
    assert "**TV Shows** `kids`\n- [Some Show (2021)](" in embed["description"]


def test_huge_list_fits_discords_limit_and_says_how_many_are_left():
    changes = [(FakeItem(f"Movie number {i}"), "kids") for i in range(1000)]
    payload, _ = discord.render(LabelsChanged(changes, added=True))
    text = payload["embeds"][0]["description"]
    assert len(text) <= 4096
    listed = text.count("\n- ")
    assert text.endswith(f"…and {1000 - listed} more")


def test_watched_card():
    payload, _ = discord.render(Watched(FakeItem(), "Alice"))
    assert payload["content"] == "🎬 Alice finished watching Some Movie (2021)"
    assert _values(payload["embeds"][0])["Watched by"] == "Alice"


def test_stale_card_tells_never_watched_from_long_ago():
    never, _ = discord.render(Stale(FakeItem(), "Alice", None))
    assert never["content"] == "⏳ Alice hasn't watched Some Movie (2021) yet"
    assert _values(never["embeds"][0])["Last watched"] == "Never"

    seen = datetime(2026, 2, 1)
    before, _ = discord.render(Stale(FakeItem(), "Alice", seen))
    assert before["content"] == "⏳ Alice hasn't watched Some Movie (2021) in a while"
    assert _values(before["embeds"][0])["Last watched"] == f"<t:{int(seen.timestamp())}:R>"


def test_names_cannot_ping_or_break_the_formatting():
    payload, _ = discord.render(Watched(FakeItem("M*A*S*H"), "@everyone"))
    assert payload["allowed_mentions"] == {"parse": []}
    assert payload["embeds"][0]["title"] == r"M\*A\*S\*H (2021)"


def test_long_summary_is_cut_at_a_word():
    payload, _ = discord.render(Watched(FakeItem(summary="word " * 100), "Alice"))
    text = payload["embeds"][0]["description"]
    assert len(text) <= 200 and text.endswith("word…")


def test_missing_details_and_a_failing_poster_still_give_a_card():
    def broken():
        raise requests.ConnectionError("https://plex/photo?X-Plex-Token=secret")

    bare = FakeItem(year=None, summary=None, content_rating=None, minutes=None, web_url=None)
    bare.poster = broken
    payload, files = discord.render(LabelsChanged([(bare, "kids")], added=True))
    embed = payload["embeds"][0]
    assert embed["title"] == "Some Movie"
    assert _values(embed) == {"Label": "`kids`"}
    assert files == {}
    assert not {"url", "description", "thumbnail"} & embed.keys()


# --- Sending -------------------------------------------------------------------


def test_poster_is_uploaded_with_the_message(posts):
    assert Notifier([HOOK]).notify("t", "b", event=Watched(FakeItem(), "Alice")) is True
    ((url, kwargs),) = posts
    assert url.endswith(f"/123456/{TOKEN}")
    assert kwargs["files"] == {"files[0]": ("poster0.jpg", b"jpeg", "image/jpeg")}
    payload = json.loads(kwargs["data"]["payload_json"])
    assert payload["embeds"][0]["thumbnail"]["url"] == "attachment://poster0.jpg"


def test_message_without_poster_is_plain_json(posts):
    Notifier([f"{HOOK}?thread=99"]).notify("t", "b", event=ChannelTest("v1.2.3"))
    ((_, kwargs),) = posts
    assert "files" not in kwargs
    assert kwargs["params"] == {"thread_id": "99"}
    assert "Test notification" in kwargs["json"]["content"]


def test_rate_limited_message_is_sent_again(posts):
    posts.replies = [FakeResponse(429, {"Retry-After": "0.5"}), FakeResponse()]
    assert Notifier([HOOK]).notify("t", "b", event=ChannelTest("v1")) is True
    assert len(posts) == 2


def test_refused_embed_falls_back_to_apprise_text(posts):
    posts.replies = [FakeResponse(400)]
    assert Notifier([HOOK]).notify("Title", "Body", event=ChannelTest("v1")) is True
    assert len(posts) == 2
    assert json.loads(posts[1][1]["data"])["embeds"][0]["title"] == "Title"


def test_discord_outage_reports_failure_without_logging_the_webhook(posts, caplog):
    posts.replies = [requests.ConnectionError(f"https://discord.com/api/webhooks/123456/{TOKEN}")]
    with caplog.at_level(logging.DEBUG):
        assert Notifier([HOOK]).notify("t", "b", event=ChannelTest("v1")) is False
    assert len(posts) == 1  # not sent twice
    assert TOKEN not in caplog.text


def test_dry_run_posts_nothing(posts):
    assert Notifier([HOOK], dry_run=True).notify("t", "b", event=ChannelTest("v1")) is True
    assert posts == []


def test_other_services_keep_the_plain_text(posts):
    notifier = Notifier([HOOK, "json://localhost"])
    sent = []

    class FakeApprise:
        def __len__(self):
            return 1

        def notify(self, **kwargs):
            sent.append(kwargs)
            return True

    notifier._apprise = FakeApprise()
    assert notifier.notify("Title", "Body", event=ChannelTest("v1")) is True
    assert sent == [{"title": "Title", "body": "Body"}]
    assert len(posts) == 1


def test_rejected_url_is_not_logged_in_full(caplog):
    Notifier(["discord://only-secret-part"])
    assert "Apprise rejected a discord:// URL" in caplog.text
    assert "only-secret-part" not in caplog.text


# --- Details read from Plex ----------------------------------------------------


class FakePlexResponse:
    def __init__(self, content_type):
        self.headers = {"Content-Type": content_type}
        self.content = b"jpeg"

    def raise_for_status(self):
        pass


@pytest.mark.parametrize(("content_type", "expected"), [("image/jpeg", b"jpeg"), ("text/html", None)])
def test_poster_is_a_small_jpeg_made_by_plex(content_type, expected):
    asked = {}

    class Server:
        class _session:
            @staticmethod
            def get(url, timeout):
                return FakePlexResponse(content_type)

        @staticmethod
        def transcodeImage(thumb, **size):
            asked.update(size, thumb=thumb)
            return "https://plex/photo"

    video = type("V", (), {"title": "Some Movie", "thumb": "/thumb/1", "_server": Server})()
    assert PlexItem(video, "movie").poster() == expected
    assert asked == {"thumb": "/thumb/1", "height": 450, "width": 300, "imageFormat": "jpeg"}


def test_details_come_from_real_plexapi_attributes():
    from xml.etree import ElementTree

    from plexapi.video import Movie

    server = type("S", (), {
        "machineIdentifier": "abc",
        "_buildWebURL": lambda self, base=None, endpoint=None, **kw: f"web/{endpoint}/{kw['key']}",
    })()
    data = ElementTree.fromstring(
        '<Video type="movie" ratingKey="7" key="/library/metadata/7" title="Some Movie"'
        ' year="2021" summary="Text" contentRating="PG" duration="5700000"/>'
    )
    item = PlexItem(Movie(server, data, initpath="/library/metadata/7"), "movie")
    assert (item.year, item.summary, item.content_rating, item.minutes) == (2021, "Text", "PG", 95)
    assert item.web_url == "web/details//library/metadata/7"
