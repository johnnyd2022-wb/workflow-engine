import test from "node:test";
import assert from "node:assert/strict";
import "../../app/features/compliant/frontend/static/calculator-catalogue.js";
const { tools, calculate } = globalThis.ProducerTools;
const mode = (id, k = 0) => tools.find((t) => t.id === id).modes[k];
const run = (id, k, args) => calculate(mode(id, k), args).map((r) => r.value);
const near = (actual, expected, tol = 1e-8) =>
  assert.ok(Math.abs(actual - expected) <= tol, actual + " vs " + expected);
// OIML R22 table IVa, pages 52 and 53. Densities rounded to 0.01 kg/m³.
const water = (32.5 * 948.05 - 20 * 897.65) / 998.2;
const examples = [
  ...[32.5, 40, 20, 65].map((x, k) => [
    "dilution",
    k,
    [
      [20, 65, 40],
      [20, 65, 32.5],
      [65, 40, 32.5],
      [20, 40, 32.5],
    ][k],
    [x, water, 13, 12.5],
  ]),
  ["dilution", 4, [65, 20, 20, 20, 40, 20], [water, 12.858445, 32.5, 65, 20, 13], 0.0003],
  ["dilution", 5, [65, 20, 20, 40, 20], [water, 12.858445, 32.5, 65, 20, 13], 0.0003],
  ["absolute-alcohol", 3, [65, 20, 20, 20], [13, 65, 20]],
  ["absolute-alcohol", 4, [65, 20, 20], [13, 65, 20]],
  ["absolute-alcohol", 5, [65, 20], [65]],
  ["absolute-alcohol", 0, [250, 12], [30]],
  ["absolute-alcohol", 1, [30, 12], [250]],
  ["absolute-alcohol", 2, [30, 250], [12]],
  ["standard-drinks", 0, [100, 10], [0.78924, 7.8924]],
  ["standard-drinks", 1, [0.78924, 10], [100]],
  ["proof", 0, [57], [114]],
  ["proof", 1, [114], [57]],
  ["alcohol-by-weight", 0, [10, 1], [7.906608174890279]],
  ["alcohol-by-weight", 1, [7.906608174890279, 1], [10]],
  ["blend", 0, [200, 50, 10, 20], [50, 150, 40]],
  ["barrel-loss", 0, [100, 10, 2], [81, 19, 19]],
  ["gravity", 0, [1.05], [12.387647125, 12.387647125, 145 / 21]],
  ...[1, 2, 3].map((k) => [
    "gravity",
    k,
    [k === 3 ? 145 / 21 : 12.387647125],
    [1.05],
  ]),
  ["fermentation-abv", 0, [1.06, 1.012], [6.3, 80]],
  ["hydrometer", 0, [1.062, 15, 15], [1.062]],
  ["refractometer", 0, [10.4, 5, 1.04], [1.00739351, 10]],
  ["yeast-pitch", 0, [100, 10, 1, 200], [5, 1000]],
  ["bitterness", 0, [20, 1.05, 25, 5, 60], [14.4165, 23.0664], 0.0001],
  ["beer-colour", 0, [3.785411784, 0.45359237, 1], [1.4922, 2.939634]],
  ["carbonation", 0, [4, 2.5], [11.86, 81.79], 0.005],
  ["potential-alcohol", 0, [24, 0.55], [13.2]],
  ["sugar-acid", 0, [21, 7], [30, 0.7]],
  ["harvest-targets", 0, [21, 24, 6, 5], [-3, 1]],
  ["harvest-yield", 0, [10, 600, 2500, 80], [6000, 3, 2000, 2000]],
  ["harvest-yield", 1, [2, 5, 625, 2500, 80], [6250, 4, 2000, 250]],
  [
    "tank-volume",
    0,
    [2, 2, 0, 1],
    [1000 * Math.PI, 2000 * Math.PI, 1000 * Math.PI],
  ],
  ["keg-fill", 0, [101, 50, 1], [2, 100, 1, 0]],
  ["bottle-yield", 1, [7.14, 700, 6, 2], [9, 1, 3, 0.1428, 0.6972]],
  ["bottle-yield", 0, [10, 750, 6, 0], [13, 2, 1, 0, 0.25]],
  ["yield-loss", 0, [100, 10, 10], [81, 19, 81, 90]],
  ["yield-loss", 1, [100, 10, 10], [80, 20, 80, 90]],
  ["unit-cost", 0, [20, 20, 50, 10, 25, 20], [4, 5, 100]],
  ["wine-cost", 0, [200, 100, 100, 100, 750, 1, 20], [4, 4, 5]],
  // Synthetic rates for arithmetic only
  ["excise", 0, [40, 50, 3], [60, 20]],
  ["excise", 1, [40, 3], [120, 40]],
];
for (const [id, k, args, expected, tol] of examples)
  test(id + " / " + mode(id, k).label, () => {
    const actual = run(id, k, args);
    expected.forEach((x, i) =>
      near(actual[i], x, id === "dilution" && i === 1 ? 0.0003 : tol),
    );
  });
