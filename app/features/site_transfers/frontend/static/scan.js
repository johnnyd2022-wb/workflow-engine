/* The Scan sheet on Stock transfers: read one code by phone camera, hand scanner or typing.

   window.BizeTransferScan(dialog, onCode) returns { open, close }. onCode(code) runs once per code and
   returns what to show: '' when it has been dealt with, a message, or a list of buttons to choose from.
   The camera uses the browser's own decoder, or the app's copy of ZXing where there is none (iPhone,
   Firefox, most desktops). It runs only while the sheet is open and the page is showing. */
(function () {
  'use strict';

  var EVERY_MS = 300;
  var WIDEST = 1024; // enough detail for a small label without keeping a phone busy
  var decoder = null;

  function loadZxing(src) {
    if (window.ZXing) return Promise.resolve(window.ZXing);
    if (!decoder) {
      decoder = new Promise(function (resolve, reject) {
        var tag = document.createElement('script');
        tag.src = src;
        tag.onload = function () { if (window.ZXing) resolve(window.ZXing); else reject(new Error('no decoder')); };
        tag.onerror = function () { tag.remove(); reject(new Error('no decoder')); };
        document.head.appendChild(tag);
      });
      decoder.catch(function () { decoder = null; });
    }
    return decoder;
  }

  window.BizeTransferScan = function (dialog, onCode) {
    var $ = function (s) { return dialog.querySelector(s); };
    var view = $('[data-scan-view]'), video = $('video'), useCamera = $('[data-scan-camera]');
    var form = $('form'), input = $('input'), note = $('[data-scan-note]'), choices = $('[data-scan-choices]');
    var stream = null, starting = false, timer = null, turn = 0, native = null, last = null;

    function show(text) { note.textContent = text; note.hidden = !text; }

    function stop() {
      turn += 1; // anything still on its way (permission, a frame) belongs to an earlier turn
      starting = false;
      clearTimeout(timer);
      if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null; last = null;
      video.srcObject = null;
      view.hidden = true;
    }

    function noCamera(text) { stop(); useCamera.hidden = false; show(text); }

    async function read(canvas) {
      if (native) {
        try {
          var found = await native.detect(canvas);
          return found.length ? found[0].rawValue : null;
        } catch (_) { native = null; } // there in name only on some phones
      }
      var zxing = await loadZxing(dialog.dataset.zxingSrc);
      try {
        var source = new zxing.HTMLCanvasElementLuminanceSource(canvas);
        return new zxing.MultiFormatReader().decode(new zxing.BinaryBitmap(new zxing.HybridBinarizer(source))).getText();
      } catch (_) { return null; } // no code in this frame
    }

    async function look(mine) {
      if (mine !== turn) return;
      var code = null;
      if (video.videoWidth) {
        var canvas = document.createElement('canvas');
        var scale = Math.min(1, WIDEST / video.videoWidth);
        canvas.width = Math.round(video.videoWidth * scale);
        canvas.height = Math.round(video.videoHeight * scale);
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        try { code = await read(canvas); } catch (_) {
          if (mine === turn) noCamera('The camera can’t read codes on this device. Type the code instead.');
          return;
        }
        if (mine !== turn) return;
      }
      // A single blurred frame can misread a barcode, so two in a row must agree.
      if (code && code === last) { stop(); take(code); return; }
      if (code) last = code;
      timer = setTimeout(look, EVERY_MS, mine);
    }

    async function start() {
      stop();
      if (document.hidden) return;
      starting = true;
      show('');
      choices.replaceChildren();
      useCamera.hidden = true;
      var mine = turn;
      try {
        var got = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment', width: { ideal: 1280 } }, audio: false });
        if (mine !== turn) { got.getTracks().forEach(function (t) { t.stop(); }); return; }
        if (document.hidden) {
          got.getTracks().forEach(function (t) { t.stop(); });
          noCamera('');
          return;
        }
        starting = false;
        stream = got;
        try { native = window.BarcodeDetector ? new window.BarcodeDetector() : null; } catch (_) { native = null; }
        view.hidden = false;
        video.srcObject = stream;
        await video.play();
      } catch (_) {
        if (mine === turn) noCamera('The camera isn’t available. Check this site may use it, or type the code.');
        return;
      }
      look(mine);
    }

    async function take(code) {
      choices.replaceChildren();
      var mine = turn;
      function current() { return mine === turn && dialog.open; }
      show('');
      var answer = await onCode(code, current);
      if (!current()) return;
      if (typeof answer === 'string') {
        show(answer);
        if (answer) { useCamera.hidden = !canUseCamera(); input.value = code; input.select(); }
        return;
      }
      show('More than one thing matches. Which is it?');
      answer.forEach(function (button) { choices.append(button); });
      answer[0].focus();
    }

    function canUseCamera() { return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia); }

    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var code = input.value.trim();
      if (code) { stop(); take(code); }
    });
    useCamera.addEventListener('click', start);
    $('[data-scan-close]').addEventListener('click', function () { stop(); dialog.close(); });
    dialog.addEventListener('close', stop);
    function hidden() { if (document.hidden && (starting || stream)) noCamera(''); }
    document.addEventListener('visibilitychange', hidden);

    return {
      open: function () {
        input.value = '';
        show('');
        choices.replaceChildren();
        view.hidden = true;
        useCamera.hidden = !canUseCamera();
        dialog.showModal();
        // On a phone go straight to the camera; its keyboard would cover it. Elsewhere be ready for a hand scanner.
        if (canUseCamera() && window.matchMedia('(pointer: coarse)').matches) start();
        else input.focus();
      },
      close: function () { stop(); dialog.close(); },
      destroy: function () { stop(); document.removeEventListener('visibilitychange', hidden); },
    };
  };
}());
