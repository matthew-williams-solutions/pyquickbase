preview = await tasks.preview_insert(
    [
        {"Title": "Inspect site"},
        {"Title": "Order steel", "Hours": 3},
    ]
)
print(len(preview.records))
