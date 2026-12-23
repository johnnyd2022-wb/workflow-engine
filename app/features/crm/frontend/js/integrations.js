/* Settings › Integrations: the Xero connection (Alpine component). */

// What the Xero OAuth routes send back in ?error=, in words.
var XERO_CONNECT_ERRORS = {
  xero_not_configured: "Xero isn't set up on this server yet. Ask whoever runs Biz-E to add the Xero app details.",
  xero_state_mismatch: "The Xero sign-in didn't match this session. Try connecting again.",
  xero_access_denied: "Xero wasn't given access. Try again and choose Allow access in Xero.",
  xero_no_code: "Xero didn't send an answer back. Try connecting again.",
  xero_no_tenant: 'No Xero organisation was chosen. Try again and pick one.',
  xero_exchange_failed: "Xero couldn't finish connecting. Try again in a minute.",
  xero_session_expired: 'Connecting took too long. Start again.',
};

function xeroIntegration() {
  return {
    loading: true,
    connected: false,
    reconnect: false,
    tenantName: '',
    contacts: 0,
    invoices: 0,
    lastTenant: '',
    countsFrom: '',
    setupFinished: true,
    newDate: '',
    savingDate: false,
    dateError: '',
    disconnecting: false,
    error: null,
    notice: '',

    async init() {
      const params = new URLSearchParams(window.location.search);
      // A failed connection used to land on Sales settings, which never read ?error=.
      const code = params.get('error');
      if (code) this.error = XERO_CONNECT_ERRORS[code] || `Xero couldn't connect (${code.replace(/^xero_/, '').replace(/_/g, ' ')}).`;
      await this.load();
    },

    async load() {
      this.loading = true;
      try {
        const data = await CRMAPI.getXeroStatus();
        this.connected = data.connected || false;
        this.reconnect = !this.connected && data.reconnect_required === true;
        this.tenantName = data.tenant_name || '';
        this.lastTenant = data.last_tenant_name || '';
        this.countsFrom = data.counts_from || '';
        this.setupFinished = data.setup_finished !== false;
        this.contacts = Number(data.contacts_count || 0);
        this.invoices = Number(data.invoices_count || 0);
      } catch (e) {
        this.error = e.message || 'The Xero connection could not be checked.';
      } finally {
        this.loading = false;
      }
    },

    get countsWords() {
      const plural = (n, one, many) => `${n.toLocaleString('en-NZ')} ${n === 1 ? one : many}`;
      return `${plural(this.contacts, 'contact', 'contacts')} · ${plural(this.invoices, 'invoice', 'invoices')}`;
    },

    dateWords(day) {
      return day ? new Date(`${day}T00:00:00`).toLocaleDateString('en-NZ', { day: 'numeric', month: 'long', year: 'numeric' }) : '';
    },

    askDate() {
      this.newDate = this.countsFrom;
      this.dateError = '';
      this.$refs.counts.showModal();
    },

    async saveDate() {
      this.savingDate = true;
      this.dateError = '';
      try {
        const saved = await CRMAPI.request('/xero/counts-from', { method: 'PUT', body: { counts_from: this.newDate } });
        this.countsFrom = saved.counts_from;
        this.$refs.counts.close();
        this.notice = `Sales now count from ${this.dateWords(this.countsFrom)}.`;
      } catch (e) {
        this.dateError = e.message || 'The date could not be saved.';
      } finally {
        this.savingDate = false;
      }
    },

    // A confirm dialog in the page, rather than window.confirm.
    askDisconnect() {
      this.$refs.disconnect.showModal();
    },

    async doDisconnect() {
      this.disconnecting = true;
      this.error = null;
      try {
        await CRMAPI.disconnectXero();
        this.$refs.disconnect.close();
        this.notice = 'Xero disconnected.';
        await this.load();
      } catch (e) {
        this.error = e.message || 'Disconnect failed.';
      } finally {
        this.disconnecting = false;
      }
    },
  };
}
