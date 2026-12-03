"""Tests for poster.py. Nothing here touches the network.

Run them from this folder with python -m unittest.
"""

import argparse
import contextlib
import csv
import datetime as dt
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import poster

HEADER = ["date", "time", "platform", "account", "text", "media", "link"]
NOON = dt.datetime(2026, 12, 14, 12, 0)


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.routes = []

    def add(self, needle, status=200, headers=None, body=None):
        self.routes.append((needle, status, headers or {}, body if body is not None else {}))

    def __call__(self, method, url, headers=None, body=None, timeout=60):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": body})
        for needle, status, response_headers, data in self.routes:
            if needle in url:
                raw = data if isinstance(data, bytes) else json.dumps(data).encode()
                return status, response_headers, raw
        return 404, {}, b"no route"

    def sent_to(self, needle):
        return [entry for entry in self.calls if needle in entry["url"]]


class PosterCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.posts = root / "posts"
        self.state = root / "state"
        self.posts.mkdir()
        self.state.mkdir()
        self.config = root / "poster.config.json"
        self.config.write_text(json.dumps({
            "posts_dir": str(self.posts),
            "max_late_hours": 12,
            "accounts": [
                {"platform": "x", "names": ["founder"], "env": "X_FOUNDER"},
                {"platform": "linkedin", "names": ["founder"], "env": "LINKEDIN_FOUNDER"},
                {"platform": "bluesky", "names": ["nurbly"], "env": "BLUESKY_NURBLY"},
                {"platform": "mastodon", "names": ["founder"], "env": "MASTODON"},
                {"platform": "discord", "names": ["announcements"], "env": "DISCORD_ANNOUNCEMENTS"},
            ],
        }), encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {
            "X_CLIENT_ID": "client-id",
            "LINKEDIN_FOUNDER_TOKEN": "li-token",
            "BLUESKY_NURBLY_HANDLE": "nurbly.bsky.social",
            "BLUESKY_NURBLY_APP_PASSWORD": "app-password",
            "MASTODON_INSTANCE": "https://example.social",
            "MASTODON_TOKEN": "masto-token",
            "DISCORD_ANNOUNCEMENTS_WEBHOOK": "https://discord.test/api/webhooks/1/SECRETPART",
        }, clear=False)
        self.env.start()
        os.environ.pop("X_CLIENT_SECRET", None)
        self.net = FakeTransport()
        self.patch = mock.patch.object(poster, "TRANSPORT", self.net)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.env.stop()
        self.temp.cleanup()

    def app(self, now=NOON):
        return poster.App(config_path=self.config, posts_dir=self.posts, state_dir=self.state, now=now)

    def write_csv(self, rows, name="week-of-2026-12-14.csv"):
        path = self.posts / name
        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle, quoting=csv.QUOTE_ALL)
            writer.writerow(HEADER)
            writer.writerows(rows)
        return path

    def x_tokens(self, expires_in=3600):
        poster.save_json(self.state / ".tokens.json", {"x": {"X_FOUNDER": {
            "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": time.time() + expires_in,
        }}})

    def quiet(self, handler, app, **options):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = handler(app, argparse.Namespace(**options))
        return code, output.getvalue()

    def approve_all(self, app=None):
        return self.quiet(poster.cmd_approve, app or self.app(), file=None, all=True, ids=None)

    def run_live(self, app=None):
        return self.quiet(poster.cmd_run, app or self.app(), live=True)

    def state_of(self, app, row):
        return app.assess(
            row, poster.load_json(app.approvals_path, {}), poster.load_json(app.ledger_path, {})
        )[0]


