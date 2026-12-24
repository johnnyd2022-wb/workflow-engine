// The history of one stock item, batch or workflow, shared by every screen that shows it.
// The server sends the newest entries, oldest first, and says how many older ones it left out;
// `place` puts that on screen at the old end of the list, with a button to load them.
(function () {
  'use strict';

  function fetchPage(type, id, offset) {
    var url = '/api/core/entities/' + encodeURIComponent(type) + '/' + encodeURIComponent(id) + '/story';
    return fetch(url + (offset ? '?offset=' + offset : ''), { credentials: 'same-origin' }).then(function (response) {
      if (!response.ok) throw new Error('story ' + response.status);
      return response.json();
    });
  }

  function load(type, id) {
    return fetchPage(type, id, 0).then(function (data) {
      var history = { events: data.events || [], older: data.older || 0 };
      var offset = data.returned || 0;
      history.loadOlder = function () {
        return fetchPage(type, id, offset).then(function (page) {
          // Something recorded since the last page moves the offset, so a page can repeat entries.
          var seen = new Set(history.events.map(function (event) { return event.id; }));
          var fresh = (page.events || []).filter(function (event) { return !seen.has(event.id); });
          history.events = fresh.concat(history.events);
          history.older = page.older || 0;
          offset += page.returned || 0;
        });
      };
      return history;
    });
  }

  // Call after drawing the list into `container`; `redraw` draws it again and calls this again.
  function place(container, history, oldestFirst, redraw) {
    if (!history.older) return;
    var note = document.createElement('div');
    note.className = 'history-older';
    var text = document.createElement('span');
    text.setAttribute('role', 'status');
    text.textContent = history.older === 1 ? '1 older entry not shown' : history.older + ' older entries not shown';
    var button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'Show older';
    button.addEventListener('click', function () {
      button.disabled = true;
      history.loadOlder().then(function () {
        if (!container.isConnected) return;
        redraw();
        var next = container.querySelector('.history-older button');
        if (!next) container.tabIndex = -1;
        (next || container).focus({ preventScroll: true });
      }).catch(function () {
        button.disabled = false;
        text.textContent = 'Could not load older entries';
      });
    });
    note.append(text, button);
    var list = container.querySelector('ol');
    if (oldestFirst) list.before(note);
    else list.after(note);
  }

  window.EntityHistory = { load: load, place: place };
})();
