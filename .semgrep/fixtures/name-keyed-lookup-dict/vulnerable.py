# Fixture: the code the rule name-keyed-lookup-dict must FIRE on.
#
# Shapes from the AUDIT-NAME-AS-ID sweep: excise profiles keyed by product name, finished lots
# grouped by name for sale matching, workflow outputs keyed by their name.
from collections import defaultdict


def profiles_by_product(profiles):
    return {p.inventory_name.casefold(): p for p in profiles if p.is_active}


def lots_by_product(items):
    lots = defaultdict(list)
    for item in items:
        lots[item.name].append(item)
    return lots


def outputs_by_name(outputs):
    return {o["name"]: o["unit"] for o in outputs}
