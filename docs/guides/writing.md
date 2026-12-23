---
description: "Inserts, updates, upserts, deletes, DataFrames, previews, rows that fail, and what each refusal leaves behind."
---

# Writing records

This page covers creating, updating, and deleting records, and what to do when rows fail.

```python
from pyquickbase import Quickbase

with Quickbase(realm="acme", token="your_user_token") as qb:
    tasks = qb.app("bq1234567").table("Tasks")
    result = tasks.insert([{"Title": "Pour slab"}])
    print(result.created_ids)
```

The other examples on this page use `tasks`, made in the same way, with the sync client. With the async
client, use `await` on each call.

| Method | What it does |
|---|---|
| `table.insert(records)` | Creates records, and never changes existing ones |
| `table.update(records)` | Changes records. Each one needs a `Record ID#` |
| `table.upsert(records, merge_on="Code")` | Updates the record whose unique field matches, or creates one |
| `table.delete(where)` | Deletes matching records and returns the count |

To choose between the three that write: use [`update()`](../reference/writes.md#Table-update) to change records you know by Record ID#,
[`upsert()`](../reference/writes.md#Table-upsert) to update or create by a unique field, and [`insert()`](../reference/writes.md#Table-insert) to only create. `insert()` refuses a
table whose key field isn't Record ID#, so use `upsert()` with `merge_on` set to the key field there.

## Writing values

Rows are dictionaries keyed by field label or ID. [Field types](../field-types.md) lists what to write
for each type.

| Python value | What happens |
|---|---|
| `date` | Written as a date |
| `datetime` with a timezone | Written as a date and time, and reads back to the second. Without a timezone, it raises [`InvalidValueError`](../reference/errors.md#InvalidValueError) |
| `Decimal` | Written exactly, so money doesn't pick up rounding errors |
| `str`, `int`, `float`, `bool`, `list`, or `dict` | Written as it is |
| `None` | Clears the field |
| [`FileUpload`](../reference/files.md#FileUpload) | Attaches a file. See [File attachments](files.md) |
| Anything else | Raises `InvalidValueError` |

## Creating records

```python
from datetime import date

result = tasks.insert(
    [
        {"Title": "Pour slab", "Status": "Not Started", "Due Date": date(2027, 1, 15)},
        {"Title": "Frame walls", "Status": "Not Started"},
    ]
)
print(result.created_ids)
```

`result.row_ids` holds each row's new Record ID#, in the order of your rows, with None for a row that
failed. `created_ids` leaves failed rows out, so it lines up with your rows only when none failed. A row
that sets `Record ID#` raises
[`InvalidValueError`](../reference/errors.md#InvalidValueError), because that would update a record.

### Tables with a custom key field

A table's key field is `Record ID#` unless someone has changed it, in the Quickbase UI or with a
[`SetKeyField`](../reference/schema-plans.md#SetKeyField) change in a [schema plan](schema.md#planning-changes-before-making-them). If they have,
Quickbase [changes the record](../api-notes.md#writes) when a row has an existing value in that field,
rather than creating one, and there's no way to ask it to only create. So [`insert()`](../reference/writes.md#Table-insert) raises
`InvalidValueError` on those tables, and sends nothing. Use [`upsert()`](../reference/writes.md#Table-upsert) instead, which updates a matching
record or creates one, and tells you which it did.

```python
print(tasks.info().key_field_id)  # 3 is Record ID#

result = tasks.upsert([{"Code": "A-100", "Title": "Pour slab"}], merge_on="Code")
print(result.created_ids, result.updated_ids)
```

## Updating records

Each row needs a `Record ID#`. Fields you leave out keep their values. A Record ID# that doesn't exist
is an error, not a new record. A record whose values didn't change is listed in `unchanged_ids`, not
`updated_ids`.

```python
result = tasks.update([{"Record ID#": 7, "Status": "Done", "Notes": None}])
print(result.updated_ids, result.unchanged_ids)
```

[Try it in the playground](../playground-app/index.html#change-records), with simulated data.

## Upserting records

`merge_on` must name a field marked as unique, and every row must set it. A row whose value doesn't
match any record **creates a new record**, so use [`update()`](../reference/writes.md#Table-update) if that isn't what you want. Repeating the
same write changes nothing, and lists the record in `unchanged_ids`.

```python
result = tasks.upsert([{"Code": "A1", "Title": "Frame walls"}], merge_on="Code")
print(result.created_ids, result.updated_ids)
```

## Writing a DataFrame

[`insert()`](../reference/writes.md#Table-insert), [`update()`](../reference/writes.md#Table-update), [`upsert()`](../reference/writes.md#Table-upsert), and [`preview_update()`](../reference/writes.md#Table-preview_update) also take a pandas or polars DataFrame, with a
column named after each field, by label or ID. Each row is one record.

```python
import pandas as pd

frame = pd.DataFrame({"Title": ["Order chairs", "Book venue"], "Status": ["Open", "Open"]})
result = tasks.insert(frame)
print(result.created_ids)
```

- A missing value, such as `NaN`, `NaT`, or `None`, leaves the field empty in `insert()`, and clears it
  in `update()` and `upsert()`. Drop the column to leave a field as it is.
- The index isn't written. Use `reset_index()` to make it a column.
- A timestamp needs a timezone, as any `datetime` does, so convert a naive column with
  `tz_localize()` first.
- Rows are checked as dictionaries are, so a column that isn't a field raises [`UnknownFieldError`](../reference/errors.md#UnknownFieldError) and
  nothing is written.

## Deleting records

`where` is required, and it's checked before sending. This matters more here than anywhere else:
Quickbase treats a lowercase operator as "contains", so a typo could delete far more than you meant.
If nothing matches, it returns 0 rather than raising an error.

```python
from pyquickbase import F

deleted = tasks.delete(F("Status") == "Cancelled")
print(deleted)
```

[Try it in the playground](../playground-app/index.html#delete-records-safely), with simulated data.

## Previewing a write

[`preview_insert()`](../reference/writes.md#Table-preview_insert), [`preview_update()`](../reference/writes.md#Table-preview_update), [`preview_upsert()`](../reference/writes.md#Table-preview_upsert), and [`preview_delete()`](../reference/writes.md#Table-preview_delete) show what a write would do, and
change nothing. They only read, so they work on a [read-only client](../policies/index.md#making-a-client-read-only).

`preview_update()` takes the same rows as [`update()`](../reference/writes.md#Table-update):

```python
created = tasks.insert([{"Title": "Pour slab", "Status": "Open"}]).created_ids[0]

preview = tasks.preview_update([{"Record ID#": created, "Status": "Done", "Title": "Pour slab"}])
for change in preview.changes:
    for label, values in change.fields.items():
        print(change.record_id, label, values.before, "->", values.after)  # Only Status changes
print(preview.unchanged_ids, preview.missing_ids)
```

| Attribute | What it holds |
|---|---|
| `changes` | The records that would change, each with `{field label: ValueChange}`, which has `before` and `after` |
| `unchanged_ids` | The records that already hold these values |
| `missing_ids` | The records that don't exist, or that the token can't see |
| `triggers` | Active webhooks, Quickbase actions, email notifications, and automations on the table, which the update may set off |

An empty field reads as `None` in both `before` and `after`. A file field shows the file's name, and leaves
out its contents and who uploaded it. If a record is in several rows, a later row wins, as it would in
`update()`. A value counts as a change whenever the comparison isn't certain, so `update()` could still
report a listed record as unchanged, but a preview doesn't leave out a change it can detect.

`preview_insert()` takes the same rows as [`insert()`](../reference/writes.md#Table-insert), and refuses what it refuses. It reads nothing but the
table's fields and triggers, and shows each new record as it would be written:

```python
preview = tasks.preview_insert([{"Title": "Inspect site", "Status": "Open"}])
print(preview.records[0].fields)  # {'Title': 'Inspect site', 'Status': 'Open'}
```

`preview_upsert()` takes the same rows and `merge_on` as [`upsert()`](../reference/writes.md#Table-upsert). It finds the record each row's
`merge_on` value matches, as Quickbase would, and compares the row with it, or shows it as a new record:

```python
preview = tasks.preview_upsert(
    [{"Code": "T-1", "Status": "Done"}, {"Code": "T-9", "Title": "Inspect site"}],
    merge_on="Code",
)
print(len(preview.created), [change.record_id for change in preview.changes], preview.unchanged_ids)
```

| Attribute | What it holds |
|---|---|
| `created` | The rows no record matches, each a [`NewRecord`](../reference/writes.md#NewRecord) with `fields`, as `preview_insert()` shows them |
| `changes` | The records a row matches that would change, as in `preview_update()` |
| `unchanged_ids` | The records a row matches that already hold its values |
| `triggers` | What the upsert may set off, as for the other previews |

Rows with the same `merge_on` value are one record, a later row winning for a field. `merge_on` must be
a unique field, and the preview says so rather than waiting for Quickbase to refuse the upsert.

`preview_delete()` takes the same `where` as [`delete()`](../reference/writes.md#Table-delete), checked the same way, and returns a page, so
`total` is how many records would be deleted, however many it returns:

```python
from pyquickbase import F

page = tasks.preview_delete(F("Status") == "Cancelled", select=["Title"], limit=25)
print(page.total, [task["Title"] for task in page.records])
```

Both previews list the table's active webhooks, Quickbase actions, email notifications, and
record-triggered automations in `triggers`, because changing records may set them off. Quickbase doesn't
say which changes set each one off, so some may not run. `triggers` is `None` when they couldn't be read,
such as when the token isn't an app administrator's.

```python
from pyquickbase import F

preview = tasks.preview_delete(F("Status") == "Cancelled")
for trigger in preview.triggers or ():
    print(trigger.type, trigger.name or trigger.url)
```

A preview can't promise what the write will do:

- **It's a snapshot.** A record can change between the preview and the write, as Quickbase has no
  transactions. Check [`WriteResult`](../reference/writes.md#WriteResult) afterward.
- **It doesn't check whether Quickbase will accept the write.** A formula field, a value outside a field's
  choices, one of the table's data rules, or a role that can't edit a field all look like a normal change.
- **It doesn't check a client's policy.** A [policy](../policies/index.md) can still
  refuse the write that follows.

## What a write returns

[`insert()`](../reference/writes.md#Table-insert), [`update()`](../reference/writes.md#Table-update), and [`upsert()`](../reference/writes.md#Table-upsert) return a [`WriteResult`](../reference/writes.md#WriteResult):

| Attribute | Meaning |
|---|---|
| `created_ids` | Record IDs of new records |
| `updated_ids` | Record IDs of records that changed |
| `unchanged_ids` | Record IDs of records whose values were already the same |
| `failed_rows` | The rows that failed. This is only ever set on `WriteError.result`, because a failure raises |
| `row_ids` | For `insert()`, each row's new Record ID#, or None for a row that failed |

## When rows fail

Quickbase writes the rows it can and reports the rest, so a [`WriteError`](../reference/errors.md#WriteError) doesn't mean nothing
changed. Its `result` lists both what was written and what failed, and `row_index` is the row's position
in the list you passed. When a later batch of a large write fails, the error's `__cause__` is that
batch's own error, such as a [`RateLimitError`](../reference/errors.md#RateLimitError).

```python
from pyquickbase import WriteError

try:
    tasks.insert(rows)
except WriteError as error:
    for row, record_id in zip(rows, error.result.row_ids):
        print(row, record_id)  # None for a row that failed
    for failed in error.result.failed_rows:
        print(rows[failed.row_index], failed.messages)
```

`reason` says why a row failed, without you having to read Quickbase's wording, which can change:

| `reason` | Why the row failed |
|---|---|
| `duplicate` | A value is already in a unique field, which `field_id` names |
| `permission` | The token's role refused it |
| `invalid_choice` | A value isn't one of the field's choices, on a field with `allowNewChoices` off, and `field_id` names the field |
| `rule` | One of the table's custom data rules refused it, and `messages` holds the rule's text |
| `other` | Anything else, such as writing to a formula or built-in field, or wording this version doesn't recognize |

This makes a repeated insert easy to treat as already done, for a table a role can add to but not
change:

```python
try:
    movements.insert([{"Key": "order-7", "Quantity": -1}])
except WriteError as error:
    if any(failed.reason != "duplicate" for failed in error.result.failed_rows):
        raise
```

A write refused by the role raises [`WritePermissionDeniedError`](../reference/errors.md#WritePermissionDeniedError), whichever way Quickbase reported it. See
[Errors](errors.md#refused-writes). **An upsert that matches an existing record needs permission to
modify**, so a role that can only add gets a refusal when a write is repeated.

[Try it in the playground](../playground-app/index.html#an-import-that-loses-a-row), with simulated data.

## Rows Quickbase could skip

A row needs at least one real value, so [`insert()`](../reference/writes.md#Table-insert) and [`upsert()`](../reference/writes.md#Table-upsert) raise [`InvalidValueError`](../reference/errors.md#InvalidValueError) for a row
where every value is empty. Quickbase can skip such a row without saying so, which also shifts
`created_ids` against your rows.

## Large writes

Large writes are split into batches of 1,000 rows, which you can change with `batch_size`. If a later
batch fails outright, [`WriteError`](../reference/errors.md#WriteError) is raised with the results so far. Check `error.result` before
trying again, so you don't write the same rows twice.

```mermaid
flowchart TD
    I["insert(2,500 rows)"] --> B1["<b>Batch 1</b> is written<br/>rows 1 to 1,000"]
    B1 --> B2["<b>Batch 2</b> is written<br/>rows 1,001 to 2,000"]
    B2 --> B3["<b>Batch 3 fails</b><br/>Refused: not written<br/>Timed out: may be written"]
    B3 --> E["<b>WriteError</b><br/>error.result holds<br/>batches 1 and 2"]
```

A write that times out, or gets a 502, 503, or 504, isn't retried, because Quickbase may already have
applied it. If batch 1 fails, its own error is raised, such as [`RateLimitError`](../reference/errors.md#RateLimitError), except a 403, which is
still a [`WritePermissionDeniedError`](../reference/errors.md#WritePermissionDeniedError).

## When something is refused

| What happened | Exception | What's left behind |
|---|---|---|
| A row sets `Record ID#` in [`insert()`](../reference/writes.md#Table-insert), or leaves it out of [`update()`](../reference/writes.md#Table-update) | [`InvalidValueError`](../reference/errors.md#InvalidValueError) | Nothing was sent |
| A row leaves out the `merge_on` field in [`upsert()`](../reference/writes.md#Table-upsert) | `InvalidValueError` | Nothing was sent |
| A row can't be sent in [`preview_update()`](../reference/writes.md#Table-preview_update), for the same reasons as `update()` | `InvalidValueError` | Nothing was read |
| `Record ID#` in `preview_update()` isn't a positive integer | `InvalidValueError` | Nothing was read |
| A row can't be sent in [`preview_insert()`](../reference/writes.md#Table-preview_insert) or [`preview_upsert()`](../reference/writes.md#Table-preview_upsert), for the same reasons as `insert()` or `upsert()` | `InvalidValueError` | Nothing was read |
| `merge_on` in `preview_upsert()` isn't a unique field | `InvalidValueError` | Nothing was read |
| [`preview_delete()`](../reference/writes.md#Table-preview_delete) with a `where` that's None or can't be sent as written | [`InvalidQueryError`](../reference/errors.md#InvalidQueryError) | Nothing was read |
| A row has no real values in `insert()` or `upsert()` | `InvalidValueError` | Nothing was sent |
| `insert()` on a table whose key field isn't `Record ID#` | `InvalidValueError` | Nothing was sent |
| A value that can't be written, such as a `datetime` without a timezone | `InvalidValueError` | Nothing was sent |
| A row names a field the table doesn't have, or the token can't see | [`UnknownFieldError`](../reference/errors.md#UnknownFieldError) | Nothing was sent |
| `batch_size` below 1, or a [`delete()`](../reference/writes.md#Table-delete) condition that can't be sent as written | `InvalidQueryError` | Nothing was sent |
| The client is read-only, or its [policy](../policies/index.md) doesn't allow this write | [`PolicyRefusedError`](../reference/errors.md#PolicyRefusedError) | Nothing was sent, unless it's a later batch, below |
| `merge_on` isn't a unique field | [`BadRequestError`](../reference/errors.md#BadRequestError) | Nothing was written |
| Some rows failed, such as a duplicate or a formula field | [`WriteError`](../reference/errors.md#WriteError) | **The other rows were written** |
| A later batch failed outright, or a [rule of your own](../policies/custom-rules.md) refused it | `WriteError` | **Earlier batches were written** |
| The role refused the write | [`WritePermissionDeniedError`](../reference/errors.md#WritePermissionDeniedError) | Check `error.result` for earlier rows |
| The request timed out | [`RequestTimeoutError`](../reference/errors.md#RequestTimeoutError) | **It may have been applied.** It isn't retried |

See [Handling errors](errors.md) for how these exceptions relate.
