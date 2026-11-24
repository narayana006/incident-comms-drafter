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
