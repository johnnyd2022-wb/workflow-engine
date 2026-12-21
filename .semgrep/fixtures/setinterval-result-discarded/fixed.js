// Fixture: the code the rule setinterval-result-discarded must stay SILENT on.
//
// Every form that keeps the ID, so clearInterval can stop the timer on navigation.
let pollTimer = null;

function startPolling(refresh) {
  const timerId = setInterval(refresh, 30000);
  return timerId;
}

function restartPolling(refresh) {
  stopPolling();
  pollTimer = setInterval(refresh, 30000);
}

function startWindowPolling(refresh) {
  window.pollTimer = setInterval(refresh, 30000);
}

function startPageTimer(page, refresh) {
  page.timer = setInterval(refresh, 30000);
}

function stopPolling() {
  clearInterval(pollTimer);
}
