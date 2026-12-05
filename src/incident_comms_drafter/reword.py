"""Optional rewording of a draft by a language model, behind the same house-style checks.

The model is never trusted. Its output replaces the template wording only if it keeps
every number and time from the original, keeps the sign-off, and introduces no new
house-style violation. Otherwise the template draft is kept and a note says why.

Two ways to supply a model, neither tied to a vendor:

* a command that reads a prompt on stdin and writes the reworded text on stdout;
* an OpenAI-compatible ``/chat/completions`` HTTP endpoint (many hosted and local servers).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import urllib.error
import urllib.request
from dataclasses import replace
from typing import Callable

from .drafts import Draft
from .style import Style, apply_style

# Audiences whose wording is reworded. The support brief is a fixed checklist that embeds
# the customer wording, so it is left as the template wrote it.
REWORDED_AUDIENCES = ("customers", "executives")

Rewriter = Callable[[str], str]  # prompt in, reworded text out

_FIGURE = re.compile(r"\d+(?::\d+)*")

_INSTRUCTIONS = (
    "Reword the incident message below so it reads naturally. Rules: keep every fact, "
    "number, time and name exactly as written; do not add facts, causes, promises or "
    "apologies that are not already there; keep the same line breaks and field labels; "
    "write for the audience named. Reply with the reworded message only.\n"
    "Audience: {audience}\n---\n{text}\n---"
)


class RewordError(RuntimeError):
    """The model could not be reached or gave no usable answer."""


def build_prompt(audience: str, text: str) -> str:
    return _INSTRUCTIONS.format(audience=audience, text=text)


def command_rewriter(command: str, timeout: float = 60) -> Rewriter:
    """Run `command` (split like a shell would, but without a shell) for each prompt."""
    argv = shlex.split(command)
    if not argv:
        raise RewordError("the reword command is empty")

    def rewrite(prompt: str) -> str:
        try:
            done = subprocess.run(argv, input=prompt, capture_output=True, text=True,
                                  timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RewordError(f"reword command failed: {exc}") from None
        if done.returncode != 0:
            raise RewordError(f"reword command exited {done.returncode}: {done.stderr.strip()[:200]}")
        return done.stdout.strip()

    return rewrite


def http_rewriter(base_url: str, model: str, api_key: str | None = None, timeout: float = 60,
                  opener: Callable[..., object] = urllib.request.urlopen) -> Rewriter:
    """Call an OpenAI-compatible chat completions endpoint at `base_url` (ending in /v1)."""
    url = base_url.rstrip("/") + "/chat/completions"

    def rewrite(prompt: str) -> str:
        body = json.dumps({"model": model, "temperature": 0,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(url, body, headers, method="POST")
        try:
            with opener(request, timeout=timeout) as response:  # type: ignore[call-arg]
                payload = json.loads(response.read().decode("utf-8"))  # type: ignore[attr-defined]
            return str(payload["choices"][0]["message"]["content"]).strip()
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise RewordError(f"reword request to {url} failed: {exc}") from None

    return rewrite


def rewriter_from_env(command: str | None, url: str | None, model: str | None) -> Rewriter | None:
    """Build a rewriter from CLI options; the key for an HTTP endpoint comes from REWORD_API_KEY."""
    if command and url:
        raise RewordError("use either --reword-cmd or --reword-url, not both")
    if command:
        return command_rewriter(command)
    if url:
        if not model:
            raise RewordError("--reword-url needs --reword-model")
        return http_rewriter(url, model, os.environ.get("REWORD_API_KEY"))
    return None


def _figures(text: str) -> list[str]:
    return sorted(_FIGURE.findall(text))


def reword_draft(draft: Draft, style: Style, rewriter: Rewriter,
                 people: tuple[str, ...] = ()) -> Draft:
    """Return the draft reworded if the result passes every check, else the draft unchanged."""
    if draft.audience not in REWORDED_AUDIENCES:
        return draft

    def keep(reason: str) -> Draft:
        return replace(draft, notes=draft.notes + [f"rewording not used: {reason}"])

    try:
        candidate = rewriter(build_prompt(draft.audience, draft.body))
    except RewordError as exc:
        return keep(str(exc))
    if not candidate:
        return keep("the model returned nothing")
    if _figures(candidate) != _figures(draft.body):
        return keep("it changed a number or time")
    if style.sign_off and style.sign_off not in candidate:
        return keep("it dropped the sign-off")
    text, style_notes, violations = apply_style(candidate, style, draft.audience, people)
    introduced = [v for v in violations if v not in draft.violations]
    if introduced:
        return keep("it broke the house style: " + "; ".join(introduced))
    return replace(draft, body=text, violations=violations,
                   notes=draft.notes + style_notes + ["body reworded by a language model; "
                                                      "read it against the facts before sending"])
