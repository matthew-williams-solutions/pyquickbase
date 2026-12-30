---
description: "Every field type, what to write, what it reads as, and field settings."
---

# Field types

These are the values [`create_field()`](reference/fields.md#Table-create_field) and [`ensure_field()`](reference/fields.md#Table-ensure_field) accept as `type`, and what each type
takes and returns. Quickbase refuses any other type with [`BadRequestError`](reference/errors.md#BadRequestError). To create fields, see
[Changing the schema](guides/schema.md).

```python
tasks = qb.app("bq1234567").table("Tasks")

tasks.create_field("Start Date", "date")
tasks.create_field("Priority", "text-multiple-choice", choices=["Low", "High"])
```

## Text types

| `type` | Holds | Write | Reads as | Empty reads as | Takes a formula |
|---|---|---|---|---|---|
| `text` | One line of text | `str` | `str` | `""` | Yes |
| `text-multiple-choice` | One choice | `str` | `str` | `""` | No |
| `text-multi-line` | Several lines of text | `str` | `str` | `""` | No |
| `rich-text` | Text containing HTML | `str` | `str` | `""` | Yes, though a [policy](policies/rules.md#schema-changes) refuses it, as the result acts as whoever opens it |
| `multitext` | Several choices | `list[str]` | `list[str]` | `[]` | Yes, if it returns a text list, such as `Split("a;b", ";")` |
| `email` | An email address | `str` | `str` | `""` | Yes |
| `url` | A link | `str` | `str` | `""` | Yes, though a [policy](policies/rules.md#schema-changes) refuses it, as the result acts as whoever opens it |
| `phone` | A phone number | `str` | `str`, formatted by Quickbase: `5551234567` reads as `(555) 123-4567` | `""` | Yes |

**An empty text field reads as `""`, not `None`**, so check for it with `if not value`.

## Number types

| `type` | Holds | Write | Reads as | Empty reads as | Takes a formula |
|---|---|---|---|---|---|
| `numeric` | A number | `float` or `int` | `float` | `None` | Yes |
| `currency` | An amount of money | `float` or `int` | `float` | `None` | Yes |
| `percent` | A percentage: write `0.5` and it reads as `0.5` | `float` or `int` | `float` | `None` | Yes |
| `rating` | A rating | `float` or `int` | `float` | `None` | Yes |
| `duration` | A length of time, in milliseconds | Whole milliseconds as an `int`, or a `timedelta`. A fraction raises [`InvalidValueError`](reference/errors.md#InvalidValueError), as Quickbase would drop it | `int` | `None` | Yes |

**In a query, numbers mean the same as when writing**, though Quickbase reads them differently, so
[`F`](reference/queries.md#F) converts them: `F("Done") >= 0.5` is 50%, and `F("Budget") > timedelta(hours=8)` or
`> 28_800_000` is 8 hours. A hand-written string is sent as written, where Quickbase compares a percent
in whole percent, `{f.GTE.'50'}`, and needs a duration as text, `{f.GT.'8 hours'}`.

**A blank number can read as 0 in a formula**, so `IsNull([Hours])` was false for an empty Hours
field made through the API. See [API notes](api-notes.md#formulas).

## Date and time types

| `type` | Holds | Write | Reads as | Empty reads as | Takes a formula |
|---|---|---|---|---|---|
| `date` | A date | `date` | `date` | `None` | Yes |
| `datetime` | A date and time. The field then reports its type as `timestamp` | Timezone-aware `datetime` | Timezone-aware `datetime` | `None` | Yes |
| `timestamp` | The same as `datetime` | Timezone-aware `datetime` | Timezone-aware `datetime` | `None` | No: use `datetime` |
| `timeofday` | A time of day | `str`, such as `13:30:00` | `str` | `""` | Yes |

## Other types

| `type` | Holds | Write | Reads as | Empty reads as | Takes a formula |
|---|---|---|---|---|---|
| `checkbox` | True or false | `bool` | `bool` | `False`, so empty and unchecked look the same | Yes |
| `user` | One Quickbase user | A [`User`](reference/records.md#User), or `{"id": ...}` | `User` | `None` | Yes, such as `User()` |
| `multiuser` | Several users | A list of `User`, or of `{"id": ...}` | A list of `User` | `[]` | No, though the Quickbase interface can make one |
| `file` | An attachment | [`FileUpload`](guides/files.md) | [`FileAttachment`](reference/files.md#FileAttachment) | `None` | No |
| `address` | An address, as display text | A mapping of its parts, such as `{"city": "Hartford"}`. See [Addresses](#addresses) | `str` | `""` | No |

A query only returns a table's default fields unless you pass `select`, and built-in fields such as
`Record Owner` may not be among them.

## Types you can't create

Fields of these types exist, but [`create_field()`](reference/fields.md#Table-create_field) refuses them:

- `recordid` is the built-in `Record ID#` field.
- `dblink` is the list of child records that a [relationship](guides/schema.md#linking-tables-with-a-relationship)
  adds to the parent.

## Field settings

`properties` holds any other settings, and is sent as it is. Quickbase refuses a key it doesn't know
with [`BadRequestError`](reference/errors.md#BadRequestError), rather than ignoring it. These were accepted and kept, and Quickbase has more:

| Key | Tested on | Example |
|---|---|---|
| `decimalPlaces` | `numeric` | `2` |
| `doesTotal` | `numeric` | `True` |
| `currencySymbol` | `currency` | `"€"` |
| `maxLength` | `text` | `10` |
| `defaultValue` | `text` | `"Open"` |
| `comments` | `text` | `"A note about this field"` |
| `numLines` | `text-multi-line` | `3` |
| `appearsAs` | `url` | `"Link"` |
| `allowNewChoices` | `text-multiple-choice` | `False`, so a value outside `choices` is refused. It's on by default |
| `sortAsGiven` | `text-multiple-choice` | `True` |

```python
tasks = qb.app("bq1234567").table("Tasks")

budget = tasks.create_field("Budget", "numeric", properties={"decimalPlaces": 2})
print(budget.decimal_places, budget.raw["properties"])
```

`decimalPlaces` only changes how a number is displayed: Quickbase still stores `1.5` in a field set to
0 places. `Field.raw` holds everything Quickbase returned for a field, including settings the SDK has
no attribute for.

[`Field`](reference/fields.md#Field) reads the common settings back as attributes, and a [schema plan](guides/schema.md#planning-changes-before-making-them)'s
[`CreateField`](reference/schema-plans.md#CreateField) and [`UpdateField`](reference/schema-plans.md#UpdateField) set them by the same names. A plan blocks a setting on a type it
doesn't fit, and finds one the field already has to be no change. Each was set and read back live:

| Name | Quickbase's name | Fits | What it does |
|---|---|---|---|
| `default` | `defaultValue` | Any type but a formula | The value a new record starts with, as text, such as `"Open"`, `"5"`, or `"1"` for a checked checkbox |
| `default_today` | `defaultToday` | `date` | A new record starts with today's date |
| `default_current_user` | `defaultKind` | `user` | A new record starts with the person who adds it |
| `allow_new_choices` | `allowNewChoices` | `text-multiple-choice`, `multitext` | People may add their own choices |
| `decimal_places` | `decimalPlaces` | `numeric`, `currency`, `percent` | Decimal places shown |
| `thousands_separators` | `commaStart` | `numeric`, `currency`, `percent` | Shows separators, such as 1,000 |
| `blank_is_zero` | `blankIsZero` | `numeric`, `currency`, `percent` | Calculations treat an empty number as 0 |
| `totals` | `doesTotal` | `numeric`, `currency`, `percent` | Reports show its total |
| `averages` | `doesAverage` | `numeric`, `currency`, `percent` | Reports show its average |
| `currency_symbol` | `currencySymbol` | `currency` | The symbol it shows, such as `€` |
| `max_length` | `maxLength` | `text`, `text-multi-line` | The most characters it takes, where 0 is no limit |
| `lines` | `numLines` | `text-multi-line` | How many lines its box shows on forms. Quickbase refuses it on `text` |
| `append_only` | `appendOnly` | `text-multi-line`, `rich-text` | Each change adds a dated entry instead of replacing the text |
| `link_text` | `appearsAs` | `url`, including a formula button | The text the link shows instead of its address |
| `max_versions` | `maxVersions` | `file` | How many versions of a file a record keeps, 1 to 1,000. A new field keeps 3, and the oldest is removed past that |
| `keep_all_versions` | `versionMode` | `file` | Keeps every version, whatever `max_versions` says |

On a client with a [policy](policies/index.md), a user field's `default` reads as empty, because it would
name a person.

A few settings go beside `properties` rather than inside it, and Quickbase refuses them inside it.
[`create_field()`](reference/fields.md#Table-create_field), [`update_field()`](reference/fields.md#Table-update_field), and [`ensure_field()`](reference/fields.md#Table-ensure_field) take them as arguments:

| Argument | Quickbase's name | What it does |
|---|---|---|
| `help_text` | `fieldHelp` | Help shown beside the field on forms. `Field.help_text` reads it back |
| `bold` | `bold` | Shows the field's values in bold |
| `no_wrap` | `noWrap` | Keeps the field's values on one line |
| `find_enabled` | `findEnabled` | Includes the field in Quickbase's search box |
| `appears_by_default` | `appearsByDefault` | Returns the field from a query without `select` |
| `add_to_forms` | `addToForms` | Adds the field to the table's forms. Only `create_field()` takes it, as Quickbase never reports it |

`Field.bold`, `Field.no_wrap`, and `Field.find_enabled` read the first three back.

```python
tasks.create_field("Priority", "text", help_text="High, Medium, or Low", bold=True)
tasks.update_field("Priority", find_enabled=False)
```

## Addresses

An `address` field holds several parts, each a field of its own, such as `City` and `Postal Code`.
Quickbase refuses a write to the address itself, and the parts of two addresses on one table have
the same labels. So write an address as a mapping of its parts, and each goes to its own field:

```python
customers.insert(
    [
        {
            "Name": "Acme",
            "Billing Address": {
                "street_1": "1 Main St",
                "city": "Hartford",
                "region": "Connecticut",
                "postal_code": "06103",
            },
        }
    ]
)
```

The parts are `street_1`, `street_2`, `city`, `region`, `postal_code`, and `country`, and `state` and
`zip` work too. A part left out keeps its value, and `None` clears it. `region` only takes Quickbase's
list of US states, such as `Connecticut` rather than `CT`, and `country` starts as `United States`.
The address reads back as one line of text, such as `1 Main St, Hartford, Connecticut 06103`.
`Field.address_parts` gives each part's field ID, to read the parts on their own, and a part's
`Field.address_field_id` names its address.
