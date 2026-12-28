/**
 * Step positions, compared exactly.
 *
 * The API sends a position as text ("10000.00000000000000000000", up to 30 digits before the point and 20
 * after). As text, step 10 comes before step 2; as a Number, large or close positions round to the same value.
 */
(function () {
  'use strict';

  var PLACES = 20; // the digits the database keeps after the point
  var DECIMAL = /^(-?)(\d+)(?:\.(\d*))?(?:e([+-]?\d{1,2}))?$/i;

  /** The position as a whole number of its smallest unit, or null for a step that has none yet. */
  function value(position) {
    var parts = position == null ? null : DECIMAL.exec(String(position).trim());
    if (!parts) return null;
    var fraction = parts[3] || '';
    var shift = PLACES - fraction.length + Number(parts[4] || 0);
    var digits = BigInt(parts[2] + fraction);
    var scaled = shift >= 0 ? digits * BigInt(10) ** BigInt(shift) : digits / BigInt(10) ** BigInt(-shift);
    return parts[1] ? -scaled : scaled;
  }

  /** For Array.sort: by position, steps without one last, then by step number. */
  function compare(a, b) {
    var pa = value(a && a.position);
    var pb = value(b && b.position);
    if (pa !== pb) {
      if (pa === null) return 1;
      if (pb === null) return -1;
      return pa < pb ? -1 : 1;
    }
    return ((a && a.step_number) || 0) - ((b && b.step_number) || 0);
  }

  window.StepPosition = Object.freeze({ value: value, compare: compare });
})();
