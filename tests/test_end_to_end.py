"""Whole runs of the app against a local stand-in for X, with nothing mocked."""

import json
import stat
import sys
import time
import types
from urllib.parse import parse_qs, urlparse

import pytest

import bookmark_downloader.main as app
from bookmark_downloader.api.auth import AuthError
from bookmark_downloader.api.twitter_client import TwitterClient, extract_media_urls
from bookmark_downloader.config import Config
from bookmark_downloader.download import media_handler

from .fake_x import FakeX, JPEG, MP4


@pytest.fixture
def x():
    fake = FakeX()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def config(x, tmp_path, monkeypatch, clean_env):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app, "_shutdown_requested", False)
    monkeypatch.setattr(media_handler.time, "sleep", lambda s: None)
    config_file = tmp_path / "config.yaml"
    config_file.write_text(json.dumps({
        "twitter": {"client_id": "client", "client_secret": "secret", "api_base_url": x.url},
        "paths": {"downloads_directory": str(tmp_path / "nas"),
                  "logs_directory": str(tmp_path / "state")},
    }))
    config = Config(str(config_file))
    TwitterClient(config).auth.store.save({
        "access_token": x.access, "refresh_token": x.refresh,
        "expires_at": int(time.time()) + 7200,
    })
    return config


@pytest.fixture
def nas(tmp_path):
    return tmp_path / "nas"


def bookmark_calls(x):
    return [q for p, q in x.requests if p.endswith("/bookmarks")]


def full_calls(x):
    return [q for q in bookmark_calls(x) if "expansions" in q]


class TestSignIn:
    def _login(self, x, config, monkeypatch, **changes):
        class Seen(dict):
            pass
        seen = Seen()
        original = app.TwitterClient

        def client(cfg):
            c = original(cfg)
            start = c.auth.start_login
            c.auth.start_login = lambda *a: seen.setdefault("request", start(*a))
            return c

        monkeypatch.setattr(app, "TwitterClient", client)

        def answer(prompt):
            params = {k: v[0] for k, v in parse_qs(urlparse(seen["request"]["url"]).query).items()}
            assert params["code_challenge_method"] == "S256"
            assert "bookmark.read" in params["scope"] and "offline.access" in params["scope"]
            state = changes.get("state", params["state"])
            return f"{params['redirect_uri']}?state={state}&code=good-code"

        monkeypatch.setattr("builtins.input", answer)
        return app.login(config)

    @pytest.mark.parametrize("secret", ["secret", ""])
    def test_login_saves_private_token_file(self, x, config, monkeypatch, secret):
        x.client_secret = config["twitter"]["client_secret"] = secret
        config.get_token_path().unlink()
        assert self._login(x, config, monkeypatch)
        saved = json.loads(config.get_token_path().read_text())
        assert saved["access_token"] == x.access
        assert saved["user"] == {"id": "1", "username": "me"}
        assert stat.S_IMODE(config.get_token_path().stat().st_mode) == 0o600

    def test_login_rejects_foreign_state(self, x, config, monkeypatch):
        with pytest.raises(AuthError, match="different sign-in"):
            self._login(x, config, monkeypatch, state="other")

    def test_expired_token_is_refreshed_and_kept(self, x, config):
        store = TwitterClient(config).auth.store
        store.save({**store.load(), "expires_at": 0})
        x.add_post("1")
        assert app.download_bookmarks(config)
        assert store.load()["refresh_token"] == x.refresh == "refresh-1"

    def test_revoked_access_token_is_refreshed_once(self, x, config):
        x.access = "revoked-elsewhere"
        assert app.download_bookmarks(config)
        assert x.counter == 1

    def test_not_signed_in(self, x, config):
        config.get_token_path().unlink()
        assert not app.download_bookmarks(config)
        assert x.requests == []


