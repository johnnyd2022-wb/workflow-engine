/* The credit note sheet (SALES-NX-CREDIT-UI): write, approve, void or delete a credit note against a biz-e
   invoice. It opens on top of the invoice sheet, whose helpers it uses (js/invoice-sheet.js), with

     crm-credit-open       detail {invoice, credits, settings, credit}: `credit` is null for a new one

   and answers crm-invoice-credited when something was saved, so the invoice and lists reload.

   A credit note is money. The server never moves stock for one: a credited product then waits under
   "Did stock come back?" on the Sales overview. */

// `var`, not `const`: an in-app visit runs this file again in the same window, where `const` throws.
var COUNTS_AS_CREDIT = ['AUTHORISED', 'PAID'];

// Which invoice line a credited one came off: the closest match first. The server caps a product's units
// across its lines, so what no line matches closely still uses up the rest of that product. A line with no
// product is only ever matched by both its words and its price: an added "Freight" of $5 isn't the freight.
var sameProduct = (a, b) => (a.product_mapping_id || null) === (b.product_mapping_id || null);
var samePrice = (a, b) => Number(a.unit_amount) === Number(b.unit_amount);
var CREDITED_FROM = [
  (line, credited) => sameProduct(line, credited) && samePrice(line, credited) && (line.description || '') === (credited.description || ''),
  (line, credited) => Boolean(line.product_mapping_id) && sameProduct(line, credited) && samePrice(line, credited),
  (line, credited) => Boolean(line.product_mapping_id) && sameProduct(line, credited),
];

// How much of each invoice line approved credit notes have used up.
function creditedByLine(lines, credits) {
  const taken = lines.map(() => 0);
  const credited = credits.filter((credit) => COUNTS_AS_CREDIT.includes(credit.status))
    .flatMap((credit) => (credit.line_items || []).map((line) => ({ line, left: Number(line.quantity || 0) })));
  for (const matches of CREDITED_FROM) {
    for (const from of credited) {
      lines.forEach((line, index) => {
        if (from.left <= 0 || !matches(line, from.line)) return;
        const take = Math.min(from.left, Number(line.quantity || 0) - taken[index]);
        taken[index] = Number((taken[index] + take).toFixed(4));
        from.left = Number((from.left - take).toFixed(4));
      });
    }
  }
  return taken;
}

// One row per invoice line, with how much of it is still there to credit.
function creditRows(invoice, credits) {
  const lines = invoice.line_items || [];
  const used = creditedByLine(lines, credits);
  return lines.map((line, index) => {
    const sold = Number(line.quantity || 0);
    const taken = used[index];
    return {
      key: crypto.randomUUID(), line_id: line.id || null, extra: false, product_mapping_id: line.product_mapping_id || null, description: line.description || '',
      sold, left: Number((sold - taken).toFixed(4)), quantity: '', unit_amount: String(line.unit_amount ?? 0), gst: line.tax_type !== 'NONE',
    };
  });
}

// What each line credits, worked out as the server does (bize_credit_notes._amounts): what everything credited
// of that sale comes to, less what approved credits already took, so the last unit credits exactly what is left.
function creditAmounts(invoice, credits, lines, registered) {
  const taxed = (line) => (line.gst === undefined ? line.tax_type !== 'NONE' : line.gst && registered);
  const saleOf = (line, gst) => JSON.stringify([line.product_mapping_id || (line.description || '').trim(), Boolean(line.product_mapping_id), Number(line.unit_amount || 0), Boolean(gst)]);
  const plain = (quantity, line, gst) => {
    const amount = invoiceCents(quantity * Number(line.unit_amount || 0));
    return [amount, gst ? invoiceCents(amount * INVOICE_GST_RATE) : 0];
  };
  const totals = (rows) => rows.reduce((all, line) => {
    const key = saleOf(line, line.tax_type !== 'NONE');  // as it was charged, whatever was chosen
    const [quantity, amount, tax] = all[key] || [0, 0, 0];
    all[key] = [
      Number((quantity + Number(line.quantity || 0)).toFixed(4)),
      invoiceCents(amount + Number(line.line_amount || 0)), invoiceCents(tax + Number(line.tax_amount || 0)),
    ];
    return all;
  }, {});
  const sold = totals(invoice?.line_items || []);
  const credited = totals(credits.filter((credit) => COUNTS_AS_CREDIT.includes(credit.status)).flatMap((credit) => credit.line_items || []));
  return lines.map((line) => {
    const key = saleOf(line, taxed(line));
    const before = credited[key] || [0, 0, 0];
    const quantity = Number((before[0] + Number(line.quantity || 0)).toFixed(4));
    let amounts = plain(Number(line.quantity || 0), line, taxed(line));
    if (sold[key] && quantity <= sold[key][0]) {
      const whole = sold[key].slice(1);
      const upto = quantity === sold[key][0] ? whole : plain(quantity, line, taxed(line));
      amounts = upto.map((value, i) => invoiceCents(Math.max(0, Math.min(value, whole[i]) - before[i + 1])));
    }
    credited[key] = [quantity, invoiceCents(before[1] + amounts[0]), invoiceCents(before[2] + amounts[1])];
    return { amount: amounts[0], tax: amounts[1] };
  });
}

