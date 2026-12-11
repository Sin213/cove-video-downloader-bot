import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot

from bot import (
    extract_supported_url,
    validate_manual_url,
    instagram_is_image_post,
    process_url,
    reddit_api_url,
    reddit_gif_url_from_log,
    reddit_image_url_from_log,
    reddit_image_url_from_post,
    reddit_vxreddit_url_from_log,
    reddit_media_gif_url_from_text,
    reddit_media_image_url_from_text,
    rewrite_instagram_image_url,
    send_reddit_image_repost,
    send_reddit_gif_repost,
    send_instagram_image_rewrite,
    user_facing_download_error,
    user_facing_upload_error,
    clean_env,
    _instagram_entry_has_video,
    _is_instagram_image_entry,
    INSTAGRAM_IMAGE_MARKER,
    _sanitize_error_line,
    _sanitize_filename,
    _check_user_rate_limit,
    USER_RATE_LIMIT,
    _user_request_times,
    youtube_cookie_player_args,
)


class FakeChannel:
    def __init__(self, events, send_error=None):
        self.events = events
        self.send_error = send_error

    async def send(self, content=None, **kwargs):
        if "file" in kwargs:
            self.events.append(("send_file", Path(kwargs["file"].fp.name).name))
            return True
        self.events.append(("send", content))
        if self.send_error:
            raise self.send_error

    def permissions_for(self, member):
        return member.permissions


class FakeMessage:
    def __init__(self, events, send_error=None, delete_error=None, guild=None):
        self.events = events
        self.channel = FakeChannel(events, send_error)
        self.delete_error = delete_error
        self.guild = guild

    async def delete(self):
        self.events.append(("delete", None))
        if self.delete_error:
            raise self.delete_error


class FakeDiscordError(Exception):
    pass


INSTAGRAM_LINK_REEL = "https://www.instagram.com/reel/DehcAu1uCuG/?vrfl=MXhhbDM5ejRkNzQxeQ%3D%3D"


@pytest.mark.parametrize("url, expected", [
    (INSTAGRAM_LINK_REEL, "https://oginstagram.com/reel/DehcAu1uCuG/?vrfl=MXhhbDM5ejRkNzQxeQ%3D%3D"),
    ("https://www.instagram.com/p/DeaRUvoq4Ro/?xtok=MTRiYXQ1NG83ZGM1dA==",
     "https://oginstagram.com/p/DeaRUvoq4Ro/?xtok=MTRiYXQ1NG83ZGM1dA=="),
])
def test_instagram_link_rewrite_preserves_post_and_query(url, expected):
    assert bot.rewrite_instagram_link_url(url, "[INSTAGRAM_LINK]\n[NOVIDEO]") == expected


@pytest.mark.parametrize("url, log_text", [
    (INSTAGRAM_LINK_REEL, "[NOVIDEO]"),
    (INSTAGRAM_LINK_REEL, "[INSTAGRAM_IMAGE]\n[NOVIDEO]"),
    (INSTAGRAM_LINK_REEL, "prefix [INSTAGRAM_LINK]"),
    (INSTAGRAM_LINK_REEL, " [INSTAGRAM_LINK] "),
    ("https://www.instagram.com/profile/", "[INSTAGRAM_LINK]"),
    ("https://example.com/reel/abc/", "[INSTAGRAM_LINK]"),
])
def test_instagram_link_rewrite_requires_exact_marker_and_supported_url(url, log_text):
    assert bot.rewrite_instagram_link_url(url, log_text) is None
    assert bot.rewrite_instagram_image_url(INSTAGRAM_LINK_REEL, "[INSTAGRAM_LINK]\n[NOVIDEO]") is None


@pytest.mark.parametrize("failure", [None, "send", "forbidden-delete", "http-delete"])
def test_instagram_link_send_once_without_gallery(monkeypatch, failure):
    events = []
    monkeypatch.setattr(bot.discord, "HTTPException", FakeDiscordError)
    def forbidden_gallery(*args):
        raise AssertionError("Link fallback must never try a gallery")
    monkeypatch.setattr(bot, "send_instagram_gallery", forbidden_gallery)
    error = FakeDiscordError("Discord failure")
    if failure == "forbidden-delete":
        monkeypatch.setattr(bot.discord, "Forbidden", FakeDiscordError)
    message = FakeMessage(events, send_error=error if failure == "send" else None,
                          delete_error=error if failure in ("forbidden-delete", "http-delete") else None)
    result = asyncio.run(bot.send_instagram_link_rewrite(message, INSTAGRAM_LINK_REEL, "[INSTAGRAM_LINK]\n[NOVIDEO]"))
    assert result is (failure != "send")
    expected = [("send", INSTAGRAM_LINK_REEL.replace("www.instagram.com", "oginstagram.com"))]
    assert events == (expected if failure == "send" else expected + [("delete", None)])


def test_oginstagram_link_is_ignored_to_prevent_reprocessing():
    assert extract_supported_url("https://oginstagram.com/reel/abc/") is None


