/** `window.localIsoDate` exactly as core-api.js defines it: the shell loads that file before every page script. */
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'app/core/frontend/js/core-api.js'), 'utf8');
const window = {};
vm.runInNewContext(SRC.match(/window\.localIsoDate = function[\s\S]*?\n    };/)[0], { window, Date, String });

module.exports = { localIsoDate: window.localIsoDate };
