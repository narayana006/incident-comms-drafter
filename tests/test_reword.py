import json
import sys
from pathlib import Path

import pytest

from incident_comms_drafter.cli import main
from incident_comms_drafter.drafts import Draft
from incident_comms_drafter.reword import (RewordError, build_prompt, command_rewriter,
                                           http_rewriter, reword_draft, rewriter_from_env)
from incident_comms_drafter.style import BannedPhrase, Style

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
CHANNEL = str(EXAMPLES / "inc-2041.json")
STYLE = str(EXAMPLES / "house-style.toml")

BODY = "We are investigating an issue affecting Checkout. We will provide another update by 14:56 UTC.\n\nThe Shop team"
STYLE_OBJ = Style(sign_off="The Shop team", banned=(BannedPhrase("outage"),))


def draft(audience="customers", body=BODY, violations=None):
    return Draft(audience, "investigating", "status page update", "Investigating - Checkout",
                 body, [], violations or [])


def test_accepts_good_rewording_and_notes_it():
    out = reword_draft(draft(), STYLE_OBJ, lambda prompt: BODY.replace("We are investigating", "We're looking into"))
    assert out.body.startswith("We're looking into")
    assert any("reworded by a language model" in note for note in out.notes)


@pytest.mark.parametrize("reply, reason", [
    ("", "returned nothing"),
    (BODY.replace("14:56", "15:30"), "changed a number or time"),
    (BODY + " It affects 40% of users.", "changed a number or time"),
    (BODY.replace("\n\nThe Shop team", ""), "dropped the sign-off"),
    (BODY.replace("an issue", "an outage"), "broke the house style"),
])
def test_rejects_bad_rewording_and_keeps_template(reply, reason):
    original = draft()
    out = reword_draft(original, STYLE_OBJ, lambda prompt: reply)
    assert out.body == original.body
    assert reason in out.notes[-1] and out.notes[-1].startswith("rewording not used")


def test_existing_violations_do_not_block_and_support_is_skipped():
    existing = draft(violations=['banned phrase "outage"'], body=BODY + " outage")
    out = reword_draft(existing, STYLE_OBJ, lambda prompt: BODY.replace("investigating", "checking") + " outage")
    assert "checking" in out.body
    support = draft("support")
    assert reword_draft(support, STYLE_OBJ, lambda prompt: pytest.fail("called")) is support


def test_model_error_keeps_template():
    def broken(prompt):
        raise RewordError("down")
    out = reword_draft(draft(), STYLE_OBJ, broken)
    assert out.body == BODY and "rewording not used: down" in out.notes


def test_prompt_names_audience_and_text():
    prompt = build_prompt("executives", "hello")
    assert "Audience: executives" in prompt and "hello" in prompt


def test_command_rewriter_runs_without_a_shell():
    echo = command_rewriter(f"{sys.executable} -c \"import sys; print(sys.stdin.read().upper())\"")
    assert "AUDIENCE: CUSTOMERS" in echo(build_prompt("customers", "x"))
    with pytest.raises(RewordError, match="exited 3"):
        command_rewriter(f"{sys.executable} -c \"import sys; sys.exit(3)\"")("p")
    with pytest.raises(RewordError, match="failed"):
        command_rewriter("/nonexistent/binary")("p")
    with pytest.raises(RewordError, match="empty"):
        command_rewriter("  ")


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def test_http_rewriter_sends_openai_style_request():
    seen = {}

    def opener(request, timeout):
        seen["url"], seen["auth"] = request.full_url, request.get_header("Authorization")
        seen["body"] = json.loads(request.data)
        return FakeResponse({"choices": [{"message": {"content": " reworded "}}]})

    rewrite = http_rewriter("http://localhost:1/v1/", "small", "k", opener=opener)
    assert rewrite("prompt") == "reworded"
    assert seen["url"] == "http://localhost:1/v1/chat/completions" and seen["auth"] == "Bearer k"
    assert seen["body"]["model"] == "small" and seen["body"]["messages"][0]["content"] == "prompt"


def test_http_rewriter_bad_payload_is_an_error():
    rewrite = http_rewriter("http://x/v1", "m", opener=lambda request, timeout: FakeResponse({"oops": 1}))
    with pytest.raises(RewordError, match="failed"):
        rewrite("p")


def test_rewriter_from_env_validation():
    assert rewriter_from_env(None, None, None) is None
    with pytest.raises(RewordError, match="not both"):
        rewriter_from_env("cat", "http://x", "m")
    with pytest.raises(RewordError, match="--reword-model"):
        rewriter_from_env(None, "http://x", None)


def test_cli_reword_cmd_end_to_end(capsys, tmp_path):
    script = tmp_path / "rw.py"
    script.write_text("import sys\nt = sys.stdin.read().split('---')[1].strip()\n"
                      "print(t.replace('We have identified', 'We now know'))\n")
    code = main(["draft", "--channel", CHANNEL, "--style", STYLE, "--reword-cmd",
                 f"{sys.executable} {script}"])
    out = capsys.readouterr().out
    assert code == 0 and "We now know the cause" in out and "reworded by a language model" in out


def test_cli_reword_failure_keeps_template(capsys):
    code = main(["draft", "--channel", CHANNEL, "--style", STYLE, "--reword-cmd", "false"])
    out = capsys.readouterr().out
    assert code == 0 and "We have identified the cause" in out and "rewording not used" in out