test("all modes covered and every field rejects missing, nonfinite and out-of-range inputs", () => {
  for (const t of tools)
    t.modes.forEach((m, k) => {
      const eg = examples.find(([id, i]) => id === t.id && i === k);
      assert.ok(eg);
      m.fields.forEach((f, i) => {
        for (const bad of [
          null,
          NaN,
          Infinity,
          f.min - 1,
          f.max + 1,
          ...(f.integer ? [2.5] : []),
        ]) {
          const args = [...eg[2]];
          args[i] = bad;
          assert.throws(() => calculate(m, args));
        }
      });
    });
});
test("invalid physical cases", () => {
  for (const [id, k, args] of [
    ["dilution", 0, [1, 40, 50]],
    ["blend", 0, [10, 40, 10, 50]],
    ["absolute-alcohol", 2, [5, 4]],
    ["tank-volume", 0, [1, 2, 1, 4]],
    ["yield-loss", 1, [1, 0.5, 0.6]],
    ["fermentation-abv", 0, [1.01, 1.02]],
  ])
    assert.throws(() => run(id, k, args));
});
test("mass and volume conservation across strengths, cones and pack boundaries", () => {
  for (let i = 1; i <= 100; i++) {
    const [end, added, lal] = run("dilution", 0, [10, i, i / 2]);
    near(end, 20);
    near(lal, i / 10);
    assert.ok(added > 0);
    const [n, packed, lost, left] = run("keg-fill", 0, [i, 0.3, 2]);
    near(packed + lost + left, i);
    assert.ok(left < 0.306 && n >= 0);
    near(
      run("tank-volume", 0, [2, 2, 1, i / 100])[0],
      (1000 * Math.PI * (i / 100) ** 3) / 3,
    );
  }
  near(run("yield-loss", 1, [0.3, 0.1, 0.2])[0], 0);
  near(run("keg-fill", 0, [0.3, 0.1, 0])[0], 3);
  near(run("keg-fill", 0, [0.299999999999, 0.1, 0])[0], 2);
});
test("zero extract corresponds to water", () => {
  near(run("gravity", 0, [1])[0], 0);
  near(run("gravity", 2, [0])[0], 1);
});
test("additional rounded OIML density pairs at 20 °C", () => {
  for (const [a, rhoA, b, rhoB] of [
    [100, 789.24, 50, 930.14],
    [80, 859.27, 40, 948.05],
    [95, 811.38, 10, 984.71],
    [60, 909.11, 30, 962.21],
  ]) {
    const [end, added] = run("dilution", 0, [10, a, b]);
    near(added, (end * rhoB - 10 * rhoA) / 998.2, 0.001);
  }
});
test("OIML R22 IVa: all pairs in the 5% grid at 20 °C", () => {
  const density = [
    998.2, 991.06, 984.71, 978.97, 973.56, 968.1, 962.21, 955.59, 948.05,
    939.54, 930.14, 919.96, 909.11, 897.65, 885.56, 872.79, 859.27, 844.85,
    829.18, 811.38, 789.24,
  ];
  for (let i = 2; i <= 20; i++)
    for (let j = 1; j < i; j++) {
      const [final, water] = run("dilution", 0, [100, i * 5, j * 5]);
      near(
        final * density[j],
        100 * density[i] + water * density[0],
        0.005 * (final + 100 + water),
      );
    }
});
test("OIML IVb and SG 20/20 use different density units", () => {
  const sg = 0.94805 / 0.998203;
  const [mass] = run("alcohol-by-weight", 0, [40, sg]);
  near(mass, 33.3, 0.005);
  near(run("alcohol-by-weight", 1, [mass, sg])[0], 40);
});
test("round trips include displayed gravity endpoints", () => {
  for (const sg of [1, 1.05, 1.15])
    run("gravity", 0, [sg]).forEach((v, i) => {
      for (const x of [v, Number(v.toFixed(3))])
        near(run("gravity", i + 1, [x])[0], sg, 0.000005);
    });
});
test("full tanks, complete fills and tiny real remainders", () => {
  for (let i = 1; i <= 35; i++)
    for (let j = 1; j <= 15; j++) {
      const [fill, cap, head] = run("tank-volume", 0, [
        1,
        i / 10,
        j / 10,
        (i + j) / 10,
      ]);
      assert.equal(fill, cap);
      assert.equal(head, 0);
    }
  assert.throws(() => run("tank-volume", 0, [1, 0.7, 0.1, 0.800001]));
  assert.equal(run("bottle-yield", 0, [4.998, 700, 6, 2]).at(-1), 0);
  near(run("bottle-yield", 0, [4.998001, 700, 6, 2]).at(-1), 0.000001, 1e-12);
  assert.equal(run("keg-fill", 0, [91.8, 30, 2])[0], 3);
});
test("cost, wine and duty round half up once at the end", () => {
  for (let i = 1; i <= 500; i++)
    for (const n of [2, 4, 5, 8, 10, 20, 25, 40, 50, 100]) {
      const [cost] = run("unit-cost", 0, [i / 100, 0.1, 0, 0, n, 0]);
      assert.equal(cost, Math.round((i + 10) / n) / 100);
    }
  assert.deepEqual(
    run("unit-cost", 0, [0.35, 0.1, 0, 0, 2, 40]),
    [0.23, 0.38, 0.45],
  );
  assert.deepEqual(
    run("wine-cost", 0, [4500, 1100, 700, 1800, 750, 1.5, 40]),
    [4.13, 3.5, 6.88],
  );
  assert.equal(run("excise", 0, [100, 5, 38.999])[0], 195);
  assert.equal(run("excise", 0, [100, 40, 71.034])[0], 2841.36);
  assert.equal(run("excise", 1, [100, 3.8999])[0], 389.99);
  for (const [i, v] of [
    [0, [100, 40, 0]],
    [1, [100, 0]],
  ])
    assert.throws(() => run("excise", i, v));
});
test("NZ pack examples round the underlying quantity once", () => {
  assert.equal(run("standard-drinks", 0, [700, 40])[2], 22);
  assert.equal(run("standard-drinks", 0, [30, 40])[2], 0.9);
  assert.equal(run("standard-drinks", 0, [330, 5])[2], 1.3);
  assert.equal(run("standard-drinks", 0, [330, 0.5]).length, 2);
});
test("flag unreliable extrapolation but keep a dry finish", () => {
  assert.throws(() => run("fermentation-abv", 0, [1.001, 0.98]));
  assert.ok(run("fermentation-abv", 0, [1.05, 0.998])[1] > 100);
  assert.throws(() => run("refractometer", 0, [30, 1, 1.04]));
});
test("every mode explains its assumptions", () => {
  for (const t of tools)
    t.modes.forEach((m, i) =>
      assert.ok(
        ProducerTools.resultNote(
          t.id,
          m.fields.map((f) => f.value),
          i,
        ),
      ),
    );
});

