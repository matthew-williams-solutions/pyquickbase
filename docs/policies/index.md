---
description: "What a policy is, how it decides, and read-only clients."
---

# Policies

A client takes one `policy`, which says what it may read and change.

| Policy | What the client can do | Use it for |
|---|---|---|
| None | Whatever the token can | Your own scripts |
| [`Policy.read_only()`](../reference/policies.md#Policy-read_only) | Read whatever the token can, and change nothing | Reports, dashboards, and anything that only looks |
| `Policy(rules=[...])`, bound to an app | Only what its rules allow | An AI agent, or a job with a narrow purpose |

A policy protects against bugs in your code and mistakes by a model. See
[what it doesn't do](limits.md), and give your token access to as little as possible,
so that Quickbase enforces the limit too. A policy also has no say in what a code page does once someone opens it,
as [Code pages](rules.md#code-pages) explains.

## How a policy decides

A policy works on both sides of each request, including one sent through [`qb.request()`](../reference/client.md#Quickbase-request):

```mermaid
flowchart TD
    R["<b>Your request</b>"] --> C["<b>Checked before sending</b><br/>against every rule"]
    C -- refused --> X["<b>PolicyRefusedError</b><br/>nothing sent"]
    C -- allowed --> Q["<b>Quickbase</b><br/>applies the token's role"]
    Q --> T["<b>Trimmed on return</b><br/>hidden tables and fields<br/>left out"]
```

A table method may read the table's metadata before its own request is checked. A hidden table or
field looks as if it doesn't exist. When a request is refused, `error.decision.layer` says which check
refused it:

| `layer` | Refused because |
|---|---|
| `policy` | No rule allows it, or a deny rule covers it. A deny always wins |
| `rows` | A row limit can't be added to it, or it would show a row-limited table's records elsewhere |
| `derived` | A formula, lookup, or summary would read something the client can't |

A confirmation that `require_preview` asks for isn't part of the policy. A missing or mismatched one
raises [`InvalidConfirmationError`](../reference/errors.md#InvalidConfirmationError).

## Binding a policy

1. **Write a [`Policy`](../reference/policies.md#Policy)** of rules, by table name and field label.
2. **Bind it to the app** once. Binding looks up every name, reports every problem at once, and
   pins each table and field by ID.
3. **Give the bound policy to a client.** From then on, every request is checked against it.

```mermaid
flowchart TD
    P["<b>Policy</b><br/>tables and fields<br/>by name"] -- "bind(app)" --> B["<b>BoundPolicy</b><br/>tables and fields<br/>by ID"]
    B -- "policy=" --> C["<b>Client</b>"]
    B -- "to_json(), then<br/>from_json()" --> O["<b>Another process</b>"]
```

A bound policy holds tables and fields by ID, so renaming one doesn't change what a rule means. A
field added after binding follows `new_fields` until you bind again, and a table the client creates
gives it a new policy, [`qb.policy`](../reference/client.md#Quickbase-policy), that includes it.

### Several policies for one app

Binding reads every table's fields and relationships. To give one app's agents different policies, read it
once with [`snapshot()`](../reference/tables.md#App-snapshot), and bind each policy to that:

```python
from pyquickbase import Policy, Quickbase, allow

reader = Policy(rules=[allow.read("Tasks", ["Title", "Status"])])
editor = Policy(rules=[allow.update("Tasks", ["Status"])])

with Quickbase(realm="acme", token="your_user_token") as setup:
    snapshot = setup.app("bq1234567").snapshot()

bound = [policy.bind(snapshot) for policy in (reader, editor)]
```

If a policy lists a table's reports by name in [`allow.report()`](../reference/rules.md#allow-report), name that table in
`snapshot(reports_of=["Tasks"])`. A snapshot doesn't change, so read another after the app does. With the
async client, `snapshot()` is awaited and binding to it isn't.

## Making a client read-only

[`Policy.read_only()`](../reference/policies.md#Policy-read_only) guarantees a client can't change data. It only sends GET requests, record
queries, report runs, and formula runs, and reads them as a client without a policy would. Running a
report adds to its usage count in Quickbase, but changes no records. It names no table, so a client
takes it without binding.

It doesn't cover everything a token can read. A client with any policy, including this one, can't list apps, ask who
a token belongs to, look up users, or read an app's members or their roles, because those aren't about one app's tables,
and only [`allow.code_pages()`](../reference/rules.md#allow-code_pages) opens code pages. Use a client without a policy for those.

```python
from pyquickbase import Policy, Quickbase

with Quickbase(realm="acme", token="your_user_token", policy=Policy.read_only()) as qb:
    print(qb.app("bq1234567").tables())
```