@pytest.mark.parametrize("diagnostic", ["empty media response", "CERTIFICATE_VERIFY_FAILED"])
def test_process_url_instagram_verified_video_link_or_specific_error(monkeypatch, tmp_path, diagnostic):
    events, markers = [], []
    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setattr(bot, "_make_job_tmpdir", lambda: str(job))

    async def probe(url):
        return False, None, None  # defer classification to extraction / mirrors

    async def ytdlp(*args, **kwargs):
        return 1, f"ERROR: Unable to download webpage: {diagnostic}"

    async def mirror(url):
        return ("video", "https://media.example/clip") if diagnostic == "empty media response" else ("error", None)

    class Session:
        def get(self, *args, **kwargs):
            raise OSError("media fetch failed")

    async def unexpected(*args):
        raise AssertionError(f"Unexpected callback: {args}")

    async def on_error(message):
        assert diagnostic != "empty media response"
        events.append(("error", message))

    async def on_no_video(log_text):
        markers.extend(log_text.splitlines())
        assert await bot.send_instagram_link_rewrite(FakeMessage(events), INSTAGRAM_LINK_REEL, log_text)

    monkeypatch.setattr(bot, "instagram_post_probe", probe)
    monkeypatch.setattr(bot, "_run_ytdlp_with_info_cache", ytdlp)
    monkeypatch.setattr(bot, "_instagram_mirror_media", mirror)
    monkeypatch.setattr(bot, "_get_http_session", Session)
    asyncio.run(process_url(INSTAGRAM_LINK_REEL, None, unexpected, on_error, unexpected, on_no_video))
    assert not job.exists()
    if diagnostic == "empty media response":
        assert bot.INSTAGRAM_LINK_MARKER == "[INSTAGRAM_LINK]"
        assert "[INSTAGRAM_LINK]" in markers and "[NOVIDEO]" in markers
        assert events == [("send", INSTAGRAM_LINK_REEL.replace("www.instagram.com", "oginstagram.com")), ("delete", None)]
    else:
        assert len(events) == 1 and events[0][0] == "error" and diagnostic in events[0][1]
        assert markers == []


def test_process_url_unsupported_instagram_shape_keeps_existing_error(monkeypatch, tmp_path):
    url = "https://www.instagram.com/someuser/reel/DehcAu1uCuG/"
    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setattr(bot, "_make_job_tmpdir", lambda: str(job))
    monkeypatch.setattr(bot, "_run_ytdlp_with_info_cache", AsyncMock(return_value=(1, "ERROR: empty media response")))
    monkeypatch.setattr(bot, "_instagram_mirror_media", AsyncMock(return_value=("video", "https://media.example/clip")))
    monkeypatch.setattr(bot, "_get_http_session", lambda: SimpleNamespace(get=Mock(side_effect=OSError("media fetch failed"))))
    logs = []
    original_download = bot.download_and_compress

    async def record_download(*args, **kwargs):
        result = await original_download(*args, **kwargs)
        logs.append(result[1])
        return result

    monkeypatch.setattr(bot, "download_and_compress", record_download)
    success, error, no_video = AsyncMock(), AsyncMock(), AsyncMock()
    asyncio.run(process_url(url, None, success, error, on_no_video=no_video))
    no_video.assert_not_awaited()
    success.assert_not_awaited()
    error.assert_awaited_once()
    assert error.await_args.args[0].startswith("Instagram refused to serve this post to the bot.")
    assert bot.INSTAGRAM_LINK_MARKER not in logs[0].splitlines()
    assert not job.exists()


@pytest.mark.parametrize("entrypoint", ["message", "slash"])
def test_instagram_link_discord_callback_wiring(monkeypatch, entrypoint):
    events, tasks = [], []
    expected = INSTAGRAM_LINK_REEL.replace("www.instagram.com", "oginstagram.com")
    forbidden = AsyncMock(side_effect=AssertionError("Link path must bypass image/gallery helpers"))
    monkeypatch.setattr(bot, "send_instagram_gallery", forbidden)
    monkeypatch.setattr(bot, "send_instagram_image_rewrite", forbidden)
    monkeypatch.setattr(bot, "rewrite_instagram_image_url", Mock(side_effect=AssertionError("Image rewrite reached")))
    monkeypatch.setattr(bot, "_validate_manual_url_dns", AsyncMock(return_value=(True, "")))

    async def process(url, guild, on_success, on_error, on_too_big=None, on_no_video=None, **kwargs):
        assert url == INSTAGRAM_LINK_REEL
        await on_no_video("[INSTAGRAM_LINK]\n[NOVIDEO]")

    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(bot, "process_url", process)
    monkeypatch.setattr(bot, "spawn_tracked", spawn)
    author = SimpleNamespace(bot=False, id=12345, display_name="Tester")
    message = FakeMessage(events)
    message.author, message.content, message.id, message.mentions = author, INSTAGRAM_LINK_REEL, 67890, []
    message.add_reaction = AsyncMock(side_effect=lambda emoji: events.append(("add", emoji)))
    message.remove_reaction = AsyncMock(side_effect=lambda emoji, user: events.append(("remove", emoji)))
    interaction = SimpleNamespace(user=author, guild=None, response=SimpleNamespace(defer=AsyncMock()),
                                  followup=FakeChannel(events))

    async def run():
        if entrypoint == "message":
            await bot.client.on_message(message)
        else:
            await bot.download_cmd.callback(interaction, INSTAGRAM_LINK_REEL)
        await asyncio.gather(*tasks)

    asyncio.run(run())
    forbidden.assert_not_awaited()
    assert events == ([("add", "\u23f3"), ("remove", "\u23f3"), ("send", "<@12345> posted:\n" + expected), ("delete", None)]
                      if entrypoint == "message" else [("send", expected)])


