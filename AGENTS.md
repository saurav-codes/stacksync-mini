# stacksync-mini

A small two-way sync between Salesforce, NetSuite and Postgres. It is a demo to walk people through, so the code must be easy to read out loud. Start with `README.md`. Details and sources are in `docs/NOTES.md`, and what is missing is in `docs/QUESTIONS.md`.

## Where things go

| Place | What it holds |
| --- | --- |
| `src/stacksync_mini/engine.py` | The rules: pull, push, who wins. It never names a real app's API. |
| `src/stacksync_mini/connectors/` | One file per app. Everything about that app's API, and nothing else. |
| `src/stacksync_mini/contact.py` | The shapes the engine and connectors pass to each other. |
| `src/stacksync_mini/calls.py` | Waiting and trying again. |
| `src/stacksync_mini/timer.py` | How long to wait before the next round. |
| `src/stacksync_mini/database.py` | The Postgres tables. |
| `src/stacksync_mini/fakes/` | Stand-ins for the real APIs. Copy the official docs, and say where the docs are unclear. |
| `demos/` | Scripts and the web page. No sync rules here. |

To add an app, write one connector with the parts in `connectors/__init__.py`. If the engine has to change, the design is wrong.

## How the code should read

- Plain English names a 12-year-old can follow: `theirs`, `ours`, `last_synced`, `_cross_off`. No short forms and no jargon.
- One function does one thing, and its name says what. Public functions come first, then helpers in the order they are called.
- Pass small dataclasses between modules, not dicts with secret keys. Every file is fully typed, the demos and fakes too. VS Code should show no errors.
- A comment says why, never what. If a comment explains what, rename something instead.
- Fix the cause. No fallbacks, no code for later, no old names kept alive. When something goes, every trace goes.
- A fixed constant at the top of the file beats a setting.
- No em-dashes anywhere.

## Never break these

- Save contacts and the bookmark in one transaction.
- Every write must be safe to send twice. Save the create key before sending a new contact.
- Push only to an app whose pull caught up.
- A value that loses goes to `conflicts`. A contact an app refuses goes to `issues`. Nothing disappears silently.
- The web page shows only what the backend recorded. It never makes up a step, number or result.
- Never say it ran on a real Salesforce or NetSuite account. It has not.

## Before you say done

```bash
uv run ruff format . && uv run ruff check . && uv run mypy && uv run pyright
for demo in demos/step*.py; do uv run "$demo" > /dev/null || echo "FAILED $demo"; done
```

For a change to the page, press every button in Chromium and WebKit, on a laptop and a phone size, in light and dark. The demos empty the `stacksync_mini` database, so don't run two at once.

Commit straight to `main` with Conventional Commits.
