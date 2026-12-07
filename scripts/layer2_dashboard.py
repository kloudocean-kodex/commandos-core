"""Render a self-contained, read-only CommandOS owner dashboard from scoped evidence."""

import argparse
from collections import Counter
import hashlib
from html import escape
import base64
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


STATUS = ("Supported in part", "Open", "Blocked", "Recorded")
PAGES = {"overview": "HQ overview", "layer1": "Layer 1", "layer2": "Layer 2"}
OWNER_PATH = re.compile(r"/owner-[A-Za-z0-9_-]+/")
L1 = "http://127.0.0.1:8765/"
RUNTIME_ROUTE = "layers/snapshot.json"
RUNTIME_FIELDS = (
    ("state", "Snapshot freshness"),
    ("as_of", "Snapshot timestamp (UTC)"),
    ("revision", "Installed revision"),
    ("queue", "Queued and leased tasks"),
    ("timer", "Heartbeat timer"),
    ("heartbeat_state", "Heartbeat freshness"),
    ("heartbeat", "Last verified heartbeat (UTC)"),
    ("inventory", "Adapter inventory"),
)
CSS = """
:root{color-scheme:dark;--bg:#0c121d;--panel:#141f2d;--line:#29394d;--text:#edf4fc;--muted:#adbed0;--teal:#72e2c5;--blue:#9abefd;--amber:#f1ca86;--red:#ffaaa4;--radius:15px}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% 0,#142334 0,transparent 540px),var(--bg);color:var(--text);font:15px/1.55 system-ui,sans-serif}
a{color:var(--blue);text-underline-offset:3px}a:focus-visible,button:focus-visible,select:focus-visible,input:focus-visible,summary:focus-visible{outline:2px solid var(--teal);outline-offset:3px}
.top{border-bottom:1px solid var(--line);background:#0d1622}.frame{width:min(1430px,100%);margin:auto;padding:0 34px}.toprow{min-height:70px;display:flex;justify-content:space-between;align-items:center;gap:24px}
.brand{display:flex;align-items:center;gap:11px;color:var(--text);text-decoration:none;font-weight:750;letter-spacing:.02em;white-space:nowrap}.mark{display:grid;place-items:center;width:30px;height:30px;border:1px solid #40766e;border-radius:8px;color:var(--teal);background:#172c32;font-size:13px}
.tabs{display:flex;align-items:center;gap:6px;flex-wrap:wrap}.tabs a{padding:8px 12px;border-radius:8px;color:var(--muted);text-decoration:none;font-size:.9rem;font-weight:650}.tabs a[aria-current=page]{color:var(--teal);background:#1b343c}.tabs a:hover{background:#223245;color:var(--text)}
.report{padding-top:34px;padding-bottom:50px}.notice{border-left:3px solid var(--teal);padding:10px 13px;background:#172734;color:#c5d6e7;border-radius:0 7px 7px 0;font-size:.88rem;margin:0 0 30px}.notice strong{color:var(--text)}
section[hidden],tr[hidden]{display:none!important}.hero{max-width:810px;margin:0 0 24px}.hero h1{font-size:clamp(2rem,5.5vw,3.65rem);font-weight:735;letter-spacing:-.045em;line-height:1.07;margin:0 0 10px}.hero p{margin:0;color:var(--muted);max-width:720px}
h2{font-size:1.2rem;letter-spacing:-.015em;margin:0 0 10px}h3{font-size:1.02rem;margin:0 0 6px}.block{margin-top:30px}.hint{color:var(--muted);margin:0 0 12px;font-size:.89rem}.mono{font-family:ui-monospace,monospace;font-size:.86rem;overflow-wrap:anywhere}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.two{grid-template-columns:repeat(2,minmax(0,1fr))}.tile,.panel{background:linear-gradient(160deg,#182634,var(--panel));border:1px solid var(--line);border-radius:var(--radius);padding:16px;min-width:0}
.label{color:var(--muted);font-size:.82rem}.value{font-size:clamp(1.08rem,2.1vw,1.9rem);font-weight:720;letter-spacing:-.035em;color:var(--text);margin:7px 0;overflow-wrap:anywhere;line-height:1.15}.note{color:var(--muted);font-size:.82rem;margin:0}.links{display:flex;flex-wrap:wrap;gap:8px 18px;margin:12px 0 0}
.tablebox{max-width:100%;overflow:auto;border:1px solid var(--line);border-radius:var(--radius);background:var(--panel)}table{width:100%;border-collapse:collapse;font-size:.89rem;text-align:left}th,td{padding:10px 12px;vertical-align:top;border-bottom:1px solid #243346}thead th{background:#1b2938;color:#c9d9ec;font-size:.78rem;font-weight:700}tbody tr:last-child td{border-bottom:0}tbody tr:hover{background:#19283a}
.sources{min-width:850px}.controls{min-width:680px}.nowrap{white-space:nowrap}.unknown{color:var(--muted);font-style:normal}.pill{display:inline-block;padding:3px 8px;border-radius:6px;background:#253347;font-size:.78rem;white-space:nowrap}.pill.supported,.pill.passed{color:var(--teal);background:#133b34}.pill.open,.pill.pending{color:var(--amber);background:#3e3528}.pill.blocked{color:var(--red);background:#493039}.pill.recorded{color:var(--blue);background:#203855}
.filters{display:flex;flex-wrap:wrap;align-items:end;gap:12px;margin:0 0 12px}.field{display:grid;gap:4px;color:var(--muted);font-size:.83rem}.field input,.field select{background:#101b2a;color:var(--text);border:1px solid #43576e;border-radius:8px;padding:9px 11px;font:inherit;min-height:40px}.searchfield{flex:1 1 260px}.filters output{align-self:center;color:var(--muted);font-size:.86rem}
.cap-list{display:flex;flex-wrap:wrap;column-gap:18px;row-gap:7px;padding:10px 0;color:var(--muted);font-size:.85rem}.cap-list span{white-space:nowrap}
.foot{border-top:1px solid var(--line);padding-top:18px;margin-top:36px;color:var(--muted);font-size:.8rem}.scope{color:var(--amber)}.hero a.action{display:inline-block;text-decoration:none;margin-top:14px;border:1px solid #3d6c76;border-radius:8px;padding:8px 12px;color:var(--teal);font-weight:700}
@media(max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.frame{padding-inline:19px}}
@media(max-width:540px){.frame{padding-inline:13px}.toprow{padding:12px 0;align-items:flex-start;flex-direction:column;gap:8px}.tabs a{padding:6px 9px}.report{padding-top:20px}.tile,.panel{padding:12px}.notice{margin-bottom:20px}.value{font-size:1.25rem}.block{margin-top:24px}}
"""
JS = """
(() => {
  const panels = [...document.querySelectorAll('[data-page]')];
  const tabs = [...document.querySelectorAll('[data-tab]')];
  function route() {
    const fragment = location.hash.slice(1);
    const key = panels.some(p => p.id === fragment) ? fragment : document.body.dataset.initial;
    panels.forEach(p => { p.hidden = p.id !== key; });
    tabs.forEach(tab => {
      if (tab.dataset.tab === key) tab.setAttribute('aria-current','page');
      else tab.removeAttribute('aria-current');
    });
  }
  addEventListener('hashchange', route);
  route();
  const query = document.getElementById('control-query');
  const status = document.getElementById('control-status');
  const gate = document.getElementById('control-gate');
  const rows = [...document.querySelectorAll('tr[data-control]')];
  function filter() {
    const keywords = query.value.trim().toLowerCase();
    let count = 0;
    rows.forEach(row => {
      const show = (!keywords || row.textContent.toLowerCase().includes(keywords))
        && (!status.value || row.dataset.status === status.value)
        && (!gate.value || row.dataset.gates.split(' ').includes(gate.value));
      row.hidden = !show;
      count += show ? 1 : 0;
    });
    document.getElementById('control-count').textContent = count + ' of ' + rows.length + ' controls';
  }
  query.addEventListener('input', filter);
  status.addEventListener('change', filter);
  gate.addEventListener('change', filter);
  filter();
})();
"""
RUNTIME_JS = """
(() => {
  const layer = document.getElementById('layer1');
  const panel = layer.querySelector('[data-runtime-snapshot]');
  const fields = [...panel.querySelectorAll('[data-runtime-field]')];
  const endpoint = new URL(panel.dataset.runtimeSnapshot, location.origin);
  let updating = false;

  function show(data) {
    fields.forEach(cell => {
      const value = data[cell.dataset.runtimeField];
      cell.textContent = value == null ? 'Unknown' : String(value);
      cell.classList.toggle('unknown', value == null);
    });
  }

  async function refresh() {
    if (layer.hidden || document.hidden || updating || endpoint.origin !== location.origin) return;
    updating = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch(endpoint, {
        credentials: 'same-origin', mode: 'same-origin', cache: 'no-store',
        redirect: 'error', signal: controller.signal
      });
      if (!response.ok) throw new Error('Local snapshot unavailable');
      show(await response.json());
    } catch {
      show({state: 'Unavailable'});
    } finally {
      clearTimeout(timeout);
      updating = false;
    }
  }
  setInterval(refresh, 60000);
  addEventListener('hashchange', refresh);
  document.addEventListener('visibilitychange', refresh);
})();
"""


