/* Producer Hub pages. Each renderer gets ctx {root, main, id, pillars, admin} and draws into ctx.main.
 * Everything from the API is rendered as text through Hub.h (A16). */
(function () {
  'use strict';

  var Hub = window.Hub;
  var h = Hub.h;
  var P = Hub.pages;

  var KIND_LABEL = { update: 'Update', launch: 'Launch', question: 'Question', offer: 'Offer', story: 'Story' };
  var OFFER_KINDS = [['member_price', 'Member price'], ['surplus', 'Surplus stock'], ['limited_release', 'Limited release'], ['early_access', 'Early access'], ['bundle', 'Exclusive bundle']];
  var OFFER_KIND = {}; OFFER_KINDS.forEach(function (k) { OFFER_KIND[k[0]] = k[1]; });
  var REACTIONS = [['like', 'like', 'Like'], ['celebrate', 'celebrate', 'Celebrate'], ['insightful', 'insightful', 'Insightful']];
  var EVENT_KINDS = [['tasting', 'Tasting'], ['visit', 'Visit'], ['workshop', 'Workshop'], ['social', 'Social'], ['other', 'Other']];
  var GROUP_CATS = [['industry', 'Industry'], ['region', 'Region'], ['interest', 'Interest'], ['collaboration', 'Collaboration']];
  var STATE_CHIP = { paused: 'warn', sold_out: 'warn', live: 'ok', scheduled: 'accent', expired: 'warn', withdrawn: 'bad', draft: '', removed: 'bad' };

  /* The page's title (and the back link before it) sits above the section bar, in [data-hub-title];
     everything after it goes in main. A page with no title of its own leaves the slot empty. */
  function render(ctx) {
    var parts = Array.prototype.slice.call(arguments, 1).filter(Boolean);
    var title = Hub.clear(ctx.root.querySelector('[data-hub-title]'));
    var cut = -1;
    parts.some(function (el, i) { if (el.classList && el.classList.contains('hub-head')) { cut = i; return true; } return false; });
    Hub.clear(ctx.main);
    parts.forEach(function (el, i) { (i <= cut ? title : ctx.main).appendChild(el); });
  }
  function chip(text, tone) { return h('span', { class: 'hub-chip' + (tone ? ' hub-chip--' + tone : '') }, text); }
  function back(href, label) { return h('a', { class: 'hub-btn hub-btn--ghost hub-btn--sm', href: href }, Hub.icon('back'), label); }

  var me = null;
  function loadMe() { return me ? Promise.resolve(me) : Hub.api('GET', '/me').then(function (d) { me = d; return d; }); }

  /* ================= feed ================= */

  var anonymousNote = "Posted anonymously (only you and moderators can see it's you)";

  function anonymousToggle() {
    return h('label', { class: 'hub-anonymous-toggle' },
      h('input', { type: 'checkbox', name: 'anonymous' }), 'Post anonymously');
  }

  function blockAnonymous(ctx, type, id) {
    Hub.sheet(ctx.root, 'Block anonymous member?', function (close) {
      var block = h('button', { class: 'hub-btn hub-btn--danger', type: 'button', onclick: function () {
        block.disabled = true;
        Hub.api('PUT', '/blocks/anonymous', { target_type: type, target_id: id })
          .then(function () { location.reload(); })
          .catch(function (err) { block.disabled = false; Hub.fail(ctx.root, err); });
      } }, 'Block');
      return h('div', { class: 'hub-form' },
        h('p', null, 'Their anonymous posts and comments will be hidden for you.'),
        h('div', { class: 'hub-form__actions' },
          h('button', { class: 'hub-btn', type: 'button', onclick: close }, 'Cancel'), block));
    });
  }

  function composer(ctx, opts, done) {
    opts = opts || {};
    Hub.sheet(ctx.root, opts.groupName ? 'Post in ' + opts.groupName : 'Share with Hub', function (close) {
      var kinds = [['update', 'Update'], ['launch', 'Launch'], ['question', 'Question']];
      var offerPick = null;
      var form = h('form', { class: 'hub-form', novalidate: true });
      var kindSelect = Hub.select('kind', kinds.concat(ctx.pillars.offers && me && me.can_publish ? [['offer', 'Offer']] : []), opts.kind || 'update');
      form.appendChild(Hub.field('What kind of post?', kindSelect));
      var offerField = h('div', { hidden: true });
      var anon = ctx.pillars.anonymous ? anonymousToggle() : null;
      form.appendChild(offerField);
      kindSelect.addEventListener('change', function () {
        offerField.hidden = kindSelect.value !== 'offer';
        if (anon) anon.hidden = !offerField.hidden;
        if (!offerField.hidden && !offerPick) {
          Hub.api('GET', '/offers?mine=1').then(function (data) {
            var live = data.offers.filter(function (o) { return o.state === 'live'; });
            offerPick = Hub.select('offer_id', live.length ? live.map(function (o) { return [o.id, o.title]; }) : [['', 'You have no live offers']]);
            offerField.appendChild(Hub.field('Which offer?', offerPick));
          });
        }
      });
      form.appendChild(Hub.field('Your post', Hub.textarea('body', { rows: '5', maxlength: '5000', required: true, placeholder: 'Share news, a launch, or ask the community…', 'data-testid': 'hub-post-body' })));
      if (anon) {
        anon.hidden = kindSelect.value === 'offer';
        form.appendChild(anon);
      }
      form.appendChild(h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'),
        h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'data-testid': 'hub-post-submit' }, Hub.icon('send'), 'Post')));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var data = Hub.formData(form);
        var payload = { kind: data.kind, body: data.body };
        if (data.kind === 'offer' && data.offer_id) payload.offer_id = data.offer_id;
        if (opts.groupId) payload.group_id = opts.groupId;
        if (anon && !anon.hidden) payload.anonymous = anon.querySelector('input').checked;
        Hub.submitting(form, true);
        Hub.api('POST', '/posts', payload).then(function (post) { close(); done(post); })
          .catch(function (err) { Hub.showErrors(form, err); Hub.submitting(form, false); });
      });
      return form;
    });
  }

  function postCard(ctx, post, opts) {
    opts = opts || {};
    var card = h('article', { class: 'hub-card hub-post', 'data-hub-post': post.id });
    var menuItems = [];
    if (post.mine && post.kind !== 'story') {
      menuItems.push({ label: 'Edit', run: function () { editPost(ctx, post, card, opts); } });
      menuItems.push({ label: 'Delete', danger: true, run: function () {
        Hub.api('DELETE', '/posts/' + post.id).then(function () { card.remove(); Hub.toast(ctx.root, 'Post deleted.'); }).catch(function (e) { Hub.fail(ctx.root, e); });
      } });
    }
    if (!post.mine) {
      menuItems.push({ label: 'Report post', run: function () { Hub.report(ctx.root, 'post', post.id); } });
      if (post.anonymous) menuItems.push({ label: 'Block anonymous member', danger: true, run: function () { blockAnonymous(ctx, 'post', post.id); } });
      if (post.author && post.author.id) menuItems.push({ label: 'Block ' + post.author.name, danger: true, run: function () { Hub.block(ctx.root, post.author, function () { card.remove(); }); } });
    }
    var tags = [chip(KIND_LABEL[post.kind] || post.kind, post.kind === 'offer' ? 'accent' : post.kind === 'launch' ? 'ok' : post.kind === 'question' ? 'warn' : '')];
    if (post.group) tags.push(h('a', { class: 'hub-chip', href: '/hub/groups/' + post.group.id }, post.group.name));
    card.appendChild(h('div', { class: 'hub-row hub-row--top' }, post.anonymous ? null : Hub.face(post.author),
      h('div', { class: 'hub-grow' }, Hub.who(post.author, post.anonymous ? (post.mine ? anonymousNote : '') :
        Hub.when(post.created_at) + (post.edited ? ' · edited' : ''))),
      h('div', { class: 'hub-row' }, tags), menuItems.length ? Hub.menu(menuItems) : null));
    card.appendChild(h('p', { class: 'hub-post__body' }, post.body));
    if (post.offer) {
      card.appendChild(h('a', { class: 'hub-attach', href: '/hub/offers/' + post.offer.id }, Hub.icon('cart'),
        h('div', { class: 'hub-grow' }, h('b', null, post.offer.title), h('div', { class: 'hub-cap' }, Hub.money(post.offer.price, post.offer.currency) + ' · member offer')),
        chip(Hub.label(post.offer.state), STATE_CHIP[post.offer.state])));
    }
    if (post.story_id) card.appendChild(h('a', { class: 'hub-attach', href: '/hub/stories/' + post.story_id }, h('b', null, 'Read the story'), h('span', { class: 'hub-cap' }, '→')));
    var actions = h('div', { class: 'hub-post__actions' });
    REACTIONS.forEach(function (r) {
      var mine = post.my_reactions.indexOf(r[0]) !== -1;
      var btn = h('button', { type: 'button', class: 'hub-react', 'aria-pressed': mine ? 'true' : 'false', 'aria-label': r[2], title: r[2], 'data-testid': 'hub-react-' + r[0] },
        Hub.icon(r[1]), h('span', null, String(post.reactions[r[0]] || 0)));
      btn.addEventListener('click', function () {
        Hub.api('POST', '/posts/' + post.id + '/reactions', { kind: r[0] }).then(function (updated) {
          card.replaceWith(postCard(ctx, updated, opts));
        }).catch(function (e) { Hub.fail(ctx.root, e); });
      });
      actions.appendChild(btn);
    });
    var commentsBox = h('div', { class: 'hub-comments', hidden: !opts.openComments });
    var toggle = h('button', { type: 'button', class: 'hub-react', 'aria-expanded': opts.openComments ? 'true' : 'false', 'data-testid': 'hub-comments-toggle' },
      Hub.icon('chat'), h('span', null, post.comment_count ? post.comment_count + (post.comment_count === 1 ? ' comment' : ' comments') : 'Comment'));
    toggle.addEventListener('click', function () {
      var open = commentsBox.hidden;
      commentsBox.hidden = !open;
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) loadComments(ctx, post, commentsBox);
    });
    actions.appendChild(toggle);
    card.appendChild(actions);
    card.appendChild(commentsBox);
    if (opts.openComments) loadComments(ctx, post, commentsBox);
    return card;
  }

  function editPost(ctx, post, card, opts) {
    Hub.sheet(ctx.root, 'Edit post', function (close) {
      var form = h('form', { class: 'hub-form', novalidate: true }, Hub.field('Your post', Hub.textarea('body', { rows: '6', maxlength: '5000', value: post.body })),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Save')));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        Hub.api('PATCH', '/posts/' + post.id, { body: Hub.formData(form).body }).then(function (updated) { close(); card.replaceWith(postCard(ctx, updated, opts)); })
          .catch(function (err) { Hub.showErrors(form, err); });
      });
      return form;
    });
  }

  function loadComments(ctx, post, box) {
    Hub.clear(box).appendChild(Hub.loading());
    Hub.api('GET', '/posts/' + post.id + '/comments').then(function (data) {
      Hub.clear(box);
      data.comments.forEach(function (c) { box.appendChild(commentRow(ctx, c)); });
      var input = Hub.textarea('body', { rows: '1', maxlength: '5000', placeholder: 'Write a comment…', 'aria-label': 'Write a comment', 'data-testid': 'hub-comment-input' });
      var anon = ctx.pillars.anonymous ? anonymousToggle() : null;
      var form = h('form', { class: 'hub-compose hub-compose--comment', novalidate: true },
        h('div', { class: 'hub-compose__text' }, input, anon),
        h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'aria-label': 'Send comment', 'data-testid': 'hub-comment-send' }, Hub.icon('send')));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        if (!input.value.trim()) return;
        Hub.api('POST', '/posts/' + post.id + '/comments', {
          body: input.value, anonymous: Boolean(anon && anon.querySelector('input').checked)
        }).then(function (c) {
          box.insertBefore(commentRow(ctx, c), form);
          input.value = '';
        }).catch(function (err) { Hub.fail(ctx.root, err); });
      });
      box.appendChild(form);
    }).catch(function (err) { Hub.clear(box).appendChild(h('p', { class: 'hub-error' }, err.message)); });
  }

  function commentRow(ctx, c) {
    var row = h('div', { class: 'hub-comment' }, c.anonymous ? null : Hub.face(c.author));
    var items = c.mine
      ? [{ label: 'Delete', danger: true, run: function () { Hub.api('DELETE', '/comments/' + c.id).then(function () { row.remove(); }); } }]
      : [{ label: 'Report comment', run: function () { Hub.report(ctx.root, 'comment', c.id); } }];
    if (c.anonymous && c.mine) items.unshift({ label: 'Edit', run: function () { editAnonymousComment(ctx, c, row); } });
    if (c.anonymous && !c.mine) items.push({ label: 'Block anonymous member', danger: true, run: function () { blockAnonymous(ctx, 'comment', c.id); } });
    var meta = c.anonymous ? (c.mine ? anonymousNote : '') : Hub.when(c.created_at);
    row.appendChild(h('div', { class: 'hub-comment__bubble' }, h('div', { class: 'hub-row' }, h('div', { class: 'hub-grow' }, Hub.who(c.author, meta)), Hub.menu(items)), h('p', null, c.body)));
    return row;
  }

  function editAnonymousComment(ctx, comment, row) {
    Hub.sheet(ctx.root, 'Edit comment', function (close) {
      var input = Hub.textarea('body', { rows: '3', maxlength: '5000', value: comment.body });
      var form = h('form', { class: 'hub-form' }, Hub.field('Your comment', input),
        h('div', { class: 'hub-form__actions' },
          h('button', { class: 'hub-btn', type: 'button', onclick: close }, 'Cancel'),
          h('button', { class: 'hub-btn hub-btn--primary', type: 'submit' }, 'Save')));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        Hub.api('PATCH', '/comments/' + comment.id, { body: input.value }).then(function (updated) {
          close();
          row.replaceWith(commentRow(ctx, Object.assign({}, comment, updated)));
        }).catch(function (err) { Hub.showErrors(form, err); });
      });
      return form;
    });
  }

  function feedList(ctx, path, list, opts) {
    var more = h('div', { class: 'hub-more' });
    function load(after) {
      return Hub.api('GET', path + (after ? (path.indexOf('?') === -1 ? '?' : '&') + 'after=' + encodeURIComponent(after) : '')).then(function (data) {
        if (!after && !data.posts.length) list.appendChild(Hub.empty(opts.emptyTitle, opts.emptyText));
        data.posts.forEach(function (post) { list.appendChild(postCard(ctx, post)); });
        Hub.clear(more);
        if (data.next) more.appendChild(h('button', { type: 'button', class: 'hub-btn', onclick: function () { load(data.next); } }, 'Show older posts'));
      });
    }
    return load().then(function () { return more; });
  }

  P.feed = function (ctx) {
    return loadMe().then(function () {
      var list = h('div', { class: 'hub-stack', 'data-hub-feed': true });
      var prompt = h('button', { type: 'button', class: 'hub-card hub-card--link hub-row', style: 'width:100%;text-align:left;border:1px solid var(--hub-rim-dim);font:inherit;cursor:pointer', 'data-testid': 'hub-compose-prompt' },
        h('span', { class: 'hub-face' }, me.initials), h('span', { class: 'hub-cap', style: 'font-size:15px' }, 'Share an update, a launch or a question…'));
      var openComposer = function () { composer(ctx, {}, function (post) { var first = list.querySelector('.hub-post'); var card = postCard(ctx, post); if (first) list.insertBefore(card, first); else { Hub.clear(list).appendChild(card); } }); };
      prompt.addEventListener('click', openComposer);
      var buttons = [{ label: 'New post', icon: 'plus', primary: true, run: openComposer, testid: 'hub-new-post' }];
      if (ctx.pillars.offers) buttons.push({ label: 'Offers', icon: 'cart', href: '/hub/offers' });
      var rail = h('aside', { class: 'hub-rail' });
      var main = h('div', null, prompt, h('div', { style: 'height:16px' }), list);
      render(ctx, Hub.head(ctx.root, 'Hub', 'News, launches and questions from producers on biz-e.', buttons), h('div', { class: 'hub-grid' }, main, rail));
      railCards(ctx, rail);
      return feedList(ctx, '/feed', list, { emptyTitle: 'Nothing here yet', emptyText: 'Be the first to post. Say hello, share a launch or ask a question.' }).then(function (more) { main.appendChild(more); });
    });
  };

  function railCards(ctx, rail) {
    if (ctx.pillars.events) {
      Hub.api('GET', '/events').then(function (data) {
        var card = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row hub-spread' }, h('h2', { class: 'hub-h2' }, 'Coming up'), h('a', { href: '/hub/events', class: 'hub-cap' }, 'All events')));
        if (!data.events.length) card.appendChild(h('p', { class: 'hub-cap' }, 'No meetups planned yet.'));
        data.events.slice(0, 3).forEach(function (ev) { card.appendChild(eventRow(ev)); });
        rail.appendChild(card);
      }).catch(function () {});
    }
    if (ctx.pillars.offers) {
      Hub.api('GET', '/offers').then(function (data) {
        var card = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row hub-spread' }, h('h2', { class: 'hub-h2' }, 'Member offers'), h('a', { href: '/hub/offers', class: 'hub-cap' }, 'See all')));
        var others = data.offers.filter(function (o) { return !o.mine; });
        if (!others.length) card.appendChild(h('p', { class: 'hub-cap' }, 'No offers from other producers yet.'));
        others.slice(0, 3).forEach(function (o) {
          card.appendChild(h('a', { class: 'hub-list__item', href: '/hub/offers/' + o.id }, Hub.face(o.business, { biz: true, href: false }),
            h('div', { class: 'hub-grow hub-who' }, h('b', null, o.title), h('small', null, (o.business ? o.business.name + ' · ' : '') + Hub.money(o.price, o.currency)))));
        });
        rail.appendChild(card);
      }).catch(function () {});
    }
  }

  P.post = function (ctx) {
    return Hub.api('GET', '/posts/' + ctx.id).then(function (post) {
      Hub.actions(ctx.root, []);
      render(ctx, h('div', { class: 'hub-main--narrow', style: 'margin:0 auto' }, h('div', { style: 'margin-bottom:12px' }, back('/hub', 'Feed')), postCard(ctx, post, { openComments: true })));
    });
  };

  /* ================= offers ================= */

  function offerImage(o) {
    return o.image_url ? h('img', { src: o.image_url, alt: o.product_name, loading: 'lazy',
      style: 'display:block;width:100%;height:180px;object-fit:contain;margin-bottom:12px' }) : null;
  }

  function offerCard(o) {
    var price = h('div', { class: 'hub-price' }, h('b', null, Hub.money(o.price, o.currency)), o.regular_price ? h('s', null, Hub.money(o.regular_price, o.currency)) : null, o.pack_size ? h('span', { class: 'hub-cap' }, o.pack_size) : null);
    return h('a', { class: 'hub-card hub-card--link', href: '/hub/offers/' + o.id, 'data-hub-offer': o.id }, offerImage(o),
      h('div', { class: 'hub-row hub-spread hub-row--wrap' }, chip(OFFER_KIND[o.kind] || o.kind, 'accent'), o.state !== 'live' ? chip(Hub.label(o.state), STATE_CHIP[o.state]) : null),
      h('h3', { class: 'hub-h3', style: 'margin-top:12px' }, o.title),
      h('p', { class: 'hub-cap', style: 'margin-top:4px' }, o.product_name + (o.business ? ' · ' + o.business.name : '')),
      price,
      o.availability ? h('p', { class: 'hub-cap' }, o.availability) : null,
      o.expires_at ? h('p', { class: 'hub-cap', style: 'margin-top:8px' }, (o.state === 'expired' ? 'Ended ' : 'Ends ') + Hub.dateTime(o.expires_at)) : null);
  }

  P.offers = function (ctx) {
    return loadMe().then(function () {
      var params = new URLSearchParams(location.search);
      var tab = params.get('tab') || 'browse';
      var tabs = [['browse', 'Browse'], ['mine', 'Your offers'], ['sent', 'Your requests']];
      if (me.can_publish) tabs.splice(2, 0, ['received', 'Requests received']);
      var tabBar = h('div', { class: 'hub-pills hub-glass', role: 'tablist' }, tabs.map(function (t) {
        return h('a', { class: 'hub-pill', href: '/hub/offers?tab=' + t[0], 'aria-current': t[0] === tab ? 'page' : null }, t[1]);
      }));
      var buttons = me.can_publish ? [{ label: 'New offer', icon: 'plus', primary: true, href: '/hub/offers/new', testid: 'hub-new-offer' }] : [];
      var body = h('div');
      render(ctx, Hub.head(ctx.root, 'Member offers', 'Private prices, surplus stock, early releases and bundles, for Hub members only.', buttons), tabBar, h('div', { style: 'height:16px' }), body);
      if (tab === 'received' || tab === 'sent') return requestsTab(ctx, body, tab);
      var kind = params.get('kind') || '';
      var bar = h('form', { class: 'hub-bar hub-glass', role: 'search' });
      var search = Hub.input('q', { type: 'search', placeholder: 'Search offers', 'aria-label': 'Search offers', value: params.get('q') || '', class: 'hub-input hub-search' });
      var kindSel = Hub.select('kind', [['', 'All kinds']].concat(OFFER_KINDS), kind, { 'aria-label': 'Kind of offer', style: 'width:auto' });
      bar.appendChild(search); bar.appendChild(kindSel);
      bar.appendChild(h('button', { type: 'submit', class: 'hub-btn' }, Hub.icon('search'), 'Search'));
      bar.addEventListener('submit', function (e) {
        e.preventDefault();
        var q = new URLSearchParams({ tab: tab });
        if (search.value) q.set('q', search.value);
        if (kindSel.value) q.set('kind', kindSel.value);
        location.search = q.toString();
      });
      if (tab === 'browse') body.appendChild(bar);
      var grid = h('div', { class: 'hub-tiles' });
      body.appendChild(grid);
      var more = h('div', { class: 'hub-more' });
      body.appendChild(more);
      function load(after) {
        var q = new URLSearchParams();
        if (tab === 'mine') q.set('mine', '1');
        if (params.get('q')) q.set('q', params.get('q'));
        if (kind) q.set('kind', kind);
        if (params.get('business')) q.set('business', params.get('business'));
        if (after) q.set('after', after);
        return Hub.api('GET', '/offers?' + q.toString()).then(function (data) {
          if (!after && !data.offers.length) {
            body.replaceChild(tab === 'mine'
              ? Hub.empty('No offers yet', 'Publish a member price, surplus stock or an early release. Only Hub members see it.', me.can_publish ? h('a', { class: 'hub-btn hub-btn--primary', href: '/hub/offers/new' }, 'New offer') : null)
              : Hub.empty('No offers match', 'Try another search, or check back soon.'), grid);
            return;
          }
          data.offers.forEach(function (o) { grid.appendChild(offerCard(o)); });
          Hub.clear(more);
          if (data.next) more.appendChild(h('button', { type: 'button', class: 'hub-btn', onclick: function () { load(data.next); } }, 'Show more'));
        });
      }
      return load();
    });
  };

  function requestsTab(ctx, body, side) {
    return Hub.api('GET', '/order-requests?side=' + side).then(function (data) {
      if (!data.requests.length) { body.appendChild(Hub.empty(side === 'sent' ? 'No requests sent' : 'No requests yet', side === 'sent' ? 'When you ask a producer to fill an order, it shows here.' : 'When a member asks to order one of your offers, it shows here.')); return; }
      var list = h('div', { class: 'hub-stack' });
      data.requests.forEach(function (r) {
        var card = h('div', { class: 'hub-card' },
          h('div', { class: 'hub-row hub-spread hub-row--wrap' }, h('a', { class: 'hub-h3', href: '/hub/offers/' + r.offer.id }, r.offer.title), chip(Hub.label(r.status), r.status === 'accepted' || r.status === 'fulfilled' ? 'ok' : r.status === 'declined' ? 'bad' : 'accent')),
          h('div', { class: 'hub-row', style: 'margin-top:10px' }, Hub.face(r.requester), Hub.who(side === 'sent' ? { name: r.offer.business ? r.offer.business.name : 'Producer', active: false } : r.requester, 'Qty ' + r.quantity + ' · ' + Hub.when(r.created_at))),
          r.message ? h('p', { class: 'hub-text' }, r.message) : null,
          r.seller_note ? h('p', { class: 'hub-cap', style: 'margin-top:8px' }, 'Producer’s note: ' + r.seller_note) : null);
        if (side === 'received') {
          var row = h('div', { class: 'hub-row hub-row--wrap', style: 'margin-top:12px' });
          [['accepted', 'Accept'], ['declined', 'Decline'], ['fulfilled', 'Mark fulfilled']].forEach(function (s) {
            if (s[0] === r.status) return;
            row.appendChild(h('button', { type: 'button', class: 'hub-btn hub-btn--sm' + (s[0] === 'accepted' ? ' hub-btn--primary' : ''), onclick: function () {
              Hub.api('PATCH', '/order-requests/' + r.id, { status: s[0] }).then(function () { location.reload(); }).catch(function (e) { Hub.fail(ctx.root, e); });
            } }, s[1]));
          });
          card.appendChild(row);
        }
        list.appendChild(card);
      });
      body.appendChild(list);
    });
  }

  P.offer = function (ctx) {
    return loadMe().then(function () { return Hub.api('GET', '/offers/' + ctx.id); }).then(function (o) {
      var buttons = [];
      if (o.mine) {
        buttons.push({ label: 'Edit', href: '/hub/offers/' + o.id + '/edit' });
        if (['live', 'scheduled', 'paused', 'sold_out'].includes(o.state)) buttons.push({ label: 'Withdraw', run: function () { setStatus('withdrawn'); }, testid: 'hub-offer-withdraw' });
        else if (o.state !== 'expired') buttons.push({ label: 'Make live', primary: true, run: function () { setStatus('live'); } });
      } else if (o.state === 'live') {
        if (o.order_mode === 'checkout_link' && o.checkout_url) buttons.push({ label: 'Buy from producer', primary: true, icon: 'link', href: Hub.safeHref(o.checkout_url) });
        else buttons.push({ label: 'Request to order', primary: true, icon: 'cart', run: requestOrder, testid: 'hub-request-order' });
      }
      function setStatus(status) {
        Hub.api('PUT', '/offers/' + o.id + '/status', { status: status }).then(function () { location.reload(); }).catch(function (e) { Hub.fail(ctx.root, e); });
      }
      function requestOrder() {
        Hub.sheet(ctx.root, 'Request to order', function (close) {
          var form = h('form', { class: 'hub-form', novalidate: true },
            h('p', { class: 'hub-cap' }, o.business ? o.business.name + ' will see your request in Hub and get back to you. Nothing is charged here.' : ''),
            Hub.field('How many?', Hub.input('quantity', { type: 'number', min: '1', max: String(o.quantity_available || 100000), value: '1', inputmode: 'numeric', required: true, 'data-testid': 'hub-order-qty' }), o.pack_size || null),
            Hub.field('Message to the producer', Hub.textarea('message', { rows: '3', maxlength: '2000', placeholder: 'Delivery address, timing, anything they should know' })),
            h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'data-testid': 'hub-order-send' }, 'Send request')));
          form.addEventListener('submit', function (e) {
            e.preventDefault();
            var d = Hub.formData(form);
            Hub.api('POST', '/offers/' + o.id + '/order-requests', { quantity: parseInt(d.quantity, 10) || 0, message: d.message || null })
              .then(function () { close(); Hub.toast(ctx.root, 'Request sent. The producer will be in touch.'); })
              .catch(function (err) { Hub.showErrors(form, err); });
          });
          return form;
        });
      }
      var facts = h('dl', { class: 'hub-facts' });
      [['Product', o.product_name], ['Pack size', o.pack_size], ['Availability', o.availability || (o.quantity_available != null ? o.quantity_available + ' available' : null)],
        ['Who can order', o.eligibility === 'all_members' ? 'All Hub members' : o.eligibility_note], ['Starts', o.starts_at && Hub.dateTime(o.starts_at)], ['Ends', o.expires_at && Hub.dateTime(o.expires_at)],
        ['Ordering', o.ordering_terms], ['Delivery', o.delivery_terms]].forEach(function (f) {
        if (f[1]) facts.appendChild(h('div', null, h('dt', null, f[0]), h('dd', null, f[1])));
      });
      var card = h('article', { class: 'hub-card' }, offerImage(o),
        h('div', { class: 'hub-row hub-row--wrap' }, chip(OFFER_KIND[o.kind] || o.kind, 'accent'), chip(Hub.label(o.state), STATE_CHIP[o.state]), h('span', { class: 'hub-grow' }),
          !o.mine ? Hub.menu([{ label: 'Report offer', run: function () { Hub.report(ctx.root, 'offer', o.id); } }]) : null),
        h('div', { class: 'hub-price' }, h('b', null, Hub.money(o.price, o.currency)), o.regular_price ? h('s', null, Hub.money(o.regular_price, o.currency)) : null, h('span', { class: 'hub-cap' }, 'member price')),
        o.product_details ? h('p', { class: 'hub-text' }, o.product_details) : null, facts);
      var biz = o.business ? h('a', { class: 'hub-card hub-card--link hub-row', href: '/hub/businesses/' + o.business.id }, Hub.face(o.business, { biz: true, href: false }), h('div', { class: 'hub-who hub-grow' }, h('b', null, o.business.name), h('small', null, o.business.tagline || [o.business.industry, o.business.region].filter(Boolean).join(' · ') || 'Producer'))) : null;
      render(ctx, h('div', { style: 'margin-bottom:8px' }, back('/hub/offers', 'Offers')), Hub.head(ctx.root, o.title, o.business ? 'From ' + o.business.name : null, buttons), h('div', { class: 'hub-grid' }, card, h('aside', { class: 'hub-rail' }, biz)));
    });
  };

  P['offer-form'] = function (ctx) {
    var editing = ctx.id && ctx.id !== 'new';
    return loadMe().then(function () { return Promise.all([
      editing ? Hub.api('GET', '/offers/' + ctx.id) : null, Hub.api('GET', '/offer-products')
    ]); }).then(function (results) {
      var o = results[0], products = results[1].products;
      o = o || { kind: 'member_price', currency: 'NZD', order_mode: 'order_request', eligibility: 'all_members' };
      var val = function (k) { return o[k] == null ? '' : String(o[k]); };
      var localDate = function (iso) { if (!iso) return ''; var d = new Date(iso); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
      var checkout = Hub.field('Checkout link', Hub.input('checkout_url', { type: 'url', maxlength: '500', placeholder: 'https://', value: val('checkout_url') }), 'Your own private checkout page. Must start with https://.');
      var mode = Hub.select('order_mode', [['order_request', 'Members send an order request'], ['checkout_link', 'Members use my checkout link']], o.order_mode);
      checkout.hidden = o.order_mode !== 'checkout_link';
      mode.addEventListener('change', function () { checkout.hidden = mode.value !== 'checkout_link'; });
      var options = [['', 'Enter manually']].concat(products.map(function (p) { return [p.id, p.label]; }));
      if (o.product_output_id && !products.some(function (p) { return p.id === o.product_output_id; })) {
        options.push([o.product_output_id, 'Product unavailable — choose another']);
      }
      var picker = Hub.select('product_output_id', options, val('product_output_id'));
      var controls = h('div', { class: 'hub-form__row' },
        Hub.field('Stock shown to members', Hub.select('stock_visibility', [['status', 'Stock status'], ['hidden', 'Hide quantity and status'], ['exact', 'Exact quantity']], o.stock_visibility || 'status'), 'Low stock means five units or fewer.'),
        Hub.field('When stock runs out', Hub.select('empty_action', [['sold_out', 'Mark sold out'], ['pause', 'Pause until restocked']], o.empty_action || 'sold_out'), 'Ordering stops in every mode.'));
      var form = h('form', { class: 'hub-form hub-card', novalidate: true, 'data-testid': 'hub-offer-form' },
        h('div', { class: 'hub-form__row' }, Hub.field('Title', Hub.input('title', { maxlength: '140', required: true, value: val('title'), placeholder: 'e.g. 20% off our autumn gin for members' })), Hub.field('Kind of offer', Hub.select('kind', OFFER_KINDS, o.kind))),
        options.length > 1 ? Hub.field('Core product', picker, 'Link the current workflow photo and live availability. Review the product text before publishing.') : null,
        controls,
        h('div', { class: 'hub-form__row' }, Hub.field('Product', Hub.input('product_name', { maxlength: '140', required: true, value: val('product_name') })), Hub.field('Pack size', Hub.input('pack_size', { maxlength: '80', value: val('pack_size'), placeholder: 'e.g. 6 × 700 ml' }))),
        Hub.field('About the product', Hub.textarea('product_details', { rows: '4', maxlength: '2000', value: val('product_details') }), 'Members see the description you save here.'),
        h('div', { class: 'hub-form__row' }, Hub.field('Member price', Hub.input('price', { type: 'number', min: '0', step: '0.01', inputmode: 'decimal', required: true, value: val('price') })),
          Hub.field('Currency', Hub.select('currency', [['NZD', 'NZD'], ['AUD', 'AUD'], ['USD', 'USD'], ['GBP', 'GBP'], ['EUR', 'EUR']], o.currency))),
        h('div', { class: 'hub-form__row' }, Hub.field('Usual price (optional)', Hub.input('regular_price', { type: 'number', min: '0', step: '0.01', inputmode: 'decimal', value: val('regular_price') })),
          Hub.field('Quantity available (optional)', Hub.input('quantity_available', { type: 'number', min: '0', step: '1', inputmode: 'numeric', value: val('quantity_available') }))),
        Hub.field('Availability', Hub.input('availability', { maxlength: '200', value: val('availability'), placeholder: 'e.g. While stocks last, ships weekly' })),
        h('div', { class: 'hub-form__row' }, Hub.field('Starts (optional)', Hub.input('starts_at', { type: 'datetime-local', value: localDate(o.starts_at) })), Hub.field('Ends (optional)', Hub.input('expires_at', { type: 'datetime-local', value: localDate(o.expires_at) }))),
        Hub.field('Who can order', Hub.input('eligibility_note', { maxlength: '300', value: val('eligibility_note'), placeholder: 'All Hub members (leave blank), or e.g. Licensed retailers only' })),
        Hub.field('Ordering terms', Hub.textarea('ordering_terms', { rows: '2', maxlength: '2000', value: val('ordering_terms'), placeholder: 'Minimum order, payment terms' })),
        Hub.field('Delivery terms', Hub.textarea('delivery_terms', { rows: '2', maxlength: '2000', value: val('delivery_terms'), placeholder: 'Pickup, courier, regions you deliver to' })),
        Hub.field('How members order', mode), checkout,
        h('div', { class: 'hub-form__actions' }, h('a', { class: 'hub-btn', href: editing ? '/hub/offers/' + ctx.id : '/hub/offers' }, 'Cancel'),
          !editing ? h('button', { type: 'submit', class: 'hub-btn', 'data-draft': 'true' }, 'Save as draft') : null,
          h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'data-testid': 'hub-offer-save' }, editing ? 'Save changes' : 'Publish to members')));
      function showLink() {
        controls.hidden = !picker.value;
        ['availability', 'quantity_available'].forEach(function (key) {
          form.elements[key].closest('label').hidden = !!picker.value;
          if (picker.value) form.elements[key].value = '';
        });
      }
      picker.addEventListener('change', function () {
        var product = products.find(function (p) { return p.id === picker.value; });
        if (product) {
          form.elements.product_name.value = product.name;
          form.elements.product_details.value = product.details;
        }
        showLink();
      });
      showLink();
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var d = Hub.formData(form);
        var iso = function (v) { return v ? new Date(v).toISOString() : null; };
        var num = function (v) { return v === '' ? null : v; };
        var payload = { title: d.title, kind: d.kind, product_name: d.product_name, product_details: d.product_details || null, pack_size: d.pack_size || null,
          price: d.price, currency: d.currency, regular_price: num(d.regular_price), availability: d.availability || null,
          quantity_available: d.quantity_available === '' ? null : parseInt(d.quantity_available, 10), eligibility: d.eligibility_note ? 'note' : 'all_members',
          eligibility_note: d.eligibility_note || null, starts_at: iso(d.starts_at), expires_at: iso(d.expires_at), ordering_terms: d.ordering_terms || null,
          delivery_terms: d.delivery_terms || null, order_mode: d.order_mode, checkout_url: d.order_mode === 'checkout_link' ? (d.checkout_url || null) : null };
        if (options.length > 1) {
          payload.product_output_id = picker.value || null;
          payload.stock_visibility = d.stock_visibility;
          payload.empty_action = d.empty_action;
        }
        if (!editing) payload.publish = !(e.submitter && e.submitter.getAttribute('data-draft'));
        Hub.submitting(form, true);
        (editing ? Hub.api('PATCH', '/offers/' + ctx.id, payload) : Hub.api('POST', '/offers', payload))
          .then(function (saved) { location.href = '/hub/offers/' + saved.id; })
          .catch(function (err) { Hub.showErrors(form, err); Hub.submitting(form, false); form.scrollIntoView({ block: 'start' }); });
      });
      Hub.actions(ctx.root, []);
      render(ctx, h('div', { class: 'hub-main--narrow', style: 'margin:0 auto' }, h('div', { style: 'margin-bottom:8px' }, back(editing ? '/hub/offers/' + ctx.id : '/hub/offers', 'Back')),
        Hub.head(ctx.root, editing ? 'Edit offer' : 'New member offer', 'Only signed-in Hub members can see it. It is never shown publicly or to search engines.', []), form));
    });
  };

  /* ================= members and businesses ================= */

  P.members = function (ctx) {
    var params = new URLSearchParams(location.search);
    var q = params.get('q') || '';
    var page = parseInt(params.get('page') || '1', 10) || 1;
    return Hub.api('GET', '/members?' + new URLSearchParams({ q: q, page: String(page) }).toString()).then(function (data) {
      var bar = h('form', { class: 'hub-bar hub-glass', role: 'search' }, Hub.input('q', { type: 'search', placeholder: 'Search people or businesses', 'aria-label': 'Search members', value: q, class: 'hub-input hub-search' }),
        h('button', { type: 'submit', class: 'hub-btn' }, Hub.icon('search'), 'Search'));
      var grid = h('div', { class: 'hub-tiles' });
      data.members.forEach(function (m) {
        grid.appendChild(h('a', { class: 'hub-card hub-card--link hub-row', href: '/hub/members/' + m.id }, Hub.face(m, { href: false }), Hub.who(m)));
      });
      var pager = h('div', { class: 'hub-more hub-row' });
      if (page > 1) pager.appendChild(h('a', { class: 'hub-btn', href: '/hub/members?' + new URLSearchParams({ q: q, page: String(page - 1) }) }, 'Previous'));
      if (page < data.pages) pager.appendChild(h('a', { class: 'hub-btn', href: '/hub/members?' + new URLSearchParams({ q: q, page: String(page + 1) }) }, 'Next'));
      render(ctx, Hub.head(ctx.root, 'Members', data.total + (data.total === 1 ? ' person' : ' people') + ' from producers on biz-e.', [{ label: 'Your profile', href: '/hub/profile' }]), bar,
        data.members.length ? grid : Hub.empty('No one matches', q ? 'Try a different name or business.' : 'Members appear here once their business joins Hub.'), pager);
    });
  };

  P.member = function (ctx) {
    return Hub.api('GET', '/members/' + ctx.id).then(function (m) {
      var buttons = [];
      if (m.me) buttons.push({ label: 'Edit your profile', href: '/hub/profile' });
      else if (m.can_message) buttons.push({ label: 'Message', icon: 'chat', primary: true, testid: 'hub-message-member', run: function () {
        Hub.api('POST', '/conversations', { member_id: m.id }).then(function (c) { location.href = '/hub/messages/' + c.id; }).catch(function (e) { Hub.fail(ctx.root, e); });
      } });
      var card = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row' }, Hub.face(m, { lg: true, href: false }), h('div', { class: 'hub-grow' }, Hub.who(m)),
        !m.me ? Hub.menu([{ label: 'Report ' + m.name, run: function () { Hub.report(ctx.root, 'member', m.id); } }, { label: 'Block ' + m.name, danger: true, run: function () { Hub.block(ctx.root, m, function () { location.href = '/hub/members'; }); } }]) : null),
        m.bio ? h('p', { class: 'hub-text' }, m.bio) : h('p', { class: 'hub-cap', style: 'margin-top:12px' }, 'No bio yet.'));
      var biz = m.business ? h('a', { class: 'hub-card hub-card--link hub-row', href: '/hub/businesses/' + m.business.id }, Hub.face(m.business, { biz: true, href: false }), h('div', { class: 'hub-who' }, h('b', null, m.business.name), h('small', null, m.business.tagline || 'See the business'))) : null;
      render(ctx, h('div', { style: 'margin-bottom:8px' }, back('/hub/members', 'Members')), Hub.head(ctx.root, m.name, m.job_title, buttons), h('div', { class: 'hub-grid' }, card, h('aside', { class: 'hub-rail' }, biz)));
    });
  };

  P.business = function (ctx) {
    return Hub.api('GET', '/businesses/' + ctx.id).then(function (b) {
      var info = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row' }, Hub.face(b, { biz: true, lg: true, href: false }), h('div', { class: 'hub-who hub-grow' }, h('b', { style: 'font-size:18px' }, b.name), h('small', null, [b.industry, b.region].filter(Boolean).join(' · ')))),
        b.tagline ? h('p', { class: 'hub-lede' }, b.tagline) : null, b.about ? h('p', { class: 'hub-text' }, b.about) : null,
        b.website ? h('p', { style: 'margin-top:12px' }, h('a', { href: Hub.safeHref(b.website), rel: 'noopener noreferrer nofollow', target: '_blank' }, b.website.replace(/^https:\/\//, ''))) : null);
      var people = h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'People'));
      if (!b.members.length) people.appendChild(h('p', { class: 'hub-cap' }, 'No one from this business is in Hub yet.'));
      b.members.forEach(function (m) { people.appendChild(h('a', { class: 'hub-list__item', href: '/hub/members/' + m.id }, Hub.face(m, { href: false }), Hub.who(m))); });
      var rail = h('aside', { class: 'hub-rail' }, people);
      var mainCol = h('div', { class: 'hub-stack' }, info);
      if (b.stories.length) {
        mainCol.appendChild(h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'Producer stories'),
          b.stories.map(function (story) {
            return h('a', { class: 'hub-list__item', href: '/hub/stories/' + story.id },
              h('div', { class: 'hub-who hub-grow' }, h('b', null, story.title), story.summary ? h('small', null, story.summary) : null));
          })));
      }
      if (ctx.pillars.offers) {
        Hub.api('GET', '/offers?business=' + encodeURIComponent(b.id)).then(function (data) {
          var card = h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'Member offers'));
          if (!data.offers.length) card.appendChild(h('p', { class: 'hub-cap' }, 'No live offers right now.'));
          data.offers.forEach(function (o) { card.appendChild(h('a', { class: 'hub-list__item', href: '/hub/offers/' + o.id }, h('div', { class: 'hub-who hub-grow' }, h('b', null, o.title), h('small', null, Hub.money(o.price, o.currency) + ' · ' + (OFFER_KIND[o.kind] || ''))))); });
          mainCol.appendChild(card);
        }).catch(function () {});
      }
      var buttons = b.can_edit ? [{ label: 'Edit business profile', href: '/hub/profile#business' }] : [];
      render(ctx, Hub.head(ctx.root, b.name, b.tagline, buttons), h('div', { class: 'hub-grid' }, mainCol, rail));
    });
  };

  /* ================= messages ================= */

  P.messages = function (ctx) {
    return Hub.api('GET', '/conversations').then(function (data) {
      var list = h('ul', { class: 'hub-list' });
      data.conversations.forEach(function (c) {
        list.appendChild(h('li', null, h('a', { class: 'hub-list__item', href: '/hub/messages/' + c.id }, Hub.face(c.with, { href: false }),
          h('div', { class: 'hub-who hub-grow' }, h('b', null, c.with.name), h('small', null, (c.last_from_me ? 'You: ' : '') + (c.last_message || ''))),
          h('div', { style: 'text-align:right' }, h('div', { class: 'hub-cap' }, Hub.when(c.last_message_at)), c.unread ? h('span', { class: 'hub-count' }, String(c.unread)) : null))));
      });
      render(ctx, Hub.head(ctx.root, 'Messages', 'Private conversations with other members.', [{ label: 'Find someone', icon: 'search', href: '/hub/members', primary: true }]),
        data.conversations.length ? h('div', { class: 'hub-card' }, list) : Hub.empty('No conversations yet', 'Open someone’s profile and choose Message to start one.', h('a', { class: 'hub-btn hub-btn--primary', href: '/hub/members' }, 'Browse members')));
    });
  };

  P.conversation = function (ctx) {
    return Hub.api('GET', '/conversations/' + ctx.id).then(function (c) {
      var thread = h('div', { class: 'hub-thread', 'data-hub-thread': true });
      var rendered = new Set();
      var hint;
      function bubble(m) {
        var report = m.mine ? null : h('button', {
          class: 'hub-msg__report', type: 'button', 'aria-label': 'Report message',
          onclick: function () { Hub.report(ctx.root, 'message', m.id); }
        }, 'Report');
        return h('div', { class: 'hub-msg' + (m.mine ? ' hub-msg--mine' : ''), 'data-hub-message': true,
          'data-message-id': m.id, 'data-message-at': m.created_at },
          h('div', null, m.body), h('div', { class: 'hub-msg__meta' }, h('small', null, Hub.when(m.created_at)), report));
      }
      function addMessage(m) {
        if (rendered.has(m.id)) return;
        rendered.add(m.id);
        if (hint) { hint.remove(); hint = null; }
        var previous = thread.lastElementChild;
        while (previous && (previous.dataset.messageAt > m.created_at ||
          (previous.dataset.messageAt === m.created_at && previous.dataset.messageId > m.id))) {
          previous = previous.previousElementSibling;
        }
        thread.insertBefore(bubble(m), previous ? previous.nextSibling : thread.firstChild);
      }
      c.messages.forEach(addMessage);
      var cursor = c.next_cursor;
      var older = h('button', { type: 'button', class: 'hub-btn hub-btn--sm', onclick: function () {
        older.disabled = true;
        Hub.api('GET', '/conversations/' + c.id + '?after=' + encodeURIComponent(cursor)).then(function (page) {
          page.messages.forEach(addMessage);
          thread.scrollTop = 0;
          cursor = page.next_cursor;
          if (!cursor) older.remove();
        }).catch(function (err) { Hub.fail(ctx.root, err); }).finally(function () { older.disabled = false; });
      } }, 'Load older messages');
      if (!c.messages.length) {
        hint = h('p', { class: 'hub-cap', style: 'text-align:center;padding:20px 0' }, 'Say hello.');
        thread.appendChild(hint);
      }
      var input = Hub.textarea('body', { rows: '2', maxlength: '2000', placeholder: 'Write a message…', 'aria-label': 'Write a message', 'data-testid': 'hub-dm-input' });
      var form = h('form', { class: 'hub-compose', novalidate: true }, input, h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'aria-label': 'Send', 'data-testid': 'hub-dm-send' }, Hub.icon('send'), 'Send'));
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        if (!input.value.trim()) return;
        Hub.api('POST', '/conversations/' + c.id + '/messages', { body: input.value }).then(function (m) {
          addMessage(m); input.value = ''; thread.scrollTop = thread.scrollHeight;
        }).catch(function (err) { Hub.fail(ctx.root, err); });
      });
      var head = h('div', { class: 'hub-row', style: 'margin-bottom:12px' }, Hub.face(c.with), h('div', { class: 'hub-grow' }, Hub.who(c.with)),
        c.with.id ? Hub.menu([{ label: 'Block ' + c.with.name, danger: true, run: function () { Hub.block(ctx.root, c.with, function () { location.href = '/hub/messages'; }); } }]) : null);
      Hub.actions(ctx.root, []);
      render(ctx, h('div', { class: 'hub-main--narrow', style: 'margin:0 auto' }, h('div', { style: 'margin-bottom:8px' }, back('/hub/messages', 'Messages')),
        h('div', { class: 'hub-card' }, head, cursor ? older : null, thread, c.can_reply ? form : h('p', { class: 'hub-cap', style: 'margin-top:12px' }, 'You can’t reply to this conversation.'))));
      thread.scrollTop = thread.scrollHeight;
      ctx.onMessages = function (messages) {
        var here = messages.filter(function (m) { return m.conversation_id === c.id; });
        if (!here.length) return;
        var atEnd = thread.scrollHeight - thread.scrollTop - thread.clientHeight <= 24;
        here.forEach(addMessage);
        if (atEnd) thread.scrollTop = thread.scrollHeight;
        return Hub.api('PUT', '/conversations/' + c.id + '/read', { message_id: here[here.length - 1].id });
      };
      var buffered = ctx.pendingMessages;
      ctx.pendingMessages = null;
      if (buffered && buffered.length) ctx.onMessages(buffered).catch(function () {});
    });
  };

  /* ================= groups ================= */

  function groupCard(ctx, g) {
    var join = g.status === 'active' ? h('button', { type: 'button', class: 'hub-btn hub-btn--sm' + (g.joined ? '' : ' hub-btn--primary'), onclick: function (e) {
      e.preventDefault();
      Hub.api(g.joined ? 'DELETE' : 'PUT', '/groups/' + g.id + '/membership').then(function (updated) { card.replaceWith(groupCard(ctx, updated)); }).catch(function (err) { Hub.fail(ctx.root, err); });
    } }, g.joined ? 'Leave' : 'Join') : chip(Hub.label(g.status), g.status === 'rejected' ? 'bad' : 'warn');
    var card = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row hub-spread' }, chip(Hub.label(g.category), 'accent'), join),
      h('a', { class: 'hub-h3', href: '/hub/groups/' + g.id, style: 'display:block;margin-top:12px;text-decoration:none' }, g.name),
      g.description ? h('p', { class: 'hub-cap', style: 'margin-top:6px' }, g.description) : null,
      h('p', { class: 'hub-cap', style: 'margin-top:10px' }, g.member_count + (g.member_count === 1 ? ' member' : ' members')),
      g.decision_note && g.status === 'rejected' ? h('p', { class: 'hub-cap' }, 'Note: ' + g.decision_note) : null);
    if (ctx.admin && g.status === 'proposed') {
      card.appendChild(h('div', { class: 'hub-row', style: 'margin-top:12px' },
        h('button', { type: 'button', class: 'hub-btn hub-btn--sm hub-btn--primary', onclick: function () { decide(true); } }, 'Approve'),
        h('button', { type: 'button', class: 'hub-btn hub-btn--sm', onclick: function () { decide(false); } }, 'Reject')));
    }
    function decide(approve) { Hub.api('POST', '/groups/' + g.id + '/decision', { approve: approve }).then(function () { card.remove(); }).catch(function (e) { Hub.fail(ctx.root, e); }); }
    return card;
  }

  P.groups = function (ctx) {
    var tab = new URLSearchParams(location.search).get('tab') === 'proposed' ? 'proposed' : 'active';
    return Hub.api('GET', '/groups?status=' + tab).then(function (data) {
      var tabs = h('div', { class: 'hub-pills hub-glass' }, h('a', { class: 'hub-pill', href: '/hub/groups', 'aria-current': tab === 'active' ? 'page' : null }, 'Groups'),
        h('a', { class: 'hub-pill', href: '/hub/groups?tab=proposed', 'aria-current': tab === 'proposed' ? 'page' : null }, data.is_admin ? 'Waiting for approval' : 'Your proposals'));
      var grid = h('div', { class: 'hub-tiles' });
      data.groups.forEach(function (g) { grid.appendChild(groupCard(ctx, g)); });
      var propose = function () {
        Hub.sheet(ctx.root, ctx.admin ? 'New group' : 'Propose a group', function (close) {
          var form = h('form', { class: 'hub-form', novalidate: true },
            !ctx.admin ? h('p', { class: 'hub-cap' }, 'A Hub admin reviews new groups, so the community stays in a few lively places rather than many quiet ones.') : null,
            Hub.field('Name', Hub.input('name', { maxlength: '80', required: true })), Hub.field('What is it about?', Hub.select('category', GROUP_CATS, 'interest')),
            Hub.field('Description', Hub.textarea('description', { rows: '3', maxlength: '1000' })),
            h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, ctx.admin ? 'Create group' : 'Send proposal')));
          form.addEventListener('submit', function (e) {
            e.preventDefault();
            var d = Hub.formData(form);
            Hub.api('POST', '/groups', { name: d.name, category: d.category, description: d.description || null }).then(function (g) {
              close(); Hub.toast(ctx.root, g.status === 'active' ? 'Group created.' : 'Proposal sent. A Hub admin will review it.');
              if (g.status === 'active') location.href = '/hub/groups/' + g.id; else location.href = '/hub/groups?tab=proposed';
            }).catch(function (err) { Hub.showErrors(form, err); });
          });
          return form;
        });
      };
      render(ctx, Hub.head(ctx.root, 'Groups', 'Talk shop by industry, region, interest or collaboration.', [{ label: ctx.admin ? 'New group' : 'Propose a group', icon: 'plus', primary: true, run: propose }]), tabs, h('div', { style: 'height:16px' }),
        data.groups.length ? grid : Hub.empty(tab === 'active' ? 'No groups yet' : 'Nothing waiting', tab === 'active' ? 'Propose the first one.' : 'Proposals you send show here until a Hub admin decides.'));
    });
  };

  P.group = function (ctx) {
    return loadMe().then(function () { return Hub.api('GET', '/groups/' + ctx.id); }).then(function (g) {
      var buttons = [];
      if (g.status === 'active' && g.joined && ctx.pillars.feed) buttons.push({ label: 'Post in group', icon: 'plus', primary: true, run: function () { composer(ctx, { groupId: g.id, groupName: g.name }, function (post) { list.insertBefore(postCard(ctx, post), list.firstChild); }); } });
      if (g.status === 'active') buttons.push({ label: g.joined ? 'Leave group' : 'Join group', primary: !g.joined, run: function () { Hub.api(g.joined ? 'DELETE' : 'PUT', '/groups/' + g.id + '/membership').then(function () { location.reload(); }); } });
      if (ctx.admin && g.status === 'active') buttons.push({ label: 'Archive', run: function () { Hub.api('POST', '/groups/' + g.id + '/archive').then(function () { location.href = '/hub/groups'; }); } });
      var list = h('div', { class: 'hub-stack' });
      var people = h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, g.member_count + (g.member_count === 1 ? ' member' : ' members')));
      g.members.forEach(function (m) { people.appendChild(h('a', { class: 'hub-list__item', href: '/hub/members/' + m.id }, Hub.face(m, { href: false }), Hub.who(m))); });
      render(ctx, h('div', { style: 'margin-bottom:8px' }, back('/hub/groups', 'Groups')), Hub.head(ctx.root, g.name, g.description, buttons), h('div', { class: 'hub-grid' }, list, h('aside', { class: 'hub-rail' }, people)));
      if (!ctx.pillars.feed) { list.appendChild(Hub.empty('Group posts are off', 'Posting is switched off for your business right now.')); return; }
      return feedList(ctx, '/groups/' + g.id + '/posts', list, { emptyTitle: 'No posts yet', emptyText: g.joined ? 'Start the conversation.' : 'Join the group to post.' }).then(function (more) { list.appendChild(more); });
    });
  };

  /* ================= events ================= */

  function eventRow(ev) {
    var d = new Date(ev.starts_at);
    return h('a', { class: 'hub-list__item', href: '/hub/events/' + ev.id }, h('div', { class: 'hub-date' }, h('small', null, d.toLocaleDateString(undefined, { month: 'short' })), h('b', null, String(d.getDate()))),
      h('div', { class: 'hub-who hub-grow' }, h('b', null, ev.title), h('small', null, [Hub.label(ev.kind), ev.location, ev.counts.going + ' going'].filter(Boolean).join(' · '))),
      ev.cancelled ? chip('Cancelled', 'bad') : ev.my_rsvp === 'going' ? chip('Going', 'ok') : null);
  }

  function eventForm(ctx, ev, done) {
    ev = ev || {};
    Hub.sheet(ctx.root, ev.id ? 'Edit event' : 'New meetup or event', function (close) {
      var local = function (iso) { if (!iso) return ''; var d = new Date(iso); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
      var groupField = h('div');
      var form = h('form', { class: 'hub-form', novalidate: true },
        Hub.field('Title', Hub.input('title', { maxlength: '140', required: true, value: ev.title || '', 'data-testid': 'hub-event-title' })),
        h('div', { class: 'hub-form__row' }, Hub.field('Kind', Hub.select('kind', EVENT_KINDS, ev.kind || 'tasting')), Hub.field('Capacity (optional)', Hub.input('capacity', { type: 'number', min: '1', inputmode: 'numeric', value: ev.capacity || '' }))),
        h('div', { class: 'hub-form__row' }, Hub.field('Starts', Hub.input('starts_at', { type: 'datetime-local', required: true, value: local(ev.starts_at), 'data-testid': 'hub-event-start' })), Hub.field('Ends (optional)', Hub.input('ends_at', { type: 'datetime-local', value: local(ev.ends_at) }))),
        Hub.field('Where', Hub.input('location', { maxlength: '200', value: ev.location || '', placeholder: 'Address, or online' })),
        Hub.field('Details', Hub.textarea('description', { rows: '3', maxlength: '3000', value: ev.description || '' })), groupField,
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary', 'data-testid': 'hub-event-save' }, ev.id ? 'Save' : 'Create event')));
      if (ctx.pillars.groups) Hub.api('GET', '/groups/mine').then(function (data) {
        if (data.groups.length) groupField.appendChild(Hub.field('Group (optional)', Hub.select('group_id', [['', 'No group']].concat(data.groups.map(function (g) { return [g.id, g.name]; })), ev.group ? ev.group.id : '')));
      });
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var d = Hub.formData(form);
        var iso = function (v) { return v ? new Date(v).toISOString() : null; };
        var payload = { title: d.title, kind: d.kind, starts_at: iso(d.starts_at), ends_at: iso(d.ends_at), location: d.location || null, description: d.description || null,
          capacity: d.capacity ? parseInt(d.capacity, 10) : null };
        if (d.group_id !== undefined) payload.group_id = d.group_id || null;
        if (!payload.starts_at) { Hub.showErrors(form, { message: 'Choose when it starts.' }); return; }
        (ev.id ? Hub.api('PATCH', '/events/' + ev.id, payload) : Hub.api('POST', '/events', payload)).then(function (saved) { close(); done(saved); }).catch(function (err) { Hub.showErrors(form, err); });
      });
      return form;
    });
  }

  P.events = function (ctx) {
    return Hub.api('GET', '/events').then(function (data) {
      var card = h('div', { class: 'hub-card' }, h('ul', { class: 'hub-list' }, data.events.map(function (ev) { return h('li', null, eventRow(ev)); })));
      render(ctx, Hub.head(ctx.root, 'Meetups and events', 'Tastings, visits, workshops and socials with other producers.', [{ label: 'New event', icon: 'calendar', primary: true, testid: 'hub-new-event', run: function () { eventForm(ctx, null, function (ev) { location.href = '/hub/events/' + ev.id; }); } }]),
        data.events.length ? card : Hub.empty('Nothing planned yet', 'Host a tasting, open your doors for a visit, or run a workshop.'));
    });
  };

  P.event = function (ctx) {
    return Hub.api('GET', '/events/' + ctx.id).then(function (ev) {
      var buttons = [];
      if (!ev.cancelled) {
        if (ev.mine) {
          buttons.push({ label: 'Edit', run: function () { eventForm(ctx, ev, function () { location.reload(); }); } });
          buttons.push({ label: 'Cancel event', run: function () { Hub.api('POST', '/events/' + ev.id + '/cancel').then(function () { location.reload(); }); } });
        }
      }
      var rsvp = h('div', { class: 'hub-pills hub-glass', role: 'group', 'aria-label': 'Your RSVP' });
      [['going', 'Going'], ['maybe', 'Maybe'], ['not_going', 'Can’t go']].forEach(function (s) {
        rsvp.appendChild(h('button', { type: 'button', class: 'hub-pill', 'aria-pressed': ev.my_rsvp === s[0] ? 'true' : 'false', disabled: ev.cancelled, 'data-testid': 'hub-rsvp-' + s[0], onclick: function () {
          Hub.api('PUT', '/events/' + ev.id + '/rsvp', { status: s[0] }).then(function () { location.reload(); }).catch(function (e) { Hub.fail(ctx.root, e); });
        } }, s[1]));
      });
      var facts = h('dl', { class: 'hub-facts' }, h('div', null, h('dt', null, 'When'), h('dd', null, Hub.dateTime(ev.starts_at) + (ev.ends_at ? ' to ' + Hub.dateTime(ev.ends_at) : ''))),
        ev.location ? h('div', null, h('dt', null, 'Where'), h('dd', null, ev.location)) : null,
        h('div', null, h('dt', null, 'Going'), h('dd', null, ev.counts.going + (ev.capacity ? ' of ' + ev.capacity : ''))), ev.group ? h('div', null, h('dt', null, 'Group'), h('dd', null, ev.group.name)) : null);
      var card = h('div', { class: 'hub-card' }, h('div', { class: 'hub-row hub-row--wrap' }, chip(Hub.label(ev.kind), 'accent'), ev.cancelled ? chip('Cancelled', 'bad') : null, h('span', { class: 'hub-grow' }),
        !ev.mine ? Hub.menu([{ label: 'Report event', run: function () { Hub.report(ctx.root, 'event', ev.id); } }]) : null),
        facts, ev.description ? h('p', { class: 'hub-text' }, ev.description) : null, h('div', { style: 'margin-top:16px' }, rsvp));
      var going = h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'Who’s going'));
      if (!ev.going.length) going.appendChild(h('p', { class: 'hub-cap' }, 'No one yet.'));
      ev.going.forEach(function (m) { going.appendChild(h('a', { class: 'hub-list__item', href: '/hub/members/' + m.id }, Hub.face(m, { href: false }), Hub.who(m))); });
      render(ctx, h('div', { style: 'margin-bottom:8px' }, back('/hub/events', 'Events')), Hub.head(ctx.root, ev.title, 'Hosted by ' + ev.host.name, buttons), h('div', { class: 'hub-grid' }, card, h('aside', { class: 'hub-rail' }, going)));
    });
  };

  /* ================= stories ================= */

  var STORY_CHIP = { draft: '', awaiting_approval: 'warn', changes_requested: 'bad', approved: 'accent', published: 'ok', withdrawn: 'bad' };

  function storyForm(ctx, story, done) {
    Hub.sheet(ctx.root, story ? 'Edit story' : 'New producer story', function (close) {
      var bizField = h('div');
      var mediaRows = h('div', { class: 'hub-stack' });
      function mediaRow(m) {
        m = m || {};
        var row = h('div', { class: 'hub-form__row' }, Hub.field('Media link', Hub.input('media_url', { type: 'url', value: m.url || '', placeholder: 'YouTube, Vimeo, Spotify, Apple Podcasts or SoundCloud' })),
          Hub.field('Kind', Hub.select('media_kind', [['video', 'Interview video'], ['podcast', 'Podcast episode'], ['clip', 'Clip']], m.kind || 'video')));
        mediaRows.appendChild(row);
      }
      (story && story.media_links && story.media_links.length ? story.media_links : [null]).forEach(mediaRow);
      var form = h('form', { class: 'hub-form', novalidate: true }, bizField,
        Hub.field('Title', Hub.input('title', { maxlength: '160', required: true, value: story ? story.title : '' })),
        Hub.field('Summary', Hub.input('summary', { maxlength: '400', value: story ? story.summary || '' : '' })),
        Hub.field('The story', Hub.textarea('body', { rows: '8', maxlength: '20000', value: story ? story.body || '' : '' }), 'Plain text. Leave a blank line between paragraphs.'),
        mediaRows, h('button', { type: 'button', class: 'hub-btn hub-btn--ghost hub-btn--sm', onclick: function () { mediaRow(); } }, Hub.icon('plus'), 'Add another link'),
        Hub.field('Who can read it', Hub.select('visibility', [['members', 'Hub members only'], ['public', 'Anyone (a public page, once approved)']], story ? story.visibility : 'members')),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Save draft')));
      if (!story) Hub.api('GET', '/businesses').then(function (data) {
        bizField.appendChild(Hub.field('Featured business', Hub.select('business_id', data.businesses.map(function (b) { return [b.id, b.name]; }))));
      });
      form.addEventListener('submit', function (e) {
        e.preventDefault();
        var d = Hub.formData(form);
        var urls = form.querySelectorAll('[name="media_url"]');
        var kinds = form.querySelectorAll('[name="media_kind"]');
        var media = [];
        for (var i = 0; i < urls.length; i++) if (urls[i].value.trim()) media.push({ kind: kinds[i].value, url: urls[i].value.trim() });
        var payload = { title: d.title, summary: d.summary || null, body: d.body || null, media: media, visibility: d.visibility };
        if (!story) payload.business_id = d.business_id;
        (story ? Hub.api('PATCH', '/stories/' + story.id, payload) : Hub.api('POST', '/stories', payload)).then(function (s) { close(); done(s); }).catch(function (err) { Hub.showErrors(form, err); });
      });
      return form;
    });
  }

  P.stories = function (ctx) {
    return Hub.api('GET', '/stories').then(function (data) {
      var grid = h('div', { class: 'hub-tiles' });
      data.stories.forEach(function (s) {
        grid.appendChild(h('a', { class: 'hub-card hub-card--link', href: '/hub/stories/' + s.id }, h('div', { class: 'hub-row hub-spread hub-row--wrap' }, h('span', { class: 'hub-eyebrow', style: 'margin:0' }, s.business ? s.business.name : ''),
          s.status !== 'published' ? chip(Hub.label(s.status), STORY_CHIP[s.status]) : s.visibility === 'public' ? chip('Public', 'ok') : null),
          h('h3', { class: 'hub-h3', style: 'margin-top:8px' }, s.title), s.summary ? h('p', { class: 'hub-cap', style: 'margin-top:6px' }, s.summary) : null,
          s.media.length ? h('p', { class: 'hub-cap', style: 'margin-top:10px' }, s.media.map(function (m) { return Hub.label(m.kind); }).join(' · ')) : null));
      });
      var buttons = data.is_admin ? [{ label: 'New story', icon: 'plus', primary: true, run: function () { storyForm(ctx, null, function (s) { location.href = '/hub/stories/' + s.id; }); } }] : [];
      render(ctx, Hub.head(ctx.root, 'Producer stories', 'Interviews with the people behind the brands.', buttons), data.stories.length ? grid : Hub.empty('No stories yet', 'biz-e interviews producers about their business, products and what they love. Stories appear here once the producer approves them.'));
    });
  };

  P.story = function (ctx) {
    return Hub.api('GET', '/stories/' + ctx.id).then(function (s) {
      var act = function (path, body) { return function () { Hub.api('POST', '/stories/' + s.id + path, body).then(function () { location.reload(); }).catch(function (e) { Hub.fail(ctx.root, e); }); }; };
      var buttons = [];
      if (s.can_edit) {
        if (s.status !== 'withdrawn') buttons.push({ label: 'Edit', run: function () { storyForm(ctx, s, function () { location.reload(); }); } });
        if (s.status === 'draft' || s.status === 'changes_requested') buttons.push({ label: 'Send for approval', primary: true, run: act('/request-approval') });
        if (s.status === 'approved') buttons.push({ label: 'Publish', primary: true, run: act('/publish') });
        if (s.status === 'withdrawn') buttons.push({ label: 'Reopen as draft', run: act('/reopen') });
      }
      if (s.can_approve && s.status === 'awaiting_approval') {
        buttons.push({ label: 'Approve', primary: true, testid: 'hub-story-approve', run: act('/decision', { approve: true }) });
        buttons.push({ label: 'Ask for changes', run: function () {
          Hub.sheet(ctx.root, 'Ask for changes', function (close) {
            var form = h('form', { class: 'hub-form' }, Hub.field('What should change?', Hub.textarea('note', { rows: '4', maxlength: '500' })),
              h('div', { class: 'hub-form__actions' }, h('button', { type: 'button', class: 'hub-btn', onclick: close }, 'Cancel'), h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Send')));
            form.addEventListener('submit', function (e) { e.preventDefault(); act('/decision', { approve: false, note: Hub.formData(form).note || null })(); });
            return form;
          });
        } });
      }
      if (s.can_approve && s.status !== 'withdrawn' && s.status !== 'draft') buttons.push({ label: 'Withdraw consent', run: act('/withdraw', { note: null }) });
      var article = h('article', { class: 'hub-card hub-story' }, h('div', { class: 'hub-row hub-row--wrap' }, chip(Hub.label(s.status), STORY_CHIP[s.status]), chip(s.visibility === 'public' ? 'Public' : 'Members only', s.visibility === 'public' ? 'ok' : '')),
        s.summary ? h('p', { class: 'hub-lede' }, s.summary) : null);
      s.media.forEach(function (m) {
        article.appendChild(h('figure', { class: 'hub-embed' }, h('iframe', { src: Hub.safeHref(m.embed), title: m.title || Hub.label(m.kind), loading: 'lazy', sandbox: 'allow-scripts allow-same-origin allow-presentation allow-popups',
          referrerpolicy: 'strict-origin-when-cross-origin', allow: 'encrypted-media; picture-in-picture; fullscreen' })));
      });
      var prose = h('div', { class: 'hub-prose' });
      s.paragraphs.forEach(function (p) { prose.appendChild(h('p', null, p)); });
      article.appendChild(prose);
      if (s.approval_note && (s.can_edit || s.can_approve)) article.appendChild(h('p', { class: 'hub-cap', style: 'margin-top:14px' }, 'Note: ' + s.approval_note));
      var biz = s.business ? h('a', { class: 'hub-card hub-card--link hub-row', href: '/hub/businesses/' + s.business.id }, Hub.face(s.business, { biz: true, href: false }), h('div', { class: 'hub-who' }, h('b', null, s.business.name), h('small', null, ctx.pillars.offers ? 'Profile and member offers' : 'See the business'))) : null;
      var share = s.status === 'published' && s.visibility === 'public' ? h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'Public page'), h('p', { class: 'hub-cap' }, 'Anyone can read this story. Member offers stay private.'),
        h('a', { href: '/stories/' + encodeURIComponent(s.slug), class: 'hub-btn hub-btn--sm', style: 'margin-top:10px' }, Hub.icon('link'), 'Open public page')) : null;
      render(ctx, h('div', { style: 'margin-bottom:8px' }, back('/hub/stories', 'Stories')), Hub.head(ctx.root, s.title, s.business ? s.business.name : null, buttons), h('div', { class: 'hub-grid' }, article, h('aside', { class: 'hub-rail' }, biz, share)));
    });
  };

  /* ================= profile, notifications, moderation ================= */

  P.profile = function (ctx) {
    return loadMe().then(function () { return Promise.all([Hub.api('GET', '/business'), Hub.api('GET', '/blocks'), me.can_manage_members ? Hub.api('GET', '/business/members') : null]); }).then(function (r) {
      var biz = r[0], blocks = r[1], team = r[2];
      function save(form, method, path, after) {
        form.addEventListener('submit', function (e) {
          e.preventDefault();
          var d = Hub.formData(form);
          Object.keys(d).forEach(function (k) { if (d[k] === '' && k !== 'display_name') d[k] = null; });
          Hub.submitting(form, true);
          Hub.api(method, path, d).then(function () { Hub.toast(ctx.root, 'Saved.'); Hub.submitting(form, false); if (after) after(); }).catch(function (err) { Hub.showErrors(form, err); Hub.submitting(form, false); });
        });
        return form;
      }
      var mine = save(h('form', { class: 'hub-card hub-form', novalidate: true, id: 'you' }, h('h2', { class: 'hub-h2' }, 'You'),
        h('div', { class: 'hub-form__row' }, Hub.field('Display name', Hub.input('display_name', { maxlength: '120', required: true, value: me.display_name })), Hub.field('Job title', Hub.input('job_title', { maxlength: '120', value: me.job_title || '' }))),
        Hub.field('About you', Hub.textarea('bio', { rows: '3', maxlength: '1000', value: me.bio || '' }), 'Other members see this. Your email and role are never shown.'),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Save'))), 'PATCH', '/me');
      var business = me.can_manage_business ? save(h('form', { class: 'hub-card hub-form', novalidate: true, id: 'business' }, h('h2', { class: 'hub-h2' }, 'Your business in Hub'),
        h('p', { class: 'hub-cap' }, 'Only these details are shown to other members. Nothing comes from your production, stock, sales or compliance records.'),
        h('div', { class: 'hub-form__row' }, Hub.field('Business name', Hub.input('display_name', { maxlength: '120', required: true, value: biz.name })), Hub.field('Tagline', Hub.input('tagline', { maxlength: '160', value: biz.tagline || '' }))),
        h('div', { class: 'hub-form__row' }, Hub.field('Industry', Hub.input('industry', { maxlength: '80', value: biz.industry || '', placeholder: 'e.g. Distillery' })), Hub.field('Region', Hub.input('region', { maxlength: '80', value: biz.region || '', placeholder: 'e.g. Wellington' }))),
        Hub.field('Website', Hub.input('website', { type: 'url', maxlength: '300', value: biz.website || '', placeholder: 'https://' })),
        Hub.field('About the business', Hub.textarea('about', { rows: '4', maxlength: '2000', value: biz.about || '' })),
        h('div', { class: 'hub-form__actions' }, h('button', { type: 'submit', class: 'hub-btn hub-btn--primary' }, 'Save'))), 'PATCH', '/business') : null;
      var prefs = h('form', { class: 'hub-card hub-form', id: 'notifications' }, h('h2', { class: 'hub-h2' }, 'Notifications'), h('p', { class: 'hub-cap' }, 'Choose what Hub tells you about. Notifications show in Hub only.'));
      var PREF_LABEL = { comment: 'Comments on your posts', reaction: 'Reactions to your posts', dm: 'New messages', order_request: 'Order requests', event: 'Event updates and RSVPs', story: 'Stories about your business', group: 'Group decisions' };
      Object.keys(me.notification_prefs).forEach(function (k) {
        var box = h('input', { type: 'checkbox', name: k });
        box.checked = !!me.notification_prefs[k];
        box.addEventListener('change', function () {
          var body = {}; body[k] = box.checked;
          Hub.api('PUT', '/me/notification-preferences', { prefs: body }).then(function () { Hub.toast(ctx.root, 'Saved.'); }).catch(function (e) { box.checked = !box.checked; Hub.fail(ctx.root, e); });
        });
        prefs.appendChild(h('label', { class: 'hub-check' }, box, PREF_LABEL[k] || Hub.label(k)));
      });
      var blocked = h('div', { class: 'hub-card', id: 'blocked' }, h('h2', { class: 'hub-h2' }, 'Blocked members'));
      if (!blocks.blocked.length) blocked.appendChild(h('p', { class: 'hub-cap' }, 'You haven’t blocked anyone.'));
      blocks.blocked.forEach(function (b) {
        var row = h('div', { class: 'hub-list__item' }, h('div', { class: 'hub-grow hub-who' }, h('b', null, b.name)), h('button', { type: 'button', class: 'hub-btn hub-btn--sm', onclick: function () { Hub.api('DELETE', '/blocks/' + b.id).then(function () { row.remove(); }); } }, 'Unblock'));
        blocked.appendChild(row);
      });
      var teamCard = null;
      if (team) {
        teamCard = h('div', { class: 'hub-card', id: 'team' }, h('h2', { class: 'hub-h2' }, 'Your team in Hub'), h('p', { class: 'hub-cap' }, 'Hub access is separate from what people can see in Production, Sales and Compliance. Removing someone from your organisation also removes them from Hub.'));
        var STATUS = { active: ['Active', 'ok'], inactive: ['Not active', ''], suspended_by_org: ['Hub access paused', 'warn'], suspended_by_hub: ['Suspended by Hub admins', 'bad'] };
        team.members.forEach(function (m) {
          var s = STATUS[m.status] || [m.status, ''];
          var action = m.me ? null : h('button', { type: 'button', class: 'hub-btn hub-btn--sm', 'data-testid': 'hub-team-toggle', onclick: function () {
            Hub.api('PUT', '/business/members/' + m.id + '/suspension', { suspended: m.status !== 'suspended_by_org' }).then(function () { location.reload(); }).catch(function (e) { Hub.fail(ctx.root, e); });
          } }, m.status === 'suspended_by_org' ? 'Restore Hub access' : 'Pause Hub access');
          teamCard.appendChild(h('div', { class: 'hub-list__item' }, h('span', { class: 'hub-face' }, m.initials), h('div', { class: 'hub-who hub-grow' }, h('b', null, m.name), h('small', null, m.job_title || '')), chip(s[0], s[1]), action));
        });
      }
      var buttons = [{ label: 'See your profile', href: '/hub/members/' + me.id }];
      if (me.is_platform_admin) buttons.push({ label: 'Moderation', href: '/hub/moderation' });
      Hub.actions(ctx.root, []);
      render(ctx, Hub.head(ctx.root, 'Your Hub profile', 'How you and your business appear to other producers.', buttons), h('div', { class: 'hub-grid' }, h('div', { class: 'hub-stack' }, mine, business, teamCard), h('aside', { class: 'hub-rail' }, prefs, blocked)));
    });
  };

  P.notifications = function (ctx) {
    return Hub.api('GET', '/notifications').then(function (data) {
      var list = h('ul', { class: 'hub-list' });
      data.notifications.forEach(function (n) {
        list.appendChild(h('li', null, h('a', { class: 'hub-list__item', href: Hub.safeHref(n.link || '/hub'), onclick: function () { Hub.api('POST', '/notifications/' + n.id + '/read').catch(function () {}); } },
          h('div', { class: 'hub-who hub-grow' }, h('b', { style: n.read ? 'font-weight:600' : '' }, n.title), h('small', null, Hub.label(n.kind) + ' · ' + Hub.when(n.created_at))), n.read ? null : h('span', { class: 'hub-count', 'aria-label': 'Unread' }, '1'))));
      });
      render(ctx, Hub.head(ctx.root, 'Notifications', null, [{ label: 'Mark all read', run: function () { Hub.api('POST', '/notifications/read').then(function () { location.reload(); }); } }, { label: 'Settings', href: '/hub/profile#notifications' }]),
        data.notifications.length ? h('div', { class: 'hub-card' }, list) : Hub.empty('You’re all caught up', 'Comments, messages, order requests and event updates show here.'));
    });
  };

  P.moderation = function (ctx) {
    var status = new URLSearchParams(location.search).get('status') || 'open';
    return Promise.all([Hub.api('GET', '/moderation/reports?status=' + encodeURIComponent(status)), Hub.api('GET', '/moderation/audit')]).then(function (r) {
      var tabs = h('div', { class: 'hub-pills hub-glass' }, [['open', 'Open'], ['actioned', 'Actioned'], ['dismissed', 'Dismissed']].map(function (t) {
        return h('a', { class: 'hub-pill', href: '/hub/moderation?status=' + t[0], 'aria-current': t[0] === status ? 'page' : null }, t[1]);
      }));
      var list = h('div', { class: 'hub-stack' });
      r[0].reports.forEach(function (rep) {
        var card = h('div', { class: 'hub-card', 'data-hub-report': rep.id }, h('div', { class: 'hub-row hub-row--wrap' }, chip(Hub.label(rep.target_type), 'accent'), chip(Hub.label(rep.reason), 'warn'), h('span', { class: 'hub-cap' }, Hub.when(rep.created_at))),
          h('p', { class: 'hub-text' }, rep.content || '(no longer available)'),
          h('p', { class: 'hub-cap', style: 'margin-top:8px' }, 'By ' + (rep.author ? rep.author.name : 'unknown') + ' · reported by ' + (rep.reporter ? rep.reporter.name : 'a member')),
          rep.details ? h('p', { class: 'hub-cap' }, '“' + rep.details + '”') : null);
        if (rep.status === 'open') {
          var resolve = function (body) { return function () { Hub.api('POST', '/moderation/reports/' + rep.id, body).then(function () { card.remove(); Hub.toast(ctx.root, 'Done.'); }).catch(function (e) { Hub.fail(ctx.root, e); }); }; };
          card.appendChild(h('div', { class: 'hub-row hub-row--wrap', style: 'margin-top:12px' },
            rep.target_type !== 'member' ? h('button', { type: 'button', class: 'hub-btn hub-btn--sm hub-btn--primary', onclick: resolve({ outcome: 'actioned', remove_content: true }) }, 'Remove content') : null,
            h('button', { type: 'button', class: 'hub-btn hub-btn--sm hub-btn--danger', onclick: resolve({ outcome: 'actioned', remove_content: rep.target_type !== 'member', suspend_member: true }) }, 'Remove and suspend member'),
            h('button', { type: 'button', class: 'hub-btn hub-btn--sm', onclick: resolve({ outcome: 'dismissed' }) }, 'Dismiss')));
        } else if (rep.resolution_note) card.appendChild(h('p', { class: 'hub-cap' }, 'Note: ' + rep.resolution_note));
        list.appendChild(card);
      });
      var audit = h('div', { class: 'hub-card' }, h('h2', { class: 'hub-h2' }, 'Recent admin actions'));
      if (!r[1].events.length) audit.appendChild(h('p', { class: 'hub-cap' }, 'Nothing yet.'));
      r[1].events.slice(0, 20).forEach(function (e) { audit.appendChild(h('div', { class: 'hub-list__item' }, h('div', { class: 'hub-who' }, h('b', null, Hub.label(e.action)), h('small', null, Hub.label(e.target_type) + ' · ' + Hub.when(e.created_at))))); });
      Hub.actions(ctx.root, []);
      render(ctx, Hub.head(ctx.root, 'Moderation', 'Reports from members, and what Hub admins did about them.', []), tabs, h('div', { style: 'height:16px' }),
        h('div', { class: 'hub-grid' }, r[0].reports.length ? list : Hub.empty('Nothing to review', status === 'open' ? 'No open reports.' : 'None yet.'), h('aside', { class: 'hub-rail' }, audit)));
    });
  };

  Hub.mount();
})();
