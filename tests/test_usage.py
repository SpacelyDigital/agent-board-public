from pathlib import Path
import json
import re
import shutil
import subprocess
import unittest
from local_quota import parse_codex_observation

ROOT = Path(__file__).resolve().parents[1]

class UsageDisplayTests(unittest.TestCase):

    @unittest.skipUnless(shutil.which("node"), "Node is required to exercise the dashboard's actual number formatters")
    def test_provider_percentages_round_once_at_whole_number_display(self):
        # Values just below .5 must not cross the whole-number threshold after
        # an intermediate two-decimal rounding step in either provider parser.
        readings, expected = [], []
        for used, display in ((55.504, "44"), (99.504, "0"), (0.504, "99"),
                              (55.5, "45"), (55.496, "45"), (0, "100")):
            now = 1_800_000_000
            readings.append(parse_codex_observation({"secondary": {"used_percent": used, "window_minutes": 10080,
                "resets_at": now + 86400}}, now, now=now)["windows"][0]["remaining_percent"])
            expected.append(display)
        app = (Path(__file__).resolve().parents[1] / "static/app.js").read_text()
        declarations = []
        for name in ("percentFormat", "creditFormat", "dollarFormat"):
            match = re.search(r"const " + name + r" = new Intl\.NumberFormat\([^\n]+", app)
            self.assertIsNotNone(match)
            declarations.append(match.group(0).replace("undefined,", '"en-US",'))
        program = "\n".join(declarations) + """
const values = JSON.parse(process.argv[1]);
process.stdout.write(JSON.stringify({percentages: values.map(value => percentFormat.format(value)),
  credits: [12345.6789, 0, -12.5].map(value => creditFormat.format(value)),
  dollars: [24.5, 0].map(value => dollarFormat.format(value))}));
"""
        rendered = json.loads(subprocess.check_output([shutil.which("node"), "-e", program, json.dumps(readings)], text=True))
        self.assertEqual(rendered["percentages"], expected)
        self.assertEqual(rendered["credits"], ["12,346", "0", "-13"])
        self.assertEqual(rendered["dollars"], ["$25", "$0"])

    @unittest.skipUnless(shutil.which("node"), "Node is required to exercise the actual usage renderer")
    def test_usage_renderer_shows_scheduled_age_and_expires_without_worker_updates(self):
        program = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
function block(from, until) {
  const begin = source.indexOf(from), end = source.indexOf(until, begin);
  assert(begin >= 0 && end > begin);
  return source.slice(begin, end);
}
function element() {
  const classes = new Set(), children = new Map();
  return {textContent:'', hidden:false, title:'', classes,
    classList:{toggle(name, on) { if(on) classes.add(name); else classes.delete(name); }},
    setAttribute(){}, querySelector(name) { if(!children.has(name)) children.set(name, element()); return children.get(name); }};
}
const nodes = new Map();
function node(id) { if(!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); }
let clock = 1240;
const context = {state:null, connected:true, attemptedConnection:true, now:()=>clock,
  document:{getElementById:node, documentElement:{dataset:{}}}, elements:{usage:node('usage')},
  usageWindows:['claude','codex'].map(provider=>({provider,window:'weekly',element:node(provider+'-weekly')})),
  creditRows:['claude','codex'].map(id=>({id,element:node(id+'-credits')})),
  resetCountdown:()=>'', localTimestamp:()=>''};
const formats = ['percentFormat','creditFormat','dollarFormat'].map(name=>{
  const result = source.match(new RegExp('^  const '+name+' = .*;$','m')); assert(result); return result[0];
}).join('\n');
vm.createContext(context);
vm.runInContext(formats + '\n' + block('  function setText(', '  function make(')
  + block('  function elapsed(', '  function projectName(')
  + block('  function usageIsStale(', '  function render()'), context);
const healthy = {id:'claude',available:true,stale:false,updated_at:1000,
  next_refresh_at:1900,stale_at:1960,windows:[{id:'weekly',remaining_percent:30,reset_at:5000}],
  credits:{status:'disabled',unit:'USD',observed_at:1000}};
function render(row=healthy, sample=false) {
  context.state={usage:[row],sample_mode:sample}; context.renderUsage();
}
render();
assert.equal(node('claude-weekly').classes.has('stale'),false);
assert.equal(node('claude-credits').classes.has('stale'),false);
assert.equal(node('usage-claude-note').textContent,'Last reading 4m ago. Next check in 11m.');
clock=1960; render(); assert.equal(node('claude-weekly').classes.has('stale'),false);
clock=1961; render();
assert.equal(node('claude-weekly').classes.has('stale'),true);
assert.equal(node('claude-credits').classes.has('stale'),true);
assert.match(node('usage-claude-note').textContent,/stale; last updated 16m ago/);
assert.equal(node('claude-weekly').querySelector('.usage-value').textContent,'30% remaining');
clock=1240; render({...healthy,stale:true,error_code:'rate_limited',retry_at:2200});
assert.equal(node('claude-weekly').classes.has('stale'),true);
assert.match(node('usage-claude-note').textContent,/rate limited.*Last reading 4m ago.*Retrying in 16m/);
render({...healthy,windows:[{id:'weekly',remaining_percent:0,reset_at:1200}]});
assert.equal(node('claude-weekly').classes.has('stale'),true);
assert.equal(node('claude-weekly').querySelector('.usage-value').textContent,'0% remaining');
render({...healthy,windows:[...healthy.windows,{id:'five_hour',remaining_percent:50,reset_at:1241}]});
assert.equal(node('claude-weekly').classes.has('stale'),false);
clock=1241; render({...healthy,windows:[...healthy.windows,{id:'five_hour',remaining_percent:50,reset_at:1241}]});
assert.equal(node('claude-weekly').classes.has('stale'),true);
assert.equal(node('claude-credits').classes.has('stale'),true);
assert.match(node('usage-claude-note').textContent,/stale; last updated 4m ago/);
clock=1240;
render({...healthy,next_refresh_at:undefined,stale_at:undefined,source:'local_export'});
assert.equal(node('claude-weekly').classes.has('stale'),true);
context.connected=false; render(); assert.equal(node('claude-weekly').classes.has('stale'),true);
context.connected=true; clock=2500; render(healthy,true);
assert.equal(node('claude-weekly').classes.has('stale'),false);
assert.equal(node('usage-claude-note').textContent,'');
assert.equal(node('usage-codex-note').textContent,'This is a sample weekly reading.');
process.stdout.write('PASS');
"""
        result = subprocess.run([shutil.which("node"), "-e", program,
                                 str(Path(__file__).resolve().parents[1] / "static/app.js")],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PASS")
