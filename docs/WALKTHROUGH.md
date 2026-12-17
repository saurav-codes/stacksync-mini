# The walkthrough: one sync, step by step

```
uv run demos/walkthrough.py
```

Press Enter to go to the next step. After each step it prints the three places and our tables, and
marks in yellow what that step changed. Each API call is printed the moment it is made. It is the
real engine: `engine.pull()` and `engine.push()`, called one at a time in the order `sync()` calls them.

## Before you start

Postgres must be running, with the database made once:

```
createdb stacksync_mini
```

Make the terminal wide (about 150 columns) and the font big, so the tables fit on a shared screen.

## The 10 steps

```mermaid
flowchart LR
    A["1-2. Edit in<br/>Salesforce"] --> B["3. Pull from<br/>Salesforce"]
    B --> C["4. Pull from<br/>NetSuite"]
    C --> D["5. Push to Salesforce:<br/>echo check, no call"]
    D --> E["6. Push to NetSuite:<br/>only the email"]
    E --> F["7. Next pull:<br/>our own write comes back"]
    F --> G["8-10. Both sides edit<br/>one phone: the owner wins"]
```

| Step | What happens | What to point at |
| --- | --- | --- |
| 1 | Everyone has the same two contacts | `id_map` and `last_synced` |
| 2 | A rep changes Ada's email in Salesforce | Only Salesforce is yellow |
| 3 | Pull from Salesforce | The query "after last_read", Postgres turns yellow, two notes appear, last_read moves on |
| 4 | Pull from NetSuite | Nothing new. We pull every app before we push |
| 5 | Push to Salesforce | No API call. The note is crossed off: Salesforce already has it |
| 6 | Push to NetSuite | One PATCH with only the email. `last_synced` for NetSuite moves |
| 7 | Next round | NetSuite returns the contact we wrote. It equals `last_synced`, so "unchanged" |
| 8 | Bob's phone changes in Salesforce and in Postgres | Two different phones |
| 9 | Pull from both apps | Postgres keeps its phone. The lost phone is in `conflicts` |
| 10 | Push to both apps | The winning phone goes to both apps. All three agree |

## What to say, in five lines

1. "Postgres sits in the middle. For every app we save the last contact we read, so a pull asks only for what changed since then."
2. "A pull saves the contacts and `last_read` in one transaction, so a crash never skips or repeats a change."
3. "The Postgres trigger writes a note for each app. A push reads the notes and uses id_map to find the contact in that app."
4. "last_synced is what the app had last time. It tells us who changed what, and it stops our own writes from going round in circles."
5. "When both sides change one field, the owner the customer chose wins, and the losing value is kept in conflicts."