test("loss per bottle remains the default and applies only to full units", () => {
  assert.deepEqual(
    run("bottle-yield", 0, [7.14, 700, 6, 2]).slice(0, 3),
    [10, 1, 4],
  );
  near(run("bottle-yield", 0, [7.14, 700, 6, 2])[3], 0.14);
  assert.deepEqual(run("bottle-yield", 0, [0.5, 700, 6, 2]), [0, 0, 0, 0, 0.5]);
  assert.throws(() => run("bottle-yield", 0, [100, 700, 6, 51]));
});
test("batch loss applies before filling and handles exact fills and total loss", () => {
  assert.deepEqual(
    run("bottle-yield", 1, [100, 700, 6, 2]),
    [140, 23, 2, 2, 0],
  );
  assert.deepEqual(
    run("bottle-yield", 1, [100, 700, 6, 100]),
    [0, 0, 0, 100, 0],
  );
  for (const size of [330, 500, 700, 750]) {
    for (const percent of [0, 2, 10, 50, 90, 99]) {
      for (const ml of [1, 699, 7140, 99999, 100000, 100001]) {
        const [n, cases, loose, lost, left] = run("bottle-yield", 1, [
          ml / 1000,
          size,
          6,
          percent,
        ]);
        assert.equal(n, Math.floor((ml * (100 - percent)) / (size * 100)));
        assert.equal(n, cases * 6 + loose);
        near((n * size) / 1000 + lost + left, ml / 1000);
      }
    }
  }
});

