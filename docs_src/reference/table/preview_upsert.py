preview = await tasks.preview_upsert(
    [
        {"Code": "T-1", "Status": "Done"},
        {"Code": "T-3", "Status": "Done"},
        {"Code": "T-9", "Title": "Inspect site"},
    ],
    merge_on="Code",
)
print(len(preview.created))
print([c.record_id for c in preview.changes])
print(preview.unchanged_ids)