class TextTests(unittest.TestCase):
    def test_x_counts_every_link_as_23(self):
        self.assertEqual(poster.text_length("x", "a https://example.com/a/very/long/path/indeed b"), 2 + 23 + 2)
        self.assertEqual(poster.text_length("x", "build.nurbly.com"), 23)
        self.assertEqual(poster.text_length("linkedin", "build.nurbly.com"), 16)

    def test_file_names_are_not_links(self):
        self.assertEqual(poster.find_links("bracket_final_v3_REAL.step and bracket.step"), [])

    def test_tracking_tags_stay_inside_the_link(self):
        text = "Go to build.nurbly.com?utm_source=x&utm_medium=social now"
        start, end, url = poster.find_links(text)[0]
        self.assertEqual(text[start:end], "build.nurbly.com?utm_source=x&utm_medium=social")
        self.assertEqual(poster.text_length("x", text), 6 + 23 + 4)
        self.assertEqual(poster.find_links("see nurbly.community and nurbly.co"), [(25, 34, "https://nurbly.co")])

    def test_trailing_full_stop_is_not_part_of_a_link(self):
        self.assertEqual(poster.find_links("See nurbly.com.")[0], (4, 14, "https://nurbly.com"))

    def test_bluesky_facets_use_byte_offsets(self):
        facets = poster.bluesky_facets("café build.nurbly.com #CAD")
        self.assertEqual(facets[0]["index"], {"byteStart": 6, "byteEnd": 22})
        self.assertEqual(facets[0]["features"][0]["uri"], "https://build.nurbly.com")
        self.assertEqual(facets[1]["index"], {"byteStart": 23, "byteEnd": 27})
        self.assertEqual(facets[1]["features"][0]["tag"], "CAD")