class FakePermissions:
    def __init__(self, embed_links=True):
        self.embed_links = embed_links


class FakeMember:
    def __init__(self, permissions):
        self.permissions = permissions


class FakeGuild:
    def __init__(self, permissions):
        self.me = FakeMember(permissions)


def test_sanitize_strips_filesystem_paths():
    raw = "ERROR: /home/user/.config/yt-dlp/cookies.txt: file not found"
    result = _sanitize_error_line(raw)
    assert "/home/" not in result
    assert "cookies" not in result.lower()


def test_sanitize_strips_ip_addresses():
    raw = "ERROR: Unable to connect to 192.168.1.50:8080"
    result = _sanitize_error_line(raw)
    assert "192.168" not in result


def test_sanitize_strips_env_variable_references():
    raw = "ERROR: DISCORD_TOKEN=abc123 invalid"
    result = _sanitize_error_line(raw)
    assert "abc123" not in result


def test_sanitize_preserves_clean_error():
    raw = "ERROR: Video unavailable"
    result = _sanitize_error_line(raw)
    assert result == "Video unavailable"


def test_sanitize_fallback_on_empty():
    assert _sanitize_error_line("") == "Download failed."
    assert _sanitize_error_line("   ") == "Download failed."


def test_sanitize_strips_error_prefix():
    raw = "ERROR: Something went wrong"
    result = _sanitize_error_line(raw)
    assert result == "Something went wrong"


def test_clean_env_strips_injection_hooks(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/tmp/evil")
    monkeypatch.setenv("PYTHONHOME", "/tmp/evil")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")
    monkeypatch.setenv("SSLKEYLOGFILE", "/tmp/keys.log")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    env = clean_env()
    assert "PYTHONPATH" not in env
    assert "PYTHONHOME" not in env
    assert "LD_PRELOAD" not in env
    assert "SSLKEYLOGFILE" not in env
    assert "GIT_CONFIG_COUNT" not in env


def test_clean_env_blocks_unknown_secrets(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "synthetic-discord-secret")
    monkeypatch.setenv("COVE_SYNTHETIC_SECRET", "synthetic-unknown-secret")
    env = clean_env()
    assert "DISCORD_TOKEN" not in env
    assert "COVE_SYNTHETIC_SECRET" not in env


def test_clean_env_preserves_path_and_home(monkeypatch):
    monkeypatch.setenv("PATH", "/synthetic/bin:/other/bin")
    monkeypatch.setenv("HOME", "/synthetic/home")
    env = clean_env()
    assert env["PATH"] == "/synthetic/bin:/other/bin"
    assert env["HOME"] == "/synthetic/home"


def test_clean_env_preserves_locale(monkeypatch):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("LC_CTYPE", "fr_FR.UTF-8")
    env = clean_env()
    assert env["LANG"] == "en_US.UTF-8"
    assert env["LC_CTYPE"] == "fr_FR.UTF-8"


def test_clean_env_preserves_certificate_paths(monkeypatch):
    paths = {
        "SSL_CERT_FILE": "/synthetic/cert.pem",
        "SSL_CERT_DIR": "/synthetic/certs",
        "REQUESTS_CA_BUNDLE": "/synthetic/requests.pem",
        "CURL_CA_BUNDLE": "/synthetic/curl.pem",
    }
    for key, value in paths.items():
        monkeypatch.setenv(key, value)
    env = clean_env()
    for key, value in paths.items():
        assert env[key] == value


def test_clean_env_blocks_cove_config_and_proxies(monkeypatch):
    blocked = (
        "GUILD_ID", "COVE_DATA_DIR", "YOUTUBE_QUALITY",
        "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy",
    )
    for key in blocked:
        monkeypatch.setenv(key, "synthetic-value")
    env = clean_env()
    assert all(key not in env for key in blocked)


def test_module_env_excludes_discord_token():
    assert "DISCORD_TOKEN" not in bot.ENV


def test_run_subprocess_passes_shared_env(monkeypatch):
    class SubprocessIntercepted(Exception):
        pass

    captured = {}

    async def fake_create_subprocess_exec(*args, **kwargs):
        captured.update(kwargs)
        raise SubprocessIntercepted

    monkeypatch.setenv("COVE_SYNTHETIC_SECRET", "synthetic-unknown-secret")
    monkeypatch.setattr(bot.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    with pytest.raises(SubprocessIntercepted):
        asyncio.run(bot.run_subprocess(["synthetic-command"]))
    assert captured["env"] is bot.ENV
    assert "COVE_SYNTHETIC_SECRET" not in captured["env"]


def test_filename_strips_path_traversal():
    assert ".." not in _sanitize_filename("../../etc/passwd.mp4")


def test_filename_strips_null_bytes():
    assert "\x00" not in _sanitize_filename("video\x00.mp4")


def test_filename_preserves_normal_name():
    assert _sanitize_filename("My Cool Video.mp4") == "My Cool Video.mp4"


def test_filename_preserves_extension_when_stem_ends_with_dot():
    assert _sanitize_filename("What Are You..mp4") == "What Are You_.mp4"


def test_filename_limits_length():
    long_name = "a" * 300 + ".mp4"
    result = _sanitize_filename(long_name)
    assert len(result) <= 200


def test_filename_fallback_on_empty():
    assert _sanitize_filename("") == "video"


def test_rate_limit_allows_first_request():
    _user_request_times.clear()
    assert _check_user_rate_limit(99999) is True


def test_rate_limit_blocks_after_exceeded():
    _user_request_times.clear()
    user_id = 88888
    for _ in range(USER_RATE_LIMIT):
        assert _check_user_rate_limit(user_id) is True
    assert _check_user_rate_limit(user_id) is False


def test_rewrite_instagram_image_url_uses_embed_proxy_host():
    result = rewrite_instagram_image_url(
        "https://www.instagram.com/p/abc123/?img_index=1",
        f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]",
    )
    assert result == "https://oginstagram.com/p/abc123/?img_index=1"


def test_rewrite_instagram_image_url_requires_image_signal():
    result = rewrite_instagram_image_url(
        "https://www.instagram.com/p/abc123/?img_index=1",
        "[NOVIDEO]\nHTTP Error 429: Too Many Requests",
    )
    assert result is None


def test_rewrite_instagram_image_url_rejects_non_instagram_url():
    result = rewrite_instagram_image_url(
        "https://x.com/example/status/123",
        f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]",
    )
    assert result is None


