/* Edit forms that never undo what somebody else saved while they were open (app/core/utils/seen_edits.py).
     var shown = BizeEdits.open(values);              when the form opens
     var body = BizeEdits.changes(shown, form);       on save: the changed fields and what they showed, or null
     message = BizeEdits.refused(err, shown);         on an error: words for the form, or '' if it was something else
                                                      (a third argument says how to leave, if not 'close this')
   After a refusal `shown` holds what is saved now, so saving again goes through. */
(function () {
  'use strict';
  function plain(value) {
    if (value == null) return '';
    return typeof value === 'string' ? value.replace(/\r\n/g, '\n').trim() : value;
  }
  window.BizeEdits = {
    open: function (values) { return Object.assign({}, values); },
    changes: function (shown, form) {
      var body = {};
      var seen = {};
      Object.keys(form).forEach(function (key) {
        if (String(plain(form[key])) === String(plain(shown[key]))) return;
        body[key] = plain(form[key]) === '' ? null : form[key];
        seen[key] = shown[key] == null ? null : shown[key];
      });
      if (!Object.keys(body).length) return null;
      body.seen = seen;
      return body;
    },
    // The record as it is now, when a save was refused because of it.
    now: function (err) { return err && err.body && err.body.code === 'changed_elsewhere' ? err.body.now : null; },
    refused: function (err, shown, leave) {
      var now = this.now(err);
      if (!now) return '';
      Object.assign(shown, now);
      return err.message + ' Save again to use your version, or ' + (leave || 'close this') + ' to keep what is there.';
    },
  };
})();
