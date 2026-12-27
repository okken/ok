# Notes for coding agents

ok's tests run with ok itself: `ok tests`. Speed checks are in `bench/bench.py`
(see "Speed checks" in the README).

## Cards setup for ok

ok's open work lives in [Cards](https://todocards.app), in the team's `ok` project.
You work there as the agent member **Claude**, with its own API key, so your
cards and comments show under your name. Brian is the developer you hand cards to.

cards is in ok's `dev` dependency group: `uv pip install -e . --group dev`
(3.5.0 or later; `cards --version` to check).

cards needs the project's settings, which include the agent's key from the
gitignored `.envrc.local`. In Claude Code they're already loaded: a startup hook
in `.claude/settings.json` loads `.envrc` before every command. Other agents
whose commands each start a fresh shell load it in the same command as cards,
every time:

    . ./.envrc && cards list --json

Check where cards will write:

    cards config --json

It must show `"backend": "web"` and `"project": "ok"`. If it shows
`"backend": "local"`, or if `.envrc.local` is missing so you'd be using Brian's
key, stop and ask rather than going on. Never put an API key in this repo, in a
command you commit, or in chat.

`add` and `list` use `CARDS_PROJECT`, or `-p ok`. Commands that act on one card
take its number and work whatever project it's in. Don't delete cards; park or
finish them instead.

<!-- cards agent-guide: start -->
## Tracking work with Cards

This project's tasks are in [Cards](https://github.com/okken/cards), a to-do list shared
between you and the developer. They read it in the web app or on their phone; you use the
`cards` command.

### Rules

- Always add `--json`, or set `CARDS_JSON=1`. Results are JSON on stdout. Errors are JSON
  on stderr, `{"error": {"code": ..., "message": ...}}`, and the exit code says what failed.
- Never wait for input. Without a terminal, cards doesn't prompt: `delete` needs `-y`, and
  details go in with `--details-text`, `--details-file` (`-` for stdin), `details N --set`
  or `details N --append`. Don't use `-d` or `--edit`, which open an editor.
- Card numbers are in `.card.id`. Commands that change a card print the card as it is
  afterward, so you never need to guess a number.

### At the start of a session

1. See what is waiting on you: `cards waiting -o Claude --json`.
   These are cards handed to you. The developer's answer is the handoff note, in
   `.handoff.note` of each card.
2. Read a card before acting on it: `cards details N --json`.
3. Take a card back by starting it: `cards start N --json`. That clears its "waiting" mark.
4. Then look at the rest of the open work: `cards list --json`.

### While you work

| To | Run |
|----|-----|
| Add a card | `cards add SUMMARY --details-text "..." --json` (then read `.card.id`) |
| Start, park or finish one | `cards start N --json`, `cards park N --json`, `cards finish N --json` |
| Add notes to a card | `cards details N --append "..." --json` |
| Comment (web app only) | `cards comment N "..." --json` |
| Find a card | `cards search WORDS --json` |
| Change summary, owner or priority | `cards update N -s "..." -o OWNER -P high --json` |

Start a card before you work on it, and finish it when the work is done and checked.

### When you need the developer, hand off; don't stop silently

If you need a decision, an answer, access, or a review, hand the card to the developer with
a note, then go on with other work or end the session:

    cards handoff N --to Brian -m "Which auth provider, A or B? Details in PR 41." --json

Write the note so it can be answered without your context: what you need, the choices,
and where to look. Use `--todo` instead of the default (parked) when the card is ready for
them to pick up, such as a review.

Never end a session with a card left in progress and no word about it. Finish it, or hand
it off with a note saying where you stopped.

If `cards handoff` isn't there (cards older than 3.5.0), park the card instead and leave
the note with `cards comment N "..."` (web app) or `cards details N --append "..."` (local).
Without `cards waiting` either, start a session with `cards list -o Claude --json` instead.

### Exit codes

0 worked, 1 other error, 2 bad options, 3 no such card, 4 API key or team not accepted,
5 web app unreachable, 6 owner didn't match one team member. On 6 the error lists
`suggestions`; use one of them, don't guess.
<!-- cards agent-guide: end -->
