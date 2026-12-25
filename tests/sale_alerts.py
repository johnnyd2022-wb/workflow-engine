"""What Notifications lists as sales still needing a batch match, read as the page reads it."""


def sale_alerts(client) -> list[tuple[str, str]]:
    """``(title, description)`` of each sale alert in GET /api/core/system-findings."""
    response = client.get("/api/core/system-findings")
    assert response.status_code == 200, response.get_json()
    return [
        (alert["title"], alert["description"])
        for finding in response.get_json()["findings"]
        if finding["check_id"] == "inventory.stock_integrity"
        for alert in finding["data"]["system_alerts"]
        if alert["id"].startswith("sale:")
    ]
