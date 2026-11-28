(function () {
  'use strict';

  var share = document.querySelector('[data-story-share]');
  var native = share.querySelector('[data-native-share]');
  var manual = share.querySelector('.hub-share__manual');
  var status = share.querySelector('.hub-share__status');
  var data = { title: share.dataset.shareTitle, url: share.dataset.shareUrl };

  function showLink() {
    manual.hidden = false;
    manual.select();
    status.textContent = 'Select and copy the story link.';
  }

  share.querySelector('[data-copy-story]').addEventListener('click', function () {
    if (!navigator.clipboard) {
      showLink();
      return;
    }
    navigator.clipboard.writeText(data.url).then(function () {
      status.textContent = 'Link copied.';
    }).catch(showLink);
  });

  if (typeof navigator.share === 'function') {
    native.hidden = false;
    native.addEventListener('click', function () {
      navigator.share(data).catch(function (error) {
        if (error.name !== 'AbortError') showLink();
      });
    });
  }
})();
