# Start over instead of trimming the pytest fork

## Status
Trying it out (prototype).

## Decision
Replace the trimmed pytest 8.3.2 fork with a new, small runner written from
scratch. It installs as `ok` (never as `pytest`) and is not pytest-compatible,
though it borrows familiar ideas: plain `assert`, fixtures, `conftest.py`,
`parametrize`, `-k`, `-x`, `-v`, `-s`.

ADRs 001 and 002 stay as history; their goal (a smaller pytest for people new
to testing) still holds.

## Context
Trimming pytest kept its architecture: full collection before anything runs,
a large hook system, and parallelism only via a plugin. The things ok wants
are architectural:

* start the first test as soon as possible: no collection phase, a queue that
  discovery fills while tests already run
* built-in parallel workers
* parametrization decided at run time
* hooks only in a few chosen places
* Rust where it speeds things up

These are easier to build fresh than to retrofit.

## Options Considered
1. Keep trimming the fork. Pro: everything works today. Con: the core design
   (collect, then run) is the thing we want to change.
2. Start over (chosen). Pro: the design follows the goals. Con: features must be
   rebuilt one at a time, and bugs pytest fixed long ago will come back.

## Consequences
* Small codebase, easy to read.
* Users of the old `ok` 0.1.x (a pytest fork) will find a different tool.
* Each pytest feature now needs a conscious "do we want this?" decision.
