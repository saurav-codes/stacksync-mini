# stacksync-mini

A small, readable version of what Stacksync does: two-way sync between Salesforce, NetSuite and a Postgres database. Built step by step.

- **Step 1:** `fake_salesforce.py`, a local stand-in for the Salesforce REST API.
- **Step 2:** `sync_engine.py`, `pull()`: Salesforce -> database.
- **Step 3:** `sync_engine.py`, `push()`: database -> Salesforce, which never sends a change back to where it came from, settles conflicts, retries, and lists issues.
- **Step 4:** `netsuite_connector.py` and `fake_netsuite.py`: a second app. The engine is the same for both.
- **Step 5:** `step5_problems.py`: breaks the sync in 8 ways and shows it recover.

```
  Salesforce  <---->  Postgres  <---->  NetSuite
    (fake)             (real)            (fake)

  salesforce_connector.py --+
                            +--> sync_engine.py (the rules) --> Postgres
  netsuite_connector.py ----+
            |
            +--> calls.py (waits and tries again) --> the app
```

There is no real Salesforce or NetSuite account here. The fakes copy the response shapes, error codes and limits from the official API docs (links below), so the sync has to deal with the same problems it would face for real.

```
createdb stacksync_mini      # once; needs a local Postgres
uv run step1_try_it.py
uv run step2_try_it.py
uv run step3_try_it.py
uv run step4_try_it.py       # all three in sync
uv run step5_problems.py     # breaks the sync in 8 ways on purpose
psql stacksync_mini          # look at the tables the last demo left behind
```

Our side is a real Postgres database. Only the two apps are fake, and each keeps its own contacts in a small in-memory SQLite table, so the three places share nothing.

## Hard questions: what is not built, why, and how I would build it

This is a small version, made to show the hard parts of a sync. It has never run against a real Salesforce or NetSuite account, and it has no real users. The "how" answers below are plans, not things I have tested.

**1. What if there are 10 million contacts?**
- **Today:** tested with 100,000 on a laptop. The first pull took about 12 seconds and 50 calls. After that, one change costs one call, because we read only what changed. The fake has no network delay, so a real run would be slower.
- **Why not more:** the hard part here is getting each change right. Size changes how we move the data, not those rules.
- **How I would build it:** use Salesforce's Bulk API for the first big copy. Read the waiting changes in pages, because push now loads them all into memory at once.

