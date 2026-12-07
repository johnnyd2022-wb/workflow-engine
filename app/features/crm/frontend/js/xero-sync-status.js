/* The Xero sync line (spec .agents/specs/xero_sync.md AC7): "Last synced from Xero: N min ago", "Syncing…",
 * a plain-words error, and an optional "Sync now" button.
 *
 * Markup: templates/crm/_xero_sync.html. The button is its own include there; delete that one line and the
 * component carries on without it (it never looks the button up).
 *
 * "Sync now" only queues a sync (POST /api/crm/xero/sync answers 202); the Xero sync worker runs it. Progress
 * comes from GET /api/crm/xero/status: polled every 4 s while a sync is queued or running, and refreshed when
 * Pulse sends `xero.synced` on org:<org>:xero (with Pulse off, Pulse.on's fallback poll does the same).
 * When a sync finishes the component dispatches `xero-synced` on window so the page reloads its own lists.
 *
 * When the status says no worker has beaten its heartbeat lately (`worker_alive: false`) the line says the sync
 * service is down instead of "Syncing…": a queued sync would otherwise spin forever (test, 2026-12-08). It
 * re-checks every 30 s and carries on as normal once the worker is back.
 */
function xeroSyncStatus() {
  var ACTIVE_POLL_MS = 4000;
  var TICK_MS = 30000;
  var DOWN_POLL_MS = 30000;

  return {
    loaded: false,
    enabled: true,
    disabledMessage: '',
    state: 'idle',
    lastSuccessAt: null,
    lastFinishedAt: null,
    errorText: '',
    stale: false,
    workerAlive: true,
    pressing: false,
    pressError: '',
    now: Date.now(),
    _poll: null,
    _tick: null,
    _off: null,
    _onQueued: null,

    init() {
      var self = this;
      this.load();
      this._tick = setInterval(function () { self.now = Date.now(); }, TICK_MS);
      // A page that queued a sync itself (an invoice created or authorised) says so; follow it from here.
      this._onQueued = function () {
        if (!self.enabled) return;
        if (self.state === 'idle') self.state = 'queued';
        self.schedule();
      };
      window.addEventListener('xero-sync-queued', this._onQueued);
      var orgId = this.$el.dataset.orgId;
      if (orgId && window.Pulse && typeof window.Pulse.on === 'function') {
        this._off = window.Pulse.on('org:' + orgId + ':xero', 'xero.synced', function () { self.load(); }, {
          fallback: function () { self.load(); },
          pollMs: 60000,
          safetyNetMs: 300000,
        });
      }
    },

    destroy() {
      if (this._poll) clearTimeout(this._poll);
      if (this._tick) clearInterval(this._tick);
      if (typeof this._off === 'function') this._off();
      if (this._onQueued) window.removeEventListener('xero-sync-queued', this._onQueued);
    },

    async load() {
      var changed = false;
      try {
        var data = await CRMAPI.getXeroStatus();
        var sync = (data && data.sync) || null;
        if (!sync) { this.loaded = true; return; }
        this.enabled = sync.enabled !== false;
        this.disabledMessage = sync.disabled_message || '';
        var nextState = sync.state || 'idle';
        var nextFinished = sync.last_finished_at || null;
        var finishedSinceLoad = this.loaded && nextFinished &&
          (!this.lastFinishedAt || Date.parse(nextFinished) > Date.parse(this.lastFinishedAt));
        changed = finishedSinceLoad || (this.state !== 'idle' && nextState === 'idle');
        this.state = nextState;
        this.lastSuccessAt = sync.last_success_at ? new Date(sync.last_success_at) : null;
        this.lastFinishedAt = nextFinished;
        this.errorText = sync.error || '';
        this.stale = sync.stale === true;
        this.workerAlive = sync.worker_alive !== false;
      } catch (e) {
        this.errorText = 'The Xero sync status could not be checked.';
      } finally {
        this.loaded = true;
      }
      if (changed) {
        window.dispatchEvent(new CustomEvent('xero-synced'));
      }
      this.schedule();
    },

    schedule() {
      var self = this;
      if (this._poll) clearTimeout(this._poll);
      this._poll = null;
      if (this.serviceDown) this._poll = setTimeout(function () { self.load(); }, DOWN_POLL_MS);
      else if (this.busy) this._poll = setTimeout(function () { self.load(); }, ACTIVE_POLL_MS);
    },

    async syncNow() {
      if (this.buttonDisabled) return;
      this.pressing = true;
      this.pressError = '';
      try {
        await CRMAPI.triggerSync();
        this.state = 'queued';
        await this.load(); // says at once if no worker is there to run it
      } catch (e) {
        this.pressError = e.status === 409
          ? (this.disabledMessage || 'Xero sync is switched off on this server.')
          : (e.message || 'The sync could not be started.');
        if (e.status === 409) this.enabled = false;
      } finally {
        this.pressing = false;
      }
    },

    // Sync is on but no worker is running: nothing queued will run until one is back.
    get serviceDown() {
      return this.loaded && this.enabled && !this.workerAlive;
    },

    get busy() {
      return this.pressing || this.state === 'queued' || this.state === 'running';
    },

    get buttonLabel() {
      if (this.serviceDown) return 'Sync now';
      return this.busy ? 'Syncing…' : 'Sync now';
    },

    // Why the button can't be pressed, said on the button itself (the line beside it says it too).
    get buttonHint() {
      if (!this.enabled) return this.disabledMessage || 'Xero sync is switched off on this server.';
      if (this.serviceDown) return 'The Xero sync service is down';
      return this.busy ? 'Syncing with Xero' : 'Sync now with Xero';
    },

    get buttonDisabled() {
      return this.busy || !this.enabled || this.serviceDown;
    },

    get dotClass() {
      if (!this.enabled) return 'xero-sync__dot--off';
      if (this.serviceDown || this.pressError || this.errorText) return 'xero-sync__dot--error';
      return this.busy ? 'xero-sync__dot--busy' : '';
    },

    get hasError() {
      return Boolean(this.pressError || this.errorText);
    },

    get shownError() {
      return this.pressError || this.errorText;
    },

    get showStale() {
      return this.stale && !this.errorText && !this.busy && this.enabled && !this.serviceDown &&
        this.lastSuccessAt !== null;
    },

    get line() {
      if (!this.loaded) return 'Checking Xero…';
      if (!this.enabled) return this.disabledMessage || 'Xero sync is switched off on this server.';
      if (this.serviceDown) return 'Xero sync service is down';
      if (this.busy) return 'Syncing with Xero…';
      if (!this.lastSuccessAt) return 'Not synced from Xero yet';
      return 'Last synced from Xero: ' + this.ago(this.lastSuccessAt);
    },

    ago(when) {
      var minutes = Math.floor((this.now - when.getTime()) / 60000);
      if (minutes < 1) return 'just now';
      if (minutes < 60) return minutes + ' min ago';
      var hours = Math.floor(minutes / 60);
      if (hours < 24) return hours + (hours === 1 ? ' hour ago' : ' hours ago');
      return when.toLocaleString('en-NZ', { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
    },
  };
}
