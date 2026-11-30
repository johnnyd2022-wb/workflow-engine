# Fixture: the code the rule repository-get-in-for-loop must FIRE on.
#
# One repository round trip per id in the request body.


def load_inputs(inventory_repo, org_id, item_ids):
    items = []
    for item_id in item_ids:
        item = inventory_repo.get_inventory_item_by_id(item_id, org_id)
        if item is not None:
            items.append(item)
    return items
