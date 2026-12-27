import io

from pyquickbase import ParentMatch

await projects.create_field("Old ID", "text", unique=True)
await projects.insert([{"Name": "Site", "Old ID": "P-1"}])
await tasks.ensure_relationship(
    projects, foreign_key="Project"
)
text = io.StringIO("Title,Old Project\nPour slab,P-1\n")
match = ParentMatch("Project", "Old ID")
rows = await tasks.rows_from_file(
    text, columns={"Old Project": match}
)
print(rows.ok, rows.columns["Old Project"])
