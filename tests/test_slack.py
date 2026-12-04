import pytest

from incident_comms_drafter import cli, slack
from incident_comms_drafter.channel import InputError

NOW = 1773500000.0  # 2026-03-14 14:53 UTC


class FakeSlack:
    """Stands in for the Slack Web API; records every call."""

    def __init__(self, page_size=None):
        self.calls = []
        self.channels = [{"id": "C0AAAAAAA", "name": "general"},
                         {"id": "C0INC2041", "name": "inc-2041"}]
        self.history = [  # Slack returns newest first
            {"type": "message", "user": "U2", "ts": "1773496990.000002",
             "text": "status: rolling back <#C0INC2041|inc-2041>"},
            {"type": "message", "subtype": "channel_join", "user": "U1",
             "ts": "1773496900.000001", "text": "joined"},
            {"type": "message", "user": "U1", "ts": "1773496800.000000",
             "text": "title: Checkout errors, cc <@U2>"},
        ]
        self.members = [{"id": "U1", "real_name": "Priya Raman"}, {"id": "U2", "name": "tomas"}]

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "conversations.list":
            if not params.get("cursor"):
                return {"ok": True, "channels": self.channels[:1],
                        "response_metadata": {"next_cursor": "page2"}}
            return {"ok": True, "channels": self.channels[1:], "response_metadata": {"next_cursor": ""}}
        if method == "conversations.history":
            return {"ok": True, "messages": self.history}
        if method == "users.list":
            return {"ok": True, "members": self.members}
        raise AssertionError(f"unexpected call {method}")


def test_reads_channel_by_name_across_pages():
    fake = FakeSlack()
    messages = slack.fetch_messages(fake, "inc-2041", since_hours=2, now=NOW)
    assert [m.author for m in messages] == ["Priya Raman", "tomas"]  # oldest first, join skipped
    assert messages[0].text == "title: Checkout errors, cc @tomas"
    assert messages[1].text == "status: rolling back #inc-2041"
    methods = [m for m, _ in fake.calls]
    assert methods == ["conversations.list", "conversations.list", "conversations.history", "users.list"]
    history = dict(fake.calls)["conversations.history"]
    assert history["channel"] == "C0INC2041"
    assert float(history["oldest"]) == NOW - 7200


def test_only_read_methods_are_called():
    fake = FakeSlack()
    slack.fetch_messages(fake, "inc-2041", now=NOW)
    assert {m for m, _ in fake.calls} <= {"conversations.list", "conversations.history", "users.list"}


def test_channel_id_skips_lookup():
    fake = FakeSlack()
    slack.fetch_messages(fake, "C0INC2041", now=NOW)
    assert "conversations.list" not in [m for m, _ in fake.calls]


def test_unknown_channel_and_api_errors():
    with pytest.raises(InputError, match="no channel named #nope"):
        slack.fetch_messages(FakeSlack(), "nope", now=NOW)
    with pytest.raises(InputError, match="token is not valid"):
        slack.fetch_messages(lambda method, params: {"ok": False, "error": "invalid_auth"}, "inc-1")


def test_parse_ref():
    assert slack.parse_ref("slack:#inc-2041") == "inc-2041"
    assert slack.parse_ref("slack:inc-2041") == "inc-2041"
    with pytest.raises(InputError):
        slack.parse_ref("slack:#")


def test_missing_token_is_a_clear_error(monkeypatch):
    monkeypatch.delenv(slack.TOKEN_ENV, raising=False)
    with pytest.raises(InputError, match="SLACK_BOT_TOKEN"):
        slack.load_live_channel("slack:#inc-2041")


def test_cli_drafts_from_live_channel(monkeypatch, capsys):
    fake = FakeSlack()
    monkeypatch.setattr(slack, "http_fetch", lambda token: fake)
    monkeypatch.setenv(slack.TOKEN_ENV, "xoxb-test")
    # the fake history is far older than 24h from the real clock, so read a wide window
    code = cli.main(["draft", "--channel", "slack:#inc-2041", "--since-hours", "1000000",
                     "--audience", "executives"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Checkout errors" in out and "DRAFT ONLY" in out
    assert all(method in {"conversations.list", "conversations.history", "users.list"}
               for method, _ in fake.calls)


class FakePost:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def __call__(self, method, body):
        self.calls.append((method, body))
        if self.fail:
            return {"ok": False, "error": self.fail}
        return {"ok": True, "ts": f"1773500{len(self.calls):03d}.000100"}


def test_offer_text_marks_draft_and_lists_fixes():
    text = slack.offer_text("customers", "status page update", "identified", "Title", "Body",
                            ["a note"], ["banned phrase"])
    assert text.startswith(slack.OFFER_MARKER)
    assert "Body" in text and "- FIX: banned phrase" in text and "- a note" in text


def test_offer_drafts_threads_later_drafts_under_the_first():
    post = FakePost()
    stamps = slack.offer_drafts(post, "C0INC2041", ["one", "two", "three"])
    assert len(stamps) == 3
    bodies = [b for _, b in post.calls]
    assert {m for m, _ in post.calls} == {"chat.postMessage"}
    assert "thread_ts" not in bodies[0]
    assert bodies[1]["thread_ts"] == bodies[2]["thread_ts"] == stamps[0]
    assert all(b["channel"] == "C0INC2041" and b["unfurl_links"] is False for b in bodies)


def test_offer_drafts_explicit_thread_and_api_error():
    post = FakePost()
    slack.offer_drafts(post, "C0INC2041", ["one"], thread_ts="1773496800.000000")
    assert post.calls[0][1]["thread_ts"] == "1773496800.000000"
    with pytest.raises(InputError, match="missing_scope"):
        slack.offer_drafts(FakePost(fail="missing_scope"), "C0INC2041", ["x"])


def test_own_offers_are_not_read_back_as_facts():
    fake = FakeSlack()
    fake.history.insert(0, {"type": "message", "user": "U2", "ts": "1773497100.000000",
                            "text": slack.OFFER_MARKER + "\nstatus: this must be ignored"})
    messages = slack.fetch_messages(fake, "inc-2041", since_hours=2, now=NOW)
    assert all("must be ignored" not in m.text for m in messages)


def test_cli_offer_is_a_dry_run_unless_post(monkeypatch, capsys):
    fake, post = FakeSlack(), FakePost()
    monkeypatch.setattr(slack, "http_fetch", lambda token: fake)
    monkeypatch.setattr(slack, "http_post", lambda token: post)
    monkeypatch.setenv(slack.TOKEN_ENV, "xoxb-test")
    args = ["offer", "--channel", "slack:#inc-2041", "--since-hours", "1000000"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and slack.OFFER_MARKER in out and post.calls == []
    assert cli.main(args + ["--audience", "executives", "--post"]) == 0
    assert len(post.calls) == 1 and post.calls[0][1]["channel"] == "C0INC2041"
    assert "posted 1 draft" in capsys.readouterr().out


def test_cli_offer_rejects_file_channels(capsys):
    assert cli.main(["offer", "--channel", "examples/inc-2041.json"]) == 2
    assert "slack:#channel-name" in capsys.readouterr().err
