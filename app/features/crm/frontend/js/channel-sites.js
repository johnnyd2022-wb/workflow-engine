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

    get mainSite() {
      const name = this.sites.find((site) => site.is_default)?.name;
      return !name || name === 'Main site' ? 'Main site' : `${name} (main site)`;
    },

    show(data) {
      const main = data.sites.find((site) => site.is_default)?.id;
      this.sites = data.sites;
      // The main site is the choice with no link, so it is listed once.
      this.channels = data.channels.map((channel) => {
        const choice = channel.site_id && channel.site_id !== main ? channel.site_id : '';
        return { ...channel, choice, saved: choice };
      });
    },

    // A site no longer in use stays listed only where it is still linked.
    choices(channel) {
      return this.sites.filter((site) => !site.is_default && (site.is_active || site.id === channel.saved));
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