def test_rewrite_instagram_image_url_accepts_reel_url():
    result = rewrite_instagram_image_url(
        "https://www.instagram.com/reel/abc123/",
        f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]",
    )
    assert result == "https://oginstagram.com/reel/abc123/"


def test_rewrite_instagram_image_url_rejects_non_post_instagram_url():
    result = rewrite_instagram_image_url(
        "https://www.instagram.com/stories/someuser/123/",
        f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]",
    )
    assert result is None


def test_instagram_image_entry_rejects_video_metadata():
    assert _is_instagram_image_entry({"duration": 12.3, "ext": "mp4"}) is False


def test_instagram_image_entry_rejects_thumbnail_only_metadata():
    assert _is_instagram_image_entry({"duration": None, "thumbnail": "https://cdn/x.jpg"}) is False


def test_instagram_image_entry_accepts_image_metadata():
    assert _is_instagram_image_entry({"duration": None, "ext": "jpg"}) is True


def test_instagram_image_entry_accepts_image_playlist_with_null_placeholder():
    assert _is_instagram_image_entry(
        {"entries": [{"duration": None, "ext": "jpg"}, None]}
    ) is True


def test_instagram_image_entry_rejects_all_null_playlist():
    assert _is_instagram_image_entry({"entries": [None]}) is False


def test_instagram_video_entry_accepts_format_mp4_metadata():
    assert _instagram_entry_has_video(
        {"entries": [{"duration": None, "ext": "jpg"}, {"formats": [{"ext": "mp4"}]}]}
    ) is True


def test_instagram_image_text_only_metadata_with_image_dicts_and_none_classifies(monkeypatch):
    async def fake_run_subprocess(cmd):
        assert "--no-playlist" not in cmd
        assert "--ignore-no-formats" in cmd
        return 0, '{"entries": [{"duration": null, "ext": "jpg"}, null]}'

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/")) is True


def test_instagram_image_post_rejects_all_null_playlist_metadata(monkeypatch):
    async def fake_run_subprocess(cmd):
        assert "--no-playlist" not in cmd
        assert "--ignore-no-formats" in cmd
        return 0, '{"entries": [null, null]}'

    async def fake_mirror_is_embeddable(url):
        return False

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot._instagram_mirror_is_embeddable", fake_mirror_is_embeddable)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/")) is False


def test_instagram_image_post_accepts_query_string_post_url(monkeypatch):
    async def fake_run_subprocess(cmd):
        assert "--no-playlist" not in cmd
        assert "--ignore-no-formats" in cmd
        return 0, '{"duration": null, "ext": "jpg"}'

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/?img_index=1")) is True


@pytest.mark.parametrize(
    "output",
    [
        "[NOVIDEO]",
        "ERROR: HTTP Error 429: Too Many Requests",
        "ERROR: This account is private",
        "ERROR: The requested content is not available, it may have been deleted",
        "ERROR: Login required",
        "ERROR: Unable to download webpage: timed out",
    ],
)
def test_instagram_image_post_rejects_non_image_no_video_errors(monkeypatch, output):
    async def fake_run_subprocess(cmd):
        return 1, output

    async def fake_mirror_is_embeddable(url):
        return False

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot._instagram_mirror_is_embeddable", fake_mirror_is_embeddable)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/")) is False


def test_instagram_image_post_rejects_no_video_error_without_json(monkeypatch):
    async def fake_run_subprocess(cmd):
        return 1, "ERROR: [Instagram] abc123: There is no video in this post"

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/")) is False


def test_instagram_image_post_rejects_no_video_error_with_rate_limit(monkeypatch):
    async def fake_run_subprocess(cmd):
        return 1, "ERROR: HTTP Error 429: Too Many Requests. There is no video in this post"

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/p/abc123/")) is False


def test_instagram_image_post_rejects_non_post_url(monkeypatch):
    async def fail_run_subprocess(cmd):
        raise AssertionError("yt-dlp should not run for unsupported Instagram paths")

    monkeypatch.setattr("bot.run_subprocess", fail_run_subprocess)

    assert asyncio.run(instagram_is_image_post("https://www.instagram.com/someuser/")) is False


