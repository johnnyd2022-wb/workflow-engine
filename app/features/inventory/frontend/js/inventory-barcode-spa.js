/**
 * Inventory add-by-barcode SPA page: camera scan + manual entry, then inline form (same fields as add manual) with API lookup.
 * Logic mirrored from core2.html barcode scan modal (BarcodeDetector + ZXing fallback).
 */
(function () {
  'use strict';

  var barcodeStream = null;
  var lastBarcodeValue = null;
  var barcodeScanLoopId = null;
  var barcodeConfidenceCounter = 0;
  var decodeInProgress = false;
  var barcodeConsecutiveFailures = 0;
  var lastBarcodeDecodeTime = 0;
  var barcodeCandidateHistory = [];
  var lastFrameStabilityScore = null;
  var BARCODE_SCAN_INTERVAL_MS = 250;
  var BARCODE_UNLIKELY_RETRY_MS = 1500;
  var lastDecodeStart = 0;
  var lastDecodeCostMs = 0;
  var DECODE_TIMEOUT_MS = 800;
  var BARCODE_EDGE_MIN_CHANGE = 16; // of 255, within two pixels
  var BARCODE_MIN_EDGES = 8; // a row through the smallest QR code has more
  var BARCODE_STABILITY_DIFF_THRESHOLD = 40;
  var BARCODE_EXPOSURE_STABILITY_MAX = 60;
  var BARCODE_HISTORY_LENGTH = 10;
  var BARCODE_VOTE_QUORUM = 5;
  var BARCODE_EDGE_VOLATILITY_MAX = 0.45;
  var BARCODE_CENTER_BORDER_MAX = 90;
  var lastFrameEdgeScore = null;
  var lowLightViolationCounter = 0;
  var motionViolationCounter = 0;
  var HYSTERESIS_LIMIT = 5;
  var lastBarcodeStatusMessage = '';
  var scannerStateEnterTime = Date.now();
  var STATE_MIN_DWELL_MS = 900;

  var SCANNER_STATE = { SCANNING: 0, VERIFYING: 1, LOW_LIGHT_WARNING: 2, HOLD_STEADY: 3, CONFIRMED: 4 };
  var scannerState = SCANNER_STATE.SCANNING;

  function transitionScannerState(newState, message) {
    if (scannerState === newState) return;
    var now = Date.now();
    if (now - scannerStateEnterTime < STATE_MIN_DWELL_MS) {
      return;
    }
    scannerState = newState;
    scannerStateEnterTime = now;
    setBarcodeStatusDebounced(message);
  }

  // Is there anything sharp enough to be a barcode? Decoding costs hundreds of milliseconds on a phone,
  // so frames without it are tried less often. A hint only: dim or tiny codes can miss it. Counts abrupt light changes along evenly spaced rows
  // and columns at full resolution: shrinking the frame would average a small label's bars away.
  function hasSharpDetail(canvas) {
    var lines = 16;
    function sharpest(length, across, draw) {
      var strip = document.createElement('canvas');
      strip.width = length;
      strip.height = lines;
      var ctx = strip.getContext('2d', { willReadFrequently: true });
      for (var n = 0; n < lines; n++) draw(ctx, Math.floor((n + 0.5) * across / lines), n);
      var data = ctx.getImageData(0, 0, length, lines).data;
      var best = 0;
      for (var y = 0; y < lines; y++) {
        var edges = 0;
        for (var x = 2; x < length; x++) {
          var i = (y * length + x) * 4;
          var change = data[i] + data[i + 1] + data[i + 2] - data[i - 8] - data[i - 7] - data[i - 6];
          if (Math.abs(change) / 3 >= BARCODE_EDGE_MIN_CHANGE) edges++;
        }
        best = Math.max(best, edges);
      }
      return best;
    }
    var w = canvas.width, h = canvas.height;
    return sharpest(w, h, function (ctx, y, n) { ctx.drawImage(canvas, 0, y, w, 1, 0, n, w, 1); }) >= BARCODE_MIN_EDGES ||
      sharpest(h, w, function (ctx, x, n) {
        ctx.setTransform(0, 1, 1, 0, 0, 0); // a column of the frame becomes a row of the strip
        ctx.drawImage(canvas, x, 0, 1, h, n, 0, 1, h);
      }) >= BARCODE_MIN_EDGES;
  }

  function frameStabilityScore(canvas) {
    var ctx = canvas.getContext('2d');
    var img = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var d = img.data;
    var cx = 0, cy = 0, total = 0;
    for (var y = 0; y < canvas.height; y++) {
      for (var x = 0; x < canvas.width; x++) {
        var idx = (y * canvas.width + x) * 4;
        var g = (d[idx] + d[idx + 1] + d[idx + 2]) / 3;
        cx += x * g;
        cy += y * g;
        total += g;
      }
    }
    if (!total) return 0;
    cx /= total;
    cy /= total;
    return Math.sqrt(cx * cx + cy * cy);
  }

  function exposureStabilityScore(canvas) {
    var ctx = canvas.getContext('2d');
    var img = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var d = img.data;
    var brightnessSamples = [];
    for (var i = 0; i < d.length; i += 4) {
      brightnessSamples.push((d[i] + d[i + 1] + d[i + 2]) / 3);
    }
    if (!brightnessSamples.length) return 0;
    var mean = brightnessSamples.reduce(function (a, b) { return a + b; }, 0) / brightnessSamples.length;
    var variance = brightnessSamples.reduce(function (a, b) { return a + (b - mean) * (b - mean); }, 0) / brightnessSamples.length;
    return Math.sqrt(variance);
  }

  function centerBorderLuminanceDiff(canvas) {
    var ctx = canvas.getContext('2d');
    var img = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var d = img.data;
    var w = canvas.width;
    var h = canvas.height;
    var margin = Math.floor(Math.min(w, h) * 0.15);
    var cx1 = margin;
    var cx2 = w - margin;
    var cy1 = margin;
    var cy2 = h - margin;
    var centerSum = 0, centerN = 0;
    var borderSum = 0, borderN = 0;
    for (var y = 0; y < h; y++) {
      for (var x = 0; x < w; x++) {
        var idx = (y * w + x) * 4;
        var g = (d[idx] + d[idx + 1] + d[idx + 2]) / 3;
        if (x >= cx1 && x < cx2 && y >= cy1 && y < cy2) {
          centerSum += g;
          centerN++;
        } else {
          borderSum += g;
          borderN++;
        }
      }
    }
    var centerMean = centerN ? centerSum / centerN : 128;
    var borderMean = borderN ? borderSum / borderN : 128;
    return Math.abs(centerMean - borderMean);
  }

  function sobelEdgeDensity(canvas) {
    var ctx = canvas.getContext('2d');
    var w = canvas.width;
    var h = canvas.height;
    var img = ctx.getImageData(0, 0, w, h);
    var d = img.data;
    var step = 4;
    var sum = 0, n = 0;
    for (var y = 1; y < h - 1; y += step) {
      for (var x = 1; x < w - 1; x += step) {
        var idx = (y * w + x) * 4;
        var g = function (xx, yy) {
          var i = (yy * w + xx) * 4;
          return (d[i] + d[i + 1] + d[i + 2]) / 3;
        };
        var gx = g(x + 1, y) - g(x - 1, y);
        var gy = g(x, y + 1) - g(x, y - 1);
        sum += Math.sqrt(gx * gx + gy * gy);
        n++;
      }
    }
    return n ? sum / n : 0;
  }

  function stopBarcodeScanLoop() {
    if (barcodeScanLoopId != null) {
      cancelAnimationFrame(barcodeScanLoopId);
      barcodeScanLoopId = null;
    }
  }

  function safeSet(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function getCodeForContinue() {
    var manual = document.getElementById('barcode-manual-input');
    var typed = manual && (manual.value || '').trim();
    if (typed) return typed;
    if (lastBarcodeValue) return String(lastBarcodeValue).trim();
    var rv = document.getElementById('barcode-result-value');
    return rv ? (rv.textContent || '').trim() : '';
  }

  function syncContinueButtonState() {
    var btn = document.getElementById('barcode-continue-btn');
    if (!btn) return;
    btn.disabled = !getCodeForContinue();
  }

  var refreshCostHint = null; // set once the Total paid field is attached
  var packField = null; // Pack size ("24 × 200 mL"), attached with the cost field

  function applyLookupToForm(code, res) {
    var bi = document.getElementById('barcode-inv-barcode-input');
    var bdw = document.getElementById('barcode-inv-barcode-display-wrap');
    var bd = document.getElementById('barcode-inv-barcode-display');
    var nameEl = document.getElementById('barcode-inv-name');
    var unitEl = document.getElementById('barcode-inv-unit');
    var supplierEl = document.getElementById('barcode-inv-supplier');
    var qtyEl = document.getElementById('barcode-inv-quantity');
    if (bi) bi.value = code;
    if (bdw) bdw.style.display = 'block';
    if (bd) bd.textContent = code;
    if (res && res.exists && res.product) {
      var p = res.product;
      if (nameEl) nameEl.value = p.name || '';
      if (unitEl) unitEl.value = p.unit || 'kg';
      if (supplierEl) supplierEl.value = (p.supplier || '').trim();
      if (packField) { packField.clear(); if (p.pack) { packField.input.value = p.pack; packField.input.dispatchEvent(new Event('input')); } }
      if (qtyEl && p.quantity != null && String(p.quantity).trim() !== '') {
        var qn = parseFloat(String(p.quantity).replace(',', '.'));
        qtyEl.value = !isNaN(qn) ? String(qn) : '';
      } else if (qtyEl) {
        qtyEl.value = '';
      }
    } else {
      if (nameEl) nameEl.value = '';
      if (unitEl) unitEl.value = 'kg';
      if (supplierEl) supplierEl.value = '';
      if (qtyEl) qtyEl.value = '';
      if (packField) packField.clear();
    }
    var pd = document.getElementById('barcode-inv-purchase');
    var bn = document.getElementById('barcode-inv-batch');
    var ed = document.getElementById('barcode-inv-expiry');
    if (pd) pd.value = '';
    if (bn) bn.value = '';
    if (ed) ed.value = '';
  }

  function showFormAfterLookup(code, res) {
    var scan = document.getElementById('barcode-step-scan');
    var formWrap = document.getElementById('barcode-step-form');
    if (scan) scan.style.display = 'none';
    if (formWrap) formWrap.style.display = 'block';
    applyLookupToForm(code, res);
    if (refreshCostHint) refreshCostHint(); // the Total paid hint follows the filled-in lot
    var q = document.getElementById('barcode-inv-quantity');
    if (q) q.focus();
  }

  function proceedToItemForm() {
    var code = getCodeForContinue();
    if (!code) {
      if (typeof window.showNotification === 'function') {
        window.showNotification('error', 'Barcode required', 'Enter or scan a barcode first.');
      }
      return;
    }
    closeBarcodeCamera();
    var btn = document.getElementById('barcode-continue-btn');
    if (!window.CoreAPI || !window.CoreAPI.lookupBarcode) {
      showFormAfterLookup(code, { exists: false });
      return;
    }
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Looking up…';
    }
    window.CoreAPI.lookupBarcode(code).then(function (res) {
      if (btn) {
        btn.disabled = false;
        btn.textContent = 'Continue';
      }
      showFormAfterLookup(code, res || { exists: false });
    }).catch(function () {
      if (btn) {
        btn.disabled = false;
        btn.textContent = 'Continue';
      }
      showFormAfterLookup(code, { exists: false });
    });
  }

  function backToScanStep() {
    var scan = document.getElementById('barcode-step-scan');
    var formWrap = document.getElementById('barcode-step-form');
    var form = document.getElementById('barcode-add-inventory-form');
    if (formWrap) formWrap.style.display = 'none';
    if (scan) scan.style.display = 'block';
    if (form) form.reset();
    if (packField) packField.clear();
    var bdw = document.getElementById('barcode-inv-barcode-display-wrap');
    if (bdw) bdw.style.display = 'none';
    lastBarcodeValue = null;
    var manual = document.getElementById('barcode-manual-input');
    if (manual) manual.value = '';
    var prev = document.getElementById('barcode-result-preview');
    if (prev) prev.style.display = 'none';
    safeSet('barcode-result-value', '');
    syncContinueButtonState();
    var cameraPanel = document.getElementById('barcode-camera-panel');
    if (cameraPanel && cameraPanel.style.display !== 'none') {
      startBarcodeCamera();
    }
  }

  function bindInventoryFormSubmit() {
    var form = document.getElementById('barcode-add-inventory-form');
    if (!form || form.getAttribute('data-barcode-inv-bound') === '1') return;
    form.setAttribute('data-barcode-inv-bound', '1');
    // Where the scanned stock goes; only shown with multiple sites on (site-picker.js).
    var sitePick = window.BizeSite ? window.BizeSite.mount(form.querySelector('[data-site-pick]')) : null;
    // Live cost (8.1e-2): what this delivery cost, for people who may enter cost. Adding to a
    // barcode already in stock prices just this delivery.
    var costField = { value: function () { return null; } };
    var paidForField = { value: function () { return {}; } };
    function attachCost() {
      var unitSel = document.getElementById('barcode-inv-unit');
      var qtyInput = document.getElementById('barcode-inv-quantity');
      if (!unitSel || !window.BizECost || costField.attached) return;
      var nameInput = document.getElementById('barcode-inv-name');
      packField = window.BizECost.packField(unitSel.closest('div'), {
        id: 'barcode-inv-pack',
        unit: function () { return unitSel.value; },
        name: function () { return nameInput ? nameInput.value : ''; },
        watch: [unitSel, nameInput],
        labelClass: 'spa-field-label',
        inputClass: 'spa-inp',
        onChange: function () { if (costField.refresh) costField.refresh(); },
      });
      costField = window.BizECost.totalPaidField(packField.input.closest('div'), {
        quantity: function () { return qtyInput.value; },
        unit: function () { return unitSel.value; },
        name: function () { return nameInput ? nameInput.value : ''; },
        pack: function () { return packField.text(); },
        watch: [qtyInput, unitSel, nameInput, packField.input],
        labelClass: 'spa-field-label',
        inputClass: 'spa-inp',
        hint: 'What this delivery cost. Lets biz-e cost every batch made from it.',
      });
      costField.attached = true;
      paidForField = window.BizECost.paidForField(unitSel.closest('div'), {
        id: 'barcode-inv-paid-for',
        total: function () { return costField; },
        hint: 'Who paid for this delivery. ',
        labelClass: 'spa-field-label',
        inputClass: 'spa-inp',
      });
      refreshCostHint = function () { if (costField.refresh) costField.refresh(); };
    }
    if (window.BizECost) attachCost(); else document.addEventListener('bizecost:ready', attachCost, { once: true });
    var saveKey = null; // one key per delivery, kept across retries so a lost reply can't add it twice
    form.addEventListener('submit', async function (e) {
      e.preventDefault();
      e.stopPropagation();
      var formData = new FormData(this);
      var name = (formData.get('name') || '').trim();
      var quantity = parseFloat(formData.get('quantity'));
      var unit = (formData.get('unit') || '').trim();
      if (!name) {
        if (window.showNotification) window.showNotification('error', 'Validation Error', 'Please enter an item name');
        return false;
      }
      if (!quantity || isNaN(quantity) || quantity <= 0) {
        if (window.showNotification) window.showNotification('error', 'Validation Error', 'Please enter a quantity greater than 0');
        return false;
      }
      if (!unit) {
        if (window.showNotification) window.showNotification('error', 'Validation Error', 'Please select a unit');
        return false;
      }
      var payload = {
        name: name,
        quantity: quantity,
        unit: unit,
        inventory_type: 'raw_material',
        supplier: (formData.get('supplier') || '').trim() || null,
        purchase_date: formData.get('purchaseDate') || null,
        supplier_batch_number: (formData.get('batchNumber') || '').trim() || null,
        expiry_date: formData.get('expiryDate') || null,
        barcode: (formData.get('barcode') || '').trim() || null,
        source_method: 'barcode_scan',
      };
      var paid = costField.value();
      if (paid === false) {
        if (window.showNotification) window.showNotification('error', 'Check total paid', 'Enter what was paid as an amount, like 45.00, or leave it blank.');
        return false;
      }
      if (paid != null) payload.total_paid = paid;
      Object.assign(payload, paidForField.value());
      var pack = packField ? packField.value() : null;
      if (pack === false) {
        if (window.showNotification) window.showNotification('error', 'Check pack size', 'Write the pack size like 24 × 200 mL, 700 mL or 25 kg, or leave it blank.');
        return false;
      }
      if (pack) payload.pack = pack;
      try {
        if (!window.CoreAPI || !window.CoreAPI.createInventoryItem) {
          console.error('CoreAPI.createInventoryItem is not available.', payload);
          return false;
        }
        if (window.BizeSite) window.BizeSite.into(payload, sitePick);
        if (!saveKey) saveKey = window.CoreAPI._newIdempotencyKey ? window.CoreAPI._newIdempotencyKey() : null;
        var added = await window.CoreAPI.createInventoryItem(payload, saveKey ? { idempotencyKey: saveKey } : {});
        saveKey = null;
        if (window.showNotification) {
          window.showNotification('success', 'Inventory Item Added', 'The item has been added to inventory.');
        }
        this.reset();
        var leave = function () { window.location.href = '/core'; };
        if (window.BizECost) window.BizECost.paidForProblems(added, leave); else leave();
      } catch (err) {
        if (err && err.status && err.status < 500 && err.status !== 401) saveKey = null;
        console.error('Failed to create inventory item', err);
        if (window.showNotification) {
          var why = err && err.status === 400 && err.message ? err.message : 'There was a problem saving this inventory item.';
          window.showNotification('error', 'Failed to Add Item', why);
        }
      }
      return false;
    });
  }

  function setBarcodeStatus(msg) {
    safeSet('barcode-capture-status', msg);
  }

  function setBarcodeStatusDebounced(msg) {
    if (msg === lastBarcodeStatusMessage) return;
    lastBarcodeStatusMessage = msg;
    setBarcodeStatus(msg);
  }

  function startBarcodeScanLoop() {
    stopBarcodeScanLoop();
    var video = document.getElementById('barcode-video');
    var statusEl = document.getElementById('barcode-capture-status');
    if (!video || !statusEl) return;
    setBarcodeStatus('Scanning…');
    function scheduleNext() {
      if (barcodeScanLoopId != null) cancelAnimationFrame(barcodeScanLoopId);
      barcodeScanLoopId = requestAnimationFrame(tick);
    }
    function tick() {
      if (barcodeScanLoopId != null) {
        cancelAnimationFrame(barcodeScanLoopId);
        barcodeScanLoopId = null;
      }
      if (lastBarcodeValue) return;
      if (!video.videoWidth || !video.readyState || video.readyState < 2) {
        scheduleNext();
        return;
      }
      if (decodeInProgress) {
        scheduleNext();
        return;
      }
      var now = Date.now();
      var intervalMs = barcodeConsecutiveFailures >= 5 ? 600 : (barcodeConfidenceCounter >= 1 ? 300 : BARCODE_SCAN_INTERVAL_MS);
      if (now - lastBarcodeDecodeTime < intervalMs) {
        scheduleNext();
        return;
      }
      lastBarcodeDecodeTime = now;

      var canvas = document.createElement('canvas');
      canvas.width = video.videoWidth;
      canvas.height = video.videoHeight;
      canvas.getContext('2d').drawImage(video, 0, 0);

      // Once a code has been read, keep going at full pace. Until then rest as long as the last miss took,
      // and try an unlikely frame only now and then.
      var likely = barcodeCandidateHistory.length > 0 || hasSharpDetail(canvas);
      if (!barcodeCandidateHistory.length) {
        var restMs = likely ? Math.min(2 * lastDecodeCostMs, BARCODE_UNLIKELY_RETRY_MS) : BARCODE_UNLIKELY_RETRY_MS;
        if (now - lastDecodeStart < restMs) {
          scheduleNext();
          return;
        }
      }
      lastDecodeStart = now;

      var currentStability = frameStabilityScore(canvas);
      if (lastFrameStabilityScore != null && Math.abs(currentStability - lastFrameStabilityScore) > BARCODE_STABILITY_DIFF_THRESHOLD) {
        motionViolationCounter += 0.2;
        if (motionViolationCounter >= HYSTERESIS_LIMIT) transitionScannerState(SCANNER_STATE.HOLD_STEADY, 'Hold camera steady');
      } else {
        motionViolationCounter = Math.max(0, motionViolationCounter - 0.3);
      }
      lastFrameStabilityScore = currentStability;

      var exposureScore = exposureStabilityScore(canvas);
      var exposureUpper = BARCODE_EXPOSURE_STABILITY_MAX * 1.5;
      var exposureLower = BARCODE_EXPOSURE_STABILITY_MAX * 0.8;

      if (exposureScore > exposureUpper) {
        lowLightViolationCounter++;
      } else if (exposureScore < exposureLower) {
        lowLightViolationCounter = Math.max(0, lowLightViolationCounter - 1);
      }

      if (lowLightViolationCounter >= HYSTERESIS_LIMIT && scannerState !== SCANNER_STATE.LOW_LIGHT_WARNING) {
        transitionScannerState(SCANNER_STATE.LOW_LIGHT_WARNING, 'Move to brighter area');
        var hintEl = document.getElementById('barcode-low-light-hint');
        if (hintEl) hintEl.style.display = 'block';
      }
      if (centerBorderLuminanceDiff(canvas) > BARCODE_CENTER_BORDER_MAX) {
        lowLightViolationCounter++;
        if (lowLightViolationCounter >= HYSTERESIS_LIMIT && scannerState !== SCANNER_STATE.LOW_LIGHT_WARNING) {
          transitionScannerState(SCANNER_STATE.LOW_LIGHT_WARNING, 'Move to brighter area');
          var hintEl2 = document.getElementById('barcode-low-light-hint');
          if (hintEl2) hintEl2.style.display = 'block';
        }
      } else {
        lowLightViolationCounter = Math.max(0, lowLightViolationCounter - 0.5);
      }
      var currentEdge = sobelEdgeDensity(canvas);
      var edgeVolatility = lastFrameEdgeScore != null
        ? Math.abs(currentEdge - lastFrameEdgeScore) / (lastFrameEdgeScore + 1)
        : 0;
      if (edgeVolatility > BARCODE_EDGE_VOLATILITY_MAX) {
        motionViolationCounter += 0.2;
        if (motionViolationCounter >= HYSTERESIS_LIMIT) transitionScannerState(SCANNER_STATE.HOLD_STEADY, 'Hold camera steady');
      } else {
        motionViolationCounter = Math.max(0, motionViolationCounter - 0.3);
      }
      lastFrameEdgeScore = currentEdge;

      decodeInProgress = true;
      decodeBarcodeFromCanvas(canvas).then(function (value) {
        decodeInProgress = false;
        lastDecodeCostMs = Date.now() - now;
        if (value && !lastBarcodeValue) {
          barcodeCandidateHistory.push(value);
          if (barcodeCandidateHistory.length > BARCODE_HISTORY_LENGTH) barcodeCandidateHistory.shift();
          var counts = {};
          for (var i = 0; i < barcodeCandidateHistory.length; i++) {
            var v = barcodeCandidateHistory[i];
            counts[v] = (counts[v] || 0) + 1;
          }
          var accepted = null;
          for (var k in counts) { if (counts[k] >= BARCODE_VOTE_QUORUM) { accepted = k; break; } }
          if (accepted) {
            // The same code read this many times is proof enough, however plain the picture.
            lastBarcodeValue = accepted;
            barcodeCandidateHistory = [];
            barcodeConsecutiveFailures = 0;
            safeSet('barcode-result-value', accepted);
            var preview = document.getElementById('barcode-result-preview');
            if (preview) preview.style.display = 'block';
            syncContinueButtonState();
            transitionScannerState(SCANNER_STATE.CONFIRMED, 'Barcode confirmed.');
            stopBarcodeScanLoop();
          } else {
            transitionScannerState(SCANNER_STATE.VERIFYING, 'Verifying barcode');
          }
        } else {
          barcodeCandidateHistory = [];
          if (value) { barcodeConsecutiveFailures = 0; }
          else if (likely) { // a miss on a blank or blurred frame says nothing about the light
            barcodeConsecutiveFailures++;
            if (barcodeConsecutiveFailures >= 8) {
              transitionScannerState(SCANNER_STATE.LOW_LIGHT_WARNING, 'Move to brighter area');
              var hintEl3 = document.getElementById('barcode-low-light-hint');
              if (hintEl3) hintEl3.style.display = 'block';
            } else {
              transitionScannerState(SCANNER_STATE.SCANNING, 'Scanning…');
            }
          }
        }
      }).catch(function () {
        decodeInProgress = false;
        barcodeConsecutiveFailures++;
      });
      scheduleNext();
    }
    scheduleNext();
  }

  function closeBarcodeCamera() {
    stopBarcodeScanLoop();
    if (barcodeStream) {
      barcodeStream.getTracks().forEach(function (t) { t.stop(); });
      barcodeStream = null;
    }
    var vid = document.getElementById('barcode-video');
    if (vid) vid.srcObject = null;
  }

  function resetScannerUi() {
    lastBarcodeValue = null;
    barcodeConfidenceCounter = 0;
    barcodeConsecutiveFailures = 0;
    barcodeCandidateHistory = [];
    lastFrameStabilityScore = null;
    lastFrameEdgeScore = null;
    lowLightViolationCounter = 0;
    motionViolationCounter = 0;
    lastBarcodeStatusMessage = '';
    scannerState = SCANNER_STATE.SCANNING;
    stopBarcodeScanLoop();
    var resultPreview = document.getElementById('barcode-result-preview');
    if (resultPreview) resultPreview.style.display = 'none';
    syncContinueButtonState();
    var manualInput = document.getElementById('barcode-manual-input');
    if (manualInput) manualInput.value = '';
    var lowLightHint = document.getElementById('barcode-low-light-hint');
    if (lowLightHint) lowLightHint.style.display = 'none';
    transitionScannerState(SCANNER_STATE.SCANNING, 'Point camera at barcode');
  }

  function startBarcodeCamera() {
    resetScannerUi();
    var cam = document.getElementById('barcode-camera-viewport');
    var video = document.getElementById('barcode-video');
    if (!video) return;
    if (cam) cam.style.display = 'block';
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      var constraints = { video: { facingMode: 'environment', width: { ideal: 1280, min: 640 }, height: { ideal: 720, min: 480 } }, audio: false };
      navigator.mediaDevices.getUserMedia(constraints).then(function (stream) {
        barcodeStream = stream;
        video.srcObject = stream;
        video.onloadedmetadata = function () {
          video.play().then(function () { startBarcodeScanLoop(); }).catch(function () { startBarcodeScanLoop(); });
        };
      }).catch(function () {
        navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' }, audio: false }).then(function (stream) {
          barcodeStream = stream;
          video.srcObject = stream;
          video.onloadedmetadata = function () {
            video.play().then(function () { startBarcodeScanLoop(); }).catch(function () { startBarcodeScanLoop(); });
          };
        }).catch(function () {
          navigator.mediaDevices.getUserMedia({ video: true, audio: false }).then(function (stream) {
            barcodeStream = stream;
            video.srcObject = stream;
            video.onloadedmetadata = function () {
              video.play().then(function () { startBarcodeScanLoop(); }).catch(function () { startBarcodeScanLoop(); });
            };
          }).catch(function () {
            if (cam) cam.style.display = 'none';
          });
        });
      });
    } else {
      if (cam) cam.style.display = 'none';
    }
  }

  function resizeCanvas(canvas, scale) {
    var temp = document.createElement('canvas');
    temp.width = Math.max(1, Math.floor(canvas.width * scale));
    temp.height = Math.max(1, Math.floor(canvas.height * scale));
    temp.getContext('2d').drawImage(canvas, 0, 0, temp.width, temp.height);
    return temp;
  }

  function adaptiveContrastEnhance(canvas) {
    var ctx = canvas.getContext('2d');
    var img = ctx.getImageData(0, 0, canvas.width, canvas.height);
    var d = img.data;
    var block = 32;
    var w = canvas.width;
    var h = canvas.height;

    function blockMean(x, y) {
      var sum = 0, n = 0;
      for (var yy = y; yy < Math.min(y + block, h); yy++) {
        for (var xx = x; xx < Math.min(x + block, w); xx++) {
          var idx = (yy * w + xx) * 4;
          sum += (d[idx] + d[idx + 1] + d[idx + 2]) / 3;
          n++;
        }
      }
      return n ? sum / n : 128;
    }

    for (var y = 0; y < h; y += block) {
      for (var x = 0; x < w; x += block) {
        var localMean = blockMean(x, y);
        var gain = 128 / (localMean + 1);
        for (var yy2 = y; yy2 < Math.min(y + block, h); yy2++) {
          for (var xx2 = x; xx2 < Math.min(x + block, w); xx2++) {
            var i = (yy2 * w + xx2) * 4;
            d[i] = Math.min(255, d[i] * gain);
            d[i + 1] = Math.min(255, d[i + 1] * gain);
            d[i + 2] = Math.min(255, d[i + 2] * gain);
          }
        }
      }
    }

    ctx.putImageData(img, 0, 0);
    return canvas;
  }

  // The ZXing fallback for browsers without BarcodeDetector. It is the library's own UMD bundle,
  // vendored as zxing-library.min.js (npm @zxing/library 0.19.1, umd/index.min.js, MIT, see
  // docs/third-party-notices.md) and served from our origin. It used to be import()ed from
  // cdn.jsdelivr.net, which the page's script-src ('self' + nonce) refuses. The template gives
  // the served URL in data-zxing-src because url_for() is not available here.
  var zxingLoading = null;
  function loadZxing() {
    if (window.ZXing) return Promise.resolve(window.ZXing);
    if (zxingLoading) return zxingLoading;
    var root = document.getElementById('barcode-spa-root');
    var src = root && root.getAttribute('data-zxing-src');
    if (!src) return Promise.reject(new Error('The barcode decoder is not configured'));
    zxingLoading = new Promise(function (resolve, reject) {
      var tag = document.createElement('script');
      tag.src = src;
      tag.onload = function () {
        if (window.ZXing) resolve(window.ZXing);
        else { zxingLoading = null; reject(new Error('The barcode decoder did not start')); }
      };
      tag.onerror = function () {
        zxingLoading = null;
        tag.remove();
        reject(new Error('The barcode decoder could not be loaded'));
      };
      document.head.appendChild(tag);
    });
    return zxingLoading;
  }

  function decodeBarcodeFromCanvas(canvas) {
    canvas = adaptiveContrastEnhance(canvas);
    var formats = ['qr_code', 'ean_13', 'ean_8', 'code_128', 'code_39', 'code_93', 'upc_a', 'upc_e', 'itf', 'codabar', 'pdf417', 'aztec', 'data_matrix'];
    function tryBarcodeDetector(targetCanvas) {
      if (typeof BarcodeDetector === 'undefined') return Promise.resolve(null);
      var detector;
      try {
        detector = new BarcodeDetector({ formats: formats });
      } catch (e) {
        try { detector = new BarcodeDetector(); } catch (e2) { return Promise.resolve(null); }
      }
      return detector.detect(targetCanvas).then(function (results) {
        return results.length ? results[0].rawValue : null;
      }).catch(function () { return null; });
    }
    function tryZxing(targetCanvas) {
      // Decode straight from the canvas: no blob: image (img-src refuses it) and no CDN.
      return loadZxing().then(function (zxing) {
        var source = new zxing.HTMLCanvasElementLuminanceSource(targetCanvas);
        var bitmap = new zxing.BinaryBitmap(new zxing.HybridBinarizer(source));
        try {
          return new zxing.MultiFormatReader().decode(bitmap).getText();
        } catch (e) {
          return null; // NotFoundException (no barcode in this frame) and checksum/format errors
        }
      }).catch(function () { return null; });
    }
    function decodeOne(c) {
      return tryBarcodeDetector(c).then(function (value) {
        if (value) return value;
        return tryZxing(c);
      });
    }
    function withTimeout(p) {
      return new Promise(function (resolve) {
        var done = false;
        var t = setTimeout(function () {
          if (done) return;
          done = true;
          resolve(null);
        }, DECODE_TIMEOUT_MS);
        p.then(function (v) {
          if (done) return;
          done = true;
          clearTimeout(t);
          resolve(v);
        }).catch(function () {
          if (done) return;
          done = true;
          clearTimeout(t);
          resolve(null);
        });
      });
    }
    return withTimeout(decodeOne(canvas)).then(function (value) {
      if (value) return value;
      return withTimeout(decodeOne(resizeCanvas(canvas, 0.75)));
    }).then(function (value) {
      if (value) return value;
      return withTimeout(decodeOne(resizeCanvas(canvas, 0.5)));
    });
  }

  function attachHandlers() {
    var captureBtn = document.getElementById('barcode-capture-btn');
    if (captureBtn) {
      captureBtn.addEventListener('click', function () {
        if (lastBarcodeValue) return;
        var video = document.getElementById('barcode-video');
        if (!video || !video.videoWidth) return;
        transitionScannerState(SCANNER_STATE.SCANNING, 'Scanning…');
        var canvas = document.createElement('canvas');
        canvas.width = video.videoWidth;
        canvas.height = video.videoHeight;
        canvas.getContext('2d').drawImage(video, 0, 0);
        decodeBarcodeFromCanvas(canvas).then(function (value) {
          if (value) {
            lastBarcodeValue = value;
            safeSet('barcode-result-value', value);
            var prev = document.getElementById('barcode-result-preview');
            if (prev) prev.style.display = 'block';
            syncContinueButtonState();
            transitionScannerState(SCANNER_STATE.CONFIRMED, 'Barcode confirmed.');
            stopBarcodeScanLoop();
          } else {
            transitionScannerState(SCANNER_STATE.SCANNING, 'Point camera at barcode');
            if (typeof window.showNotification === 'function') {
              window.showNotification('info', 'No barcode in shot', 'Hold the barcode in view or tap Capture again.');
            }
          }
        }).catch(function (err) {
          transitionScannerState(SCANNER_STATE.SCANNING, 'Point camera at barcode');
          if (typeof window.showNotification === 'function') {
            window.showNotification('error', 'Decode failed', err && err.message ? err.message : 'Try manual entry.');
          }
        });
      });
    }

    var manualInput = document.getElementById('barcode-manual-input');
    if (manualInput) {
      manualInput.addEventListener('input', function () {
        syncContinueButtonState();
      });
      manualInput.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') {
          e.preventDefault();
          var v = (this.value || '').trim();
          if (v) {
            lastBarcodeValue = v;
            safeSet('barcode-result-value', v);
            var resPrev = document.getElementById('barcode-result-preview');
            if (resPrev) resPrev.style.display = 'block';
            syncContinueButtonState();
          }
        }
      });
    }

    var continueBtn = document.getElementById('barcode-continue-btn');
    if (continueBtn) {
      continueBtn.addEventListener('click', function () {
        proceedToItemForm();
      });
    }

    var changeCodeBtn = document.getElementById('barcode-change-code-btn');
    if (changeCodeBtn) {
      changeCodeBtn.addEventListener('click', function () {
        backToScanStep();
      });
    }

    bindInventoryFormSubmit();

    window.addEventListener('pagehide', closeBarcodeCamera);

    if (!window.__barcodeSpaHtmxCleanupBound) {
      window.__barcodeSpaHtmxCleanupBound = true;
      document.body.addEventListener('htmx:afterSwap', function () {
        if (!document.getElementById('barcode-spa-root')) closeBarcodeCamera();
      });
    }
  }

  function isBarcodeCameraAvailable() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {
      return Promise.resolve(false);
    }
    var CAMERA_CHECK_TIMEOUT_MS = 3000;
    return new Promise(function (resolve) {
      var settled = false;
      var timer = setTimeout(function () {
        if (settled) return;
        settled = true;
        resolve(false);
      }, CAMERA_CHECK_TIMEOUT_MS);
      try {
        navigator.mediaDevices.enumerateDevices()
          .then(function (devices) {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            resolve(devices.some(function (d) { return d && d.kind === 'videoinput'; }));
          })
          .catch(function () {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            resolve(false);
          });
      } catch (e) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(false);
      }
    });
  }

  function initPage() {
    var root = document.getElementById('barcode-spa-root');
    if (!root || root.getAttribute('data-barcode-spa-init') === '1') return;
    root.setAttribute('data-barcode-spa-init', '1');

    attachHandlers();
    syncContinueButtonState();

    var cameraPanel = document.getElementById('barcode-camera-panel');
    var noCamMsg = document.getElementById('barcode-no-camera-msg');

    isBarcodeCameraAvailable().then(function (hasCamera) {
      if (hasCamera && cameraPanel) {
        cameraPanel.style.display = 'block';
        startBarcodeCamera();
      } else {
        if (cameraPanel) cameraPanel.style.display = 'none';
        if (noCamMsg) noCamMsg.style.display = 'block';
      }
    }).catch(function () {
      if (cameraPanel) cameraPanel.style.display = 'none';
      if (noCamMsg) noCamMsg.style.display = 'block';
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initPage);
  } else {
    initPage();
  }
})();