class TestOnePassword:
    @pytest.fixture
    def vault(self, config, monkeypatch):
        """A stand-in for the 1Password SDK, holding the X app's credentials."""
        items = {"op://nuc001/x/id": "client", "op://nuc001/x/secret": "secret"}
        reads = []

        class Client:
            @classmethod
            async def authenticate(cls, auth, integration_name, integration_version):
                if auth != "ops_good":
                    raise Exception("invalid service account token")
                client = cls()
                client.secrets = client
                return client

            async def resolve(self, reference):
                reads.append(reference)
                if reference not in items:
                    raise Exception("no matching item")
                return items[reference]

        monkeypatch.setitem(sys.modules, "onepassword", types.SimpleNamespace(Client=Client))
        monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)
        config["twitter"]["client_id"] = "op://nuc001/x/id"
        config["twitter"]["client_secret"] = "op://nuc001/x/secret"
        (config.get_logs_dir() / "1password-token").write_text("ops_good\n")
        return types.SimpleNamespace(items=items, reads=reads)

    def _expire(self, config):
        store = TwitterClient(config).auth.store
        store.save({**store.load(), "expires_at": 0})

    def test_refreshes_with_credentials_from_1password(self, x, config, vault, tmp_path):
        self._expire(config)
        x.add_post("1")
        assert app.download_bookmarks(config)
        assert x.counter == 1
        assert sorted(vault.reads) == ["op://nuc001/x/id", "op://nuc001/x/secret"]
        kept = [p for p in (tmp_path / "state").iterdir() if p.is_file()]
        assert all(b'"secret"' not in p.read_bytes() for p in kept)

    def test_not_contacted_while_the_sign_in_is_valid(self, x, config, vault):
        assert app.download_bookmarks(config)
        assert vault.reads == []

    @pytest.mark.parametrize("break_it,message", [
        (lambda c, v: (c.get_logs_dir() / "1password-token").unlink(), "No 1Password service"),
        (lambda c, v: (c.get_logs_dir() / "1password-token").write_text("x"), "invalid service"),
        (lambda c, v: v.items.clear(), "no matching item"),
    ])
    def test_problems_are_reported_and_keep_the_sign_in(
        self, x, config, vault, caplog, break_it, message
    ):
        break_it(config, vault)
        assert not app.verify_setup(config)
        self._expire(config)
        assert not app.download_bookmarks(config)
        assert message in caplog.text and x.counter == 0

    def test_token_can_come_from_the_environment(self, config, vault, monkeypatch):
        (config.get_logs_dir() / "1password-token").unlink()
        monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "ops_good")
        assert app.verify_setup(config)


