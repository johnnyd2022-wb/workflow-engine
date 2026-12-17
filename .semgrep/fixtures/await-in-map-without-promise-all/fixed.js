// Fixture: the code the rule await-in-map-without-promise-all must stay SILENT on.
//
// Promise.all collects the promises, so the requests run together and the caller gets rows.
async function loadRows(ids) {
  return Promise.all(
    ids.map(async (id) => {
      const row = await api.getRow(id);
      return row;
    }),
  );
}

// A synchronous callback has no await to run in sequence.
function labels(rows) {
  return rows.map((row) => row.label);
}
