// Fixture: the code the rule sequential-independent-awaits must stay SILENT on.
//
// Independent requests run together.
async function loadHome() {
  const [orders, stock] = await Promise.all([api.listOrders(), api.listStock()]);
  render(orders, stock);
}

// The second await uses the first one's result, so the order matters.
async function loadDetail(id) {
  const order = await api.getOrder(id);
  const lines = await api.listLines(order.id);
  return lines;
}

async function loadWithArgument(id) {
  const customerId = await api.customerFor(id);
  const customer = await api.getCustomer(customerId);
  return customer;
}

// Reading the body of a response is a method on the first await's result.
async function loadJson(url) {
  const response = await fetch(url);
  const data = await response.json();
  return data;
}

// The first result can be anywhere in the second call's arguments.
async function loadLinesFor(id) {
  const order = await api.getOrder(id);
  const lines = await api.listLines(id, order.id);
  return lines;
}

async function loadTotalsFor(id) {
  const order = await api.getOrder(id);
  const totals = await api.sumLines(id, order);
  return totals;
}
