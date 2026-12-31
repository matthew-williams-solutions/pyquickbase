from pyquickbase import tool_schema

schema = tool_schema("preview_schema_changes")
changes = schema["properties"]["changes"]
kinds = [
    item["properties"]["action"]["const"]
    for item in changes["items"]["oneOf"]
]
print(len(kinds), kinds[0])
