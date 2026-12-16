/* Sales-to-batch matching (plan 1.1): hybrid review list and manual assignment.
   The server enforces the rules (quantities must add up, whole bottles, batch must be the
   mapped product); this component only presents them. */
function crmMatching() {
  return {
    loading: true,
    error: null,
    notice: null,
    mode: 'fifo',
    pending: [],
    toAssign: [],
    unmatched: [],
    products: [], // [{ source_output_id, label }]: every finished product, labelled "Workflow – Output" when names collide
    productChoice: {}, // { [mapping id]: chosen source_output_id } for lines whose mapping names no product
    picker: null, // { line, batches: [{...candidate, pick}], error }

    async init() {
      await this.load();
    },

    async load() {
      this.loading = true;
      this.error = null;
      try {
        const data = await CRMAPI.request('/matching');
        this.mode = data.mode;
        this.pending = data.pending_review || [];
        this.toAssign = data.to_assign || [];
        this.unmatched = data.unmatched || [];
        this.products = data.products || [];
      } catch (e) {
        this.error = e.message;
      } finally {
        this.loading = false;
      }
    },

    modeLabel() {
      return { fifo: 'FIFO (automatic)', hybrid: 'Hybrid (automatic, with review)', manual: 'Manual (you pick each batch)' }[this.mode] || this.mode;
    },

    fmtDate(iso) {
      if (!iso) return '—';
      const d = new Date(iso);
      return isNaN(d) ? iso : d.toLocaleDateString('en-NZ', { day: 'numeric', month: 'short', year: 'numeric' });
    },

    // What a person reads for a product: its label says which workflow when two share a name.
    productLabel(line) {
      return line.product_label || line.product_name || 'Unnamed product';
    },

    fixLink(line) {
      if (line.reason === 'unmapped') {
        const phrase = line.description || line.item_code || '';
        return `/crm/configuration?map=${encodeURIComponent(phrase)}`;
      }
      if (line.reason === 'invalid_quantity') return '/crm';
      return '/core/inventory/add';
    },

    fixLabel(line) {
      if (line.reason === 'unmapped') return 'Map product';
      if (line.reason === 'invalid_quantity') return 'Review invoice';
      return 'Receive stock';
    },

    unmatchedReason(line) {
      if (line.reason === 'unmapped') return 'No product mapping';
      if (line.reason === 'invalid_quantity') return 'Invoice line has no valid positive quantity';
      if (line.reason === 'awaiting_assignment') return 'Waiting for a batch choice';
      if (line.reason === 'needs_product') return line.message || 'Pick which product this mapping sells';
      if (line.reason === 'returned_conflict') return line.message || 'Some of this sale came back before Xero changed it';
      if (line.reason === 'awaiting_replay') return 'Stock is available; matching needs to be re-run';
      if (line.reason === 'allocation_mismatch') return `Needs ${line.quantity || '—'}; ${line.available} allocated to batches`;
      return `Needs ${line.quantity || '—'}; ${line.available} available`;
    },

    async confirm(line) {
      try {
        await CRMAPI.request('/matching/confirm', { method: 'POST', body: { invoice_id: line.invoice_id, line_key: line.line_key } });
        this.notice = `Confirmed ${line.invoice_number || 'sale'}.`;
        await this.load();
      } catch (e) { this.error = e.message; }
    },

    // Pick again for a line that already has batches: the whole quantity it took, less any units
    // the customer sent back (those stay on their batches).
    repick(line) {
      const took = line.batches.reduce((s, b) => s + Number(b.quantity), 0);
      return this.openPicker({ ...line, quantity: took - Number(line.returned || 0) });
    },

    // A line some of which came back before it changed: batches for the units not returned.
    pickRest(line) {
      return this.openPicker({ ...line, quantity: line.to_pick, batches: [] });
    },

    async openPicker(line) {
      this.error = null;
      try {
        if (!line.source_output_id) {
          this.error = 'Pick which product this sale is for first.';
          return;
        }
        // Ask for this line's candidates: a batch it holds offers the units choosing again frees.
        const query = new URLSearchParams({ source_output_id: line.source_output_id });
        if (line.invoice_id && line.line_key) {
          query.set('invoice_id', line.invoice_id);
          query.set('line_key', line.line_key);
        }
        const data = await CRMAPI.request('/matching/candidates?' + query.toString());
        const needed = Number(line.quantity ?? (line.batches || []).reduce((s, b) => s + Number(b.quantity), 0));
        let left = needed;
        const batches = (data.batches || []).map(b => {
          const take = Math.max(0, Math.min(Number(b.available), left));
          left -= take;
          return { ...b, pick: take || '' };
        });
        this.picker = { line, needed, batches, error: null };
      } catch (e) { this.error = e.message; }
    },

    pickedTotal() {
      return (this.picker?.batches || []).reduce((s, b) => s + (Number(b.pick) || 0), 0);
    },

    async savePicker() {
      const picks = this.picker.batches.filter(b => Number(b.pick) > 0)
        .map(b => ({ inventory_item_id: b.inventory_item_id, quantity: String(b.pick) }));
      try {
        const res = await CRMAPI.request('/matching/assign', {
          method: 'POST', body: { invoice_id: this.picker.line.invoice_id, line_key: this.picker.line.line_key, picks },
        });
        this.notice = `Saved ${this.picker.line.invoice_number || 'sale'}${res.presold ? ' (pre-sold: filled from a batch made after the invoice)' : ''}.`;
        this.picker = null;
        await this.load();
      } catch (e) { this.picker.error = e.message; }
    },

    // A mapping that names a product but not its workflow output: the owner says which product it
    // is, by id. Nothing is guessed from the name.
    async setProduct(line) {
      const outputId = this.productChoice[line.product_mapping_id];
      if (!outputId || !line.product_mapping_id) {
        this.error = 'Choose a product first.';
        return;
      }
      try {
        await CRMAPI.updateProductMapping(line.product_mapping_id, { biz_e_source_output_id: outputId });
        const chosen = this.products.find(p => p.source_output_id === outputId);
        this.notice = `Mapped to ${chosen ? chosen.label : 'that product'}. Re-run matching to take its stock.`;
        delete this.productChoice[line.product_mapping_id];
        await this.load();
      } catch (e) { this.error = e.message; }
    },

    async runNow() {
      try {
        const res = await CRMAPI.request('/matching/run', { method: 'POST' });
        const s = res.summary || {};
        const needs = s.needs_product ? `, ${s.needs_product} need a product picked` : '';
        this.notice = `Matching re-run: ${s.allocated || 0} matched, ${s.awaiting_assignment || 0} waiting for a batch${needs}, ${s.auto_confirmed || 0} confirmed after review.`;
        await this.load();
      } catch (e) { this.error = e.message; }
    },
  };
}