class TestDownload:
    def test_saves_photos_and_videos(self, x, config, nas):
        x.add_post("10", "alice", ["photo", "photo"])
        x.add_post("11", "bob", ["video"], text="look")
        assert app.download_bookmarks(config)
        assert (nas / "@alice/10_1.jpg").read_bytes() == JPEG
        assert (nas / "@alice/10_2.jpg").read_bytes() == JPEG
        assert (nas / "@bob/11_1.mp4").read_bytes() == MP4
        assert "look" in (nas / "@bob/11.txt").read_text()
        assert any("name=orig" in d for d in x.downloads)
        assert all("640x360" not in d for d in x.downloads)
        assert sorted(p.name for p in (nas / "@bob").iterdir()) == [
            "11.txt", "11_1.mp4", "_metadata.json"]

    @pytest.mark.parametrize("style", ["tweet", "post"])
    def test_quoted_post_is_saved_under_its_author(self, x, config, nas, style):
        x.style = style
        x.add_post("5", "bob", ["photo"], bookmark=False, text="original")
        x.add_post("6", "alice", quotes="5")
        assert app.download_bookmarks(config)
        assert (nas / "@bob/5_1.jpg").read_bytes() == JPEG
        assert "original" in (nas / "@alice/6_quoted_1.link").read_text()

    def test_link_falls_back_to_text_without_symlinks(self, x, config, nas, monkeypatch):
        def refuse(self, target):
            raise OSError("Operation not supported")
        monkeypatch.setattr("pathlib.Path.symlink_to", refuse)
        x.add_post("5", "bob", bookmark=False)
        x.add_post("6", "alice", quotes="5")
        assert app.download_bookmarks(config)
        assert (nas / "@alice/6_quoted_1.link").read_text() == "../@bob/5.txt\n"

    def test_deleted_quote_does_not_fail_the_post(self, x, config, nas):
        x.add_post("6", "alice", ["photo"], quotes="5")
        assert app.download_bookmarks(config)
        assert (nas / "@alice/6_1.jpg").exists()
        assert not (nas / "@alice/6_quoted_1.link").is_symlink()

    def test_quote_does_not_replace_a_bookmarked_posts_text(self, x, config, nas):
        x.add_post("4", "carol", bookmark=False)
        x.add_post("6", "alice", quotes="5")
        x.add_post("5", "bob", quotes="4")
        assert app.download_bookmarks(config)
        assert "Quoted Tweet: 4" in (nas / "@bob/5.txt").read_text()

    def test_first_run_reads_every_page_then_only_the_first(self, x, config, nas):
        for i in range(250):
            x.add_post(str(1000 + i))
        assert app.download_bookmarks(config)
        assert len(list(nas.glob("@alice/*.txt"))) == 250

        x.requests.clear()
        x.add_post("2000")
        assert app.download_bookmarks(config)
        assert (nas / "@alice/2000.txt").exists()
        # Page one held something new, page two did not
        assert len(full_calls(x)) == 1
        assert [q["max_results"] for q in bookmark_calls(x)] == ["20"] * 3

        x.requests.clear()
        assert app.download_bookmarks(config)
        assert len(bookmark_calls(x)) == 1 and not full_calls(x)

    def test_interrupted_first_run_is_completed_by_the_next(self, x, config, nas):
        for i in range(150):
            x.add_post(str(1000 + i))
        assert app.download_bookmarks(config, limit=100)
        assert len(list(nas.glob("@alice/*.txt"))) == 100
        assert app.download_bookmarks(config)
        assert len(list(nas.glob("@alice/*.txt"))) == 150

    def test_limit(self, x, config, nas):
        for i in range(10):
            x.add_post(str(i))
        assert app.download_bookmarks(config, limit=3)
        assert sorted(p.stem for p in nas.glob("@alice/*.txt")) == ["7", "8", "9"]
        assert {q["max_results"] for q in bookmark_calls(x)} == {"3"}

    def test_dry_run_changes_nothing(self, x, config, nas, capsys):
        x.add_post("1", media=["photo"])
        assert app.download_bookmarks(config, dry_run=True)
        assert "status/1" in capsys.readouterr().out
        assert list(nas.iterdir()) == [] and not full_calls(x)

    def test_waits_for_rate_limit(self, x, config, nas, monkeypatch):
        waits = []
        monkeypatch.setattr(app, "_sleep", waits.append)
        x.add_post("1")
        TwitterClient(config).get_me()
        x.api_errors = [(429, {"x-rate-limit-reset": str(int(time.time()) + 50)})]
        assert app.download_bookmarks(config)
        assert len(waits) == 1 and 45 < waits[0] < 55
        assert (nas / "@alice/1.txt").exists()

    def test_out_of_credit_ends_the_run_without_quarantine(self, x, config, caplog):
        x.add_post("1")
        TwitterClient(config).get_me()
        x.api_errors = [(402, None)]
        assert not app.download_bookmarks(config)
        assert "out of credit" in caplog.text
        assert not config.get_quarantine_dir().exists()

    def test_missing_marker_ends_the_run_before_any_request(self, x, config, nas, caplog):
        config["paths"]["marker_file"] = ".x-bookmarks"
        nas.mkdir()
        x.add_post("1")
        assert not app.download_bookmarks(config)
        assert "not mounted" in caplog.text and x.requests == []
        (nas / ".x-bookmarks").touch()
        assert app.download_bookmarks(config)

    def test_second_process_is_refused(self, x, config):
        with app._run_lock(config):
            assert not app.download_bookmarks(config)
        assert x.requests == []


class TestFailures:
    def test_failed_media_is_retried_until_it_works(self, x, config, nas):
        x.add_post("1", media=["photo", "photo"])
        x.fail_media = {"/media/11.jpg"}
        assert app.download_bookmarks(config)
        assert (nas / "@alice/1_1.jpg").exists() and not (nas / "@alice/1_2.jpg").exists()
        assert (config.get_quarantine_dir() / "1").exists()

        assert app.retry_quarantine(config)
        state = app.StateManager(config)
        assert state.get_quarantined_bookmarks()[0]["retry_count"] == 1
        state.close()

        x.fail_media = set()
        x.downloads.clear()
        assert app.retry_quarantine(config)
        assert (nas / "@alice/1_2.jpg").exists()
        assert len(x.downloads) == 1  # the photo that worked is not fetched again
        assert not (config.get_quarantine_dir() / "1").exists()
        state = app.StateManager(config)
        stats = state.get_processing_stats()
        state.close()
        assert (stats.total_processed, stats.total_quarantined) == (1, 0)
        assert stats.total_media_downloaded == 2
        assert json.loads((nas / "@alice/_metadata.json").read_text())["posts_downloaded"] == 1

    def test_quarantined_post_is_not_fetched_again_by_download(self, x, config):
        x.add_post("1", media=["photo"])
        x.fail_media = {"/media/"}
        app.download_bookmarks(config)
        x.requests.clear()
        app.download_bookmarks(config)
        assert not full_calls(x)

    def test_automatic_retries_stop(self, x, config):
        x.add_post("1", media=["photo"])
        x.fail_media = {"/media/"}
        app.download_bookmarks(config)
        for _ in range(2):
            app.retry_quarantine(config, max_retries=2)
        x.requests.clear()
        app.retry_quarantine(config, max_retries=2)
        assert x.requests == []