class RowTests(PosterCase):
    def test_reads_bom_quotes_and_line_breaks(self):
        path = self.posts / "a.csv"
        path.write_bytes(
            b'\xef\xbb\xbf"date","time","platform","account","text","media","link"\r\n'
            b'"2026-12-14","09:15","X","@founder","line one\r\nline, two","",""\r\n'
        )
        row = poster.read_rows(path)[0]
        self.assertEqual((row.platform, row.account, row.text), ("x", "founder", "line one\nline, two"))
        self.assertEqual(row.when, dt.datetime(2026, 12, 14, 9, 15))

    def test_states_follow_approval_and_time(self):
        path = self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens()
        row = poster.read_rows(path)[0]
        self.assertEqual(self.state_of(self.app(), row), "unapproved")
        self.approve_all()
        self.assertEqual(self.state_of(self.app(now=dt.datetime(2026, 12, 14, 9, 0)), row), "waiting")
        self.assertEqual(self.state_of(self.app(now=dt.datetime(2026, 12, 14, 9, 20)), row), "due")
        self.assertEqual(self.state_of(self.app(now=dt.datetime(2026, 12, 15, 9, 20)), row), "missed")

    def test_edit_after_approval_needs_a_new_approval(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens()
        self.approve_all()
        path = self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello, edited", "", ""]])
        self.assertEqual(self.state_of(self.app(), poster.read_rows(path)[0]), "unapproved")

    def test_placeholder_length_and_video_block_approval(self):
        path = self.write_csv([
            ["2026-12-14", "09:15", "discord", "announcements", "Hi, I'm [first name]", "", ""],
            ["2026-12-14", "09:15", "x", "founder", "x" * 281, "", ""],
            ["2026-12-14", "09:15", "x", "founder", "clip", "media/clip-a.mp4", ""],
            ["2026-12-14", "09:15", "x", "founder", "picture", "media/missing.png", ""],
        ])
        app = self.app()
        code, output = self.approve_all(app)
        self.assertIn("Approved 0 rows", output)
        reasons = [app.assess(row, {}, {})[1] for row in poster.read_rows(path)]
        self.assertIn("placeholder", reasons[0])
        self.assertIn("281", reasons[1])
        self.assertIn("video upload to x is not built yet", reasons[2])
        self.assertIn("was not found", reasons[3])

    def test_other_platforms_and_unknown_accounts_are_manual(self):
        path = self.write_csv([
            ["2026-12-14", "09:15", "instagram", "nurbly_platform", "reel", "", ""],
            ["2026-12-14", "09:15", "linkedin", "page", "company post", "", ""],
        ])
        app = self.app()
        self.assertEqual([app.assess(row, {}, {})[0] for row in poster.read_rows(path)], ["manual", "manual"])


class RunTests(PosterCase):
    def test_dry_run_sends_nothing(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens()
        self.approve_all()
        code, output = self.quiet(poster.cmd_run, self.app(), live=False)
        self.assertEqual(self.net.calls, [])
        self.assertIn("Would post to x as founder", output)
        self.assertFalse((self.posts / "posted.json").exists())

    def test_unapproved_rows_are_never_sent(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens()
        self.run_live()
        self.assertEqual(self.net.calls, [])

    def test_live_run_posts_once_only(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello build.nurbly.com", "", ""]])
        self.x_tokens()
        self.net.add("/2/tweets", 201, body={"data": {"id": "123", "text": "hello"}})
        self.approve_all()
        code, output = self.run_live()
        self.assertEqual(code, 0)
        sent = self.net.sent_to("/2/tweets")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["headers"]["Authorization"], "Bearer old-access")
        self.assertEqual(json.loads(sent[0]["body"]), {"text": "hello build.nurbly.com"})
        ledger = poster.load_json(self.posts / "posted.json", {})
        self.assertEqual([entry["state"] for entry in ledger.values()], ["posted"])
        self.assertIn("https://x.com/i/status/123", output)
        self.run_live()
        self.assertEqual(len(self.net.sent_to("/2/tweets")), 1)

    def test_expired_x_token_is_refreshed_and_the_new_one_kept(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens(expires_in=-10)
        self.net.add("/2/oauth2/token", body={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 7200})
        self.net.add("/2/tweets", 201, body={"data": {"id": "9"}})
        self.approve_all()
        self.run_live()
        refresh = self.net.sent_to("/2/oauth2/token")[0]
        self.assertIn(b"grant_type=refresh_token", refresh["body"])
        self.assertIn(b"refresh_token=old-refresh", refresh["body"])
        self.assertIn(b"client_id=client-id", refresh["body"])
        self.assertEqual(self.net.sent_to("/2/tweets")[0]["headers"]["Authorization"], "Bearer new-access")
        stored = poster.load_json(self.state / ".tokens.json", {})["x"]["X_FOUNDER"]
        self.assertEqual(stored["refresh_token"], "new-refresh")

    def test_x_image_is_uploaded_then_attached(self):
        media = self.posts.parent / "media"
        media.mkdir()
        (media / "still.png").write_bytes(b"\x89PNG fake")
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "look", "media/still.png", ""]])
        self.x_tokens()
        self.net.add("/2/media/upload", body={"data": {"id": "777"}})
        self.net.add("/2/tweets", 201, body={"data": {"id": "5"}})
        self.approve_all()
        self.run_live()
        upload = json.loads(self.net.sent_to("/2/media/upload")[0]["body"])
        self.assertEqual(upload["media_category"], "tweet_image")
        self.assertEqual(json.loads(self.net.sent_to("/2/tweets")[0]["body"])["media"], {"media_ids": ["777"]})

    def test_failure_is_recorded_and_not_retried_until_cleared(self):
        path = self.write_csv([["2026-12-14", "09:15", "discord", "announcements", "hello", "", ""]])
        self.net.add("discord.test", 400, body={"message": "bad request"})
        self.approve_all()
        code, output = self.run_live()
        self.assertEqual(code, 1)
        ledger_text = (self.posts / "posted.json").read_text(encoding="utf-8")
        log_text = (self.posts / "poster.log").read_text(encoding="utf-8")
        for text in (output, ledger_text, log_text):
            self.assertNotIn("SECRETPART", text)
        self.run_live()
        self.assertEqual(len(self.net.sent_to("discord.test")), 1)
        self.quiet(poster.cmd_retry, self.app(), file=None, ids="1")
        self.run_live()
        self.assertEqual(len(self.net.sent_to("discord.test")), 2)

    def test_a_bad_address_never_shows_the_secret(self):
        self.write_csv([["2026-12-14", "09:15", "discord", "announcements", "hello", "", ""]])
        self.approve_all()

        def broken(method, url, headers=None, body=None, timeout=60):
            raise ValueError(f"unknown url type: {url!r}")

        with mock.patch.object(poster, "TRANSPORT", broken):
            code, output = self.run_live()
            check_code, check_output = self.quiet(poster.cmd_check, self.app())
        self.assertEqual(code, 1)
        self.assertEqual(check_code, 1)
        self.assertIn("address that can't be used", output)
        ledger_text = (self.posts / "posted.json").read_text(encoding="utf-8")
        log_text = (self.posts / "poster.log").read_text(encoding="utf-8")
        for text in (output, check_output, ledger_text, log_text):
            self.assertNotIn("SECRETPART", text)

    def test_check_tells_not_set_apart_from_failed(self):
        os.environ.pop("MASTODON_TOKEN")
        self.net.add("discord.test", body={"name": "Poster hook", "token": "SECRETPART"})
        self.net.add("/v2/userinfo", body={"name": "Test Person"})
        self.net.add("createSession", body={"accessJwt": "j", "did": "d", "handle": "nurbly.bsky.social"})
        code, output = self.quiet(poster.cmd_check, self.app())
        self.assertEqual(code, 0)
        self.assertIn("not set  x founder", output)
        self.assertIn("not set  mastodon founder", output)
        self.assertIn("ok       discord announcements", output)
        self.assertIn("webhook Poster hook", output)
        self.assertNotIn("SECRETPART", output)
        self.net.routes.insert(0, ("discord.test", 404, {}, {"message": "Unknown Webhook"}))
        code, output = self.quiet(poster.cmd_check, self.app())
        self.assertEqual(code, 1)
        self.assertIn("not ok   discord announcements", output)

    def test_discord_payload_cannot_ping_everyone(self):
        self.write_csv([["2026-12-14", "09:15", "discord", "announcements", "hello @everyone", "", ""]])
        self.net.add("discord.test", body={"id": "42"})
        self.approve_all()
        self.run_live()
        sent = self.net.sent_to("discord.test")[0]
        self.assertTrue(sent["url"].endswith("?wait=true"))
        self.assertEqual(json.loads(sent["body"])["allowed_mentions"], {"parse": []})

    def test_linkedin_post_shape(self):
        self.write_csv([["2026-12-14", "09:15", "linkedin", "founder", "A post (with brackets)", "", "nurbly.com"]])
        self.net.add("/v2/userinfo", body={"sub": "abc123", "name": "Test Person"})
        self.net.add("/v2/ugcPosts", 201, headers={"X-RestLi-Id": "urn:li:share:99"}, body={"id": "urn:li:share:99"})
        self.approve_all()
        code, output = self.run_live()
        sent = self.net.sent_to("/v2/ugcPosts")[0]
        body = json.loads(sent["body"])
        self.assertEqual(sent["headers"]["X-Restli-Protocol-Version"], "2.0.0")
        self.assertEqual(sent["headers"]["Authorization"], "Bearer li-token")
        self.assertEqual(body["author"], "urn:li:person:abc123")
        self.assertEqual(body["lifecycleState"], "PUBLISHED")
        content = body["specificContent"]["com.linkedin.ugc.ShareContent"]
        self.assertEqual(content, {"shareCommentary": {"text": "A post (with brackets)"}, "shareMediaCategory": "NONE"})
        self.assertEqual(body["visibility"], {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"})
        self.assertIn("https://www.linkedin.com/feed/update/urn:li:share:99", output)
        self.assertIn("first comment", output)

    def test_mastodon_sends_an_idempotency_key(self):
        path = self.write_csv([["2026-12-14", "09:15", "mastodon", "founder", "hello #CAD", "", ""]])
        self.net.add("/api/v1/statuses", body={"id": "1", "url": "https://example.social/@me/1"})
        self.approve_all()
        self.run_live()
        sent = self.net.sent_to("/api/v1/statuses")[0]
        self.assertEqual(sent["headers"]["Idempotency-Key"], poster.read_rows(path)[0].key)
        self.assertEqual(json.loads(sent["body"]), {"status": "hello #CAD", "visibility": "public"})

    def test_bluesky_post_shape(self):
        self.write_csv([["2026-12-14", "09:15", "bluesky", "nurbly", "See build.nurbly.com", "", ""]])
        self.net.add("createSession", body={"accessJwt": "jwt", "did": "did:plc:abc", "handle": "nurbly.bsky.social"})
        self.net.add("createRecord", body={"uri": "at://did:plc:abc/app.bsky.feed.post/3k", "cid": "c"})
        self.approve_all()
        code, output = self.run_live()
        login = json.loads(self.net.sent_to("createSession")[0]["body"])
        self.assertEqual(login, {"identifier": "nurbly.bsky.social", "password": "app-password"})
        sent = json.loads(self.net.sent_to("createRecord")[0]["body"])
        self.assertEqual(sent["repo"], "did:plc:abc")
        self.assertEqual(sent["collection"], "app.bsky.feed.post")
        self.assertEqual(sent["record"]["text"], "See build.nurbly.com")
        self.assertEqual(sent["record"]["facets"][0]["index"], {"byteStart": 4, "byteEnd": 20})
        self.assertIn("https://bsky.app/profile/nurbly.bsky.social/post/3k", output)

    def test_mark_posted_stops_a_send(self):
        self.write_csv([["2026-12-14", "09:15", "x", "founder", "hello", "", ""]])
        self.x_tokens()
        self.approve_all()
        self.quiet(poster.cmd_mark_posted, self.app(), file=None, ids="1")
        self.run_live()
        self.assertEqual(self.net.calls, [])


if __name__ == "__main__":
    unittest.main()