def test_rewritten_instagram_url_is_not_auto_downloaded():
    assert extract_supported_url("https://kkinstagram.com/p/abc123/") is None
    assert extract_supported_url("https://instagram7.com/p/abc123/") is None


def test_direct_gif_url_is_not_auto_downloaded():
    assert extract_supported_url("https://i.redd.it/isd965xyhwsf1.gif") is None


def test_reddit_media_url_extracts_direct_gif():
    assert (
        reddit_media_gif_url_from_text(
            "ERROR: Unsupported URL: "
            "https://www.reddit.com/media?url=https%3A%2F%2Fi.redd.it%2Fisd965xyhwsf1.gif"
        )
        == "https://i.redd.it/isd965xyhwsf1.gif"
    )


def test_reddit_media_url_extracts_direct_image():
    assert (
        reddit_media_image_url_from_text(
            "ERROR: Unsupported URL: "
            "https://www.reddit.com/media?url=https%3A%2F%2Fi.redd.it%2Fexample.jpg"
        )
        == "https://i.redd.it/example.jpg"
    )


def test_reddit_api_url_normalizes_old_reddit_to_www():
    assert (
        reddit_api_url("https://old.reddit.com/r/aliens/comments/1tnlhwb/title/?share_id=abc")
        == "https://www.reddit.com/r/aliens/comments/1tnlhwb/title/.json?limit=1"
    )


def test_reddit_image_url_from_gallery_post():
    assert (
        reddit_image_url_from_post(
            {
                "media_metadata": {
                    "abc": {
                        "s": {
                            "u": "https://preview.redd.it/example.jpg?width=960&amp;format=pjpg&amp;auto=webp&amp;s=abc"
                        }
                    }
                }
            }
        )
        == "https://preview.redd.it/example.jpg?width=960&format=pjpg&auto=webp&s=abc"
    )


def test_reddit_image_url_from_gallery_uses_gallery_order():
    assert (
        reddit_image_url_from_post(
            {
                "gallery_data": {"items": [{"media_id": "second"}, {"media_id": "first"}]},
                "media_metadata": {
                    "first": {"s": {"u": "https://preview.redd.it/first.jpg?width=960&amp;format=pjpg"}},
                    "second": {"s": {"u": "https://preview.redd.it/second.jpg?width=960&amp;format=pjpg"}},
                },
            }
        )
        == "https://preview.redd.it/second.jpg?width=960&format=pjpg"
    )


def test_reddit_image_url_from_preview_source():
    assert (
        reddit_image_url_from_post(
            {
                "preview": {
                    "images": [
                        {"source": {"url": "https://preview.redd.it/example.png?width=960&amp;format=png"}}
                    ]
                }
            }
        )
        == "https://preview.redd.it/example.png?width=960&format=png"
    )


def test_user_facing_download_error_cookie_and_private_cases():
    assert "expired" in user_facing_download_error("ERROR: cookies expired, login required").lower()
    assert "private" in user_facing_download_error("ERROR: this post is private").lower()


def test_youtube_cookie_player_args_avoid_broken_authenticated_client(monkeypatch):
    monkeypatch.setattr(bot, "COOKIES_EXIST", True)
    assert youtube_cookie_player_args("https://youtu.be/IYnsfV5N2n8") == [
        "--extractor-args",
        "youtube:player_client=default,web_embedded,-tv_downgraded",
    ]
    assert youtube_cookie_player_args("https://vimeo.com/123") == []

    monkeypatch.setattr(bot, "COOKIES_EXIST", False)
    assert youtube_cookie_player_args("https://youtu.be/IYnsfV5N2n8") == []


def test_youtube_quality_probe_uses_authenticated_player_fallback(monkeypatch):
    commands = []

    async def fake_run(cmd, timeout=None):
        commands.append(cmd)
        return 0, '{"filesize_approx": 1024}'

    monkeypatch.setattr(bot, "COOKIES_EXIST", True)
    monkeypatch.setattr(bot, "COOKIES_FILE", "/tmp/cookies.txt")
    monkeypatch.setattr(bot, "_ytdlp_info_cache", {})
    monkeypatch.setattr(bot, "run_subprocess", fake_run)

    quality = asyncio.run(
        bot._probe_youtube_quality(
            "https://youtu.be/IYnsfV5N2n8", "1080", 10 * 1024 * 1024
        )
    )

    assert quality == "1080"
    assert len(commands) == 1
    assert ["--cookies", "/tmp/cookies.txt"] == commands[0][
        commands[0].index("--cookies") : commands[0].index("--cookies") + 2
    ]
    assert [
        "--extractor-args",
        "youtube:player_client=default,web_embedded,-tv_downgraded",
    ] == commands[0][
        commands[0].index("--extractor-args") : commands[0].index("--extractor-args")
        + 2
    ]


