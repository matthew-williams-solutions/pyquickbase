preview = await tasks.preview_insert(
    [{"Title": "Inspect site", "Status": "Open"}]
)
print(preview.records[0].fields)
