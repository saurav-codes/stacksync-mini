# How it works, in pictures

Five small pictures, from the big picture down to the code. Every arrow is real code in `src/stacksync_mini` or `demos/hands_on.py`. Salesforce and NetSuite are fakes that copy the official APIs. It has never run on a real Salesforce or NetSuite account.

Colors stay the same in every flowchart:

- **Blue**: Salesforce (fake)
- **Orange**: NetSuite (fake)
- **Dark blue**: Postgres (real), the customer's own table
- **Grey**: our own tables, also in Postgres
- **Green**: the worker that runs the sync
- **Red**: something went wrong

## 1. The big picture

Look at the middle: one worker keeps checking both apps. It reads what changed in an app and saves it in Postgres (pull), then reads the notes Postgres wrote and sends what changed (push). The web page only shows what the worker recorded.

```mermaid
flowchart LR
    SF["Salesforce<br/>(fake)"]
    NS["NetSuite<br/>(fake)"]
    W["The worker<br/>one round every 1 or 5 seconds"]
    SF -->|"pull: contacts changed<br/>after last_read"| W
    NS -->|"pull: contacts changed<br/>after last_read"| W
    W -->|"push: only the<br/>changed fields"| SF
    W -->|"push: only the<br/>changed fields"| NS

    subgraph PG["Postgres (real)"]
        C[("contacts<br/>the customer's table")]
        CH[("changes<br/>notes: row 7 changed")]
        OURS[("id_map with last_synced<br/>last_read<br/>conflicts, issues")]
        C -->|"a trigger writes<br/>one note per app"| CH
    end

    W -->|"save contacts"| C
    W <-->|"read and save"| OURS
    CH -->|"notes to send"| W
    W -->|"what each round did"| PAGE["The web page<br/>shows only what<br/>was recorded"]

    classDef sf fill:#dbeefc,stroke:#0176d3,color:#0b1f33
    classDef ns fill:#fde9d9,stroke:#e0720b,color:#3a1d04
    classDef pg fill:#dbe4f0,stroke:#336791,color:#0f1e33
    classDef ours fill:#e5e7eb,stroke:#4b5563,color:#111827
    classDef worker fill:#dcfce7,stroke:#16a34a,color:#052e16
    classDef page fill:#ffffff,stroke:#111827,color:#111827
    class SF sf
    class NS ns
    class C pg
    class CH,OURS ours
    class W worker
    class PAGE page
```

Our own tables, in plain words:

| Table | What it holds |
| --- | --- |
| `contacts` | The customer's own table. People and their apps edit it directly. |
| `changes` | Notes: "this row changed". A trigger writes one for each app, after every edit, no matter who made it. |
| `id_map` | Which contact in which app is which row, and `last_synced`: the values that app had the last time we read it or wrote to it. |
| `last_read` | The last contact we read in each app, so the next pull goes on from there. |
| `conflicts` | The value that lost when both sides changed the same field. |
| `issues` | Contacts an app refused, and why. They wait for a person. |

## 2. One change, start to finish

A person changes Ada's phone in Salesforce. Follow it down: the next round pulls it, Postgres writes a note for each app, the push sends only the phone to NetSuite, and the round after that finds nothing new.

```mermaid
sequenceDiagram
    actor P as A person
    participant SF as Salesforce (fake)
    participant W as The worker
    participant PG as Postgres
    participant NS as NetSuite (fake)

    P->>SF: change Ada's phone
    Note over W: next round, up to 1 second later
    W->>PG: what is last_read for Salesforce?
    W->>SF: contacts changed after last_read
    SF-->>W: Ada, new phone
    W->>PG: one transaction: save Ada in contacts,<br/>last_synced for Salesforce, last_read
    PG->>PG: trigger writes 2 notes:<br/>row 1 changed, for Salesforce and for NetSuite
    W->>PG: read the notes for Salesforce
    Note over W: Salesforce already has<br/>this phone (same as its<br/>last_synced): send nothing
    W->>PG: cross off the Salesforce note
    W->>PG: read the notes for NetSuite
    W->>NS: update row 1: phone only
    NS-->>W: done
    W->>PG: save last_synced for NetSuite, cross off the note
    Note over W: next round
    W->>NS: contacts changed after last_read
    NS-->>W: Ada, the phone we just sent
    Note over W: same as last_synced:<br/>our own push coming back.<br/>Nothing to do, it stops here
```

Why there is no ping-pong: before sending, push compares the row with `last_synced` for that app, and after sending, it saves what it sent as `last_synced`. When pull reads our own push back, it matches `last_synced`, so pull changes nothing in `contacts`, the trigger writes no note, and there is nothing left to push.

## 3. Inside one round

`sync()` pulls from every app first, then pushes only to the apps whose pull caught up. If a pull stopped early, we have not read all the news, and a push could write over it. At the end, `was_quiet()` sets the pace: a quiet round read no changed contact, sent nothing, and every pull and push caught up. A person editing a cell on the page brings the next round within 1 second.

```mermaid
flowchart LR
    START["Round starts"] --> PULL["Pull from Salesforce,<br/>then from NetSuite"]
    PULL --> OK{"Did this app's<br/>pull catch up?"}
    OK -->|yes| PUSH["Push to that app"]
    OK -->|"no: stopped early"| SKIP["No push to that<br/>app this round"]
    PUSH --> QUIET{"Quiet round?"}
    SKIP --> QUIET
    QUIET -->|"no news, 3 rounds in a row"| SLOW["Wait 5 seconds"]
    QUIET -->|"there was news,<br/>or fewer than 3 quiet"| FAST["Wait 1 second"]
    FAST --> START
    SLOW --> START

    classDef worker fill:#dcfce7,stroke:#16a34a,color:#052e16
    classDef wrong fill:#fee2e2,stroke:#dc2626,color:#450a0a
    class START,PULL,OK,PUSH,QUIET,FAST,SLOW worker
    class SKIP wrong
```