class TestRemoveSaved:
    def test_brings_older_bookmarks_into_reach(self, x, config, nas):
        """Assumes X lists older bookmarks once newer ones go, which is unconfirmed."""
        x.visible = 5
        for i in range(10, 18):
            x.add_post(str(i))
        assert app.download_bookmarks(config)
        assert len(list(nas.glob("@alice/*.txt"))) == 5
        assert app.remove_saved(config, limit=3)
        assert x.bookmarks == ["17", "16", "12", "11", "10"]  # oldest listed ones went
        assert app.download_bookmarks(config)
        assert len(list(nas.glob("@alice/*.txt"))) == 8

    def test_only_removes_what_is_on_disk(self, x, config, nas):
        x.add_post("1", media=["photo", "photo"])
        x.add_post("2", media=["photo"])
        x.add_post("3")
        x.add_post("4")
        x.fail_media = {"/media/20.jpg"}
        app.download_bookmarks(config)
        x.add_post("5")                      # never downloaded
        (nas / "@alice/1_2.jpg").unlink()    # lost since
        (nas / "@alice/3.txt").write_text("")
        assert app.remove_saved(config, limit=50)
        assert x.bookmarks == ["5", "3", "2", "1"]

    def test_dry_run_and_missing_limit_remove_nothing(self, x, config, capsys):
        x.add_post("1")
        app.download_bookmarks(config)
        assert app.remove_saved(config, limit=1, dry_run=True)
        assert "status/1" in capsys.readouterr().out
        assert not app.remove_saved(config, limit=None)
        assert x.bookmarks == ["1"]

    def test_without_permission(self, x, config, caplog):
        x.can_remove = False
        x.add_post("1")
        app.download_bookmarks(config)
        assert not app.remove_saved(config, limit=1)
        assert "--allow-removal" in caplog.text

    def test_download_never_removes(self, x, config):
        x.add_post("1")
        app.download_bookmarks(config)
        app.retry_quarantine(config)
        assert not [q for _, q in x.requests if q.get("method") == "DELETE"]

    def test_permission_is_only_requested_when_asked_for(self, config):
        auth = TwitterClient(config).auth
        assert "bookmark.write" not in auth.start_login()["url"]
        assert "bookmark.write" in auth.start_login(allow_removal=True)["url"]


class TestServe:
    def test_runs_repeatedly_and_survives_a_failed_run(self, x, config, nas, monkeypatch):
        config["schedule"]["interval_hours"] = 2
        x.add_post("1")
        TwitterClient(config).get_me()
        x.api_errors = [(402, None)]
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                app._handle_shutdown_signal(15, None)

        monkeypatch.setattr(app, "_sleep", sleep)
        assert app.serve(config)
        assert waits == [7200, 7200]
        assert (nas / "@alice/1.txt").exists()


def test_verify_setup(x, config):
    assert app.verify_setup(config)
    config.get_token_path().unlink()
    assert not app.verify_setup(config)


@pytest.mark.parametrize("quality,expected", [
    ("best", "1280x720"), ("720p", "1280x720"), ("480p", "640x360"), ("240p", "640x360"),
])
def test_video_quality(x, quality, expected):
    x.add_post("1", media=["video"])
    includes = {"media": list(x.media.values())}
    url = extract_media_urls(x.posts["1"], includes, video_quality=quality)[0]["url"]
    assert expected in url


def test_long_post_text_is_kept_in_full(x, config, nas):
    x.add_post("1")
    x.posts["1"]["note_tweet"] = {"text": "long " * 100}
    assert app.download_bookmarks(config)
    assert "long " * 100 in (nas / "@alice/1.txt").read_text()