def test_youtube_download_command_uses_authenticated_player_fallback(
    monkeypatch, tmp_path
):
    commands = []
    job_tmp = tmp_path / "job"
    job_tmp.mkdir()

    async def fake_run(url, cmd, tmp, timeout, **kwargs):
        commands.append(cmd)
        return 1, "ERROR: [youtube] IYnsfV5N2n8: unavailable"

    monkeypatch.setattr(bot, "COOKIES_EXIST", True)
    monkeypatch.setattr(bot, "COOKIES_FILE", "/tmp/cookies.txt")
    monkeypatch.setattr(bot, "get_youtube_quality", lambda: "720")
    monkeypatch.setattr(bot, "_make_job_tmpdir", lambda: str(job_tmp))
    monkeypatch.setattr(bot, "_run_ytdlp_with_info_cache", fake_run)

    path, _log = asyncio.run(
        bot.download_and_compress("https://youtu.be/IYnsfV5N2n8", None)
    )

    assert path is None
    assert len(commands) == 1
    assert ["--cookies", "/tmp/cookies.txt"] == commands[0][
        commands[0].index("--cookies") : commands[0].index("--cookies") + 2
    ]
    assert [
        "--extractor-args",
        "youtube:player_client=default,web_embedded,-tv_downgraded",
    ] == commands[0][
        commands[0].index("--extractor-args") : commands[0].index("--extractor-args")
        + 2
    ]


def test_user_facing_upload_error_large_file():
    assert "too large" in user_facing_upload_error(Exception("413 Request Entity Too Large")).lower()


def test_process_url_reddit_unsupported_direct_gif_sends_repost(monkeypatch):
    url = "https://old.reddit.com/r/Transmogrification/comments/1nwzkfx/flameforged_gnomie"
    sent = []

    async def fake_run_subprocess(cmd):
        return 1, (
            "WARNING: [generic] Falling back on generic information extractor\n"
            "ERROR: Unsupported URL: "
            "https://www.reddit.com/media?url=https%3A%2F%2Fi.redd.it%2Fisd965xyhwsf1.gif"
        )

    async def fail_success(filepath):
        raise AssertionError("on_success should not run")

    async def fail_error(message):
        raise AssertionError(f"on_error should not run: {message}")

    async def fail_too_big(duration):
        raise AssertionError(f"on_too_big should not run: {duration}")

    async def on_no_video(log_text=""):
        gif_url = reddit_gif_url_from_log(log_text)
        if gif_url:
            sent.append(("send", gif_url))

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot.reddit_has_video", lambda url: asyncio.sleep(0, result=True))

    asyncio.run(process_url(url, None, fail_success, fail_error, fail_too_big, on_no_video))

    assert sent == [("send", "https://i.redd.it/isd965xyhwsf1.gif")]


def test_process_url_reddit_no_video_sends_vxreddit_rewrite(monkeypatch):
    url = "https://www.reddit.com/r/shitposting/comments/example/title/"
    sent = []

    async def fail_success(filepath):
        raise AssertionError("on_success should not run")

    async def fail_error(message):
        raise AssertionError(f"on_error should not run: {message}")

    async def fail_too_big(duration):
        raise AssertionError(f"on_too_big should not run: {duration}")

    async def on_no_video(log_text=""):
        vx_url = reddit_vxreddit_url_from_log(log_text)
        if vx_url:
            sent.append(("send", vx_url))

    monkeypatch.setattr("bot.reddit_has_video", lambda url: asyncio.sleep(0, result=False))
    monkeypatch.setattr("bot.reddit_gallery_image_urls", lambda url: asyncio.sleep(0, result=[]))

    asyncio.run(process_url(url, None, fail_success, fail_error, fail_too_big, on_no_video))

    assert sent == [("send", "https://vxreddit.com/r/shitposting/comments/example/title/")]


def test_reddit_gif_repost_deletes_after_success():
    events = []
    message = FakeMessage(events)

    result = asyncio.run(send_reddit_gif_repost(message, "https://i.redd.it/isd965xyhwsf1.gif"))

    assert result is True
    assert events == [
        ("send", "https://i.redd.it/isd965xyhwsf1.gif"),
        ("delete", None),
    ]


def test_reddit_gif_repost_requires_embed_links_permission():
    events = []
    guild = FakeGuild(FakePermissions(embed_links=False))
    message = FakeMessage(events, guild=guild)

    result = asyncio.run(send_reddit_gif_repost(message, "https://i.redd.it/isd965xyhwsf1.gif"))

    assert result is False
    assert events == []


def test_reddit_image_repost_uploads_file_and_deletes_after_success(monkeypatch, tmp_path):
    image_path = tmp_path / "example.jpg"
    image_path.write_bytes(b"image")
    events = []
    message = FakeMessage(events)

    monkeypatch.setattr(
        "bot.download_reddit_image",
        lambda url, guild: asyncio.sleep(0, result=str(image_path)),
    )

    result = asyncio.run(send_reddit_image_repost(message, "https://i.redd.it/example.jpg"))

    assert result is True
    assert events == [
        ("send_file", "example.jpg"),
        ("delete", None),
    ]


def test_successful_instagram_image_rewrite_deletes_original_message(monkeypatch):
    monkeypatch.setattr("bot.send_instagram_gallery", lambda message, url: asyncio.sleep(0, result=False))
    events = []
    message = FakeMessage(events)
    log_text = f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]"

    result = asyncio.run(
        send_instagram_image_rewrite(
            message,
            "https://www.instagram.com/p/DWw6liflLcV/",
            log_text,
        )
    )

    assert result is True
    assert events == [
        ("send", "https://oginstagram.com/p/DWw6liflLcV/"),
        ("delete", None),
    ]


