# Fixture: the code the rule repository-get-in-for-loop must stay SILENT on.
#
# One batched repository call before the loop; the loop only reads the dict.


def load_inputs(inventory_repo, org_id, item_ids):
    by_id = {item.id: item for item in inventory_repo.get_inventory_items_by_ids(item_ids, org_id)}
    items = []
    for item_id in item_ids:
        item = by_id.get(item_id)
        if item is not None:
            items.append(item)
    return items