function extraCreditRow(values = {}) {
  return {
    key: crypto.randomUUID(), extra: true, counted: false, product_mapping_id: null, description: '', sold: 0, left: 0,
    quantity: '1', unit_amount: '', gst: true, ...values,
  };
}

// The parts a draft's edit is saved in, as an invoice's are.
var CREDIT_PARTS = { date: 'date', reference: 'reference', line_items: 'lines' };

function crmCreditNoteSheet() {
  let root = null;
  let openedAs = '';
  let editing = null;    // the saved draft as the form showed it: an edit sends only what differs
  let openedFrom = null;
  let requestKey = '';

  return {
    mode: '',              // '', 'view' or 'edit'
    invoice: null,
    credits: [],
    settings: {},
    credit: null,          // the credit note being seen or edited; null for a new one
    form: { date: '', reference: '', rows: [] },
    confirming: '',        // '', 'approve', 'void' or 'delete'
    saving: false,
    error: '',
    notice: '',
    canRecord: false,
    canApprove: false,

    init() {
      root = this.$root;
      this.canRecord = root.dataset.canRecord === 'true';
      this.canApprove = root.dataset.canApprove === 'true';
    },

    open(detail) {
      if (!detail?.invoice || (!detail.credit && !this.canRecord)) return;
      openedFrom = document.activeElement;
      Object.assign(this, {
        invoice: detail.invoice, credits: detail.credits || [], settings: detail.settings || {}, credit: detail.credit || null,
        confirming: '', saving: false, error: '', notice: '',
      });
      if (this.credit) this.mode = 'view';
      else this.write();
      this.$nextTick(() => root.querySelector('[role="dialog"]')?.focus({ preventScroll: true }));
    },

    get isOpen() { return this.mode !== ''; },
    get isDirty() { return this.mode === 'edit' && this.snapshot() !== openedAs; },
    snapshot() { return JSON.stringify([this.form.date, this.form.reference, this.form.rows.map((r) => [r.description, r.quantity, r.unit_amount, r.gst])]); },

    close() {
      if (this.saving) return;
      if (this.isDirty && !window.confirm('Close without saving? What you typed will be lost.')) return;
      this.mode = '';
      this.confirming = '';
      if (openedFrom?.isConnected) openedFrom.focus({ preventScroll: true });
    },

    onEscape() {
      if (!this.isOpen) return;
      if (this.confirming) { if (!this.saving) this.confirming = ''; return; }
      this.close();
    },

    cancelEdit() {
      if (!this.credit) { this.close(); return; }
      if (this.saving || (this.isDirty && !window.confirm('Leave without saving? Your changes will be lost.'))) return;
      this.error = '';
      this.mode = 'view';
    },

    money(value) { return invoiceMoney(value, this.invoice?.currency_code); },
    date(value) { return invoiceDate(value); },
    quantity(value) { return Number(value || 0).toLocaleString('en-NZ', { maximumFractionDigits: 4 }); },
    get invoiceNumber() { return this.invoice?.invoice_number || 'this invoice'; },
    get title() {
      if (!this.credit) return 'New credit note';
      if (this.mode === 'edit') return 'Edit draft credit note';
      return this.credit.number ? `Credit note ${this.credit.number}` : 'Draft credit note';
    },
    get isDraft() { return this.credit?.status === 'DRAFT'; },
    get isApproved() { return COUNTS_AS_CREDIT.includes(this.credit?.status); },
    get statusWords() { return creditStatusWords(this.credit); },
    get statusClass() { return creditStatusClass(this.credit); },
    get canVoid() { return this.isApproved && this.canApprove && this.invoice?.status === 'AUTHORISED'; },
    get waitingForApprover() { return this.isDraft && !this.canApprove; },
    get hasProducts() { return (this.credit?.line_items || []).some((line) => line.product_mapping_id); },
    lineSummary(line) { return `${this.quantity(line.quantity)} × ${this.money(line.unit_amount)}${Number(line.tax_amount) > 0 ? ' + GST' : ' · No GST'}`; },

    // ── the form ─────────────────────────────────────────────────
    write() {
      if (this.saving) return; // the approve question is still being checked
      this.openForm();
      requestKey = crypto.randomUUID();
      this.error = '';
      this.notice = '';
      this.mode = 'edit';
    },

    openForm() {
      const today = invoiceToday();
      this.form = {
        date: this.credit?.date || (this.invoice.date > today ? this.invoice.date : today),
        reference: this.credit?.reference || '', rows: this.rowsFor(this.credit?.line_items || []),
      };
      openedAs = this.snapshot();
      editing = this.payload();
    },

    // The invoice's lines with what these credit of each, then anything else they credit as its own amount.
    rowsFor(lines) {
      const rows = creditRows(this.invoice, this.credits);
      for (const line of lines) {
        // A saved line doesn't say which of two identical invoice lines it came off: take one with that many left.
        const fits = (row) => row.left >= Number(line.quantity);
        const [same] = rows.filter((row) => !row.extra && row.quantity === '' && row.product_mapping_id === (line.product_mapping_id || null)
          && row.description === line.description && Number(row.unit_amount) === Number(line.unit_amount) && row.gst === line.gst)
          .sort((a, b) => fits(b) - fits(a) || (fits(a) ? a.left - b.left : b.left - a.left));
        if (same) same.quantity = String(line.quantity);
        else rows.push(this.amountRow(line));
      }
      return rows;
    },

    // What a line credits, as an amount of its own: no invoice line is like it.
    amountRow(line) {
      return extraCreditRow({
        counted: Boolean(line.product_mapping_id) || Number(line.quantity) !== 1,  // its quantity needs showing
        product_mapping_id: line.product_mapping_id || null, description: line.description || '',
        quantity: String(line.quantity), unit_amount: String(line.unit_amount), gst: line.gst,
      });
    },

    // The invoice as it is now, with what was typed. Each quantity stays on the invoice line it was typed against,
    // never on one that only looks the same. A line can keep its id and become another product or price: what was
    // typed was never meant for that, so it is left out, and `changed` and `gone` name it for the person.
    keepTyped(typed) {
      const rows = creditRows(this.invoice, this.credits);
      const sold = (row) => JSON.stringify([row.product_mapping_id, Number(row.unit_amount), row.gst, row.description]);
      const [changed, gone] = [[], []];
      for (const row of typed) {
        const now = !row.extra && rows.find((other) => other.line_id && other.line_id === row.line_id);
        if (row.extra) rows.push(row);
        else if (now && sold(now) === sold(row)) Object.assign(now, { key: row.key, quantity: row.quantity });
        else if (Number(row.quantity)) (now ? changed : gone).push(`“${row.description}”`);
      }
      return { rows, changed, gone };
    },

    // Someone saved this draft while it was being edited. The form takes on what they changed, keeps what was
    // changed here, and says both, so that saving again is a choice. As on an invoice (invoice-sheet.js).
    async takeOnTheirChanges() {
      const [before, hadGst] = [editing, this.gstRegistered];
      if (!(await this.reload())) return '';
      const [mine, typed] = [this.payload(), this.form.rows]; // read now: it could still be typed in while the draft loaded
      if (!this.isDraft) {
        this.mode = 'view';
        return `This credit note is now ${this.statusWords.toLowerCase()}, so your changes weren’t saved.`;
      }
      this.openForm();
      const theirs = invoicePartsChanged(before, editing, CREDIT_PARTS);
      const ours = invoicePartsChanged(before, mine, CREDIT_PARTS);
      const both = ours.filter((part) => theirs.includes(part));
      if (ours.includes('date')) this.form.date = mine.date;
      if (ours.includes('reference')) this.form.reference = mine.reference || '';
      const kept = ours.includes('line_items') ? this.keepTyped(typed) : { rows: this.form.rows, changed: [], gone: [] };
      this.form.rows = kept.rows;
      const gstMoved = hadGst !== this.gstRegistered;
      const what = theirs.length || !gstMoved
        ? `Someone changed ${theirs.length ? `the ${invoicePartWords(theirs, CREDIT_PARTS)}` : 'this credit note'}`
        : `Whether ${this.invoiceNumber} has GST changed`;
      const words = [`${what} while you had it open. Nothing was saved.`];
      if (gstMoved) words.push(`${this.invoiceNumber} ${this.gstRegistered ? 'now has' : 'no longer has'} GST, so this credit note comes to ${this.money(this.total)}.`);
      if (both.includes('line_items')) words.push(`Their lines come to ${this.money(this.credit.total)}.`);
      if (kept.changed.length) words.push(`${kept.changed.join(', ')} changed on the invoice, so enter how many to credit again.`);
      if (kept.gone.length) words.push(`${kept.gone.join(', ')} ${kept.gone.length > 1 ? 'are' : 'is'} no longer on the invoice, so ${kept.gone.length > 1 ? 'they were' : 'it was'} taken out.`);
      if (kept.changed.length || kept.gone.length) words.push('Check the credit note, then save again, or cancel to keep theirs.');
      else words.push(both.length ? `Save again to use your ${invoicePartWords(both, CREDIT_PARTS)}, or cancel to keep theirs.` : 'What you typed is still here. Check the credit note, then save again.');
      return words.join(' ');
    },

    // A credit gives back GST when its invoice could charge it, whatever the settings say now. An invoice from
    // before that was kept goes by the settings, or by GST it did charge (bize_invoices.issued_gst_registration).
    get gstRegistered() {
      if (typeof this.invoice?.issuer_gst_registered === 'boolean') return this.invoice.issuer_gst_registered;
      return this.settings.gst_registered === true || Number(this.invoice?.total_tax) > 0;
    },
    get soldRows() { return this.form.rows.filter((row) => !row.extra); },
    get extraRows() { return this.form.rows.filter((row) => row.extra); },
    get canCreditEverything() { return this.soldRows.some((row) => row.left > 0 && Number(row.quantity) !== row.left); },
    creditEverything() { this.soldRows.forEach((row) => { if (row.left > 0) row.quantity = String(row.left); }); },
    soldWords(row) {
      const words = `${this.quantity(row.sold)} sold at ${this.money(row.unit_amount)}`;
      if (row.left <= 0) return `${words} · all credited`;
      return row.left < row.sold ? `${words} · ${this.quantity(row.left)} left to credit` : words;
    },

    addAmount() {
      const row = extraCreditRow();
      this.form.rows.push(row);
      this.$nextTick(() => root.querySelector(`[data-row="${row.key}"] input`)?.focus());
    },
    removeAmount(row) { this.form.rows = this.form.rows.filter((r) => r.key !== row.key); },

    get amounts() { return creditAmounts(this.invoice, this.credits, this.chosen, this.gstRegistered); },
    // A line with no quantity isn't being credited; an amount nobody filled in is left out.
    get chosen() {
      return this.form.rows.filter((row) => (row.extra ? row.description.trim() || String(row.unit_amount).trim() : String(row.quantity).trim() && Number(row.quantity) !== 0));
    },
    get subtotal() { return invoiceCents(this.amounts.reduce((sum, row) => sum + row.amount, 0)); },
    get gstTotal() { return invoiceCents(this.amounts.reduce((sum, row) => sum + row.tax, 0)); },
    get total() { return invoiceCents(this.subtotal + this.gstTotal); },

    // Approved credits come off what can still be credited; drafts don't count until they are approved.
    get leftToCredit() {
      const approved = this.credits.filter((c) => COUNTS_AS_CREDIT.includes(c.status)).reduce((sum, c) => sum + Number(c.total || 0), 0);
      return Math.max(0, invoiceCents(Number(this.invoice?.total || 0) - approved));
    },

    // What's wrong, and the field to put the cursor in.
    problem() {
      if (!this.form.date) return ['Enter the credit note date.', '[data-credit-date]'];
      if (this.invoice.date && this.form.date < this.invoice.date) return ['The date can’t be before the invoice’s.', '[data-credit-date]'];
      for (const row of this.chosen) {
        const at = (field) => `[data-row="${row.key}"] [data-field="${field}"]`;
        const name = row.description.trim() || 'The amount you added';
        if (row.extra && !row.description.trim()) return ['Say what the amount is for.', at('desc')];
        if (!(Number(row.quantity) > 0)) return [`${name}: enter a quantity above 0.`, at('quantity')];
        if (!row.extra && Number(row.quantity) > row.left) {
          return [`${name}: ${row.left > 0 ? `only ${this.quantity(row.left)} can be credited` : 'it is already all credited'}.`, at('quantity')];
        }
        if (row.extra && !(String(row.unit_amount).trim() && Number(row.unit_amount) > 0)) return [`${name}: enter an amount above 0.`, at('price')];
      }
      if (!this.chosen.length) return ['Enter how many to credit, or add an amount.', '[data-row] [data-field="quantity"]'];
      if (this.total > this.leftToCredit) return [`Only ${this.money(this.leftToCredit)} is left to credit on this invoice.`, null];
      return null;
    },

    payload() {
      return {
        date: this.form.date, reference: this.form.reference.trim() || null,
        line_items: this.chosen.map((row) => ({
          product_mapping_id: row.product_mapping_id, description: row.description.trim(), quantity: String(row.quantity),
          unit_amount: String(row.unit_amount), gst: row.gst,
        })),
      };
    },

    // Whether the saved lines still suit the invoice. If they now come to another total than the one on screen, or
    // credit a product the invoice has since lost, any save sends them, so that what's saved is what was seen.
    get linesFit() {
      const sold = (this.invoice.line_items || []).map((line) => line.product_mapping_id);
      return this.approvedTotal === Number(this.credit.total)
        && (this.credit.line_items || []).every((line) => !line.product_mapping_id || sold.includes(line.product_mapping_id));
    },

    async save() {
      if (this.saving) return;
      const wrong = this.problem();
      this.error = wrong ? wrong[0] : '';
      if (wrong) { if (wrong[1]) root.querySelector(wrong[1])?.focus(); return; }
      let body = this.payload();
      if (this.credit) {
        const parts = invoicePartsChanged(editing, body, CREDIT_PARTS);
        if (!parts.includes('line_items') && !this.linesFit) parts.push('line_items');
        // Saving also moves a draft to its invoice's customer, so that is a reason to save with nothing typed.
        if (!parts.length && this.credit.contact_id === this.invoice.contact_id) { this.mode = 'view'; return; }
        body = Object.fromEntries(parts.map((part) => [part, body[part]]));
        body.seen = { updated_at: this.credit.updated_at, gst_registered: this.gstRegistered };
      }
      this.saving = true;
      try {
        const data = this.credit
          ? await CRMAPI.updateCreditNote(this.credit.id, body, requestKey)
          : await CRMAPI.createCreditNote(this.invoice.id, body, requestKey);
        this.credit = data.credit_note;
        this.notice = 'Draft saved. It doesn’t count until it is approved.';
        this.mode = 'view';
        this.changed();
      } catch (e) {
        this.error = e.message || 'The credit note could not be saved. Try again.';
        if (e.body?.code === 'changed_elsewhere') {
          try { this.error = (await this.takeOnTheirChanges()) || this.error; } catch (_) { /* the reason is already on screen */ }
          this.changed();
        }
      } finally {
        this.saving = false;
      }
    },

    // ── confirmations ────────────────────────────────────────────
    // The credit note, its invoice and the settings as they are now, not as they were when this opened.
    async reload() {
      const id = this.credit.id;
      const [invoice, notes, settings] = await Promise.all([
        CRMAPI.getInvoice(this.invoice.id), CRMAPI.getInvoiceCreditNotes(this.invoice.id), CRMAPI.getInvoiceSettings(),
      ]);
      const credit = (notes.credit_notes || []).find((note) => note.id === id);
      if (this.credit?.id !== id) return false;  // closed, or another one opened, meanwhile
      Object.assign(this, { invoice: invoice.invoice, credits: notes.credit_notes || [], settings: settings.settings || {} });
      if (!credit) throw new Error('Someone deleted this draft.');
      this.credit = credit;
      return true;
    },

    async ask(action) {
      if (this.saving) return;
      this.error = '';
      this.notice = '';
      requestKey = crypto.randomUUID();
      if (action !== 'delete') {
        const before = this.credit.updated_at;
        this.saving = true;
        try {
          if (!(await this.reload())) return;
        } catch (e) {
          this.error = e.message || 'This credit note could not be checked. Try again.';
          return;
        } finally {
          this.saving = false;
        }
        if (!this.isOpen) return;
        // Changed by someone else since it was opened: show it as it is now before asking anything.
        if (this.credit.updated_at !== before || !(action === 'approve' ? this.isDraft : this.canVoid)) {
          this.error = 'This credit note or its invoice changed since you opened it. Check it, then try again.';
          this.changed();
          return;
        }
      }
      this.confirming = action;
    },

    // What the approve question is built from. The server refuses if any of it has changed.
    get shown() {
      return {
        updated_at: this.credit.updated_at, invoice_status: this.invoice.status,
        amount_due: this.invoice.amount_due, gst_registered: this.gstRegistered,
        amount: this.approvedTotal,
      };
    },

    // Approving works the amounts out again, from what is credited already, what each line was set to and
    // whether the invoice was issued under a GST registration.
    get approvedTotal() {
      const amounts = creditAmounts(this.invoice, this.credits, this.credit?.line_items || [], this.gstRegistered);
      return invoiceCents(amounts.reduce((sum, line) => sum + line.amount + line.tax, 0));
    },

    get confirmTitle() {
      return { approve: 'Approve this credit note?', void: `Void ${this.credit?.number || 'this credit note'}?`, delete: 'Delete this draft?' }[this.confirming] || '';
    },
    get confirmText() {
      const number = this.invoiceNumber;
      const due = Number(this.invoice?.amount_due || 0);
      if (this.confirming === 'approve') {
        const money = this.invoice?.status === 'PAID'
          ? `${number} is already paid, so pay the refund to your customer yourself. Once approved, this credit note can’t be voided.`
          : `${this.money(Math.max(0, invoiceCents(due - this.approvedTotal)))} will be left to pay on ${number}.`;
        return `It credits ${this.money(this.approvedTotal)}. ${money}${this.hasProducts ? ' No stock moves until you record what came back.' : ''}`;
      }
      return {
        void: `It stays in your records as void, and ${this.money(this.credit?.total)} is owed on ${number} again. This can’t be undone.`,
        delete: 'It has no number yet, so nothing is kept. This can’t be undone.',
      }[this.confirming] || '';
    },
    get confirmButton() {
      if (this.saving) return 'Working…';
      return { approve: 'Approve credit note', void: 'Void credit note', delete: 'Delete draft' }[this.confirming] || '';
    },

    async confirmAction() {
      const action = this.confirming;
      if (!action || this.saving) return;
      this.saving = true;
      this.error = '';
      try {
        if (action === 'delete') {
          await CRMAPI.deleteCreditNote(this.credit.id);
          this.mode = '';
        } else {
          this.credit = (await CRMAPI.creditNoteAction(this.credit.id, action, requestKey, action === 'approve' ? { shown: this.shown } : {})).credit_note;
          this.notice = action === 'void' ? 'This credit note is void.' : `Approved as ${this.credit.number}. Print or download it to send to your customer.`;
        }
        this.confirming = '';
        this.changed();
      } catch (e) {
        this.error = e.message || 'That did not work. Try again.';
        if (e.status === 409) {
          this.confirming = '';
          try { await this.reload(); } catch (_) { /* the reason is already on screen */ }
          this.changed();
        }
      } finally {
        this.saving = false;
      }
    },

    get printUrl() { return this.credit ? `/crm/credit-notes/${encodeURIComponent(this.credit.id)}/print` : '#'; },
    async download() {
      this.error = '';
      try {
        await saveInvoicePdf(CRMAPI.creditNotePdfUrl(this.credit.id), this.credit.number || 'draft-credit-note');
      } catch (e) {
        this.error = e.message || 'The PDF could not be made. Try again.';
      }
    },

    changed() { window.dispatchEvent(new CustomEvent('crm-invoice-credited', { detail: { invoice_id: this.invoice.id } })); },
    // The invoice sheet reloaded what this one was opened with.
    refresh(detail) {
      if (!this.isOpen || detail?.invoice?.id !== this.invoice?.id) return;
      this.invoice = detail.invoice;
      this.credits = detail.credits || [];
    },
  };
}
