// Fixture: the code the rule promise-all-map-individual-fetch must stay SILENT on.
//
// One bulk request for every ID, instead of one request per row.
async function loadOrderDetails(orders) {
  const details = await api.getOrders(orders.map((order) => order.id));
  return details;
}

// Concurrent requests that do not fetch a row by its ID are not the N+1 pattern.
async function loadSummaries(sections) {
  return Promise.all(sections.map(async (section) => await api.getSummary(section)));
}