def test_failed_instagram_image_rewrite_repost_does_not_delete(monkeypatch):
    monkeypatch.setattr("bot.send_instagram_gallery", lambda message, url: asyncio.sleep(0, result=False))
    monkeypatch.setattr("bot.discord.HTTPException", FakeDiscordError)
    events = []
    message = FakeMessage(events, send_error=FakeDiscordError("send failed"))
    log_text = f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]"

    result = asyncio.run(
        send_instagram_image_rewrite(
            message,
            "https://www.instagram.com/p/DWw6liflLcV/",
            log_text,
        )
    )

    assert result is False
    assert events == [("send", "https://oginstagram.com/p/DWw6liflLcV/")]


def test_instagram_video_download_path_does_not_delete_original_message():
    events = []
    message = FakeMessage(events)

    result = asyncio.run(
        send_instagram_image_rewrite(
            message,
            "https://www.instagram.com/p/DYPONveG9kZ/",
            "[INFO] Downloaded: 1.0 MB",
        )
    )

    assert result is False
    assert events == []


def test_instagram_image_rewrite_forbidden_delete_failure_does_not_crash(monkeypatch):
    monkeypatch.setattr("bot.send_instagram_gallery", lambda message, url: asyncio.sleep(0, result=False))
    monkeypatch.setattr("bot.discord.Forbidden", FakeDiscordError)
    events = []
    message = FakeMessage(events, delete_error=FakeDiscordError("delete forbidden"))
    log_text = f"{INSTAGRAM_IMAGE_MARKER}\n[NOVIDEO]"

    result = asyncio.run(
        send_instagram_image_rewrite(
            message,
            "https://www.instagram.com/p/DWw6liflLcV/",
            log_text,
        )
    )

    assert result is True
    assert events == [
        ("send", "https://oginstagram.com/p/DWw6liflLcV/"),
        ("delete", None),
    ]


def test_process_url_instagram_image_text_only_no_video_sends_rewritten_url(monkeypatch):
    url = "https://www.instagram.com/p/DWw6liflLcV/"
    sent = []

    async def fake_run_subprocess(cmd):
        assert "--dump-single-json" in cmd
        assert "--no-playlist" not in cmd
        assert "--ignore-no-formats" in cmd
        return 0, (
            '{"id": "DWw6liflLcV", "title": "Video by memedwyd", '
            '"description": "text post", "formats": [], "_type": "video"}'
        )

    async def fail_success(filepath):
        raise AssertionError("on_success should not run")

    async def fail_error(message):
        raise AssertionError(f"on_error should not run: {message}")

    async def fail_too_big(duration):
        raise AssertionError(f"on_too_big should not run: {duration}")

    async def on_no_video(log_text=""):
        rewritten = rewrite_instagram_image_url(url, log_text)
        if rewritten:
            sent.append(("send", rewritten))

    async def fake_mirror_is_embeddable(u):
        return True

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot._instagram_mirror_is_embeddable", fake_mirror_is_embeddable)

    asyncio.run(process_url(url, None, fail_success, fail_error, fail_too_big, on_no_video))

    assert sent == [("send", "https://oginstagram.com/p/DWw6liflLcV/")]


@pytest.mark.parametrize(
    "output",
    [
        "ERROR: This account is private",
        "ERROR: The requested content is not available, it may have been deleted",
        "ERROR: Login required",
        "ERROR: HTTP Error 429: Too Many Requests",
        "ERROR: Unable to download webpage: timed out",
    ],
)
def test_process_url_instagram_private_deleted_login_rate_limit_timeout_sends_no_rewrite(
    monkeypatch, output
):
    url = "https://www.instagram.com/p/DYPONveG9kZ"
    sent = []
    calls = []
    errors = []

    async def fake_run_subprocess(cmd):
        calls.append(cmd)
        return 1, output

    async def fail_success(filepath):
        raise AssertionError("on_success should not run")

    async def on_error(message):
        errors.append(message)

    async def fail_too_big(duration):
        raise AssertionError(f"on_too_big should not run: {duration}")

    async def on_no_video(log_text=""):
        rewritten = rewrite_instagram_image_url(url, log_text)
        if rewritten:
            sent.append(("send", rewritten))

    async def fake_mirror_is_embeddable(u):
        return False

    async def fake_mirror_download(u, tmp):
        return None, None

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot._instagram_mirror_is_embeddable", fake_mirror_is_embeddable)
    monkeypatch.setattr("bot.download_instagram_via_mirror", fake_mirror_download)

    asyncio.run(process_url(url, None, fail_success, on_error, fail_too_big, on_no_video))

    assert calls
    assert sent == []
    assert errors


