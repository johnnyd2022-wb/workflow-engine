/* Sales settings: which site each Xero tracking option ships from. */
function crmChannelSites() {
  return {
    loading: true,
    saving: false,
    loadError: '',
    error: '',
    note: '',
    sites: [],
    channels: [],

    init() {
      return this.load();
    },

    siteName(site) {
      if (!site.is_active) return `${site.name} (not in use)`;
      return site.is_default && site.name !== 'Main site' ? `${site.name} (main site)` : site.name;
    },

    show(data) {
      this.sites = data.sites;
      this.channels = data.channels.map((channel) => {
        const choice = channel.site_id || ''; // no link: biz-e asks when several sites have stock
        return { ...channel, choice, saved: choice };
      });
    },

    // A site no longer in use stays listed only where it is still linked.
    choices(channel) {
      return this.sites.filter((site) => site.is_active || site.id === channel.saved);
    },

    changed() {
      return this.channels.filter((channel) => channel.choice !== channel.saved);
    },

    async load() {
      this.loading = true;
      this.loadError = '';
      try {
        this.show(await CRMAPI.request('/channel-sites'));
      } catch (e) {
        this.loadError = e.message || 'Could not load where sales ship from.';
      } finally {
        this.loading = false;
      }
    },

    // A sync can bring in new options; a choice not saved yet is left alone.
    afterSync() {
      if (!this.saving && !this.changed().length) this.load();
    },

    async save() {
      if (this.saving) return;
      this.saving = true;
      this.error = this.note = '';
      const channels = this.changed().map(({ option_id, choice }) => ({ option_id, site_id: choice || null }));
      try {
        this.show(await CRMAPI.request('/channel-sites', { method: 'PUT', body: { channels } }));
        this.note = 'Saved.';
      } catch (e) {
        this.error = e.message || 'Could not save.';
      } finally {
        this.saving = false;
      }
    },
  };
}
