/* Edit forms that never undo what somebody else saved while they were open (app/core/utils/seen_edits.py).
     var shown = BizeEdits.open(values);     each time a form opens, for a new record too. It stands for that opening.
     var out = await BizeEdits.save({
       shown: shown,
       form: values,                         what is in the form now; leave out for a new record, which sends it all
       send: function (body) { ... },        body: the changed fields and what they showed
       current: function () { ... },         the opening on screen now, for a page that uses one form again and again
       on: element,                          or the form's own element, when each opening builds a new one
       name: 'Ring the bottle store',        what to call the record if the answer comes too late for its form
       leave: 'reload the page',             how to keep what is there, if not 'close this'
       pairs: [['quantity', 'unit']],        fields that only mean something together
     });
     out.late        the form was closed or opened again meanwhile, so leave whatever is on screen alone
     out.saved       what send() answered      out.unchanged   nothing to save, nothing sent
     out.answer      what the server said with a refusal
     out.error       words for the form        out.now         the record as it is now, if that is why it was refused
   After a refusal `shown` holds what is saved now, so saving again goes through.
   base_spa.html loads this with every page change too, so a tab open since before it existed has it. */
(function () {
  'use strict';
  function plain(value) {
    if (value == null) return '';
    return typeof value === 'string' ? value.replace(/\r\n/g, '\n').trim() : value;
  }
  function known(value) { return value == null ? null : value; }
  window.BizeEdits = {
    open: function (values) { return Object.assign({}, values); },
    changes: function (shown, form, pairs) {
      var body = {};
      var seen = {};
      Object.keys(form).forEach(function (key) {
        if (String(plain(form[key])) === String(plain(shown[key]))) return;
        body[key] = plain(form[key]) === '' ? null : form[key];
        seen[key] = known(shown[key]);
      });
      if (!Object.keys(body).length) return null;
      (pairs || []).forEach(function (pair) {
        if (pair.some(function (key) { return key in body; })) {
          pair.forEach(function (key) { seen[key] = known(shown[key]); });
        }
      });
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
    save: async function (edit) {
      function late() {
        return !!((edit.on && !edit.on.isConnected) || (edit.current && edit.current() !== edit.shown));
      }
      var body = edit.form ? this.changes(edit.shown, edit.form, edit.pairs) : undefined;
      if (body === null) return { late: false, unchanged: true };
      try {
        var saved = await edit.send(body);
        return { late: late(), saved: saved };
      } catch (err) {
        var out = { late: late(), now: this.now(err), answer: err && err.body, error: (err && err.message) || 'Could not save. Try again.' };
        // Its form has gone, so nothing else would say that what they typed was not saved.
        if (out.late && window.showNotification) {
          window.showNotification('error', (edit.name ? '“' + edit.name + '”' : 'Your last change') + ' was not saved', out.error);
        }
        if (!out.late) out.error = this.refused(err, edit.shown, edit.leave) || out.error;
        return out;
      }
    },
  };
})();