How the page gets its pictures: one worker thread owns everything. It runs the rounds by itself, and does each web request between two rounds. An edit on the page changes only that one place (Salesforce, NetSuite or Postgres) and does no sync. The worker finds it on its next check. The page asks `GET /rounds` again and again, and plays back the steps each round recorded: the real API calls, what `pull()` and `push()` returned, and the tables after each step. A quiet round keeps its numbers but not its steps.

## 4. When two sides disagree, or something goes wrong

### Who wins

This happens during pull, for each field, by comparing three values: the app's value now (`theirs`), our value now (`ours`) and `last_synced`. Only when both changed the same field does the owner win, and the losing value goes to `conflicts`, so nothing disappears silently.

```mermaid
flowchart TD
    A{"Who changed<br/>this field since<br/>last_synced?"} -->|"only the app,<br/>or both agree"| T["Take the app's value"]
    A -->|"only Postgres"| O["Keep our value.<br/>The next push sends it"]
    A -->|"both, differently"| OWN{"Does this app<br/>own the field?"}
    OWN -->|yes| T2["The app's value wins"]
    OWN -->|no| O2["Our value wins"]
    T2 -->|"the value that lost"| CF[("conflicts")]
    O2 -->|"the value that lost"| CF

    classDef ours fill:#e5e7eb,stroke:#4b5563,color:#111827
    class CF ours
```

The owners are written in `OWNER` at the top of `engine.py`: Salesforce owns `first_name`, `last_name` and `email`, Postgres owns `phone`. NetSuite owns no field, so when NetSuite and Postgres both change a field, Postgres wins.

### What can go wrong with a call

Each push gets one answer per contact. A refused contact goes to `issues` and waits for a person. A call that gets no reply, or hears "too busy", is tried again by `calls.py`. When it still fails, the run stops and keeps the notes, so the next round sends the rest.

```mermaid
flowchart TD
    S["Send to the app"] --> R{"What came back?"}
    R -->|"done"| OK["Save last_synced,<br/>cross off the note"]
    R -->|"no reply, or 429 / 503"| WAIT["Wait about 1, 2, 4, 8 seconds,<br/>then send it again.<br/>5 tries in all"]
    WAIT --> S
    WAIT -->|"still failing"| STOP["Stop this run. Keep the notes.<br/>The next round sends the rest"]
    R -->|"Salesforce: this contact<br/>is locked right now"| LOCK["Try that contact again,<br/>4 times in all"]
    LOCK -->|"still locked"| KEEP["Keep its note<br/>for the next round"]
    R -->|"refused: bad data"| ISS["Cross off the note.<br/>Write it in issues"]
    ISS --> FIX["A person fixes the row.<br/>The trigger writes a new note,<br/>and the next push tries again"]
    R -->|"Salesforce: 90% of today's<br/>calls used"| REST["Rest for an hour"]
    REST --> STOP

    classDef wrong fill:#fee2e2,stroke:#dc2626,color:#450a0a
    classDef ours fill:#e5e7eb,stroke:#4b5563,color:#111827
    class STOP,KEEP,REST wrong
    class ISS ours
```

The same "wait and try again, then stop" happens on pull. A stopped pull keeps the pages it already saved, because each page is saved with `last_read` in one transaction. The next pull goes on from the last contact we read.

### When the reply to a create is lost

We send a new contact, the app makes it, and the reply never arrives. Sending it again must not make a copy. So we write the create key in `id_map` before we send, and the app finds the contact by that key.

```mermaid
sequenceDiagram
    participant W as The worker
    participant PG as Postgres
    participant SF as Salesforce (fake)

    W->>PG: save in id_map: row 9, create key k-123, no app id yet
    W->>SF: create or update the contact with key k-123
    SF--xW: the reply is lost
    W->>SF: same call again, same key k-123
    SF-->>W: done: found the one with k-123, no copy made
    W->>PG: save the app id and last_synced
    Note over W,SF: If every try fails, the note stays.<br/>The next push sends k-123 again. Or the next pull<br/>sees a contact with k-123 and links it to row 9
```

NetSuite works the same way, with `PUT .../contact/eid:k-123`. Salesforce uses `External_Id__c`.

## 5. Where each part lives

The engine holds the rules and never names a real app's API. Each connector knows one app. `calls.py` waits and tries again for both.

```mermaid
flowchart LR
    HO["demos/hands_on.py<br/>and recording.py<br/>the worker and the page"] --> T["timer.py<br/>1 or 5 seconds"]
    HO --> E["engine.py<br/>pull, push, who wins"]
    T --> E
    E --> D["database.py<br/>tables and trigger"]
    E --> K["contact.py<br/>shapes passed around"]
    E --> S["connectors/salesforce.py"]
    E --> N["connectors/netsuite.py"]
    S --> C["calls.py<br/>wait and try again"]
    N --> C
    C --> FS["fakes/salesforce.py"]
    C --> FN["fakes/netsuite.py"]

    classDef sf fill:#dbeefc,stroke:#0176d3,color:#0b1f33
    classDef ns fill:#fde9d9,stroke:#e0720b,color:#3a1d04
    classDef pg fill:#dbe4f0,stroke:#336791,color:#0f1e33
    classDef worker fill:#dcfce7,stroke:#16a34a,color:#052e16
    class S,FS sf
    class N,FN ns
    class D pg
    class HO,T worker
```

All of it is in `src/stacksync_mini`, except the demo. To add an app, write one connector with the parts listed in `connectors/__init__.py`. The engine does not change.