def test_process_url_instagram_video_success_sends_no_rewrite(monkeypatch):
    url = "https://www.instagram.com/p/DYPONveG9kZ"
    sent = []
    succeeded = []

    async def fake_run_subprocess(cmd):
        if "--dump-single-json" in cmd:
            assert "--no-playlist" not in cmd
            assert "--ignore-no-formats" in cmd
            return 0, (
                '{"entries": ['
                '{"duration": null, "ext": "jpg"}, null, '
                '{"duration": null, "ext": "jpg"}, null, '
                '{"duration": 12.3, "ext": "mp4"}]}'
            )

        assert "--playlist-items" in cmd
        assert cmd[cmd.index("--playlist-items") + 1] == "5"
        assert "--no-playlist" not in cmd
        output_path = Path(cmd[cmd.index("-o") + 1].replace(bot.YTDLP_OUTPUT_NAME, "clip.mp4"))
        output_path.write_bytes(b"video")
        return 0, "downloaded"

    async def on_success(filepath):
        succeeded.append(Path(filepath).name)

    async def fail_error(message):
        raise AssertionError(f"on_error should not run: {message}")

    async def fail_too_big(duration):
        raise AssertionError(f"on_too_big should not run: {duration}")

    async def on_no_video(log_text=""):
        rewritten = rewrite_instagram_image_url(url, log_text)
        if rewritten:
            sent.append(("send", rewritten))

    async def fake_compress_to_target(src, dest, target_mb, duration=None):
        Path(dest).write_bytes(b"video")
        return True, "0.01 MB"

    monkeypatch.setattr("bot.run_subprocess", fake_run_subprocess)
    monkeypatch.setattr("bot.get_duration", lambda filepath: asyncio.sleep(0, result=12.3))
    monkeypatch.setattr(
        "bot.get_media_info",
        lambda filepath: asyncio.sleep(0, result={"format": {"duration": "12.3"}, "streams": []}),
    )
    monkeypatch.setattr("bot.compress_to_target", fake_compress_to_target)

    asyncio.run(process_url(url, None, on_success, fail_error, fail_too_big, on_no_video))

    # The 5-byte fake download fits under the Discord limit, so compression is
    # skipped and the original file is sent as-is.
    assert succeeded == ["clip.mp4"]
    assert sent == []


def test_validate_manual_url_blocks_mirrors_but_allows_fixup_hosts():
    ok, msg = asyncio.run(validate_manual_url("https://instagram7.com/p/abc/"))
    assert ok is False
    assert "mirror" in msg

    # Fixup hosts must not be blacklist-rejected: the download pipelines
    # rewrite them to x.com via resolve_fixup_url. DNS may fail offline, so
    # only assert the rejection reason is not the mirror/proxy message.
    _ok, msg = asyncio.run(validate_manual_url("https://fxtwitter.com/user/status/123"))
    assert "mirror" not in msg


def test_extract_supported_url_strips_trailing_punctuation():
    base = "https://twitter.com/user/status/123"
    for trail in ("!", "?", ";", ":", "'", '"', "]", "}", ")!?"):
        assert extract_supported_url(f"check this {base}{trail}") == base
    # Query strings must survive: rstrip only touches trailing chars.
    q = "https://twitter.com/user/status/123?s=20"
    assert extract_supported_url(f"see {q},") == q


def test_load_ytdlp_json_skips_log_noise_and_extra_objects():
    from bot import _load_ytdlp_json

    # Log line containing "{" before the real JSON (merged stdout+stderr).
    noisy = '[debug] fmt {format_id} selected\n{"id": "vid1", "duration": 30}'
    assert _load_ytdlp_json(noisy) == {"id": "vid1", "duration": 30}

    # Playlist output: multiple JSON objects; first dict wins.
    multi = '{"id": "vid1"}\n{"id": "vid2"}'
    assert _load_ytdlp_json(multi) == {"id": "vid1"}

    assert _load_ytdlp_json("no json here") is None
    assert _load_ytdlp_json("[1, 2, 3]") is None


def test_reddit_gif_repost_keeps_credit_and_comment():
    events = []
    message = FakeMessage(events)

    result = asyncio.run(
        send_reddit_gif_repost(message, "https://i.redd.it/isd965xyhwsf1.gif", "<@1> posted: lol")
    )

    assert result is True
    assert events == [
        ("send", "<@1> posted: lol\nhttps://i.redd.it/isd965xyhwsf1.gif"),
        ("delete", None),
    ]


def test_instagram_link_rewrite_keeps_credit_and_comment():
    events = []
    message = FakeMessage(events)

    result = asyncio.run(
        bot.send_instagram_link_rewrite(
            message, INSTAGRAM_LINK_REEL, "[INSTAGRAM_LINK]\n[NOVIDEO]", "Sin: check this"
        )
    )

    assert result is True
    assert events == [
        ("send", "Sin: check this\n" + INSTAGRAM_LINK_REEL.replace("www.instagram.com", "oginstagram.com")),
        ("delete", None),
    ]


def test_attributed_link_reports_sent_message_to_on_sent():
    sent_message = object()
    seen = []

    class Channel:
        async def send(self, content=None, **kwargs):
            return sent_message

    async def on_sent(sent):
        seen.append(sent)

    message = SimpleNamespace(channel=Channel())
    asyncio.run(bot.send_attributed_link(message, "https://vxreddit.com/r/x/comments/y/", "<@1> posted:", on_sent))
    assert seen == [sent_message]


def test_reddit_gif_repost_registers_sent_message():
    events, seen = [], []

    class Channel(FakeChannel):
        async def send(self, content=None, **kwargs):
            await super().send(content, **kwargs)
            return "sent"

    async def on_sent(sent):
        seen.append(sent)

    message = FakeMessage(events)
    message.channel = Channel(events)
    assert asyncio.run(send_reddit_gif_repost(message, "https://i.redd.it/a.gif", "<@1> posted:", on_sent))
    assert seen == ["sent"]