def csp(*, refresh_runtime=False):
    def digest(data):
        return base64.b64encode(hashlib.sha256(data.encode()).digest()).decode()

    scripts = f"'sha256-{digest(JS)}'"
    connect = "'none'"
    if refresh_runtime:
        scripts += f" 'sha256-{digest(RUNTIME_JS)}'"
        connect = "'self'"
    return (f"default-src 'none'; style-src 'sha256-{digest(CSS)}'; "
            f"script-src {scripts}; connect-src {connect}; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def html(value):
    return escape(str(value), quote=True)


def number(value):
    if value is None:
        return '<span class="unknown">Unknown</span>'
    if type(value) is not int or value < 0:
        raise ValueError("A metric must be a non-negative integer or null")
    return f"{value:,}"


def safe_url(value):
    if value == L1:
        return value
    u = urlsplit(value)
    prefixes = ("/kloudocean-kodex/commandos-core/", "/kloudocean-kodex/commandos-execution/")
    if (u.scheme == "https" and u.netloc == "github.com" and u.path.startswith(prefixes)
            and not u.query and not u.fragment and re.fullmatch(r"/[A-Za-z0-9_./-]+", u.path)
            and ".." not in u.path and "//" not in u.path):
        return value
    raise ValueError("Unsupported dashboard evidence URL")


def links(items):
    return '<div class="links">' + "".join(
        f'<a href="{html(safe_url(url))}" rel="noreferrer noopener">{html(label)}</a>'
        for label, url in items
    ) + "</div>"


def pill(status):
    klass = "supported" if status == "Supported in part" else status.lower()
    return f'<span class="pill {html(klass)}">{html(status)}</span>'


def tiles(items):
    return '<div class="grid">' + "".join(
        f'<article class="tile"><div class="label">{html(label)}</div>'
        f'<div class="value">{html(value) if value is not None else number(None)}</div>'
        f'<p class="note">{html(note)}</p></article>'
        for label, value, note in items
    ) + "</div>"


def table(headers, rows, classes=""):
    label = {"sources": "Historical source coverage", "controls": "Acceptance controls"}.get(classes)
    region = "" if label is None else f' role="region" aria-label="{html(label)}" tabindex="0"'
    return (f'<div class="tablebox"{region}><table class="{html(classes)}"><thead><tr>'
            + "".join(f'<th scope="col">{html(item)}</th>' for item in headers)
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>")


def row(*cells, attrs=""):
    return f"<tr{attrs}>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def section(page, title, detail, inside, action=""):
    return (f'<section id="{page}" data-page><header class="hero"><h1>{html(title)}</h1>'
            f'<p>{html(detail)}</p>{action}</header>{inside}</section>')


def block(title, inner, detail=None):
    caption = f'<p class="hint">{html(detail)}</p>' if detail else ""
    return f'<div class="block"><h2>{html(title)}</h2>{caption}{inner}</div>'


def validate(model):
    expected = [f"{letter}{n:02}" for letter in "ABCDEFGHIJ" for n in range(1, 7)]
    if [row["id"] for row in model["controls"]] != expected or any(
        row["status"] not in STATUS for row in model["controls"]
    ):
        raise ValueError("Expected the 60 unique Layer 2 controls in register order")
    if [gate["id"] for gate in model["gates"]] != [f"L2-{i:02}" for i in range(1, 13)]:
        raise ValueError("Expected the 12 Layer 2 release gates")
    if {control for gate in model["gates"] for control in gate["controls"]} != set(expected):
        raise ValueError("Release gate coverage does not match the controls")
    for source in model["sources"]:
        for key in ("discovered", "acquired", "verified", "parsed", "indexed", "reconciled"):
            number(source[key])


def overview(model, owner_home):
    def panel(title, detail, target):
        return (f'<article class="panel"><h2>{html(title)}</h2><p class="hint">{html(detail)}</p>'
                f'<a href="#{target}" data-tab="{target}">Open {html(title)}</a></article>')

    capabilities = "".join(f"<span>{html(value)}</span>" for value in model["capabilities"])
    owner_action = "" if not owner_home else f'<a class="action" href="{html(owner_home)}">Existing HQ control centre</a>'
    return section("overview", "CommandOS HQ", "Release readiness, runtime evidence and historical knowledge.",
                   tiles(model["overview_cards"])
                   + block("Layers", '<div class="grid two">'
                           + panel("Layer 1", "Infrastructure, runtime, integrations and certification.", "layer1")
                           + panel("Layer 2", "Historical sources, retrieval, recovery and acceptance.", "layer2")
                           + "</div>")
                   + block("CommandOS capabilities", f'<div class="cap-list">{capabilities}</div>',
                           "Existing HQ roadmap. Capability names do not imply live deployment."),
                   owner_action)


def layer_one(model, runtime_snapshot, owner_home, runtime_endpoint=None):
    first = model["layer1"]
    actions = links(first["links"])
    statuses = [
        row(html(name), pill(status), html(detail)) for name, status, detail in first["readiness"]
    ]
    access = [
        row(html(device), html(current), html(detail)) for device, current, detail in first["access"]
    ]
    runtime = ""
    if runtime_snapshot is not None:
        endpoint = html(runtime_endpoint or owner_home + RUNTIME_ROUTE)
        rows = []
        for key, label in RUNTIME_FIELDS:
            value = runtime_snapshot[key]
            display = number(None) if value is None else html(value)
            rows.append(f'<tr><td>{html(label)}</td><td data-runtime-field="{key}">{display}</td></tr>')
        title = "Private Layer 1 runtime snapshot" if runtime_endpoint is not None else "Owner-local Layer 1 snapshot"
        description = (
            "The authenticated page rereads its allowlisted snapshot each minute while Layer 1 is visible. "
            "Values become stale after 15 minutes."
            if runtime_endpoint is not None else
            "This private page rereads the selected local snapshot each minute while Layer 1 is visible. "
            "The snapshot freshness limit is 15 minutes."
        )
        runtime = block(title,
                        f'<div data-runtime-snapshot="{endpoint}">'
                        + table(("Field", "Value"), rows) + "</div>",
                        description)
    return section("layer1", "Layer 1 · Infrastructure & control", first["description"],
                   tiles(first["cards"])
                   + runtime
                   + block("Release and operating gates", table(("Gate", "State", "Latest evidence"), statuses))
                   + block("Owner access", table(("Device", "Current access", "Boundary"), access) + actions)
                   + block("Certification checkpoints", table(("Clock basis", "Earliest time", "Condition"),
                                                             [row(*(html(x) for x in line)) for line in first["clock"]])))


def gate_table(model):
    return table(("Gate", "Required evidence", "Mapped controls"), [
        row(f'<span class="mono nowrap">{html(gate["id"])}</span> {html(gate["title"])}',
            html(gate["condition"]), html(", ".join(gate["controls"]))) for gate in model["gates"]
    ])


def controls_table(model):
    membership = {
        control["id"]: [gate["id"] for gate in model["gates"] if control["id"] in gate["controls"]]
        for control in model["controls"]
    }
    status_choices = "".join(f'<option value="{html(status)}">{html(status)}</option>' for status in STATUS)
    gate_choices = "".join(f'<option value="{html(gate["id"])}">{html(gate["id"])} · {html(gate["title"])}</option>'
                           for gate in model["gates"])
    filters = ('<div class="filters"><div class="field searchfield"><label for="control-query">Search register</label>'
               '<input id="control-query" type="search" placeholder="Control ID, name or evidence"></div>'
               '<div class="field"><label for="control-status">Status</label>'
               '<select id="control-status"><option value="">All statuses</option>'
               + status_choices + '</select></div><div class="field"><label for="control-gate">Release gate</label>'
               '<select id="control-gate"><option value="">All gates</option>' + gate_choices + '</select></div>'
               '<output id="control-count" aria-live="polite">60 of 60 controls</output></div>')
    rows = []
    for item in model["controls"]:
        attrs = (f' data-control="{html(item["id"])}" data-status="{html(item["status"])}"'
                 f' data-gates="{html(" ".join(membership[item["id"]]))}"')
        rows.append(row(f'<span class="mono nowrap">{html(item["id"])}</span> {html(item["title"])}',
                        pill(item["status"]), html(item["detail"]), attrs=attrs))
    return filters + table(("Control", "State", "Evidence and closure"), rows, "controls")


def layer_two(model):
    second = model["layer2"]
    counts = Counter(control["status"] for control in model["controls"])
    status_tiles = [(status, counts[status], "Acceptance controls") for status in STATUS]
    source_rows = [row(html(s["name"]), html(s["unit"]),
                       *(number(s[k]) for k in ("discovered", "acquired", "verified", "parsed", "indexed", "reconciled")),
                       html(s["note"])) for s in model["sources"]]
    proof_rows = [row(*(html(x) for x in proof)) for proof in second["proofs"]]
    operating = [row(html(name), html(current) if current is not None else number(None), html(detail))
                 for name, current, detail in second["operations"]]
    return section("layer2", "Layer 2 · Historical knowledge & memory", second["description"],
                   tiles(second["cards"])
                   + block("Engineering evidence", table(("Scope", "Pass evidence", "Boundary"), proof_rows) + links(second["links"]))
                   + block("Historical source coverage",
                           table(("Source", "Unit", "Discovered", "Acquired", "Verified", "Parsed", "Indexed",
                                  "Reconciled", "Evidence and gaps"), source_rows, "sources"),
                           "Counts apply to the unit and scope named on each row. Unknown stages remain unknown.")
                   + block("Operating evidence", table(("Capability", "Current evidence", "Boundary"), operating))
                   + block("Acceptance summary", tiles(status_tiles), "These states classify the evidence for each control.")
                   + block("12 release gates", gate_table(model))
                   + block("60-control register", controls_table(model)))


def render_hq(model, *, initial="layer2", owner_home=None, runtime_snapshot=None, runtime_endpoint=None):
    validate(model)
    if initial not in PAGES or (owner_home is not None and not OWNER_PATH.fullmatch(owner_home)):
        raise ValueError("Invalid dashboard route")
    if runtime_endpoint is not None and (owner_home is not None or runtime_endpoint != "/" + RUNTIME_ROUTE):
        raise ValueError("Invalid runtime snapshot endpoint")
    if runtime_endpoint is not None and runtime_snapshot is None:
        raise ValueError("A runtime snapshot is required for its endpoint")
    refresh_runtime = runtime_snapshot is not None and (owner_home is not None or runtime_endpoint is not None)
    scripts = f"<script>{JS}</script>"
    if refresh_runtime:
        scripts += f"<script>{RUNTIME_JS}</script>"
    meta_policy = csp(refresh_runtime=refresh_runtime).replace("; frame-ancestors 'none'", "")
    navigation = "".join(f'<a href="#{key}" data-tab="{key}">{label}</a>' for key, label in PAGES.items())
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{html(meta_policy)}">'
        f'<meta name="referrer" content="no-referrer"><title>CommandOS HQ</title><style>{CSS}</style></head>'
        f'<body data-initial="{initial}"><header class="top"><div class="frame toprow">'
        '<a href="#overview" class="brand"><span class="mark" aria-hidden="true">C</span>CommandOS HQ</a>'
        f'<nav class="tabs" aria-label="Dashboard layers">{navigation}</nav></div></header>'
        '<main class="frame report"><p class="notice"><strong>Evidence preview</strong> · '
        f'{html(model["evidence_date"])} · saved operating evidence, exact CI and scoped synthetic results</p>'
        + overview(model, owner_home)
        + layer_one(model, runtime_snapshot if refresh_runtime else None, owner_home, runtime_endpoint)
        + layer_two(model)
        + '<footer class="foot">Read-only evidence. Source and test denominators stay separate.</footer></main>'
        f'{scripts}</body></html>\n'
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--initial", choices=PAGES, default="overview")
    args = parser.parse_args()
    model = json.loads(args.evidence.read_text(encoding="utf-8"))
    rendered = render_hq(model, initial=args.initial)
    with args.output.open("x", encoding="utf-8", newline="\n") as result:
        result.write(rendered)


if __name__ == "__main__":
    main()
