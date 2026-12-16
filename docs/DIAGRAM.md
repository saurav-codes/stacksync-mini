# The full diagram

One run of the sync, from top to bottom. Every step is real code in `src/stacksync_mini`.

- **Blue**: pull, news coming in
- **Green**: push, news going out
- **Purple**: the call to an app
- **Orange**: something went wrong
- **Grey**: a Postgres table

```mermaid
flowchart TD
    START["Press a button on the page,<br/>or run a demo"] --> SYNC["sync()<br/>pull from every app,<br/>then push to every app"]
    SYNC -->|"1. pull"| READ["Read the bookmark.<br/>Ask: what changed since?"]

    READ --> PULLCALL["connector: the app's API<br/>calls.py: call it safely"]
    PULLCALL <--> PULLSF["Salesforce<br/>(fake)"]
    PULLCALL <--> PULLNS["NetSuite<br/>(fake)"]
    PULLCALL -->|"failed 5 times, or<br/>Salesforce is near<br/>its daily limit"| PULLSTOP["Stop. No push to this app.<br/>The bookmark is safe, so<br/>the next run goes on"]

    PULLCALL --->|"each contact"| KNOWN{"Is it linked<br/>to a row?"}
    KNOWN -->|yes| GONE{"Deleted in<br/>the app?"}
    KNOWN -->|no| LOST{"Does it carry a key<br/>we are waiting for?"}
    LOST -->|"yes: a reply got lost"| LINK["Link it to its row"]
    LINK --> GONE
    LOST -->|no| NEWROW["Add a new row<br/>(skip it if deleted)"]
    GONE -->|yes| MARK["Mark the row<br/>as deleted"]
    GONE -->|no| NEWS{"Different from<br/>last_synced?"}
    NEWS -->|"no news"| SAVE
    NEWS -->|yes| WHO{"For each field:<br/>who changed it?"}
    WHO -->|"only the app"| THEIRS["Take the<br/>app's value"]
    WHO -->|"only Postgres"| OURS["Keep<br/>our value"]
    WHO -->|both| OWNER["The owner wins.<br/>Salesforce: names, email<br/>Postgres: phone"]
    MARK --> SAVE["Save everything in<br/>one transaction"]
    THEIRS --> SAVE
    OURS --> SAVE
    OWNER --> SAVE
    NEWROW --> SAVE

    SAVE --> BOOKMARK[("bookmark<br/>where we stopped")]
    SAVE --> IDMAP[("id_map<br/>which contact is which row,<br/>last_synced, our key")]
    SAVE ---> CONTACTS[("contacts<br/>the customer's table")]
    SAVE -->|"the value<br/>that lost"| CONFLICTS[("conflicts")]
    PERSON["A person edits<br/>a row in Postgres"] --> CONTACTS
    CONTACTS -->|"a trigger writes<br/>one note per app"| CHANGES[("changes<br/>notes: this row changed")]

    IDMAP -->|"what the app<br/>had last time"| WHAT{"What does this<br/>app need?"}
    CHANGES -->|"2. push, only if<br/>the pull finished"| WHAT
    WHAT -->|"it is new"| KEY["Create it.<br/>Save our key first"]
    WHAT -->|"a field is different"| UPDATE["Update only<br/>those fields"]
    WHAT -->|"deleted here"| DELETE["Delete it"]
    WHAT -->|"nothing: this<br/>stops loops"| SAME["Cross off<br/>the note"]

    KEY --> PUSHCALL["connector: the app's API<br/>calls.py: call it safely<br/>Salesforce: up to 200 a call<br/>NetSuite: 1 a call"]
    UPDATE --> PUSHCALL
    DELETE --> PUSHCALL
    PUSHCALL <--> PUSHSF["The same<br/>Salesforce"]
    PUSHCALL <--> PUSHNS["The same<br/>NetSuite"]
    PUSHCALL -->|"failed 5 times, or<br/>Salesforce is near<br/>its daily limit"| PUSHSTOP["Stop. The notes are safe,<br/>so the next run<br/>sends the rest"]

    PUSHCALL --->|"one answer<br/>per contact"| ANSWER{"Did it work?"}
    ANSWER -->|yes| SYNCED["Update id_map.<br/>Cross off the note"]
    ANSWER -->|"contact is locked"| LOCKED["Try it 4 times.<br/>Still locked? Keep the<br/>note for the next run"]
    ANSWER -->|"bad data"| REFUSED["Cross off the note.<br/>Fixing the row<br/>writes a new one"]
    REFUSED --> ISSUES[("issues<br/>what was refused, and why")]

    classDef pull fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef push fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef outside fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef wrong fill:#ffedd5,stroke:#ea580c,color:#111827
    classDef table fill:#e5e7eb,stroke:#4b5563,color:#111827
    classDef start fill:#ffffff,stroke:#111827,color:#111827
    class START,SYNC,PERSON start
    class READ,KNOWN,GONE,LOST,LINK,NEWROW,MARK,NEWS,WHO,THEIRS,OURS,OWNER,SAVE pull
    class WHAT,KEY,UPDATE,DELETE,SAME,ANSWER,SYNCED push
    class PULLCALL,PULLSF,PULLNS,PUSHCALL,PUSHSF,PUSHNS outside
    class PULLSTOP,PUSHSTOP,REFUSED,LOCKED wrong
    class BOOKMARK,IDMAP,CONTACTS,CHANGES,CONFLICTS,ISSUES table
```

"Call it safely" means: if there is no reply, or the app is too busy, wait about 1, 2, 4, then 8 seconds and try again.

The next run pulls our own push back. It is the same as `last_synced`, so there is nothing to do, and the change stops there.
