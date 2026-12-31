---
description: "Previews before writes, and schema changes from an agent."
---

# Previews, writes, and schema changes

## Checking a change before making it

### Requiring the preview

Telling a model to preview first isn't enough: in testing, a model updated a record without a preview,
or any approval. With `require_preview=True`, the `insert`, `update`, `upsert`, and `delete` operations
only run with the `confirmation` that `preview_insert`, `preview_update`, `preview_upsert`, or
`preview_delete` returned, for exactly the same arguments:

```python
from pyquickbase import tool_result

preview = tasks.operation("preview_update")
update = tasks.operation("update", require_preview=True)
arguments = {"records": [{"Record ID#": 1, "Status": "Done"}]}

shown = tool_result(preview.run(arguments))  # holds "confirmation"
# ... the person approves what the preview showed ...
update.run({**arguments, "confirmation": shown["confirmation"]})
```

- **The arguments must match.** The order of records, and of fields in a record, doesn't matter, but
  any other difference refuses the call, so a model can't preview one change and make another.
- **A confirmation lasts 15 minutes.**
- **A delete's confirmation holds how many records matched**, so the delete is refused if that has
  changed since the preview. A preview of more records than the delete may match gives no confirmation.
- **It's signed with a key each client makes when it starts**, so nothing is stored, a model can't make
  one up, and the preview and the change must come from the same client. Give them the same `scope`.

```mermaid
---
config:
  sequence: { width: 100, actorMargin: 20 }
---
sequenceDiagram
    participant P as Person
    participant M as Model
    participant S as pyquickbase
    M->>S: preview_update
    S-->>M: The changes, and<br/>a confirmation
    M->>P: The changes
    P-->>M: Approve
    Note over P,M: pyquickbase<br/>can't see this
    M->>S: update, with the<br/>confirmation
    alt Same call, within<br/>15 minutes
        S-->>M: Written
    else Changed or expired
        S-->>M: needs_confirmation,<br/>nothing written
    end
```

It makes sure a preview happened, not that a person saw it. Ask your client to show each change for
approval too.

### Previews without operations

Have a tool show what it would do, and make the change only once someone has approved it. A preview only
reads, so the tool that shows it can use a read-only client, and only the tool that writes needs more.

```python
from pyquickbase import F, Policy, Quickbase, tool_result, where_from_dict


def preview_status_change(record_id: int, status: str) -> dict:
    """The tool the model calls first. It changes nothing."""
    with Quickbase.from_env(policy=Policy.read_only()) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        preview = tasks.preview_update([{"Record ID#": record_id, "Status": status}])
    return tool_result(preview)


def preview_delete_tasks(project: str, where: dict) -> dict:
    """Shows how many tasks a delete would remove, and the first few."""
    with Quickbase.from_env(policy=Policy.read_only()) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        condition = (F("Project") == project) & where_from_dict(where, fields=["Status"])
        page = tasks.preview_delete(condition, select=["Title"], limit=10)
    return tool_result(page)
```

