"""What an inbox item answers, per platform (no network)."""

from providers.inbox_context import (
    STORY_GONE,
    dm_items,
    facebook_context,
    instagram_context,
    item,
    reply_to_mid,
    safe_url,
    youtube_context,
)
from providers.meta_messaging import dm_context_fields, dm_extra


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeRequest:
    """Answers by URL suffix; records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("params") or {}))
        for suffix, data in self.routes.items():
            if url.endswith(suffix):
                if isinstance(data, Exception):
                    raise data
                return FakeResponse(data)
        raise AssertionError(f"unexpected call {url}")


def test_item_keeps_only_https_and_trims():
    entry = item("post", "On your post", text="x" * 2000, image="http://insecure/x.jpg", link="https://ok.example/p")
    assert entry["image"] == ""
    assert entry["link"] == "https://ok.example/p"
    assert len(entry["text"]) == 1000 and entry["text"].endswith("…")
    assert safe_url("https://user:pw@host/x") == ""
    assert item("weird", "x")["role"] == "post"


def test_instagram_comment_shows_the_post_and_the_parent_comment():
    request = FakeRequest(
        {
            "/m1": {
                "caption": "Our post",
                "media_type": "IMAGE",
                "media_url": "https://cdn/x.jpg",
                "permalink": "https://www.instagram.com/p/abc/",
                "username": "ourbrand",
            },
            "/c0": {"text": "first!", "username": "someone"},
        }
    )
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="comment",
        extra={"post_id": "m1", "parent_id": "c0"},
        platform="instagram",
    )
    assert [i["role"] for i in items] == ["post", "parent"]
    assert items[0]["text"] == "Our post" and items[0]["image"] == "https://cdn/x.jpg"
    assert items[0]["link"] == "https://www.instagram.com/p/abc/"
    assert items[1]["text"] == "first!" and items[1]["author"] == "someone"


def test_instagram_video_uses_its_thumbnail():
    request = FakeRequest(
        {
            "/m1": {
                "caption": "Reel",
                "media_type": "VIDEO",
                "media_url": "https://cdn/v.mp4",
                "thumbnail_url": "https://cdn/t.jpg",
            }
        }
    )
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="comment",
        extra={"post_id": "m1"},
        platform="instagram",
    )
    assert items[0]["image"] == "https://cdn/t.jpg"


def test_instagram_caption_mention_reads_the_mentioning_post():
    request = FakeRequest(
        {
            "/ig1": {
                "mentioned_media": {
                    "caption": "Thanks @ourbrand",
                    "username": "friend",
                    "media_type": "IMAGE",
                    "media_url": "https://cdn/m.jpg",
                }
            }
        }
    )
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="mention",
        extra={"media_id": "m9", "post_id": "m9"},
        platform="instagram",
    )
    assert items[0]["role"] == "mention" and items[0]["text"] == "Thanks @ourbrand"
    assert "mentioned_media.media_id(m9)" in request.calls[0][2]["fields"]


def test_instagram_comment_mention_reads_the_comment_and_its_post():
    request = FakeRequest(
        {
            "/ig1": {
                "mentioned_comment": {
                    "text": "ask @ourbrand",
                    "username": "friend",
                    "media": {"caption": "their post", "username": "them"},
                }
            }
        }
    )
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="mention",
        extra={"comment_id": "c9", "media_id": "m9"},
        platform="instagram",
    )
    assert [i["role"] for i in items] == ["post", "mention"]
    assert items[0]["label"] == "On them's post"
    assert items[1]["text"] == "ask @ourbrand"


def test_a_failed_lookup_gives_no_items_not_an_error():
    request = FakeRequest({"/m1": RuntimeError("boom")})
    assert (
        instagram_context(
            request,
            base_url="https://g",
            ig_user_id="ig1",
            access_token="t",
            message_type="comment",
            extra={"post_id": "m1"},
            platform="instagram",
        )
        == []
    )


def test_polled_dm_fields_are_kept_as_links_and_ids():
    message = {
        "id": "mid.1",
        "created_time": "2026-12-15T06:01:13+0000",
        "shares": {
            "data": [{"link": "https://www.instagram.com/reel/XYZ/"}],
            "paging": {"next": "https://x?access_token=secret"},
        },
        "story": {"mention": {"link": "", "id": "s1"}},
        "reply_to": {"mid": "mid.0", "is_self_reply": False},
    }
    extra = dm_extra(message, sender_id="u1")
    assert extra["dm_context"] == {
        "shares": [{"link": "https://www.instagram.com/reel/XYZ/"}],
        "story": {"mention": {"link": "", "id": "s1"}},
        "reply_to": {"mid": "mid.0"},
    }
    assert "secret" not in str(extra)
    assert dm_context_fields({}) == {}


def test_dm_items_from_a_poll():
    extra = {
        "dm_context": {
            "shares": [{"link": "https://www.instagram.com/reel/XYZ/"}],
            "story": {"mention": {"link": ""}, "reply_to": {"link": "https://cdn/story.jpg"}},
        }
    }
    items = dm_items(extra)
    labels = [i["label"] for i in items]
    assert "Shared a Reel" in labels
    assert "Mentioned you in their story" in labels and "Replied to your story" in labels
    gone = next(i for i in items if i["label"] == "Mentioned you in their story")
    assert gone["text"] == STORY_GONE
    replied = next(i for i in items if i["label"] == "Replied to your story")
    assert replied["image"] == "https://cdn/story.jpg"


def test_dm_items_from_a_webhook():
    extra = {
        "message": {
            "mid": "m",
            "reply_to": {"story": {"url": "https://cdn/s.mp4", "id": "s"}},
            "attachments": [
                {"type": "ig_reel", "payload": {"url": "https://cdn/r.mp4", "title": "A reel caption"}},
                {"type": "share", "payload": {"url": "https://www.instagram.com/p/abc/"}},
                {"type": "story_mention", "payload": {"url": "https://cdn/m.jpg"}},
                {"type": "image", "payload": {"url": "https://cdn/i.jpg"}},
            ],
        }
    }
    items = dm_items(extra)
    assert [i["label"] for i in items] == [
        "Replied to your story",
        "Shared a Reel",
        "Shared a post",
        "Mentioned you in their story",
    ]
    assert items[1]["video"] == "https://cdn/r.mp4" and items[1]["text"] == "A reel caption"
    assert reply_to_mid({"message": {"reply_to": {"mid": "m0"}}}) == "m0"
    assert reply_to_mid({"dm_context": {"reply_to": {"mid": "m1"}}}) == "m1"
    assert reply_to_mid({}) == ""


def test_instagram_dm_sharing_our_own_post_shows_its_caption():
    request = FakeRequest(
        {
            "/ig1/media": {
                "data": [
                    {
                        "shortcode": "XYZ",
                        "caption": "Our reel",
                        "media_type": "VIDEO",
                        "thumbnail_url": "https://cdn/t.jpg",
                        "permalink": "https://www.instagram.com/reel/XYZ/",
                    }
                ]
            }
        }
    )
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="dm",
        extra={"dm_context": {"shares": [{"link": "https://www.instagram.com/reel/XYZ/"}]}},
        platform="instagram",
    )
    assert items[0]["label"] == "Shared your post" and items[0]["text"] == "Our reel"
    assert items[0]["image"] == "https://cdn/t.jpg"


def test_instagram_dm_sharing_someone_elses_reel_keeps_the_link():
    request = FakeRequest({"/ig1/media": {"data": []}})
    items = instagram_context(
        request,
        base_url="https://g",
        ig_user_id="ig1",
        access_token="t",
        message_type="dm",
        extra={"dm_context": {"shares": [{"link": "https://www.instagram.com/reel/OTHER/"}]}},
        platform="instagram",
    )
    assert items == [item("share", "Shared a Reel", link="https://www.instagram.com/reel/OTHER/")]


def test_facebook_comment_and_reply():
    request = FakeRequest(
        {
            "/p_1": {
                "message": "Page post",
                "full_picture": "https://cdn/f.jpg",
                "permalink_url": "https://www.facebook.com/p/1",
            },
            "/c_0": {"message": "parent", "from": {"name": "Ann"}},
        }
    )
    items = facebook_context(
        request,
        base_url="https://g",
        access_token="t",
        message_type="comment",
        extra={"post_id": "p_1", "parent_id": "c_0"},
        platform="facebook",
    )
    assert [(i["role"], i["text"]) for i in items] == [("post", "Page post"), ("parent", "parent")]
    assert items[1]["author"] == "Ann"


def test_youtube_video_and_parent_comment():
    request = FakeRequest(
        {
            "/videos": {
                "items": [
                    {
                        "snippet": {
                            "title": "Ask a doctor",
                            "channelTitle": "Our Brand",
                            "thumbnails": {"medium": {"url": "https://i.ytimg.com/vi/v1/mq.jpg"}},
                        }
                    }
                ]
            },
            "/comments": {"items": [{"snippet": {"textOriginal": "top comment", "authorDisplayName": "@a"}}]},
        }
    )
    items = youtube_context(
        request,
        base_url="https://yt",
        access_token="t",
        message_type="comment",
        extra={"video_id": "v1", "parent_id": "pc"},
        platform="youtube",
    )
    assert items[0]["text"] == "Ask a doctor" and items[0]["link"] == "https://www.youtube.com/watch?v=v1"
    assert items[1]["text"] == "top comment"