test("OIML R 22 Table I, pp. 21–27: reduce measured volume to 20 °C", () => {
  // Each density is rounded to 0.01 kg/m³ in the printed tables.
  for (const [abw, densities] of [
    [50, [929.17, 921.59, 913.77, 905.71, 897.44]],
    [100, [806.22, 797.76, 789.24, 780.65, 771.93]],
  ]) {
    const strength = abw * densities[2] / 789.24;
    densities.forEach((rho, i) => {
      const [, , litres] = run("absolute-alcohol", 4, [strength, 100, i * 10]);
      near(litres * densities[2] / 100, rho, 0.01);
    });
  }
});

test("OIV-MA-AS312-02 Table II, pp. 18–19: ordinary glass corrections", () => {
  for (const [reading, temperature, corrected] of [
    [20, 5, 24.83], [30, 5, 36.23], [20, 15, 21.56], [30, 15, 32.03],
    [20, 25, 18.44], [30, 25, 28.01],
  ]) near(run("absolute-alcohol", 5, [reading, temperature])[0], corrected, 0.01);
});

test("warm and cold readings agree with known-strength, LAL and reference dilution modes", () => {
  for (const [reading, sample, volume, bulk, target, waterTemp] of [
    [65, 25, 20, 25, 40, 15], [80, 12, 250, 10, 42, 12], [95, 30, 100, 32, 37.5, 27],
  ]) {
    const inputs = [reading, sample, volume, bulk];
    const [waterL, kg, final, abv, litres, lal] = run("dilution", 4, [...inputs, target, waterTemp]);
    assert.deepEqual(run("absolute-alcohol", 3, inputs), [lal, abv, litres]);
    assert.deepEqual(run("absolute-alcohol", 4, [abv, volume, bulk]), [lal, abv, litres]);
    const [end20, water20, alcohol] = run("dilution", 0, [litres, abv, target]);
    near(final, end20);
    near(lal, alcohol);
    near(kg, water20 * 0.99820123);
    const [warm, mass] = run("dilution", 5, [abv, volume, bulk, target, 40]);
    near(mass, kg);
    assert.ok(warm > waterL);
    near(final * target / 100, lal);
  }
});

test("reject impossible alcoholmeter readings and dilution above corrected strength", () => {
  for (const inputs of [[0, 40], [100, 0]])
    assert.throws(() => run("absolute-alcohol", 5, inputs), /alcoholmeter range/);
  assert.throws(() => run("dilution", 4, [40, 30, 100, 30, 39, 20]), /corrected strength/);
});

test("glass meter readings match Harris Organic's displayed precision for spirit examples", () => {
  // https://www.organicvodka.com.au/alcohol-temperature-correction-calculator.html
  for (const [reading, sample, expected] of [
    [65, 25, 63.3], [80, 12, 82.3], [95, 30, 92.7], [40, 10, 44], [60, 32, 55.7],
  ]) near(run("absolute-alcohol", 5, [reading, sample])[0], expected, 0.05);
});
