# Hard questions

This is a small version, made to show the hard parts of a sync. It has never run against a real Salesforce or NetSuite account, and it has no real users. The "how" answers below are plans, not things I have tested.

**1. What if there are 10 million contacts?**
- **Today:** tested with 100,000 on a laptop. The first pull took about 12 seconds and 50 calls. After that, one change costs one call, because we read only what changed. The fake has no network delay, so a real run would be slower.
- **Why not more:** the hard part here is getting each change right. Size changes how we move the data, not those rules.
- **How I would build it:** use Salesforce's Bulk API for the first big copy. Read the waiting changes in pages, because push now loads them all into memory at once.

**2. How fast is it? Can it be faster?**
- **Today:** on the fake apps, one round takes a few thousandths of a second. The `hands_on` page checks once a second while data changes, and once every five seconds after three quiet rounds (`timer.py`). The other demos sync when a script calls them, to show one step at a time.
- **Why not more:** every check of an app costs at least one API call, even when nothing changed. A quiet round here costs 3.
- **How I would build it:** check often when data is changing and less often when it is quiet. [Stacksync's docs](https://docs.stacksync.com/connectors/salesforce/two-way-sync) describe the same idea. Each check costs at least one API call, so faster also means more calls.

**3. What if the customer adds a new field?**
- **Today:** we copy four fixed fields. A new field is ignored. If one of our four is removed, the sync stops with an error.
- **Why not:** guessing can put the wrong data in the wrong place.
- **How I would build it:** keep the field list in a table for each customer. Ask the app which fields it has, show new ones to the customer, and let them choose. If a field we use is gone, pause that sync and say why.

**4. How would you run this for 1,000 companies?**
- **Today:** one company, one worker.
- **Why not:** it needs a job queue and safe storage for each customer's login, which would hide the sync rules I want to show.
- **How I would build it:** give each company its own `last_read`, notes and call limit. Put the syncs in a queue with many workers, but run only one worker per company and app at a time. One slow company then can't block the others.

**5. How do you know a sync is stuck?**
- **Today:** every run says what it did and why it stopped. `SELECT app, count(DISTINCT db_id) FROM changes GROUP BY app` shows how many rows are waiting, and `issues` shows what was refused.
- **Why not more:** there is no server running all day, so there is nothing to send an alert.
- **How I would build it:** save the time on each note. Alert when the oldest one is too old, when `last_read` stops moving while the app has changes, or when issues jump.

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

**10. Can two copies of the sync run at once?**
- **Today:** no. Run together, they can make duplicates or save an old value.
- **How I would build it:** take one lock in Postgres for each company, so a second copy waits its turn.

**11. Who wrote this?** I built it on 16 December 2026 with AI help, to think through this problem.
