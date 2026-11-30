# Fixture: the code the rule linear-search-in-sort-key must FIRE on.
#
# A next(... for ... if ...) scan inside the sort key: O(n) per comparison key, O(n^2) overall.


def order_steps(steps, positions):
    steps.sort(key=lambda s: next(p["index"] for p in positions if p["step_id"] == s["id"]))
    return steps
