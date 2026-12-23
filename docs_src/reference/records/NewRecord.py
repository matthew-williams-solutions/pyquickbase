preview = await tasks.preview_upsert(
    [{"Code": "T-9", "Title": "Inspect site"}],
    merge_on="Code",
)
print(preview.created[0].fields)
