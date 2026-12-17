# stacksync-mini

Change a contact in one place, and it changes in all three.

```mermaid
flowchart LR
    SF["Salesforce<br/>(fake)"] <--> PG[("Postgres<br/>(real)")] <--> NS["NetSuite<br/>(fake)"]
```

## Run it

```
createdb stacksync_mini             # once
uv run demos/walkthrough.py         # one sync, step by step: press Enter to see each step
uv run demos/live_demo.py           # a page with buttons: watch the sync work, and break it
uv run demos/step4_three_places.py  # all three in sync
uv run demos/step5_problems.py      # break it in 8 ways, watch it recover
```

## 1. How one change travels

```mermaid
flowchart LR
    A["Phone changes<br/>in NetSuite"] -->|pull| B[("Saved in<br/>Postgres")]
    B -->|Postgres writes it down| C["Note:<br/>row 7 changed"]
    C -->|push| D["Phone changes<br/>in Salesforce"]
```

**Pull** brings news in. **Push** sends news out. Pull always goes first.

## 2. Pull: what is new?

```mermaid
flowchart LR
    A["Bookmark:<br/>where we stopped"] --> B["Ask the app:<br/>what changed since?"]
    B --> C["Save the contacts"]
    C --> D["Move the bookmark"]
    D -->|next time| A
```

The contacts and the bookmark are saved together. After a crash, we start again from the bookmark.

## 3. Push: what do we send?

```mermaid
flowchart LR
    N["Note: row 7 changed"] --> G{"Deleted in<br/>Postgres?"}
    G -->|yes| H1{"Does the app<br/>have it?"}
    G -->|no| H2{"Does the app<br/>have it?"}
    H1 -->|yes| DEL["Delete it"]
    H1 -->|no| X["Send nothing"]
    H2 -->|no| CRE["Create it"]
    H2 -->|yes| S{"Different from<br/>last time?"}
    S -->|yes| UPD["Update it"]
    S -->|no| X
```

"Different from last time?" also stops a change from going round in circles.

## 4. Both sides changed it. Who wins?

```mermaid
flowchart TD
    A{"Who changed<br/>this field?"} -->|only the app| B["Take the app's value"]
    A -->|only Postgres| C["Keep our value"]
    A -->|both| D["The owner wins"]
    D --> E["The other value is<br/>saved in conflicts"]
```

Salesforce owns the name and email. Postgres owns the phone.

## 5. When a call goes wrong

```mermaid
flowchart TD
    S["Send to the app"] --> R{"What came back?"}
    R -->|it worked| OK["Cross off the note"]
    R -->|no reply, or too busy| W["Wait, then try again"]
    W --> S
    W -->|still failing| L["Stop. Keep the note<br/>for the next run"]
    R -->|bad data| I["Put it in issues<br/>for a person to fix"]
    R -->|near the daily limit| P["Rest for an hour"]
    P --> L
```

Sending twice is safe: each new contact carries our own key, so the app finds it instead of making a copy.

## The code

```mermaid
flowchart LR
    E["engine.py<br/>the rules"] --> D["database.py<br/>the tables"]
    E --> S["connectors/salesforce.py"]
    E --> N["connectors/netsuite.py"]
    S --> C["calls.py<br/>wait and try again"]
    N --> C
    C --> FS["fakes/salesforce.py"]
    C --> FN["fakes/netsuite.py"]
```

It all lives in `src/stacksync_mini`. A new app needs a new connector with the same five parts, listed in `connectors/__init__.py`. The rules stay the same.

## What it is not

A small version, built in one day with AI help. It has never run on a real Salesforce or NetSuite account. It handles one company and four fields, and it has no timer.

- **[WALKTHROUGH.md](docs/WALKTHROUGH.md)**: the step by step demo, and what each step shows
- **[DIAGRAM.md](docs/DIAGRAM.md)**: everything above in one full diagram
- **[QUESTIONS.md](docs/QUESTIONS.md)**: what is missing, why, and how I would build it
- **[NOTES.md](docs/NOTES.md)**: every detail, with links to the official docs
