// Fixture: the code the rule await-in-map-without-promise-all must FIRE on.
//
// The async callback's promises are returned, and each await runs on its own with nothing
// collecting them, so a caller that expects the loaded rows gets an array of promises.
function loadRows(ids) {
  return ids.map(async (id) => {
    const row = await api.getRow(id);
    return row;
  });
}
