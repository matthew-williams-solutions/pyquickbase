access = await tasks.field_access()
limited = [item for item in access if item.access != "Modify"]
print(len(limited))
