# stacksync-mini

A small, readable version of what Stacksync does: two-way sync between Salesforce and a Postgres-style database. Built step by step.

- **Step 1 (this commit):** `fake_salesforce.py`, a local stand-in for the Salesforce REST API.
- Step 2 and later: the sync engine on top of it.

There is no real Salesforce account here. The fake copies the response shapes, error codes and limits from Salesforce's official REST API docs (links at the bottom), so the sync has to deal with the same problems it would face for real.

```
python3 step1_try_it.py      # Python 3.9+, no packages needed
```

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
- **Queries** understand one shape only, the one a sync needs: `SELECT ... FROM Contact WHERE SystemModstamp >= <time> ORDER BY SystemModstamp, Id`. Results come in pages (default 2,000, you can ask for 200 to 2,000 with `Sforce-Query-Options: batchSize=N`). If there is more, the response has `done: false` and a `nextRecordsUrl` to fetch the next page.
- **Timestamps are whole seconds.** A data import of 2,500 rows gives all 2,500 the same `SystemModstamp`. So a sync cursor of "last timestamp seen" is not enough; it needs "last timestamp and last Id".
- **Collections** write up to 200 records per call. With `allOrNone: false` (the default) each record succeeds or fails on its own, and the response has one result per record, in the same order. With `allOrNone: true` one failure rolls back all of them.
- **Per-record errors** the fake produces: `INVALID_EMAIL_ADDRESS` and `REQUIRED_FIELD_MISSING` (bad data, retrying won't help), `UNABLE_TO_LOCK_ROW` (someone else holds the row, retrying usually works), `INVALID_FIELD_FOR_INSERT_UPDATE` (you tried to write a read-only field like `Name`), `DUPLICATE_VALUE`, `ENTITY_IS_DELETED`.
- **Upsert by `External_Id__c`** creates the record the first time and updates it after that. Same call twice, still one record. This is the main tool against duplicates.
- **Deletes are soft.** The row goes to the recycle bin with `IsDeleted = true` and a new `SystemModstamp`. `/query` hides it; `/queryAll` shows it. That is how a sync finds out something was deleted.
- **`SystemModstamp` vs `LastModifiedDate`.** Automation (triggers, background jobs) moves `SystemModstamp` but not `LastModifiedDate`. Poll by `LastModifiedDate` and you miss those changes.

## Salesforce behaviour copied, and where it comes from

| Behaviour | What the fake does | Salesforce doc |
| --- | --- | --- |
| Query pages | `totalSize`, `done`, `records`, `nextRecordsUrl` | [Query](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-query.html), [Query More Results](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-query-more-results.html) |
| Page size | default 2,000, ask for 200 to 2,000, not guaranteed | [Query Options header](https://developer.salesforce.com/docs/platform/api-rest/guide/headers-queryoptions.html) |
| Deleted rows | only `/queryAll` returns them | [QueryAll](https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/dome_queryall.htm) |
| Bulk writes | max 200 records, `allOrNone` default false, per-record `success` and `errors` | [sObject Collections update](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-composite-sobjects-collections-update.html), [upsert](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-composite-sobjects-collections-upsert.html) |
| Daily limit | HTTP 403 `REQUEST_LIMIT_EXCEEDED` | [Status codes and error responses](https://developer.salesforce.com/docs/platform/api-rest/guide/errorcodes.html) |
| SystemModstamp | also moved by automation | [System fields](https://developer.salesforce.com/docs/atlas.en-us.object_reference.meta/sfdx_cli_reference/system_fields.htm) |
| Delete history | `getDeleted` covers at most 15 days (not built yet, noted) | [sObject Get Deleted](https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api/resources_getdeleted.htm) |

`UNABLE_TO_LOCK_ROW` is a common real error when two processes update the same record; it isn't on the REST status-code page, so its wording here follows how it shows up in practice.

## What is simplified (say this if asked)

- One object (Contact), one query shape, no auth, no SOQL parser.
- Lock errors are random at a rate you set; in real orgs they come from parent records and triggers.
- Query results are frozen when the query runs, and page sizes are exact.
- No Bulk API 2.0 (the async CSV API for millions of rows) yet. A real backfill of millions of records would use it.

## Questions a CTO may ask about step 1

1. **Why build a fake instead of using a Salesforce developer org?** It's fast, free, repeatable, and I can force the hard cases (lock errors, limits, ties) on demand. A real org is the next test, not the first.
2. **Why poll `SystemModstamp` and not `LastModifiedDate`?** Automation changes `SystemModstamp` only. If I watched `LastModifiedDate`, trigger and workflow changes would never sync.
3. **Why does the cursor need the Id too?** Timestamps are whole seconds and imports stamp thousands of rows with the same second. With only a timestamp, `>` skips rows and `>=` repeats them forever. `(SystemModstamp, Id)` gives a strict order.
4. **What do you do with a partial failure in a 200-record call?** Read the result per record. Retry only `UNABLE_TO_LOCK_ROW` and similar, with backoff. Bad data like `INVALID_EMAIL_ADDRESS` goes to a dead-letter list for a human, because retrying it only burns API calls.
5. **How do you avoid running out of API calls?** Batch 200 per call, ask for big query pages, skip records that didn't really change, watch `Sforce-Limit-Info`, and slow down before the limit, not after the 403.
