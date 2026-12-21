// Fixture: the code the rule sequential-independent-awaits must FIRE on.
//
// The second request does not use the first one's result, yet it waits for it.
async function loadHome() {
  const orders = await api.listOrders();
  const stock = await api.listStock();
  render(orders, stock);
}

// Arguments that are not the first request's result do not make the second one dependent.
async function loadSite(siteId) {
  const site = await api.getSite(siteId);
  const stock = await api.listStock(siteId, 50);
  render(site, stock);
}
