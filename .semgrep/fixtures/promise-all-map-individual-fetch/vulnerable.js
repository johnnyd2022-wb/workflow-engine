// Fixture: the code the rule promise-all-map-individual-fetch must FIRE on.
//
// One HTTP request per row, each fetched by its ID, although the list endpoint already ran.
async function loadOrderDetails(orders) {
  return Promise.all(
    orders.map(async (order) => {
      const detail = await api.getOrder(order.id);
      return detail;
    }),
  );
}