**2. How fast is it? Can it be faster?**
- **Today:** it syncs when a script calls it. There is no timer yet.
- **Why not:** a timer is easy to add, and running by hand lets me show one step at a time.
- **How I would build it:** check often when data is changing and less often when it is quiet. [Stacksync's docs](https://docs.stacksync.com/connectors/salesforce/two-way-sync) describe the same idea. Each check costs at least one API call, so faster also means more calls.

**3. What if the customer adds a new field?**
- **Today:** we copy four fixed fields. A new field is ignored. If one of our four is removed, the sync stops with an error.
- **Why not:** guessing can put the wrong data in the wrong place.
- **How I would build it:** keep the field list in a table for each customer. Ask the app which fields it has, show new ones to the customer, and let them choose. If a field we use is gone, pause that sync and say why.

**4. How would you run this for 1,000 companies?**
- **Today:** one company, one worker.
- **Why not:** it needs a job queue and safe storage for each customer's login, which would hide the sync rules I want to show.
- **How I would build it:** give each company its own bookmark, notes and call limit. Put the syncs in a queue with many workers, but run only one worker per company and app at a time. One slow company then can't block the others.

**5. How do you know a sync is stuck?**
- **Today:** every run says what it did and why it stopped. `SELECT app, count(DISTINCT db_id) FROM changes GROUP BY app` shows how many rows are waiting, and `issues` shows what was refused.
- **Why not more:** there is no server running all day, so there is nothing to send an alert.
- **How I would build it:** save the time on each note. Alert when the oldest one is too old, when the bookmark stops moving while the app has changes, or when issues jump.

**6. How do you do the first big copy without blocking live changes?**
- **Today:** the first copy and later changes use the same code. If it stops, it goes on from the last saved page, but new changes wait until it is done.
- **Why not:** one path is easier to trust, and it is fast enough at this size.
- **How I would build it:** save the time first, then do the big copy on one path and live changes on another. The big copy must never write over a row that a live change has already updated.

**7. What if both apps already have the same person?**
- **Today:** we make two rows. We do not match people.
- **Why not:** two people can share a name, and even an email. Joining the wrong two is worse than having two rows.
- **How I would build it:** before the first sync, suggest pairs by email and let a person approve them.

**8. Can it lose an edit?**
- **Today:** yes, in two rare cases. First, Salesforce changes a field after our pull, and we push the same field. Second, we send an edit, every reply is lost, and the app edits that field again. The next pull then thinks our own first edit came from a sales rep. In the second case the lost value is saved in `conflicts`.
- **Why not fixed:** no single save can cover two systems, so a small gap always stays.
- **How I would make it smaller:** read the records again right before writing. We already write down what we are about to create before we send it. I would do the same for edits.

**9. Does stopping at 90% really keep calls for the other tools?**
- **Today:** mostly. Near the limit we stop, and then make one call an hour to see if there is room again.
- **How I would build it:** slow down step by step before the limit, and let each customer choose how big our share is.

**10. Can someone trick it with our label?** We put a key like `db-7` on contacts we create.
- **Today:** a key counts only while we wait for the reply about that row. Someone who can edit that field and guesses the next number could get their contact joined to our row, or make the sync stop with an error.
- **How I would build it:** let only the sync's own user edit that field, and use a long random key instead of the row number.

**11. Can two copies of the sync run at once?**
- **Today:** no. Run together, they can make duplicates or save an old value.
- **How I would build it:** take one lock in Postgres for each company, so a second copy waits its turn.

**12. Who wrote this?** I built it on 16 December 2026 with AI help, to think through this problem.

## How step 1 works

```
   step1_try_it.py / later: the sync engine
              |
              |  request(method, path, params, body, headers)
              v
  +------------------------------------------------------+
  |  FakeSalesforce.request()                            |
  |   1. daily allowance used up?  -> 403 REQUEST_LIMIT_EXCEEDED
  |   2. route by method + path, like the real REST API  |
  |                                                      |
  |   GET  /query?q=SOQL      -> page 1 + nextRecordsUrl |
  |   GET  /query/<locator>-N -> next page               |
  |   GET  /queryAll?q=SOQL   -> same, plus deleted rows |
  |   POST   /composite/sobjects            create  <=200|
  |   PATCH  /composite/sobjects            update  <=200|
  |   PATCH  /composite/sobjects/Contact/External_Id__c  |
  |                                         upsert  <=200|
  |   DELETE /composite/sobjects?ids=...    delete  <=200|
  |   GET  /limits            -> DailyApiRequests        |
  +---------------------------+--------------------------+
                              |
                              v
               SQLite table "contact" (in memory)
   Id | FirstName | LastName | Email | Phone | External_Id__c
   IsDeleted | CreatedDate | LastModifiedDate | SystemModstamp

  admin_* methods = things that happen inside Salesforce without the API:
  a data import, a sales rep editing in the UI, automation touching a row.
```

## Each piece in plain words

- **`request()`** is the only door in, like HTTP. It returns `(status, headers, json)`. Every call costs one request from a daily allowance, and every response carries `Sforce-Limit-Info: api-usage=used/max`, so a client can slow down before it hits the wall.
- **Ids** are 18 characters. `003` means Contact. The last 3 characters are a checksum of which letters are uppercase, so tools that ignore case can still tell two Ids apart.
- **Queries** understand one shape only, the one a sync needs: `SELECT ... FROM Contact WHERE SystemModstamp >= <time> ORDER BY SystemModstamp, Id`, plus its bookmark form `WHERE SystemModstamp > <time> OR (SystemModstamp = <time> AND Id > '<id>')`. Results come in pages (default 2,000, you can ask for 200 to 2,000 with `Sforce-Query-Options: batchSize=N`). If there is more, the response has `done: false` and a `nextRecordsUrl` to fetch the next page.
- **Timestamps are whole seconds.** A data import of 2,500 rows gives all 2,500 the same `SystemModstamp`. So a sync bookmark of "last timestamp seen" is not enough; it needs "last timestamp and last Id".
- **Collections** write up to 200 records per call. With `allOrNone: false` (the default) each record succeeds or fails on its own, and the response has one result per record, in the same order. With `allOrNone: true` one failure rolls back all of them.
- **Per-record errors** the fake produces: `INVALID_EMAIL_ADDRESS` and `REQUIRED_FIELD_MISSING` (bad data, retrying won't help), `UNABLE_TO_LOCK_ROW` (someone else holds the row, retrying usually works), `INVALID_FIELD_FOR_INSERT_UPDATE` (you tried to write a read-only field like `Name`), `DUPLICATE_VALUE`, `ENTITY_IS_DELETED`.
- **Upsert by `External_Id__c`** creates the record the first time and updates it after that. Same call twice, still one record. This is the main tool against duplicates.
- **Deletes are soft.** The row goes to the recycle bin with `IsDeleted = true` and a new `SystemModstamp`. `/query` hides it; `/queryAll` shows it. That is how a sync finds out something was deleted.
- **`SystemModstamp` vs `LastModifiedDate`.** Salesforce's own background code can move `SystemModstamp` without moving `LastModifiedDate`. The docs say this does not mean Apex triggers, the ones customers write. Poll by `LastModifiedDate` and you can miss those changes.

## Salesforce behaviour copied, and where it comes from

| Behaviour | What the fake does | Salesforce doc |
| --- | --- | --- |
| Query pages | `totalSize`, `done`, `records`, `nextRecordsUrl` | [Query](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-query.html), [Query More Results](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-query-more-results.html) |
| Page size | default 2,000, ask for 200 to 2,000, not guaranteed | [Query Options header](https://developer.salesforce.com/docs/platform/api-rest/guide/headers-queryoptions.html) |
| Deleted rows | only `/queryAll` returns them | [QueryAll](https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/dome_queryall.htm) |
| Bulk writes | max 200 records, `allOrNone` default false, per-record `success` and `errors` | [sObject Collections update](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-composite-sobjects-collections-update.html), [upsert](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-composite-sobjects-collections-upsert.html) |
| Daily limit | HTTP 403 `REQUEST_LIMIT_EXCEEDED` | [Status codes and error responses](https://developer.salesforce.com/docs/platform/api-rest/guide/errorcodes.html) |
| SystemModstamp | also moved by Salesforce's own background code | [System fields](https://developer.salesforce.com/docs/platform/object-reference/guide/system-fields.html) |
| Delete history | `getDeleted` covers at most 15 days (not built yet, noted) | [sObject Get Deleted](https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api/resources_getdeleted.htm) |

`UNABLE_TO_LOCK_ROW` is a common real error when two processes update the same record; it isn't on the REST status-code page, so its wording here follows how it shows up in practice.

## What is simplified (say this if asked)

- One object (Contact), one query shape, no auth, no SOQL parser.
- Lock errors are random at a rate you set; in real orgs they come from parent records and triggers.
- The bookmark query (`... OR (SystemModstamp = <time> AND Id > '<id>')`) is not tested on a real org. The docs cover each part, but not the whole query, and not whether `Id >` follows the same order as `ORDER BY Id`.
- A delete gives the contact a new `SystemModstamp` here. Our delete sync depends on that, and the docs don't say it plainly, so it needs a test on a real org.
- Creating a contact with the External Id of one in the recycle bin is refused here. The docs don't say what really happens.
- No `AccountId`, so on a real org the contacts we create would belong to no account.
- No length limits on names, emails or phones.
- Query results are frozen when the query runs, and page sizes are exact.
- No Bulk API 2.0 (the async CSV API for millions of rows) yet. A real backfill of millions of records would use it.

## Questions a CTO may ask about step 1

1. **Why build a fake instead of using a Salesforce developer org?** It's fast, free, repeatable, and I can force the hard cases (lock errors, limits, ties) on demand. A real org is the next test, not the first.
2. **Why poll `SystemModstamp` and not `LastModifiedDate`?** `LastModifiedDate` is for changes by a user. `SystemModstamp` also moves when Salesforce's own background code changes a record, so it misses less.
3. **Why does the bookmark need the Id too?** Timestamps are whole seconds and imports stamp thousands of rows with the same second. With only a timestamp, `>` skips the rest of that second and `>=` reads the whole second again on every poll. `(SystemModstamp, Id)` gives a strict order.
4. **What do you do with a partial failure in a 200-record call?** Read the result per record. Retry only `UNABLE_TO_LOCK_ROW` and similar, waiting longer each time. Bad data like `INVALID_EMAIL_ADDRESS` goes to a list of issues for a human, because retrying it only burns API calls.
5. **How do you avoid running out of API calls?** Batch 200 per call, ask for big query pages, skip records that didn't really change, watch `Sforce-Limit-Info`, and slow down before the limit, not after the 403.

---

## How step 2 works: Salesforce -> database

```
        Salesforce (fake)                         our database (Postgres)
              |
              |  GET /queryAll   "everything after the bookmark, oldest first"
              v
     +------------------+        per record            +----------------------------+
     |  pull()          | ---------------------------> | id_map                     |
     |  page by page    |   look up the Salesforce Id  | sf_id |db_id| last_synced  |
     +------------------+                              +-------------+--------------+
              |                                                      |
              |   not in the map        -> INSERT row, add map row   |
              |   in the map, changed   -> UPDATE row, save values   v
              |   in the map, the same  -> skip               +-------------+
              |   IsDeleted = true      -> flag row deleted   | contacts    |
              |                                               +-------------+
              v
     after each page, in ONE transaction with the rows:
     +----------------------------------+
     | bookmark: (SystemModstamp, Id)   |   "the last record I applied"
     +----------------------------------+
```

- **One loop does both jobs.** The first load is just a pull with no bookmark. Every later poll is a pull with one.
- **The bookmark is two values.** 2,500 imported rows share one second, so the next query says "later than this second, or this second with a bigger Id". Demo 2 stops and resumes in the middle of such a group and loses nothing.
- **The bookmark is saved with the data.** Rows, id_map and bookmark commit together after each page. A crash can't leave the bookmark ahead of the data.
- **The id_map answers "have I seen this record?"** Not in the map means insert. In the map means update that exact row. Applying the same record twice gives the same result.
- **The last synced values save writes.** The id_map keeps the copied fields as Salesforce last had them. Automation moves `SystemModstamp` without changing them, so the record comes back, the values match, and nothing is written.
- **Deletes come from `/queryAll`.** A deleted record shows up with `IsDeleted = true`. The database row is flagged, not removed.
- **Rows from the current second wait.** More rows can still get that same second, some with a smaller Id than the bookmark. Skipping the current second until it is over closes that hole.
- **Out of API calls means pause.** A 403 stops the pull with the bookmark saved. Data is late, not lost.

### What is simplified in step 2

- The first load uses the same REST query as a poll. Millions of rows would use Bulk API 2.0 and run beside live changes, not before them.
- One tenant, one object, one worker, no queue. Order is free here because one loop applies records one at a time.
- A single clock. In real life the two sides disagree by a little, so the wait would be a few seconds, not one.
- It stops at 90% of the daily calls. A real sync would slow down step by step before that.

### Questions a CTO may ask about step 2

1. **Why an id_map and not just a Salesforce Id column on the table?** The customer's table has its own keys and I shouldn't force my columns into it. The map also holds sync state (the last synced values), and step 3 needs the lookup in both directions.
2. **What happens if it crashes in the middle of a page?** Nothing was committed for that page, including the bookmark. The next pull reads the page again and applies it, and the id_map makes that safe.
3. **Why compare values and not `LastModifiedDate`?** Dates tell me the record was touched, not that my fields changed. The saved values are exactly the fields I copy. A hash would be smaller, but step 3 needs the old values to merge.
4. **How do you find deletes after the recycle bin is emptied?** I don't, here. A hard-deleted record never comes back from `/queryAll`. The real answer is a full check from time to time that compares the Ids on both sides.
5. **Does this hold at 20 million rows?** The bookmark and the map do. The transport doesn't: REST pages would burn the daily allowance, so the first load moves to Bulk API 2.0, and live changes get their own lane so they don't wait behind it.

---

## How step 3 works: database -> Salesforce, and both ways at once

```
     our database (Postgres)                                    Salesforce (fake)
              |
              |  a trigger writes the id of every changed row to "changes"
              v
     +------------------+     batches of at most 200      +--------------------------+
     |  push()          | ------------------------------> | new     -> create or     |
     |  no news? skip   |                                 | update by External_Id__c |
     |                  |                                 | changed -> PATCH by Id   |
     +------------------+                                 | deleted -> DELETE        |
                                                          +------------+-------------+
                                                                       |
              one result per record                                    |
              +--------------------------------------------------------+
              |
              |   success             -> save the values in id_map.last_synced
              |   UNABLE_TO_LOCK_ROW  -> retry that record, at most 3 times
              |   any other error     -> issues, wait for a fix
              |   HTTP 403            -> stop, the rest stays pending

     pull() now merges, field by field, against id_map.last_synced:
     +-------------------------------------+---------------------------------------+
     | only Salesforce changed the field   | take the Salesforce value             |
     | only the database changed the field | keep ours, the next push sends it     |
     | both changed it                     | the owner wins, loser -> conflicts    |
     +-------------------------------------+---------------------------------------+
```

- **Postgres tells us what changed.** A trigger on `contacts` writes the row's id into `changes` after every insert, update or delete, whoever made it. Push reads only those rows. [Stacksync's docs](https://docs.stacksync.com/connectors/postgres/two-way-sync) say triggers are their default for Postgres too.
- **`changes` says which row, not what changed.** Push reads the row's current values. Five quick edits become one write to Salesforce.
- **A change is crossed off only after Salesforce answers.** If push crashes or runs out of API calls, the note is still there. We delete exactly the ids we read, so an edit made during the API call is kept for the next push.
- **One idea does most of the work.** `id_map.last_synced` holds the values Salesforce had after our last read or write. A side that still equals it has no news.
- **Our own changes don't bounce back.** After a push, the next pull gets our own write back, it equals `last_synced`, and it is skipped. After a pull, the trigger fires on our own write too, but the row equals `last_synced`, so push sends nothing.
- **Creates are safe to repeat.** A new row is sent as "create or update" with the key `db-<our id>`. If the reply is lost, sending it again finds the same contact. Before we send it, we write down the row and its values. If pull sees that contact first, it knows which row it belongs to and what we sent.
- **Updates send only the changed fields.** A field we didn't touch is never overwritten with an old value.
- **Conflicts are per field.** Pull compares both sides with `last_synced` to see who changed what. If both changed the same field, the `OWNER` table decides and the losing value goes to `conflicts`.
- **Pull locks the row while it merges.** `SELECT ... FOR UPDATE` makes an app edit to that row wait until the page is saved, so the merge can't overwrite an edit it never saw.
- **No transaction stays open during an API call.** Salesforce can be slow, and an open transaction would hold locks while we wait. We call first, then save the results in one short transaction.
- **Pull runs before push.** Pull is where conflicts are found. Push does not look at Salesforce first.
- **Locked is not bad data.** Locked records are retried alone. If they stay locked, they stay in `changes`, so the next push tries again.
- **Bad data becomes an issue.** `issues` keeps the refused values and the reason. The fix is an edit, so the trigger logs it and push sends the row again.
- **Deletes drop the id_map row.** No pair means nothing to send back, so a delete doesn't bounce back either. A delete beats an edit on the other side.

### What is simplified in step 3

- The trigger adds a small write to every change the customer's app makes. Logical replication (reading the Postgres WAL) avoids that, but needs extra rights and setup. Stacksync's docs list it as opt-in.
- There is a gap between pull and push. If Salesforce changes a field after the pull (or in the second the pull left for later) and we push the same field, our value wins and nothing is logged, whoever owns the field.
- One bad field holds back the whole row.
- Every error except a lock counts as bad data. A real system needs a longer list of errors worth retrying.
- A delete that beats an edit is not logged in `conflicts`.
- A contact restored in Salesforce comes back as a new row. The old row stays marked as deleted.
- If someone else types one of our `db-` keys into Salesforce, we treat that contact as a new one. The key alone proves nothing.

### Questions a CTO may ask about step 3

1. **How do you stop an infinite loop between the two sides?** I keep the last synced values per record. My own write comes back equal to them, so it is skipped. I don't need to know who made the change, only whether the values are news.
2. **Why not last-writer-wins?** It drops a whole edit because of a clock, and the two clocks don't agree. With the last synced values I can keep both edits when the fields differ. When they don't, a rule the customer chose decides, and the loser is saved.
3. **The create call times out. Did it work?** I can't know, so I make it safe to send again. The External Id comes from our own row id, so sending it twice updates the first contact.
4. **Can you still lose an edit?** Yes, in the gap between pull and push, on the same field. A smaller gap helps. Reading the records again right before the write makes it smaller still, but does not close it.
5. **What happens when one record in a batch of 200 is bad?** The other 199 go in. The bad one goes to `issues` with its code and message, and is not sent again until someone changes the row.
6. **Why a trigger and not logical replication?** A trigger works with normal rights on any Postgres and is easy to reason about. It costs one extra insert per change. For a very busy table I would look at logical replication.
7. **What breaks first at scale?** The API allowance. A huge first push would go through Bulk API 2.0, not 200 records per call. Push also loads all waiting changes at once, so a big backlog needs to be read in pages.

---

## How step 4 works: adding NetSuite

The apps never talk to each other. A change in NetSuite lands in Postgres. The trigger writes one note for each app, and the next push sends it to Salesforce. Adding an app means writing a connector, not changing the rules.

| | Salesforce | NetSuite |
| --- | --- | --- |
| How we read changes | SOQL text | [SuiteQL text](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_157909186990.html) |
| Deleted contacts | same list, with a flag | [a separate list](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_0701101315.html), so it has its own bookmark |
| One write call | up to 200 contacts | one contact |
| Limit | calls per day | calls running at the same time |
| When we hit it | stop until the next day | wait a moment and try again |

### What is simplified in step 4

- We send one NetSuite write at a time, so we never fill its limit ourselves. The fake rolls dice to say "too many calls". A faster version would send a few at once, with a fixed cap.
- NetSuite can also take up to 100 records in one background job. We don't use that.
- The docs don't say which time zone NetSuite prints for the time of the last change. The fake uses UTC. This is the first thing to check on a real account.
- The docs don't clearly give every error code for bad data. Places where the fake had to guess say "not settled by the docs".
- When Postgres or NetSuite loses a conflict over a field that Salesforce owns, `conflicts` says the winner is "database" if the winning value was already in Postgres.
- If the two apps store the same value in different ways, such as `+555` and `555`, the sync would keep changing it back and forth. Each connector should turn values into one common form first.
- If a NetSuite create loses its reply and someone deletes that contact before our next pull, we create it again. NetSuite's deleted list doesn't keep our key.
- A row that is marked deleted and then brought back in Postgres is refused by Salesforce here, and goes to `issues`.

### Questions a CTO may ask about step 4

1. **Why put Postgres in the middle?** With it, each app needs one connector. Without it, every pair of apps needs its own sync. And if NetSuite is down, Salesforce and Postgres keep working. `sync()` reads from every app first, and skips the push to any app it could not finish reading.
2. **Why does one change not go round in circles?** Each app has its own last synced values. When our own write comes back, it matches them, so it is skipped.
3. **What if one app accepts data the other refuses?** NetSuite takes a contact with no last name and Salesforce doesn't. It reaches Postgres and waits in `issues` for Salesforce. When someone adds the name, it goes through by itself.
4. **Would more workers make NetSuite faster?** Only up to its limit. After that they just get "too many calls".
