/* Sales-to-batch matching (plan 1.1): hybrid review list and manual assignment.
   The server enforces the rules (quantities must add up, whole bottles, batch must be the
   mapped product); this component only presents them. */
// Invoice, allocation and inventory quantities are stored to four decimal places.
function matchingQuantity(value) {
  return Number(value.toFixed(4));
}

function crmMatching() {
  return {
    loading: true,
    error: null,
    notice: null,
    mode: 'fifo',
    rows: [],
    filter: 'all',
    search: '',
    busy: false,
    opening: null,
    filters: [
      { id: 'all', name: 'All' },
      { id: 'pick', name: 'To match' },
      { id: 'review', name: 'Review' },
      { id: 'fix', name: 'Needs attention' },
    ],
    products: [], // [{ source_output_id, label }]: every finished product, labelled "Workflow – Output" when names collide
    productChoice: {}, // { [mapping id]: chosen source_output_id } for lines whose mapping names no product
    picker: null, // { line, batches: [{...candidate, pick}], error }

    async init() {
      this.$watch('search', () => this.closeHiddenPicker());
      this.$watch('filter', () => this.closeHiddenPicker());
      await this.load();
    },

    closeHiddenPicker() {
      if (this.busy) return;
      const key = this.opening || this.picker?.line.key;
      if (key && !this.subset(this.filter).some(row => row.key === key)) {
        this.opening = null;
        this.picker = null;
      }
    },

    async load() {
      this.loading = true;
      this.error = null;
      try {
        const data = await CRMAPI.request('/matching');
        this.mode = data.mode;
        this.rows = this.feed(data);
        this.products = data.products || [];
      } catch (e) {
        this.rows = [];
        this.error = e.message;
      } finally {
        this.loading = false;
      }
    },

    // Manual sales also appear in unmatched. Keep their stock warning and picker together.
    // A held edit takes priority over any review of the original allocation.
    feed(data) {
      const rows = new Map();
      const add = (line, group) => {
        const key = JSON.stringify([line.invoice_id, line.line_key]);
        const quantity = line.quantity ?? matchingQuantity(line.batches.reduce((sum, b) => sum + Number(b.quantity), 0));
        rows.set(key, { ...rows.get(key), ...line, key, group, quantity });
      };
      for (const line of data.to_assign || []) add(line, 'pick');
      for (const line of data.pending_review || []) add(line, 'review');
      for (const line of data.unmatched || []) {
        const pick = line.reason === 'awaiting_assignment' || line.conflict === 'pick_batches';
        add(line, pick ? 'pick' : 'fix');
      }
      return [...rows.values()];
    },

    get results() {
      const term = this.search.trim().toLowerCase();
      if (!term) return this.rows;
      return this.rows.filter(line => [line.invoice_number, line.item_code, line.description,
        this.productLabel(line), ...(line.batches || []).map(b => b.batch)]
        .some(value => value?.toLowerCase().includes(term)));
    },

    subset(group) {
      return group === 'all' ? this.results : this.results.filter(row => row.group === group);
    },

    clearFilters() {
      this.filter = 'all';
      this.search = '';
    },

    modeLabel() {
      return { fifo: 'Automatic FIFO', hybrid: 'Hybrid', manual: 'Manual' }[this.mode] || this.mode;
    },

    canChoose(line) {
      return line.group === 'pick' || (line.reason === 'no_stock' && this.mode === 'manual');
    },

    needed(line) {
      return matchingQuantity(Number(line.to_pick ?? (line.quantity - Number(line.returned || 0))));
    },

    modeHint() {
      return {
        fifo: 'Sales use the oldest available stock.',
        manual: 'Choose batches for each sale.',
        hybrid: 'Pre-sales and loose matches auto-confirm after review.',
      }[this.mode];
    },

    isOpen(line) {
      return this.picker?.line.key === line.key;
    },

    closePicker() {
      if (!this.busy) this.picker = null;
    },

    rowClass(line) {
      return 'mt-group-' + line.group + (this.isOpen(line) ? ' mt-open' : '');
    },

    statusLabel(line) {
      if (line.group === 'review') return 'Suggested match';
      if (line.conflict === 'pick_batches') return 'Edited after return';
      if (line.group === 'pick') return 'Ready to match';
      return {
        no_stock: 'Short on stock', unmapped: 'Unmapped item', ambiguous: 'Two mappings match', mapping_off: 'Mapping turned off', site_unclear: 'Site needed', needs_product: 'Product needed',
        returned_conflict: 'Check in Xero', invalid_quantity: 'Check quantity',
        awaiting_replay: 'Stock available', allocation_mismatch: 'Quantity changed',
      }[line.reason] || 'Needs attention';
    },

    hasFixLink(line) {
      return ['unmapped', 'ambiguous', 'mapping_off', 'site_unclear', 'invalid_quantity', 'no_stock'].includes(line.reason);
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
      if (line.reason === 'ambiguous' || line.reason === 'mapping_off') return '/crm/configuration#mappings';
      if (line.reason === 'site_unclear') return '/crm/configuration#ship-from';
      if (line.reason === 'invalid_quantity') return '/crm';
      return '/core/inventory/add';
    },

    fixLabel(line) {
      if (line.reason === 'unmapped') return 'Map product';
      if (line.reason === 'ambiguous' || line.reason === 'mapping_off') return 'Check mappings';
      if (line.reason === 'site_unclear') return 'Check sites';
      if (line.reason === 'invalid_quantity') return 'Review invoice';
      return 'Receive stock';
    },

    detail(line) {
      if (line.conflict === 'pick_batches') return `${line.returned} returned · ${line.to_pick} left to match`;
      if (line.group === 'review') return '';
      if (line.reason === 'unmapped') return 'No product mapping';
      if (['ambiguous', 'mapping_off', 'site_unclear'].includes(line.reason)) return line.message;
      if (line.reason === 'invalid_quantity') return 'Invoice line has no valid positive quantity';
      if (line.group === 'pick') return line.available != null ? line.available + ' available before this sale' : 'Choose one or more batches.';
      if (line.reason === 'needs_product') return line.message || 'Pick which product this mapping sells';
      if (line.reason === 'returned_conflict') return line.message || 'Some of this sale came back before Xero changed it';
      if (line.reason === 'awaiting_replay') return 'Re-run matching to allocate this stock.';
      if (line.reason === 'allocation_mismatch') return `Needs ${line.quantity || '—'}; ${line.available} allocated to batches`;
      return `Only ${line.available} available ${line.site_name ? 'at ' + line.site_name : 'for this sale'}.`;
    },

    async update(action) {
      if (this.busy || this.loading) return;
      this.busy = true;
      this.notice = this.error = null;
      this.opening = null;
      try {
        this.notice = await action();
        this.picker = null;
        await this.load();
      } catch (e) {
        if (this.picker) this.picker.error = e.message;
        else this.error = e.message;
      } finally {
        this.busy = false;
      }
    },

    confirm(line) {
      return this.update(async () => {
        await CRMAPI.request('/matching/confirm', { method: 'POST', body: { invoice_id: line.invoice_id, line_key: line.line_key } });
        return `Confirmed ${line.invoice_number || 'sale'}.`;
      });
    },

    async openPicker(line, button) {
      this.error = this.notice = null;
      this.picker = null;
      this.opening = line.key;
      try {
        if (!line.source_output_id) throw new Error('Choose a product first.');
        const query = new URLSearchParams({
          source_output_id: line.source_output_id, invoice_id: line.invoice_id, line_key: line.line_key,
        });
        const data = await CRMAPI.request('/matching/candidates?' + query);
        if (this.opening !== line.key) return;
        const needed = this.needed(line);
        const batches = (data.batches || []).map(b => ({
          ...b, limit: b.counted ? Math.floor(Number(b.available)) : Number(b.available), pick: '',
        }));
        this.picker = { line, needed, batches, error: null };
        this.suggest();
        if (button) this.$nextTick(() => {
          const row = button.closest('.mt-row');
          if (row && this.isOpen(line)) row.scrollIntoView({ block: 'nearest' });
        });
      } catch (e) {
        if (this.opening === line.key) this.error = e.message;
      } finally {
        if (this.opening === line.key) this.opening = null;
      }
    },

    suggest() {
      let left = this.picker.needed;
      for (const b of this.picker.batches) {
        const take = Math.min(b.limit, b.counted ? Math.floor(left) : left);
        b.pick = take || '';
        left = matchingQuantity(left - take);
      }
    },

    useBatch(batch) {
      for (const b of this.picker.batches) {
        b.pick = b.inventory_item_id === batch.inventory_item_id ? this.picker.needed : '';
      }
    },

    availableLabel(batch) {
      const unit = batch.unit || '';
      const quantity = (batch.limit + ' ' + (batch.limit === 1 && batch.counted ? unit.replace(/s$/i, '') : unit)).trim();
      const fromSale = Number(batch.available_from_sale || 0);
      if (!fromSale) return quantity;
      if (fromSale >= batch.limit) return quantity + ' available from this sale';
      return quantity + ' (' + fromSale + ' from this sale)';
    },

    selectedBatches() {
      return this.picker.batches.filter(b => Number(b.pick) > 0);
    },

    pickedLabel() {
      return this.pickedAmount() + ' of ' + this.picker.needed + ' matched';
    },

    pickedAmount() {
      const total = this.picker.batches.reduce((sum, b) => sum + Number(b.pick || 0), 0);
      return matchingQuantity(total);
    },

    get remaining() {
      return matchingQuantity(this.picker.needed - this.pickedAmount());
    },

    get balance() {
      if (!this.picker) return '';
      if (this.picker.batches.some(b => !Number.isFinite(Number(b.pick)) || b.pick < 0 || Number(b.pick) > b.limit)) return 'Check available quantities';
      if (this.picker.batches.some(b => b.counted && !Number.isInteger(Number(b.pick)))) return 'Use whole units';
      if (this.picker.batches.some(b => Number(b.pick) !== matchingQuantity(Number(b.pick)))) return 'Use up to four decimal places';
      if (this.remaining > 0) return `${this.remaining} left to match`;
      if (this.remaining < 0) return `${-this.remaining} over`;
      return '';
    },

    savePicker() {
      if (!this.picker || this.balance) return;
      const { line } = this.picker;
      const picks = this.selectedBatches()
        .map(b => ({ inventory_item_id: b.inventory_item_id, quantity: String(b.pick) }));
      return this.update(async () => {
        const res = await CRMAPI.request('/matching/assign', {
          method: 'POST', body: { invoice_id: line.invoice_id, line_key: line.line_key, picks },
        });
        return `Matched ${line.invoice_number || 'sale'}${res.presold ? ' (pre-sold from a later batch)' : ''}.`;
      });
    },

    // A mapping that names a product but not its workflow output: the owner says which product it
    // is, by id. Nothing is guessed from the name.
    async setProduct(line) {
      const outputId = this.productChoice[line.product_mapping_id];
      if (!outputId || !line.product_mapping_id) {
        this.error = 'Choose a product first.';
        return;
      }
      return this.update(async () => {
        await CRMAPI.updateProductMapping(line.product_mapping_id, { biz_e_source_output_id: outputId });
        const chosen = this.products.find(p => p.source_output_id === outputId);
        delete this.productChoice[line.product_mapping_id];
        return `Mapped to ${chosen ? chosen.label : 'that product'}. Re-run matching to take its stock.`;
      });
    },

    async runNow() {
      return this.update(async () => {
        const res = await CRMAPI.request('/matching/run', { method: 'POST' });
        const s = res.summary || {};
        const needs = s.needs_product ? `, ${s.needs_product} need a product picked` : '';
        return `Matching re-run: ${s.allocated || 0} matched, ${s.awaiting_assignment || 0} waiting for a batch${needs}, ${s.auto_confirmed || 0} confirmed after review.`;
      });
    },
  };
}
