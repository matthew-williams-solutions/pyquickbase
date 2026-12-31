snapshot = await app.snapshot()
tasks_id = next(
    table.id
    for table in snapshot.tables
    if table.name == "Job Tasks"
)
print(len(snapshot.fields[tasks_id]))
print(snapshot.relationships_complete)
