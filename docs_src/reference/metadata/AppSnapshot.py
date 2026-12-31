from pyquickbase import Policy, allow

snapshot = await app.snapshot()
reads = Policy(rules=[allow.read("Job Tasks", ["Title"])])
writes = Policy(rules=[allow.update("Job Tasks", ["Status"])])
# Neither contacts Quickbase again.
for bound in (
    reads.bind(snapshot),
    writes.bind(snapshot),
):
    offers = bound.offers("Job Tasks")
    print([item.name for item in offers.updatable])
