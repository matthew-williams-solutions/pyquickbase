preview = await tasks.preview_upsert(
    [
        {"Code": "T-2", "Hours": 16},
        {"Code": "T-9", "Title": "Inspect site"},
    ],
    merge_on="Code",
)
change = preview.changes[0]
hours = change.fields["Hours"]
print(change.record_id, hours.before, hours.after)
print(len(preview.created))
