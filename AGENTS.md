# Notes for coding agents

ok's tests run with ok itself: `ok tests`. Speed checks are in `bench/bench.py`
(see "Speed checks" in the README).

## Tracking work with Cards

ok's open work lives in [Cards](https://todocards.app), in the team's `ok` project.
Use it to see what's next, to claim a card before you start, and to leave
notes for Brian when you stop. This section covers cards 3.4.0; it can be
replaced by the output of `cards agent-guide` once that command ships.

### Before the first command

`.envrc` sets `CARDS_PROJECT=ok` for anyone using direnv. Your shell may not
load it, so set it yourself, and turn on JSON for every command:

    export CARDS_PROJECT=ok CARDS_JSON=1

Then check where cards will write:

    cards config

It must show `"backend": "web"` and `"project": "ok"`. If it shows
`"backend": "local"`, `CARDS_URL`, `CARDS_TEAM` or `CARDS_API_KEY` isn't set:
stop and ask, rather than adding cards to a local file nobody else sees.
Never put an API key in this repo or in a command you commit.

### Everyday commands

    cards                         # open cards on the Sooner list
    cards list -s all --all       # everything, done and Later included
    cards search parallel         # find cards by words in summary or details
    cards details 42              # a card's details and comments
    cards start 42                # claim it: state "in prog"
    cards update 42 -o me         # make yourself (the API key's user) the owner
    cards comment 42 opened PR 23 # progress notes, shown on the card's page
    cards park 42                 # stuck or waiting: park it and comment why
    cards finish 42               # done (after the PR merges)
    cards add fix the thing --details-text "What, why, and how to check it."
    cards add someday idea --later   # goes on the Later list

Commands that act on one card (`start`, `finish`, `comment`, ...) take its
number and work whatever project it's in. `add` and `list` use
`CARDS_PROJECT`, or `-p ok`.

### Reading results

- Commands that change a card print `{"card": {...}}` with the card as it is
  afterward; `cards add ... | jq .card.id` gives the new card's number.
- `list` and `search` print `{"project": ..., "cards": [...], "later_count": ...}`.
- Every failure exits non-zero, with `{"error": {"code": ..., "message": ...}}`
  on stderr: 1 `error`, 2 `usage`, 3 `card_not_found`, 4 `not_allowed`,
  5 `unreachable`, 6 `owner_not_found` (the error lists `suggestions`).
- cards never prompts when it isn't at a terminal. `delete` needs `-y`;
  don't delete cards, park or finish them instead.

### Habits

- Claim before you work: `cards start N`, so two agents don't take the same card.
- One card per piece of work a PR can finish. Put the branch or PR in a comment.
- When you stop on something only Brian can decide, `cards park N` and
  `cards comment N` with the question.
- Agents share Brian's API key for now, so comments show under his name.
  Start each comment with `agent:` so they can be told apart.
