# Fixture: the code the rule linear-search-in-sort-key must stay SILENT on.
#
# Build the lookup once, then sort by a dict read.


def order_steps(steps, positions):
    index_by_step = {p["step_id"]: p["index"] for p in positions}
    steps.sort(key=lambda s: index_by_step[s["id"]])
    return steps
