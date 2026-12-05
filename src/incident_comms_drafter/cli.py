"""Command-line interface. Drafts are printed; they are posted to Slack only by
`offer --post`, and then only as a clearly marked draft for a person to review."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
from . import slack
from .channel import InputError, load_channel, parse_time
from .drafts import AUDIENCES, Draft, build_drafts
from .facts import STAGES, Facts, extract_facts
from .reword import RewordError, reword_draft, rewriter_from_env
from .style import StyleError, apply_style, load_style

FOOTER = "DRAFT ONLY - nothing has been sent. A person must review, edit and post this."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="incident-comms-drafter",
        description="Draft status page updates and stakeholder messages from an incident "
                    "channel export. Output is always a draft for a person to review.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    draft = commands.add_parser("draft", help="draft an update for one or all audiences")
    draft.add_argument("--channel", required=True, metavar="PATH",
                       help="Slack export (JSON file or directory), a text transcript, or "
                            "slack:#channel-name to read a live channel (needs SLACK_BOT_TOKEN)")
    draft.add_argument("--since-hours", type=float, default=24, metavar="N",
                       help="live Slack only: how far back to read (default 24)")
    draft.add_argument("--audience", choices=(*AUDIENCES, "all"), default="customers")
    draft.add_argument("--stage", choices=(*STAGES, "auto"), default="auto",
                       help="auto (default) reads the stage from the channel")
    draft.add_argument("--severity", help="override the severity read from the channel")
    draft.add_argument("--title", help="override the incident title")
    draft.add_argument("--style", metavar="FILE", help="house style rules (TOML)")
    draft.add_argument("--as-of", metavar="TIME",
                       help="ignore messages after this time (ISO 8601), to redraft an earlier update")
    draft.add_argument("--reword-cmd", metavar="CMD",
                       help="reword customer and executive drafts with this command (prompt on "
                            "stdin, reworded text on stdout); template wording is kept if the "
                            "result fails the checks")
    draft.add_argument("--reword-url", metavar="URL",
                       help="reword with an OpenAI-compatible endpoint, e.g. http://localhost:11434/v1 "
                            "(key from REWORD_API_KEY)")
    draft.add_argument("--reword-model", metavar="NAME", help="model name for --reword-url")
    draft.add_argument("--format", choices=("text", "json"), default="text")
    draft.add_argument("--strict", action="store_true",
                       help="exit with status 1 if any draft has house-style violations")

    offer = commands.add_parser(
        "offer", help="offer the drafts in the Slack incident channel for a person to review")
    offer.add_argument("--channel", required=True, metavar="slack:#NAME",
                       help="live Slack channel to read and offer the drafts in")
    offer.add_argument("--since-hours", type=float, default=24, metavar="N")
    offer.add_argument("--audience", choices=(*AUDIENCES, "all"), default="all")
    offer.add_argument("--stage", choices=(*STAGES, "auto"), default="auto")
    offer.add_argument("--style", metavar="FILE", help="house style rules (TOML)")
    offer.add_argument("--thread", metavar="TS", help="post into the thread of this message timestamp")
    offer.add_argument("--post", action="store_true",
                       help="actually post (needs chat:write); without it the messages are only printed")

    check = commands.add_parser("check", help="check any text file against the house style")
    check.add_argument("file", help="text to check, or - for stdin")
    check.add_argument("--style", metavar="FILE", help="house style rules (TOML)")
    check.add_argument("--audience", choices=AUDIENCES, default="customers")
    return parser


def _render_text(draft: Draft, facts: Facts) -> str:
    lines = [f"=== {draft.audience}: {draft.kind} | stage: {draft.stage} ===", "",
             draft.title, "", draft.body, "", "--- review notes ---",
             f"- stage: {facts.stage_source}" if draft.stage == facts.stage
             else f"- stage: set with --stage (the channel suggests {facts.stage})"]
    lines += [f"- {note}" for note in draft.notes]
    lines += [f"- FIX: {violation}" for violation in draft.violations]
    lines.append(FOOTER)
    return "\n".join(lines)


def _draft(args: argparse.Namespace) -> int:
    if slack.is_slack_ref(args.channel):
        messages = slack.load_live_channel(args.channel, args.since_hours)
    else:
        messages = load_channel(args.channel)
    if args.as_of:
        cutoff = parse_time(args.as_of)
        messages = [message for message in messages if message.time <= cutoff]
    if not messages:
        print("incident-comms-drafter: no messages found in the channel", file=sys.stderr)
        return 1
    style = load_style(args.style)
    facts = extract_facts(messages)
    if args.severity:
        facts.severity = args.severity.upper()
    if args.title:
        facts.title = args.title
    audiences = AUDIENCES if args.audience == "all" else (args.audience,)
    drafts = build_drafts(facts, style, audiences, None if args.stage == "auto" else args.stage)
    rewriter = rewriter_from_env(args.reword_cmd, args.reword_url, args.reword_model)
    if rewriter:
        drafts = [reword_draft(d, style, rewriter, tuple(facts.people)) for d in drafts]

    if args.format == "json":
        payload = {"facts": {key: (value.isoformat() if hasattr(value, "isoformat") else value)
                             for key, value in asdict(facts).items()},
                   "drafts": [asdict(draft) for draft in drafts], "sent": False}
        print(json.dumps(payload, indent=2))
    else:
        print("\n\n".join(_render_text(draft, facts) for draft in drafts))
    return 1 if args.strict and any(draft.violations for draft in drafts) else 0


def _offer(args: argparse.Namespace) -> int:
    if not slack.is_slack_ref(args.channel):
        raise InputError("offer needs a live channel: --channel slack:#channel-name")
    fetch = slack.http_fetch(slack._token())
    messages = slack.fetch_messages(fetch, slack.parse_ref(args.channel), args.since_hours)
    if not messages:
        print("incident-comms-drafter: no messages found in the channel", file=sys.stderr)
        return 1
    facts = extract_facts(messages)
    audiences = AUDIENCES if args.audience == "all" else (args.audience,)
    drafts = build_drafts(facts, load_style(args.style), audiences,
                          None if args.stage == "auto" else args.stage)
    texts = [slack.offer_text(d.audience, d.kind, d.stage, d.title, d.body, d.notes, d.violations)
             for d in drafts]
    if not args.post:
        print("\n\n".join(texts))
        print("\nDRY RUN - nothing was posted. Add --post to offer these in the channel.")
        return 0
    channel_id = slack.resolve_channel(fetch, slack.parse_ref(args.channel))
    stamps = slack.offer_drafts(slack.http_post(slack._token()), channel_id, texts, args.thread)
    print(f"posted {len(stamps)} draft message(s) to {args.channel}; nothing was sent to customers")
    return 0


def _check(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text("utf-8")
    _, notes, violations = apply_style(text, load_style(args.style), args.audience)
    for note in notes:
        print(f"would be {note}")
    for violation in violations:
        print(f"FIX: {violation}")
    if not notes and not violations:
        print("no house-style problems found")
    return 1 if notes or violations else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return {"draft": _draft, "offer": _offer, "check": _check}[args.command](args)
    except (InputError, StyleError, RewordError, OSError) as exc:
        print(f"incident-comms-drafter: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