The delete preview's `page.total` is how many tasks the delete would remove. Add [`tool_error()`](../reference/operations.md#tool_error) as in
[Returning results to a model](results.md#returning-results-to-a-model) to return a refusal too.

Both previews' results also have `triggers`: the table's active webhooks, Quickbase actions, email
notifications, and automations, which the change may set off, with a warning when there are any. Show
these to the person too, as a change can send email or reach other systems. `triggers` is `null` when the
token can't read them, which needs an app administrator.

The values in a preview are record data, so treat them as [untrusted](results.md#reading-results), and only return
fields the model should see. A preview isn't a guarantee, as records can change before the write, and
[it doesn't check](../guides/writing.md#previewing-a-write) whether Quickbase will accept it. Compare a delete's
result with the preview's `total`, and tell the user if they differ.

## Changing the schema from an agent

[`app.operation()`](../reference/operations.md#App-operation) offers three schema tools. `describe_schema` lists the tables and fields the client
can read. `preview_schema_changes` says what a list of changes would do. `apply_schema_changes` makes them, but only with
the `confirmation` that `preview_schema_changes` returned for exactly those changes, within 15 minutes, while the
schema is as it was. Unlike `require_preview` for records, this can't be turned off.

```python
from pyquickbase import AsyncQuickbase, Policy, allow, tables, tool_result

policy = Policy(
    rules=[
        allow.read("Tasks"),
        allow.schema(
            "Tasks",
            "create_field",
            "update_field",
            "formula",
            field_types=["text", "numeric", "date", "checkbox", "text-multiple-choice"],
        ),
        allow.create_tables(),
        allow.read(tables.created()),
        allow.schema(tables.created(), "create_field", "update_field", "delete_field"),
    ]
)
async with AsyncQuickbase.from_env() as setup:
    bound = await policy.bind(setup.app("bq1234567"))
async with AsyncQuickbase.from_env(token_env="QB_SCHEMA_TOKEN", policy=bound) as qb:
    app = qb.app("bq1234567")
    describe = await app.operation("describe_schema")
    plan = await app.operation("preview_schema_changes", max_changes=10)
    apply = await app.operation("apply_schema_changes", max_changes=10)
    # What a model sends, such as adding a text field to Tasks.
    arguments = {
        "changes": [{"action": "create_field", "table": "Tasks", "label": "Crew", "type": "text"}]
    }
    shown = tool_result(await plan.run(arguments))  # holds "confirmation" if nothing blocks it
```

A change names what it does in `action`, such as `create_field`, `create_lookup_field`, or
`create_summary_field`, and a relationship's tables in `child_table` and `parent_table`. A summary's
`function` is `sum`, `avg`, `min`, `max`, `count`, `std_dev`, `distinct_count`, `combined_text`, or
`combined_user`. `run()` also reads what models tend to send instead: `kind` for `action`,
`create_lookup` and `create_summary`, `child` and `parent`, and Quickbase's own function names, such
as `SUM` or `STD-DEV`, or words like `total` and `average`. The result lists each change with its
`status`: `ready`, `already_done`, or `blocked`.

- **Each schema offers only what the policy allows:** the actions, the tables that can change, and
  the field types they can create. A plan reports anything the policy would refuse as a blocker,
  so the person sees it before approving.
- **Rich text and URL formulas need `rich_formula` as well as `formula`.** They can show markup and
  links, such as a progress bar or a button, and a link acts as whoever clicks it.
- **Formulas that call `AppID()`, `Dbid()`, `Rurl()`, or `URLRoot()`, or name a table's ID, as in
  `[_DBID_TASKS]`, need `address_formula` too.** Buttons use them to link within the app. They read
  no records.
- **Formulas that read other records need `query_formula` too.** `GetRecords()` and the functions
  like it can show anything in the app, so grant it only to an agent that may read every record.
- **A changed formula may keep an app variable it already uses,** if the agent can see that formula,
  which takes `show_all_formulas=True`. None can start to use one, as apps often keep keys in them.
- **Each change is granted where it lands.** A lookup is granted on the child, and needs `read` on
  the parent's field. A summary is granted on the parent, and needs `read` on the child's field and
  `filter` on the fields its filter uses. A relationship needs both tables, as it adds fields to the
  parent too.
- **Formulas, lookups, and summaries may only use fields the client can already read.** A formula
  can't call a function that reads other records, such as `GetRecords()`, without `query_formula`.
- **A field's formula is left out if it could name something hidden:** if it uses a field the client
  can't read, or reads other records. [`Policy(show_all_formulas=True)`](../reference/policies.md#Policy) shows every
  one, but only the text, so the client can read and write no more than before. A summary's filter is
  shown when every field it uses is readable on the child.
- **A plan says what the policy would do with each change,** in its `policy_effects`: who could read
  and write a new field, the tags a new formula, lookup, or summary would get, and which rules lose
  a deleted field or table. A deletion that would leave a rule matching nothing is a blocker, and so
  is a label a field the client can't see already uses.
- **Tables the client creates are covered by [`tables.created()`](../reference/rules.md#tables-created).** Creating one gives the client a
  new policy that includes it, so a table the model creates is off limits unless a rule names
  `tables.created()` or [`tables.all()`](../reference/rules.md#tables-all).
- **Use a separate token for schema changes.** Changing the schema needs more rights than reading and
  writing records, so keep those on a token with less.
- **A confirmation is signed with the client's key, and tied to its policy.** Give clients in several
  processes the same `confirmation_key`, and the same bound policy, if a plan may be applied by
  another one.

A plan's [`tool_result()`](../reference/operations.md#tool_result) has `plan.changes`, each with its `description`, `risk`, `settings`, `warnings`,
`blockers`, any `policy_effects`, and a `url` to check it in Quickbase, then `blockers`, `warnings`, `confirmation`, and
`expires_at`. Show the person the summaries and warnings, and send `apply_schema_changes` the same changes with
the confirmation once they approve. It makes sure a plan happened, not that a person saw it, so ask
your client to show each change for approval too.

### One tool for several apps

`app.operation()` gives a schema with that app's own tables. To list one tool before an app is chosen, as an
MCP server does, use [`tool_schema()`](../reference/operations.md#tool_schema), which needs no app and names no tables. It offers every kind of
change and allows none of them: make each call with the chosen app's own operation, which checks it
against the client's policy.

```python
from pyquickbase import tool_schema

tool = {
    "name": "plan_changes",
    "input_schema": tool_schema("preview_schema_changes"),
}
```

## Code pages from an agent

[`app.operation()`](../reference/operations.md#App-operation) makes four tools for an app's code pages. They need a client whose policy has
[`allow.code_pages()`](../reference/rules.md#allow-code_pages), or `allow.code_pages(write=True)` for the two that write.

| Operation | The model sends | Returns |
|---|---|---|
| `list_code_pages` | Nothing | A list of [`CodePageInfo`](../reference/code-pages.md#CodePageInfo) |
| `read_code_page` | `code_page`, by name or ID | [`CodePageContent`](../reference/code-pages.md#CodePageContent) |
| `preview_code_page_change` | `code_page`, `text` | [`CodePagePreview`](../reference/code-pages.md#CodePagePreview), with a diff and a `confirmation` |
| `apply_code_page_change` | `code_page`, `text`, `confirmation` | [`CodePageWriteResult`](../reference/code-pages.md#CodePageWriteResult), with what the page held before |

A write only runs with the confirmation its preview returned, for exactly that page and text, within 15 minutes, while
the page is as it was. Show the person the preview before they approve it.

!!! danger "A page runs with the viewer's permissions"
    A code page runs in the browser of whoever opens it, with that person's permissions, so the policy doesn't limit
    what it does once someone opens it. An agent that can write pages can run code as anyone who views one, including an
    administrator. Treat page writes as the most trusted thing you give a model.

## Writes

Quickbase writes the rows it can and reports the rest, so a failed write can still have changed
data. Check [`WriteError`](../reference/errors.md#WriteError), which [lists both](../guides/writing.md#when-rows-fail):

```python
from pyquickbase import WriteError

try:
    result = tasks.insert(rows)
except WriteError as error:
    print("Written:", error.result.created_ids)
    for failed in error.result.failed_rows:
        print("Failed:", rows[failed.row_index], failed.messages)
```

Rate limits, connection failures, and reads that timed out are retried for you. A write that timed out
isn't, because it
may already have applied, so an agent should check the data before trying again.

| Exception | What it means for a write |
|---|---|
| [Mistakes caught before sending](../guides/errors.md#mistakes-caught-before-sending), such as [`InvalidQueryError`](../reference/errors.md#InvalidQueryError), [`InvalidValueError`](../reference/errors.md#InvalidValueError), and [`PolicyRefusedError`](../reference/errors.md#PolicyRefusedError) | This request wasn't sent |
| `WriteError` | Some rows may have been written. If a large write stopped at a later batch, `result` covers only the earlier batches, `errors` can be empty, and the failed batch may have been written |
| [`NetworkError`](../reference/errors.md#NetworkError), [`RequestTimeoutError`](../reference/errors.md#RequestTimeoutError), [`ServerError`](../reference/errors.md#ServerError), [`InvalidResponseError`](../reference/errors.md#InvalidResponseError) | Unknown, so check the data first |
| Other [`APIError`](../reference/errors.md#APIError)s, such as [`BadRequestError`](../reference/errors.md#BadRequestError) | Quickbase answered with an error, so fix the cause rather than repeating the request |

[`create_field()`](../reference/fields.md#Table-create_field) with `required` or `unique` takes two requests, so if it raises an error, the field
[may already exist](../guides/schema.md). This includes `PolicyRefusedError`, when only the first is allowed.

Repeating an [`update()`](../reference/writes.md#Table-update), or an [`upsert()`](../reference/writes.md#Table-upsert) on a unique field, reports the record as unchanged rather
than adding another, but repeating an [`insert()`](../reference/writes.md#Table-insert) can add a duplicate.
