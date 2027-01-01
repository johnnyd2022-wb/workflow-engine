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
  ["absolute-alcohol", 0, [250, 12], [30]],
  ["absolute-alcohol", 1, [30, 12], [250]],
  ["absolute-alcohol", 2, [30, 250], [12]],
  ["standard-drinks", 0, [100, 10], [0.78924, 7.8924]],
  ["standard-drinks", 1, [0.78924, 10], [100]],
  ["proof", 0, [57], [114]],
  ["proof", 1, [114], [57]],
  ["alcohol-by-weight", 0, [10, 1], [7.8924]],
  ["alcohol-by-weight", 1, [7.8924, 1], [10]],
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
