// Offline calculation catalogue. Inputs and outputs use the units declared here.
// A mode has its own defaults and a pure calculation. No subscriber or batch data.
(function (root) {
  "use strict";
  const tools = [];
  const groups = {
    d: "Distilling",
    b: "Brewing",
    w: "Winemaking",
    p: "Stock & packaging",
    c: "Costing & compliance",
  };
  const number = (label, unit, value, min = 0, max = 1e9) => ({
    label,
    unit,
    value,
    min,
    max,
  });
  const vol = (label, value) => number(label, "L", value, 0.000001);
  const pct = (label, value, min = 0, max = 100) =>
    number(label, "%", value, min, max);
  const count = (label, value) => ({
    ...number(label, "", value, 1, 1e7),
    integer: true,
  });
  const money = (label, value) => number(label, "NZ$", value);
  const strength = (v = 40) => pct("Alcohol by volume", v);
  // Keep decimal amounts as exact fractions through allocation, margins and duty.
  // Round non-negative amounts once, half up, at the final display precision.
  function decimal(value) {
    const [digits, exponent = "0"] = String(value).split("e");
    const places = (digits.split(".")[1]?.length || 0) - Number(exponent);
    const coefficient = BigInt(digits.replace(".", ""));
    return places < 0
      ? [coefficient * 10n ** BigInt(-places), 1n]
      : [coefficient, 10n ** BigInt(places)];
  }
  const plus = ([a, b], [c, d]) => [a * d + c * b, b * d];
  const times = ([a, b], [c, d]) => [a * c, b * d];
  const divide = ([a, b], [c, d]) => [a * d, b * c];
  const sum = (...values) => values.map(decimal).reduce(plus);
  function rounded([n, d], digits) {
    const scale = 10n ** BigInt(digits);
    const units = (2n * n * scale + d) / (2n * d);
    assert(
      units <= BigInt(Number.MAX_SAFE_INTEGER),
      "Amount is too large to round reliably.",
    );
    return Number(units) / Number(scale);
  }
  const price = (cost, margin) =>
    divide(times(cost, decimal(100)), sum(100, -margin));
  const cash = (label, amount) => line(label, rounded(amount, 2), "NZ$", 2);
  const line = (label, value, unit = "", digits = 3) => ({
    label,
    value,
    unit,
    digits,
  });
  const mode = (label, fields, solve) => ({ label, fields, solve });
  function assert(valid, message) {
    if (!valid) throw Error(message);
  }
  function calculate(m, values) {
    assert(values.length === m.fields.length, "Complete all fields.");
    const args = values.map((n, i) => {
      const f = m.fields[i];
      assert(
        Number.isFinite(n),
        "Enter a number for " + f.label.toLowerCase() + ".",
      );
      assert(
        n >= f.min && n <= f.max,
        f.label +
          " must be between " +
          f.min +
          " and " +
          f.max +
          " " +
          f.unit +
          ".",
      );
      assert(
        !f.integer || Number.isInteger(n),
        "Use a whole number for " + f.label.toLowerCase() + ".",
      );
      return n;
    });
    const rows = m.solve(...args);
    assert(
      rows.every((x) => Number.isFinite(x.value) && Math.abs(x.value) < 1e14),
      "Check the quantities and units.",
    );
    return rows;
  }
  function add(id, title, categories, description, method, modes, source) {
    tools.push({ id, title, categories, description, method, modes, source });
  }
  const simple = (fields, solve) => [mode("Calculate", fields, solve)];
  function inverse(fn, target, lo, hi) {
    assert(
      target >= fn(lo) && target <= fn(hi),
      "Reading outside the supported range.",
    );
    for (let i = 0; i < 60; i++) {
      const x = (lo + hi) / 2;
      if (fn(x) < target) lo = x;
      else hi = x;
    }
    return (lo + hi) / 2;
  }
  // OIML R 22 (1975), pp. 12–13. Row i contains B_i then C_i,k in
  // increasing powers of ethanol mass fraction. Row zero is A.
  const densityRows = [
    [998.20123, -192.9769495, 389.1238958, -1668.103923, 13522.15441,
      -88292.78388, 306287.4042, -613838.1234, 747017.2998, -547846.1354,
      223446.0334, -39032.85426],
    [-0.20618513, 0.1693443461530087, -10.46914743455169, 71.96353469546523,
      -704.7478054272792, 3924.090430035045, -12101.64659068747,
      22486.46550400788, -26055.62982188164, 18523.73922069467,
      -7420.201433430137, 1285.617841998974],
    [-0.0052682542, -0.01193013005057010, 0.2517399633803461, -2.170575700536993,
      13.53034988843029, -50.29988758547014, 109.6355666577570,
      -142.2753946421155, 108.0435942856230, -44.14153236817392, 7.442971530188783],
    [0.000036130013, -0.0006802995733503803, 0.01876837790289664,
      -0.2002561813734156, 1.022992966719220, -2.895696483903638,
      4.810060584300675, -4.672147440794683, 2.458043105903461, -0.5411227621436812],
    [-3.8957702e-7, 4.075376675622027e-6, -8.763058573471110e-6,
      6.515031360099368e-6, -1.515784836987210e-6],
    [7.1693540e-9, -2.788074354782409e-8, 1.345612883493354e-8],
    [-9.9739231e-11],
  ];
  function rho(w, t = 20) {
    // kg/m³. Evaluate each polynomial by Horner's method.
    const atMass = (row) => row.reduceRight((y, c) => y * w + c);
    if (t === 20) return atMass(densityRows[0]);
    return densityRows.reduceRight((y, row) => y * (t - 20) + atMass(row), 0);
  }
  const abv20 = (w) => w * (rho(w) / rho(1)) * 100;
  const fraction = (abv) => inverse(abv20, abv, 0, 1);
  const density = (abv) => rho(fraction(abv)) / rho(0);

  // A 20 °C glass alcoholmeter indicates the density at its calibration
  // mark. Correct for expansion of the glass (R 22, Annex I, VIIIb), then solve for
  // mass fraction at the sample temperature. Never clamp impossible readings.
  function correctReading(reading, sample) {
    if (sample === 20) return reading;
    const observed = rho(fraction(reading)) * (1 - 25e-6 * (sample - 20));
    assert(observed <= rho(0, sample) && observed >= rho(1, sample),
      "Reading outside the alcoholmeter range at this temperature. Check the sample and instrument.");
    return abv20(inverse((w) => -rho(w, sample), -observed, 0, 1));
  }
  const degrees = (label) => number(label, "°C", 20, 0, 40);
  const meterFields = [pct("Alcoholmeter reading", 65), degrees("Sample temperature")];
  const correctionMethod =
    " Temperature correction is for plain ethanol and water from 0 to 40 °C. " +
    "Use a glass alcoholmeter calibrated at 20 °C (OIML R 44, glass expansion 25 × 10⁻⁶ per °C) " +
    "or select known ABV if your strength is already corrected. " +
    "Bulk temperature is the temperature of the spirit when you measured its volume. Sugar and extracts change density.";
  function temperatureModes(dilute) {
    return [true, false].map((meter) => mode(
      meter ? "Alcoholmeter + temperature" : "Known ABV + temperature",
      [
        ...(meter ? meterFields : [pct("Known ABV at 20 °C", 65)]),
        vol("Measured volume", 20), degrees("Bulk temperature"),
        ...(dilute ? [pct("Target ABV at 20 °C", 40, 0.0001), degrees("Water temperature")] : []),
      ],
      (reading, ...args) => {
        const strength = meter ? correctReading(reading, args.shift()) : reading;
        const [volume, bulk, target, waterTemp] = args;
        const w = fraction(strength);
        const start = volume * (rho(w, bulk) / rho(w));
        const alcohol = start * strength / 100;
        const details = [
          line("Strength at 20 °C", strength, "% ABV"),
          line("Starting volume at 20 °C", start, "L"),
          line("Absolute alcohol", alcohol, "LAL"),
        ];
        if (!dilute) return [details[2], details[0], details[1]];
        assert(target < strength, "Target ABV must be below the corrected strength.");
        const end = start * strength / target;
        // L × kg/m³ is grams. Water mass is independent of its temperature.
        const grams = end * rho(fraction(target)) - start * rho(w);
        return [
          line("Water to add · estimate", grams / rho(0, waterTemp), "L"),
          line("Water mass", grams / 1000, "kg"),
          line("Final volume at 20 °C", end, "L"),
          ...details,
        ];
      },
    ));
  }
  function snapCount(x) {
    const n = Math.round(x);
    return Math.abs(n - x) <= Number.EPSILON * x * 2 ? n : x;
  }
  const dilutionFields = [
    vol("Starting volume", 20),
    pct("Starting strength", 65, 0.0001),
    pct("Target strength", 40, 0.0001),
    vol("Final volume", 32.5),
  ];
  add(
    "dilution",
    "Alcohol dilution",
    "d",
    "Use readings at 20 °C or choose a temperature mode to correct your spirit and water volumes.",
    "Final volume conserves litres of alcohol. Water accounts for contraction using OIML R 22 for ethanol and water at 20 °C. Verify strength before labelling." + correctionMethod,
    [3, 2, 0, 1].map((k) =>
      mode(
        dilutionFields[k].label,
        dilutionFields.filter((_, i) => i !== k),
        (...v) => {
          v.splice(k, 0, null);
          let [start, a, b, end] = v;
          if (k === 3) end = (start * a) / b;
          if (k === 0) start = (end * b) / a;
          if (k === 2) b = (start * a) / end;
          if (k === 1) a = (end * b) / start;
          assert(
            a <= 100 && b > 0 && b < a && end > start,
            "Target strength must be lower, final volume higher and strength at most 100%.",
          );
          const solved = [start, a, b, end][k];
          return [
            line(dilutionFields[k].label, solved, dilutionFields[k].unit),
            line(
              "Water to add · estimate",
              end * density(b) - start * density(a),
              "L",
            ),
            line("Absolute alcohol", (start * a) / 100, "LAL"),
            line("Volume increase", end - start, "L"),
          ];
        },
      ),
    ).concat(temperatureModes(true)),
    "https://www.oiml.org/en/files/pdf_r/r022-e75.pdf#page=13",
    "OIML alcohol tables",
  );
  const lal = number("Absolute alcohol", "LAL", 8);
  add(
    "absolute-alcohol",
    "Litres of absolute alcohol",
    "dcw",
    "Calculate pure alcohol at 20 °C or correct a spirit reading and volume for temperature.",
    "LAL equals litres of product multiplied by the ABV fraction. For NZ excise, follow Customs rules for the volume and strength you declare. Temperature modes use OIML R 22." + correctionMethod,
    [
      mode(
        "Absolute alcohol",
        [vol("Product volume", 20), strength()],
        (v, a) => [line("Absolute alcohol", (v * a) / 100, "LAL")],
      ),
      mode("Volume", [lal, pct("Alcohol by volume", 40, 0.0001)], (l, a) => [
        line("Product volume", (l * 100) / a, "L"),
      ]),
      mode("Strength", [lal, vol("Product volume", 20)], (l, v) => {
        assert(l <= v, "Absolute alcohol cannot exceed total volume.");
        return [line("Alcohol by volume", (l * 100) / v, "%")];
      }),
      ...temperatureModes(false),
      mode("Alcoholmeter only", meterFields, (reading, sample) => [
        line("Strength at 20 °C", correctReading(reading, sample), "% ABV"),
      ]),
    ],
    "https://www.customs.govt.nz/business/excise/alcohol-and-excise/volume-of-alcohol-rules-summary-for-excise-declarants",
    "NZ Customs volume rules",
  );
  const pack = (name = "Bottle size", v = 700) =>
    number(name, "mL", v, 0.001, 1e7);
  const nzDrinks =
    "https://www.legislation.gov.au/F2015L00469/2025-08-13/2025-08-13/text/original/pdf";
  add(
    "standard-drinks",
    "NZ standard drinks",
    "cdbw",
    "Estimate the number of standard drinks in a bottle, can or pour.",
    "One NZ standard drink contains 10 g of ethanol at 20 °C. For a full package over 0.5% ABV, the label example rounds the original calculation to one decimal up to and including 10 drinks, then to whole drinks. Check Standard 2.7.1 for your product.",
    [
      mode(
        "Standard drinks",
        [pack("Serving size", 330), strength(5)],
        (v, a) => {
          const drinks = divide(
            times(times(decimal(v), decimal(a)), decimal(0.78924)),
            decimal(1000),
          );
          const precision = drinks[0] <= 10n * drinks[1] ? 1 : 0;
          return [
            line("Estimated standard drinks", (v * a * 0.78924) / 1000, "", 3),
            line("Pure alcohol", (v * a * 0.78924) / 100, "g"),
            ...(a > 0.5
              ? [
                  {
                    ...line(
                      "Whole pack label example",
                      rounded(drinks, precision),
                      "drinks",
                      precision,
                    ),
                    fixed: true,
                  },
                ]
              : []),
          ];
        },
      ),
      mode(
        "Serving size",
        [number("Standard drinks", "", 1), pct("Alcohol by volume", 5, 0.0001)],
        (d, a) => [line("Serving size", (d * 1000) / (a * 0.78924), "mL", 2)],
      ),
    ],
    nzDrinks,
  );
  add(
    "proof",
    "US proof converter",
    "d",
    "Switch between US proof and alcohol by volume.",
    "US proof is twice the numerical ABV percentage. Historical British proof uses another scale.",
    [
      mode("US proof", [strength()], (a) => [line("US proof", a * 2, "proof")]),
      mode("ABV", [number("US proof", "proof", 80, 0, 200)], (a) => [
        line("Alcohol by volume", a / 2, "%"),
      ]),
    ],
  );
  const waterDensity = 0.998203; // g/mL, OIV-MA-AS2-01 at 20 °C
  const sg = number("Gravity at 20/20 °C", "SG", 1.01, 0.700001, 1.099999);
  add(
    "alcohol-by-weight",
    "ABV & ABW",
    "dbw",
    "Convert alcohol by volume to alcohol by weight or back.",
    "Enter specific gravity measured at 20 °C relative to water at 20 °C. Density in g/mL is SG multiplied by 0.998203. Ethanol density is 0.78924 g/mL.",
    [
      mode("Alcohol by weight", [strength(5), sg], (a, s) => {
        const v = (a * 0.78924) / (s * waterDensity);
        assert(v <= 100, "Check your strength and gravity.");
        return [line("Alcohol by weight", v, "% ABW")];
      }),
      mode("Alcohol by volume", [pct("Alcohol by weight", 4), sg], (a, s) => {
        const v = (a * s * waterDensity) / 0.78924;
        assert(v <= 100, "Check your strength and gravity.");
        return [line("Alcohol by volume", v, "% ABV")];
      }),
    ],
  );
  add(
    "blend",
    "RTD blending",
    "d",
    "Split your finished volume between a spirit and a mixer.",
    "Uses an alcohol balance and assumes additive volumes. Real blends may contract. Check volume and strength after mixing.",
    simple(
      [
        vol("Finished volume", 100),
        pct("Spirit strength", 40),
        pct("Mixer strength", 0),
        pct("Target strength", 5),
      ],
      (v, a, b, t) => {
        assert(
          a > b && t >= b && t <= a,
          "Enter the stronger component first and a target between the two strengths.",
        );
        const s = (v * (t - b)) / (a - b);
        return [
          line("Spirit needed", s, "L"),
          line("Mixer needed", v - s, "L"),
          line("Absolute alcohol", (v * t) / 100, "LAL"),
        ];
      },
    ),
  );
  add(
    "barrel-loss",
    "Barrel evaporation",
    "dw",
    "Project how much liquid will remain after ageing.",
    "Compounds the annual volume loss you enter. Actual losses and changes in strength vary with storage conditions.",
    simple(
      [
        vol("Starting volume", 225),
        pct("Annual loss", 2),
        number("Time in barrel", "years", 3, 0, 100),
      ],
      (v, r, t) => {
        const left = v * (1 - r / 100) ** t;
        return [
          line("Volume remaining", left, "L"),
          line("Total loss", v - left, "L"),
          line("Share lost", (100 * (v - left)) / v, "%"),
        ];
      },
    ),
  );
  const plato = (s) =>
    Math.max(0, -616.868 + 1111.14 * s - 630.272 * s ** 2 + 135.997 * s ** 3);
  const scales = ["SG", "°Plato", "°Brix", "°Baumé"];
  add(
    "gravity",
    "Gravity converter",
    "bw",
    "Read the same measurement in SG, Plato, Brix and Baumé.",
    "Uses the ASBC cubic for Plato and a Baumé modulus of 145. Brix is approximated by Plato. This conversion does not correct a fermented sample for alcohol.",
    scales.map((unit, i) =>
      mode(
        "From " + unit,
        [
          number(
            "Reading",
            unit,
            [1.05, 12, 22, 10][i],
            i === 0 ? 1 : 0,
            [1.15, 34.243, 34.243, 18.913044][i],
          ),
        ],
        (v) => {
          const s =
            i === 0
              ? v
              : i === 3
                ? Math.min(1.15, 145 / (145 - v))
                : v === 0
                  ? 1
                  : inverse(plato, Math.min(v, plato(1.15)), 1, 1.15);
          return [s, plato(s), plato(s), 145 - 145 / s]
            .map((x, k) =>
              line(
                ["Specific gravity", "Plato", "Brix", "Baumé"][k],
                x,
                scales[k],
                k ? 3 : 5,
              ),
            )
            .filter((_, k) => k !== i);
        },
      ),
    ),
  );
  add(
    "fermentation-abv",
    "ABV from gravity",
    "bwd",
    "Estimate alcohol and apparent attenuation from two gravity readings.",
    "Uses the approximate Palmer factor 131.25 times the gravity drop. Use independently measured ABV for tax or labels.",
    simple(
      [
        number("Original gravity", "SG", 1.05, 1.000001, 1.2),
        number("Final gravity", "SG", 1.01, 0.98, 1.1),
      ],
      (o, f) => {
        assert(o > f, "Final gravity must be lower than original gravity.");
        // Guard the near-zero denominator without rejecting all dry finishes below SG 1.
        assert(
          1 - f <= o - 1 + Number.EPSILON,
          "Recheck both gravity readings. The finish is too far below 1.000 for this estimate.",
        );
        return [
          line("Estimated alcohol", (o - f) * 131.25, "% ABV"),
          line("Attenuation · gravity points", (100 * (o - f)) / (o - 1), "%"),
        ];
      },
    ),
  );
  const temp = (label, v) => number(label, "°C", v, 0, 70);
  add(
    "hydrometer",
    "Hydrometer correction",
    "bw",
    "Adjust a gravity reading for the sample temperature.",
    "Uses a cubic temperature correction in Fahrenheit, normalised to the calibration temperature. For specific gravity hydrometers only.",
    simple(
      [
        number("Observed gravity", "SG", 1.05, 0.95, 1.2),
        temp("Sample temperature", 30),
        temp("Calibration", 20),
      ],
      (s, t, c) => {
        function factor(x) {
          const f = x * 1.8 + 32;
          return (
            1.00130346 -
            0.000134722124 * f +
            0.00000204052596 * f * f -
            0.00000000232820948 * f ** 3
          );
        }
        return [
          line("Corrected gravity", (s * factor(t)) / factor(c), "SG", 5),
        ];
      },
    ),
    "https://www.brewersfriend.com/hydrometer-temp/",
  );
  add(
    "refractometer",
    "Refractometer correction",
    "b",
    "Estimate final beer gravity using two refractometer readings.",
    "Bonham polynomial for fermented beer. Both readings use the same instrument. Enter both raw readings. Only the original reading is divided by the wort factor. Verify unusual results with a hydrometer.",
    simple(
      [
        number("Original reading", "°Bx", 12, 1, 30),
        number("Final reading", "°Bx", 6, 0, 30),
        number("Wort factor", "", 1.04, 0.8, 1.3),
      ],
      (a, b, k) => {
        assert(a > b, "Enter a lower final reading.");
        const o = a / k,
          f = b;
        const s =
          1.001843 -
          0.002318474 * o -
          0.000007775 * o ** 2 -
          0.000000034 * o ** 3 +
          0.00574 * f +
          0.00003344 * f ** 2 +
          0.000000086 * f ** 3;
        // Same final-gravity window as the beer gravity calculator.
        assert(
          s >= 0.98 && s <= 1.1,
          "Outside the supported beer range (0.980–1.100 SG). Check the raw readings with a hydrometer.",
        );
        return [
          line("Estimated final gravity", s, "SG", 5),
          line("Adjusted original reading", o, "°Bx"),
        ];
      },
    ),
    "https://cdn.homebrewtalk.com/data/attach/717/717202-Alkoholmessung-mit-dem-Refraktometer-en-US.pdf#page=9",
  );
  add(
    "yeast-pitch",
    "Yeast pack count",
    "b",
    "Convert your brewery’s specified pitch rate into whole packs.",
    "Uses your pack specification and assumes full viability. Round up to whole packs.",
    simple(
      [
        vol("Batch volume", 20),
        number("Gravity", "°P", 12, 0.001, 40),
        number("Specified rate", "M/mL/°P", 0.75, 0.001, 5),
        number("Cells per pack", "billion", 100, 0.001),
      ],
      (v, g, r, n) => [
        line("Packs needed", Math.ceil(snapCount((v * g * r) / n))),
        line("Cells specified", v * g * r, "billion"),
      ],
    ),
  );
  const batch = vol("Batch volume", 20);
  add(
    "bitterness",
    "Hop bitterness",
    "b",
    "Estimate the bitterness from one kettle addition.",
    "Tinseth utilisation based on boil gravity and time. Sum the contributions of separate additions at the same final volume. Actual utilisation depends on your equipment.",
    simple(
      [
        batch,
        number("Boil gravity", "SG", 1.05, 1, 1.2),
        number("Hop weight", "g", 25),
        pct("Alpha acids", 5),
        number("Boil time", "min", 60, 0, 240),
      ],
      (v, g, w, a, t) => {
        const u =
          (1.65 * 0.000125 ** (g - 1) * (1 - Math.exp(-0.04 * t))) / 4.15;
        return [
          line("Bitterness", (u * w * a * 10) / v, "IBU", 1),
          line("Estimated utilisation", u * 100, "%", 1),
        ];
      },
    ),
  );
  add(
    "beer-colour",
    "Beer colour",
    "b",
    "Compare your grain bill in SRM and EBC.",
    "Morey formula using US gallons and pounds. For mixed grain bills use the weight-averaged Lovibond colour. EBC is approximately 1.97 times SRM.",
    simple(
      [
        batch,
        number("Grain weight", "kg", 5),
        number("Average colour", "°L", 4, 0, 800),
      ],
      (v, w, c) => {
        const s = 1.4922 * ((c * w) / 0.45359237 / (v / 3.785411784)) ** 0.6859;
        return [
          line("Estimated colour", s, "SRM", 1),
          line("European scale", s * 1.97, "EBC", 1),
        ];
      },
    ),
    "https://www.brewersfriend.com/srm-calculator/",
  );
  add(
    "carbonation",
    "Beer carbonation",
    "b",
    "Compare temperature and dissolved CO₂ at equilibrium.",
    "Empirical beer carbonation polynomial at sea level. The result is a modelled equilibrium value, not equipment operating guidance. Always follow equipment limits.",
    simple(
      [
        number("Beer temperature", "°C", 4, 0, 20),
        number("Carbonation", "vol CO₂", 2.5, 1.5, 3.5),
      ],
      (c, v) => {
        const t = c * 1.8 + 32;
        const psi =
          -16.6999 -
          0.0101059 * t +
          0.00116512 * t * t +
          0.173354 * t * v +
          4.24267 * v -
          0.0684226 * v * v;
        assert(
          psi >= 0,
          "This combination is outside the positive gauge range.",
        );
        return [
          line("Equilibrium pressure", psi, "psi gauge", 2),
          line("Metric pressure", psi * 6.894757, "kPa gauge", 1),
        ];
      },
    ),
    "https://byo.com/wp-content/uploads/Guide-to-Kegging2.pdf#page=28",
  );
  const brix = number("Sugar reading", "°Bx", 22, 0, 40);
  const acid = number("Titratable acidity", "g/L", 7, 0.01, 50);
  add(
    "potential-alcohol",
    "Potential wine alcohol",
    "w",
    "Estimate potential alcohol from a must reading before fermentation.",
    "A planning estimate using your conversion factor times Brix. Residual sugar and process losses affect actual alcohol. Use the separate gravity tool for two readings.",
    simple([brix, number("Conversion factor", "", 0.55, 0.1, 0.8)], (b, k) => [
      line("Potential alcohol", b * k, "% ABV", 2),
    ]),
    "https://www.cepaos.com/en-NZ/tools/abv-calculator",
  );
  add(
    "sugar-acid",
    "Sugar & acid balance",
    "w",
    "Compare Brix and titratable acidity across fruit samples.",
    "The maturity ratio uses acidity in g per 100 mL, expressed as tartaric acid. It is a comparison between samples, not a universal picking threshold.",
    simple([brix, acid], (b, a) => [
      line("Brix / acidity", (b * 10) / a, "", 2),
      line("Titratable acidity", a / 10, "g/100 mL"),
    ]),
  );
  add(
    "harvest-targets",
    "Harvest targets",
    "w",
    "See how a vineyard sample compares with your own targets.",
    "Shows measured value minus your target. A positive number is above target. Interpret together with flavour, weather and vineyard observations.",
    simple(
      [
        brix,
        number("Target sugar", "°Bx", 23, 0, 40),
        acid,
        number("Target acidity", "g/L", 6, 0, 50),
      ],
      (b, t, a, u) => [
        line("Sugar difference", b - t, "°Bx"),
        line("Acidity difference", a - u, "g/L"),
      ],
    ),
  );
  const harvestFields = [
    number("Expected yield", "L/t", 700, 1, 1100),
    vol("Tank size", 2000),
    pct("Working fill", 90, 1),
  ];
  function harvest(t, y, v, p) {
    const total = t * y,
      space = (v * p) / 100,
      n = Math.ceil(snapCount(total / space));
    return [
      line("Expected juice", total, "L"),
      line("Tanks needed", Math.max(1, n)),
      line("Working volume each", space, "L"),
      line("Last tank fill", total - (Math.max(1, n) - 1) * space, "L"),
    ];
  }
  add(
    "harvest-yield",
    "Harvest & tank planner",
    "w",
    "Turn your harvest forecast into litres and a tank fill plan.",
    "Multiply tonnes by your expected litres per tonne. Tanks are identical and filled in sequence to your working limit. Equipment and losses affect the actual yield.",
    [
      mode(
        "By weight",
        [number("Fruit weight", "t", 12, 0.001), ...harvestFields],
        harvest,
      ),
      mode(
        "By area",
        [
          number("Block area", "ha", 3, 0.001),
          number("Crop yield", "t/ha", 4, 0.001),
          ...harvestFields,
        ],
        (a, b, ...rest) => harvest(a * b, ...rest),
      ),
    ],
  );
  add(
    "tank-volume",
    "Tank volume",
    "pwbd",
    "Check liquid volume and available space in a vertical tank.",
    "Measure from the bottom tip to the liquid level. Uses a vertical cylinder with an optional downward cone. Set cone height to zero for a flat base. Excludes fittings and dished heads.",
    simple(
      [
        number("Inside diameter", "m", 1, 0.001, 100),
        number("Straight wall", "m", 2, 0.001, 100),
        number("Cone height", "m", 0.3, 0, 100),
        number("Fill height", "m", 1, 0, 200),
      ],
      (d, h, c, f) => {
        const full = Math.abs(f - (h + c)) <= 2 * Number.EPSILON * (h + c);
        assert(full || f <= h + c, "Fill height exceeds the tank height.");
        const area = Math.PI * d * d * 250,
          cap = area * (h + c / 3);
        const fill = full
          ? cap
          : c > 0 && f < c
            ? (area * f ** 3) / (3 * c ** 2)
            : area * (c / 3 + f - c);
        return [
          line("Liquid volume", fill, "L"),
          line("Tank capacity", cap, "L"),
          line("Headspace", Math.max(0, cap - fill), "L"),
        ];
      },
    ),
  );
  const loss = pct("Loss per fill", 2, 0, 50);
  function fill(v, size, p) {
    const draw = size * (1 + p / 100);
    const n = Math.floor(snapCount(v / draw));
    const remainder = v - n * draw;
    return [
      n,
      n * size,
      (n * size * p) / 100,
      remainder <= 4 * Number.EPSILON * v ? 0 : remainder,
    ];
  }
  add(
    "keg-fill",
    "Keg filling",
    "pb",
    "Count full kegs and see how much will remain in the tank.",
    "Per-fill loss is a percentage of the nominal keg fill. The last partial keg stays in the tank.",
    simple(
      [vol("Available volume", 103), vol("Keg size", 50), loss],
      (v, s, p) => {
        const [n, packed, lost, left] = fill(v, s, p);
        return [
          line("Full kegs", n),
          line("Packaged", packed, "L"),
          line("Filling loss", lost, "L"),
          line("Remaining", left, "L"),
        ];
      },
    ),
  );
  function bottleMode(batch) {
    return mode(
      batch ? "Once per batch" : "Per bottle or can",
      [
        vol("Available volume", 100),
        pack(),
        count("Units per case", 6),
        pct("Loss allowance", 2, 0, batch ? 100 : 50),
      ],
      (v, size, k, p) => {
        const available = batch ? v * ((100 - p) / 100) : v;
        const [n, , fillingLoss, left] = fill(
          available,
          size / 1000,
          batch ? 0 : p,
        );
        return [
          line("Full units", n),
          line("Full cases", Math.floor(n / k)),
          line("Loose units", n % k),
          batch
            ? line("Batch loss", (v * p) / 100, "L")
            : line("Filling loss", fillingLoss, "L"),
          line("Remaining", left, "L"),
        ];
      },
    );
  }
  add(
    "bottle-yield",
    "Bottle & case yield",
    "pdbw",
    "Plan a bottling or canning run down to the last full case.",
    "Per bottle or can adds the allowance to each fill. At 2%, a 700 mL bottle uses 714 mL. Once per batch removes the allowance from your starting volume before counting full units. At 2%, 100 L leaves 98 L to package. Loose units are included in the total.",
    [bottleMode(false), bottleMode(true)],
  );
  function losses(unit) {
    const m = mode(
      unit === "%" ? "Percentage losses" : "Litre losses",
      [
        vol("Starting volume", 100),
        number("Step 1 loss", unit, 5, 0, unit === "%" ? 99.999999 : 1e9),
        number("Step 2 loss", unit, 2, 0, unit === "%" ? 99.999999 : 1e9),
      ],
      (v, ...steps) => {
        let left = v;
        const rows = steps.map((x, i) => {
          left -= unit === "%" ? (left * x) / 100 : x;
          if (Math.abs(left) <= Number.EPSILON * v * 2 && unit === "L")
            left = 0;
          assert(
            left >= 0,
            "Loss exceeds the liquid remaining at step " + (i + 1) + ".",
          );
          return line("After step " + (i + 1), left, "L");
        });
        return [
          line("Final volume", left, "L"),
          line("Total loss", v - left, "L"),
          line("Yield", (100 * left) / v, "%"),
          ...rows.slice(0, -1),
        ];
      },
    );
    return { ...m, repeat: true };
  }
  add(
    "yield-loss",
    "Yield & loss",
    "pdbw",
    "Track how much of your batch survives each production step.",
    "Each loss applies to the volume remaining after the previous step. Use the same unit for every step.",
    [losses("%"), losses("L")],
  );
  const margin = pct("Target gross margin", 40, 0, 99.99);
  function costing(total, n, m) {
    const unit = divide(total, decimal(n));
    return [
      cash("Cost per unit", unit),
      cash("Target selling price", price(unit, m)),
      cash("Total batch cost", total),
    ];
  }
  add(
    "unit-cost",
    "Cost per bottle",
    "cdbw",
    "Find your break-even cost and price for a target gross margin.",
    "Enter costs for the full batch on the same GST basis. Include any duty in your costs if applicable. Selling price uses gross margin, not markup.",
    simple(
      [
        money("Ingredients", 420),
        money("Labour & overhead", 230),
        money("Packaging", 140),
        money("Other costs", 10),
        count("Saleable units", 200),
        margin,
      ],
      (a, b, c, d, n, m) => costing(sum(a, b, c, d), n, m),
    ),
  );
  add(
    "wine-cost",
    "Wine production cost",
    "wc",
    "Compare your cost per litre and per bottle after cellar losses.",
    "Enter saleable litres after losses. All costs except packaging are allocated to those litres. Packaging applies per bottle. Use consistent GST and duty assumptions.",
    simple(
      [
        money("Grapes", 4500),
        money("Cellar costs", 1100),
        money("Labour & overhead", 700),
        vol("Finished wine", 1800),
        pack("Bottle size", 750),
        money("Packaging per bottle", 1.5),
        margin,
      ],
      (a, b, c, v, size, p, m) => {
        const litre = divide(sum(a, b, c), decimal(v)),
          bottle = plus(
            times(litre, divide(decimal(size), decimal(1000))),
            decimal(p),
          );
        return [
          cash("Cost per bottle", bottle),
          cash("Bulk cost per litre", litre),
          cash("Target selling price", price(bottle, m)),
        ];
      },
    ),
  );
  function duty(amount, r) {
    assert(
      r > 0,
      "Enter a positive rate from NZ Customs. This tool covers dutiable products only.",
    );
    return cash("Excise duty only", times(amount, decimal(r)));
  }
  add(
    "excise",
    "NZ excise estimate",
    "cdwb",
    "Check a duty amount against a rate you have verified with NZ Customs.",
    "Choose the basis from your excise item and enter its rate for the relevant date. The date is recorded for your reference only. This arithmetic check excludes levies, GST and adjustments. Use your Customs return for filing.",
    [
      mode(
        "Per LAL",
        [vol("Dutiable volume", 100), strength(), money("NZ$ per LAL", null)],
        (v, a, r) => [
          duty(divide(times(decimal(v), decimal(a)), decimal(100)), r),
          line("Absolute alcohol", (v * a) / 100, "LAL"),
        ],
      ),
      mode(
        "Per litre",
        [vol("Dutiable volume", 100), money("NZ$ per litre", null)],
        (v, r) => [duty(decimal(v), r), line("Dutiable volume", v, "L")],
      ),
    ],
    "https://www.customs.govt.nz/business/excise/excise-duty-estimator",
  );
  // Plain-language limits travel with the numbers in copied and printed results.
  function resultNote(id, values, modeIndex) {
    if ((id === "dilution" && modeIndex >= 4) || (id === "absolute-alcohol" && modeIndex >= 3)) {
      const meter = modeIndex !== (id === "dilution" ? 5 : 4);
      return (meter ? "For a glass alcoholmeter calibrated at 20 °C. " : "Use ABV already corrected to 20 °C. ") +
        "Plain ethanol and water only. " +
        (id === "dilution" ? "Water volume is at the entered water temperature. Verify final strength." : "Results refer to 20 °C.");
    }
    const notes = {
      dilution:
        "Use readings at 20 °C. Includes expected contraction. Alcohol and water take up less space once mixed. Sugar or flavourings can change the result.",
      "absolute-alcohol":
        "Use volume and strength at 20 °C. For other temperatures, choose a correction mode.",
      "standard-drinks":
        modeIndex === 1
          ? "This is a serving estimate. Use the full pack volume for a label."
          : values[1] > 0.5
            ? "For a label, use the whole pack volume. The label example is rounded once from your original figures."
            : "This is an estimate for the volume entered. Check the labelling rules for low-alcohol drinks.",
      proof: "This uses US proof. A 40% spirit is 80 proof.",
      "alcohol-by-weight":
        "Use a gravity reading taken at 20 °C with water as the reference at 20 °C. A density reading in g/mL needs conversion first.",
      blend:
        "Assumes the two volumes add up. For plain water and spirit, use Alcohol dilution to include shrinkage.",
      "barrel-loss":
        "Each year’s loss comes off what’s left in the barrel. Actual losses depend on storage conditions.",
      gravity:
        "Brix here is an estimate based on Plato. Alcohol in a fermented sample changes the reading.",
      "fermentation-abv":
        values[1] < 1
          ? "Double-check the finish below 1.000 SG. Gravity points can give more than 100% attenuation. Verify strength separately."
          : "Estimated from the drop in gravity points. Check the actual strength before labelling or calculating duty.",
      hydrometer:
        "For a closer reading, let the sample reach the temperature printed on your hydrometer.",
      refractometer:
        "Use the two raw readings. This estimate uses the Bonham method. Check the finish with a hydrometer.",
      "yeast-pitch":
        "Rounds up to whole packs using your supplier’s figures. Assumes full viability.",
      bitterness:
        "This is one hop addition. Add the estimates for all additions at the same finished volume.",
      "beer-colour":
        "For mixed grains, use the average colour weighted by each grain’s share of the total weight.",
      carbonation:
        "This estimates pressure at sea level. Always check the limits of your equipment.",
      "potential-alcohol":
        "This estimates the potential before fermentation. Sugar left in the wine can lower the final strength.",
      "sugar-acid":
        "Acidity is expressed as tartaric acid. Use this ratio to compare samples from your vineyard.",
      "harvest-targets":
        "A minus sign means the sample is below your target. A positive number means it’s above.",
      "harvest-yield":
        "Fills one tank at a time up to your chosen limit. The last tank holds the balance.",
      "tank-volume":
        "Measure up from the lowest point inside the tank. Enter zero cone height for a flat base.",
      "keg-fill":
        "Only full kegs count. Filling loss uses extra liquid for each keg you fill.",
      "bottle-yield":
        modeIndex === 1
          ? "We subtract the loss once from your starting volume, then count full bottles or cans."
          : "Each full bottle or can uses extra liquid equal to the loss percentage of its size.",
      "yield-loss":
        "Each step starts with what was left after the previous step.",
      "unit-cost":
        "Margin is a share of the selling price. We round once to the nearest cent, with half cents rounded up.",
      "wine-cost":
        "Bulk cost excludes packaging. The bottle price includes it. Half cents round up after the calculation.",
      excise:
        "Excludes the alcohol levy and GST. We don’t check the rate against the date you enter. Confirm both with NZ Customs.",
    };
    return notes[id];
  }
  root.ProducerTools = { tools, groups, calculate, resultNote };
})(globalThis);
