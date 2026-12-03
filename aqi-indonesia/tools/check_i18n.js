// Verify the two dictionaries have identical keys and no empty strings.
const fs = require('fs');
const src = fs.readFileSync(__dirname + '/../templates/index.html', 'utf8');
const blocks = [...src.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const js = blocks.join('\n');

// pull the t() dictionaries by evaluating only the object literals
const pick = (name) => {
  const i = js.indexOf(name);
  if (i < 0) throw new Error('missing ' + name);
  let depth = 0, start = js.indexOf('{', i), end = start;
  for (let j = start; j < js.length; j++) {
    if (js[j] === '{') depth++;
    else if (js[j] === '}') { depth--; if (!depth) { end = j + 1; break; } }
  }
  return eval('(' + js.slice(start, end) + ')');
};
const i18n = pick('const I18N = ');
const en = i18n.en, id = i18n.id;
if (!en || !id) { console.log('I18N keys:', Object.keys(i18n)); process.exit(1); }
// nested objects (guidance, aqiLevels) are not translation strings
const strings = o => Object.fromEntries(Object.entries(o).filter(([, v]) => typeof v === 'string'));
const e2 = strings(en), i2 = strings(id);
const ek = Object.keys(e2), ik = Object.keys(i2);
const missId = ek.filter(k => !(k in i2));
const missEn = ik.filter(k => !(k in e2));
const str = v => typeof v === 'string' ? v.trim() : '';
const empty = [...ek, ...ik].filter(k => !str(e2[k]) || !str(i2[k]));
console.log(`EN string keys: ${ek.length} | ID string keys: ${ik.length}`);
console.log('missing in ID:', missId.length ? missId : 'none');
console.log('missing in EN:', missEn.length ? missEn : 'none');
console.log('empty strings:', empty.length ? [...new Set(empty)] : 'none');
if (missId.length || missEn.length || empty.length) process.exit(1);
