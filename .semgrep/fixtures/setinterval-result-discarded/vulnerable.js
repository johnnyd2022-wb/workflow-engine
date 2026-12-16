// Fixture: the code the rule setinterval-result-discarded must FIRE on.
//
// The timer's ID is thrown away, so navigating away from the page cannot stop it.
function startPolling(refresh) {
  setInterval(refresh, 30000);
}
