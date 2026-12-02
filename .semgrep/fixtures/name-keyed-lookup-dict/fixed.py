# Fixture: the code the rule name-keyed-lookup-dict must stay SILENT on.
#
# The fix: key the lookup on the row's id, or on the foreign key it is resolved through.
from collections import defaultdict


def profiles_by_output(profiles):
    return {p.source_output_id: p for p in profiles if p.is_active}


def lots_by_output(items):
    lots = defaultdict(list)
    for item in items:
        lots[item.source_output_id].append(item)
    return lots


def outputs_by_id(outputs):
    return {o["id"]: o["unit"] for o in outputs}
