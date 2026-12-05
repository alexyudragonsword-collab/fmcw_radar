"""The workbench page, driven in a real Chromium against the real local
host: the page draws what Python computed and nothing else.

Skipped where there is no browser driver; CI's ``test-gui`` job installs
one and sets ``FMCW_REQUIRE_BROWSER=1``, which turns a skip into a failure.
``FMCW_BROWSER`` names a Chromium binary to use instead of the driver's own."""

import json
import os
import threading

import pytest

from fmcw_radar import guispec, guiutil, webhost
from fmcw_radar.config import RadarConfig, config_to_dict

try:
    from playwright.sync_api import sync_playwright
except ImportError:                                     # pragma: no cover
    sync_playwright = None

pytestmark = pytest.mark.skipif(sync_playwright is None and os.environ.get("FMCW_REQUIRE_BROWSER") != "1",
                                reason="no browser driver (pip install playwright; playwright install chromium)")
FAST = {"chirp.n_chirps": 8, "lo.engine": "response"}


def _serve(backend):
    srv = webhost.make_server(0, backend=backend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


@pytest.fixture(scope="module")
def browser():
    assert sync_playwright is not None, "FMCW_REQUIRE_BROWSER=1 but playwright is not installed"
    with sync_playwright() as pw:
        exe = os.environ.get("FMCW_BROWSER")
        b = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
        yield b
        b.close()


@pytest.fixture()
def page(browser):
    srv, url = _serve("thread")
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    p = ctx.new_page()
    p.errors = []
    p.on("pageerror", lambda e: p.errors.append(str(e)))
    p.on("console", lambda m: p.errors.append(m.text) if m.type == "error" else None)
    p.goto(url)
    p.wait_for_selector(".kpi")
    yield p
    assert p.errors == []
    ctx.close()
    srv.shutdown()
    srv.server_close()


def _set(p, path, value):
    sel = f'[data-path="{path}"]'
    if p.evaluate(f"document.querySelector('{sel}').tagName") == "SELECT":
        p.select_option(sel, value)
    else:
        p.fill(sel, str(value))
        p.press(sel, "Enter")


def _tile(p, n):
    return p.evaluate(f"document.querySelectorAll('.kpi .v')[{n}].textContent.trim()")


def _settled(p):
    p.wait_for_function("document.getElementById('busy').hidden === true && !document.querySelector('.empty.span2')")
    p.wait_for_timeout(350)                              # past the 250 ms debounce
    p.wait_for_function("document.getElementById('busy').hidden === true")


def test_the_page_shows_what_python_computed(page):
    """Every control from the spec, the default run's headline numbers as
    guiutil gives them, one id per control."""
    ref = guiutil.run_report({})
    assert page.evaluate("document.querySelectorAll('.fld').length") == len(guispec.controls()) == 88
    ids = page.evaluate("[...document.querySelectorAll('[id]')].map(e => e.id)")
    assert len(ids) == len(set(ids))
    assert _tile(page, 1) == f"{ref['metrics']['snr_cell_db']:.2f}dB" and _tile(page, 0) == "通过"
    assert _tile(page, 3) == f"{ref['metrics']['range_res_m'] * 100:.2f}cm"
    assert page.evaluate("document.querySelector('.kv').textContent").count(ref["repro"]["config_sha256"]) == 1
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
    # the tag beside an untouched sourced field is the source table's, and its citation opens
    assert page.evaluate("document.querySelector('[data-fld=\"frontend.tx_power_dbm\"] .tag').textContent") == "spec"
    page.click('[data-fld="frontend.tx_power_dbm"] .tag')
    assert "60g_sensing.tx_power_dbm = 12" in page.evaluate("document.getElementById('pop').textContent")


def test_turning_a_knob_recomputes_and_an_edited_number_is_assumed(page):
    _set(page, "lo.engine", "response")                  # the fast engine for the rest
    _set(page, "target.range_m", 10)
    _settled(page)
    ref = guiutil.run_report({"lo.engine": "response", "target.range_m": 10.0})
    assert _tile(page, 1) == f"{ref['metrics']['snr_cell_db']:.2f}dB"
    # a sourced number edited on the page turns assumed; typed back, it is the citation again
    row = '[data-fld="frontend.tx_power_dbm"]'
    _set(page, "frontend.tx_power_dbm", 10)
    _settled(page)
    assert page.evaluate(f"document.querySelector('{row} .tag').textContent") == "assumed"
    assert page.evaluate(f"document.querySelector('{row} .tag').classList.contains('edited')")
    assert "EIRP 12.0 / 14 dBm" in page.evaluate("document.querySelector('.kpi .d').textContent")
    _set(page, "frontend.tx_power_dbm", 12)
    _settled(page)
    assert page.evaluate(f"document.querySelector('{row} .tag').textContent") == "spec"
    assert page.evaluate(f"document.querySelector('{row} input').classList.contains('chg')") is False
    # the display unit is the spec's: 100 us shows as 100, and goes back as 1e-4 s
    assert page.evaluate("document.querySelector('[data-path=\"chirp.duration_s\"]').value") == "100"


def test_a_refusal_is_the_schemas_sentence_beside_the_control(page):
    _set(page, "lo.engine", "response")
    _settled(page)
    before = _tile(page, 1)
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    _set(page, "mimo.n_rx", 2)
    page.wait_for_selector(".refusal")
    text = page.evaluate("document.querySelector('.refusal').textContent")
    assert "2 virtual elements" in text and "use angle_window 'rect' or 'hamming'" in text
    assert page.evaluate("document.querySelector('[data-fld=\"mimo.angle_window\"]').classList.contains('bad')")
    assert _tile(page, 1) == before                      # the last legal run stays on screen
    assert page.evaluate("document.querySelector('[data-act=frame]').disabled")
    _set(page, "mimo.angle_window", "rect")
    page.wait_for_selector(".refusal", state="detached")
    # an option the config would refuse is greyed out in its menu before the user can pick it
    assert page.evaluate("[...document.querySelectorAll('[data-path=\"lo.dp_cal\"] option')].filter(o => o.disabled).map(o => o.value)") == ["online"]
    _set(page, "lo.engine", "event")
    _settled(page)
    assert page.evaluate("[...document.querySelectorAll('[data-path=\"lo.dp_cal\"] option')].filter(o => o.disabled).length") == 0


def test_idle_controls_are_greyed_out_with_the_reason(page):
    row = '[data-fld="leakage.isolation_db"]'
    assert page.evaluate(f"document.querySelector('{row}').classList.contains('inert')")
    assert "建模收发泄漏 = true" in page.evaluate(f"document.querySelector('{row} .why').textContent")
    assert page.evaluate("document.querySelectorAll('.fld.inert').length") == len(guispec.inert({}))
    _set(page, "lo.engine", "response")
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    _set(page, "leakage.enabled", "true")
    _settled(page)
    assert not page.evaluate(f"document.querySelector('{row}').classList.contains('inert')")
    assert page.evaluate("document.querySelectorAll('.fld.inert').length") == len(guispec.inert({"lo.engine": "response", "leakage.enabled": True}))


def test_the_time_engine_is_a_job_and_its_frame_knows_its_settings(page):
    _set(page, "lo.engine", "response")
    _set(page, "chirp.n_chirps", 8)
    _settled(page)
    assert page.evaluate("!!document.querySelector('.empty')") and "还没跑" in page.evaluate("document.querySelector('.engrow').textContent")
    page.click("[data-act=frame]")
    page.wait_for_selector('[data-chart="rd"] svg', timeout=60000)
    assert page.evaluate("document.querySelectorAll('[data-chart=\"rd\"] .heat rect').length") > 100
    f = guiutil.run_frame(FAST)
    assert f"{f['time_engine']['snr_cell_local_db']:.2f}" in page.evaluate("document.querySelector('.engrow').textContent")
    assert f"{f['time_engine']['snr_cell_db']:.2f}" in page.evaluate("document.querySelector('[data-row=band]').textContent")     # the map-wide reading, in the card below
    assert page.evaluate("document.querySelector('.dlist tbody tr td:last-child').textContent") == str(f["cell_counts"]["target_lobe"])
    # another setting: the frame on screen is no longer this config's, and says so
    _set(page, "target.range_m", 7)
    _settled(page)
    assert "上一组参数" in page.evaluate("document.querySelector('.engrow').textContent")
    assert page.evaluate("document.querySelector('[data-chart=\"rd\"]').classList.contains('dim')")


def test_with_the_high_pass_on_the_tables_show_the_levels_on_the_map(page):
    """A level in dBc is the beat signal's ahead of the IF high-pass; with
    the filter on the page shows where the map has it: one more column in
    the phase-noise table, and in the detection list the ghost's level on
    the map over the floor where it sits (the pre-filter level in the
    cell's title).  Without the filter neither is there."""
    hp = {**FAST, "rx.hpf_corner_hz": 1.0e6, "rx.hpf_order": 2}
    _set(page, "lo.engine", "response")
    _set(page, "chirp.n_chirps", 8)
    _settled(page)
    heads = "[...document.querySelectorAll('[data-tab=pn] .pngrid table')].pop().querySelectorAll('thead th').length"
    assert page.evaluate(heads) == 3
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    _set(page, "rx.hpf_corner_hz", 1000)                                    # the control's unit is kHz
    _settled(page)                                                          # the order's field wakes with the corner
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    _set(page, "rx.hpf_order", 2)
    _settled(page)
    ref = guiutil.run_report(hp)["report"]
    assert page.evaluate(heads) == 4
    cells = page.evaluate("[...[...document.querySelectorAll('[data-tab=pn] .pngrid table')].pop().querySelectorAll('tbody tr')].map(r => r.lastElementChild.textContent)")
    minus = lambda t: t.replace("\u2212", "-")                             # noqa: E731  the page writes a typographic minus
    assert [minus(c) for c in cells] == [f"{row['per_cell_map_dbc']:.2f} dBc" for row in ref["phase_noise"]["floor"]]
    assert ref["phase_noise"]["floor"][-1]["map_shift_db"] > 1.0
    page.click("[data-act=frame]")
    page.wait_for_selector('[data-chart="rd"] svg', timeout=60000)
    ghosts = ref["cfar"]["ghosts"]
    assert ghosts and any(abs(g["level_map_dbc"] - g["level_dbc"]) > 1.0 for g in ghosts)
    assert "图上电平" in page.evaluate("document.querySelector('.dlist thead').textContent")
    rows = page.evaluate("[...document.querySelectorAll('.dlist tbody tr')].slice(1).map(r => [r.children[2].textContent, r.children[2].title, r.children[3].textContent, r.children[4].textContent])")
    assert [[minus(c) for c in r] for r in rows] == [[f"{g['level_map_dbc']:.1f}", f"滤波前 {g['level_dbc']:.1f} dBc", f"{g['floor_dbc']:.1f}", f"{g['snr_db']:.1f}"] for g in ghosts]


# ---------------------------------------------------------------- P3: the system diagram, the band table, the sweep, the baseline

_OVERFLOW = """() => { const out = []; document.querySelectorAll('svg.sys .blk').forEach(g => { const r = g.querySelector('rect').getBBox();
  g.querySelectorAll('.bl,.bo,.bt').forEach(t => { const tb = t.getBBox();
    const chip = [...g.querySelectorAll('.stag')].find(s => Math.abs(s.getBBox().y + 10 - (tb.y + tb.height - 3)) < 6);
    const lim = chip ? chip.getBBox().x - 2 : r.x + r.width - 6;
    if (tb.x + tb.width > lim) out.push([g.dataset.id, t.textContent]); }); }); return out; }"""


def _go(p, name):
    p.click(f"a[data-page={name}]")
    p.wait_for_selector(f".pnav a.on[data-page={name}]")                    # the page has been drawn, not only the address changed


def test_the_system_diagram_draws_the_runs_stages(page):
    _set(page, "lo.engine", "response")
    _set(page, "frontend.tx_power_dbm", 10)
    _settled(page)
    ref = guiutil.run_report({"lo.engine": "response", "frontend.tx_power_dbm": 10.0})
    _go(page, "system")
    page.wait_for_selector("svg.sys")
    stages = {s["id"]: s for s in ref["system"]["stages"]}
    assert page.evaluate("[...document.querySelectorAll('svg.sys .blk')].map(g => g.dataset.id)") == list(stages) and len(stages) == 25
    # the optional stages not in play are drawn as options; the rest are not
    assert set(page.evaluate("[...document.querySelectorAll('svg.sys .blk.dashed')].map(g => g.dataset.id)")) == {i for i, s in stages.items() if not s["active"]} == {"leak", "hpf", "dbf"}
    # numbers are the run's: the conducted power after the transmitter, the EIRP after the antenna, the resolution
    text = lambda i: page.evaluate(f"document.querySelector('svg.sys .blk[data-id={i}]').textContent")      # noqa: E731
    assert f"{stages['pa']['out']['value']:.2f} dBm" in text("pa") and f"{stages['txant']['out']['value']:.2f} dBm" in text("txant")
    assert f"{ref['metrics']['range_res_m'] * 100:.2f} cm" in text("rfft") and "✓" in text("comp")
    # a number edited on the page is assumed in the diagram too, and its chip opens the same note
    assert page.evaluate("document.querySelector('svg.sys .blk[data-id=pa] .stag').getAttribute('class')") == "stag t-assumed"
    page.click("svg.sys .blk[data-id=pa] .stag")
    assert "assumed" in page.evaluate("document.getElementById('pop').textContent") and "frontend.tx_power_dbm" in page.evaluate("document.getElementById('pop').textContent")
    page.keyboard.press("Escape")
    # no line runs out of its box, in either language
    assert page.evaluate(_OVERFLOW) == []
    page.click("[data-act=lang][data-v=en]")
    assert page.evaluate(_OVERFLOW) == [] and "conducted" in text("pa")
    # ... nor in a font wider than the one the sheet was laid out in (another machine's): the line is squeezed, not cut
    page.evaluate("document.documentElement.style.setProperty('--sans', 'monospace')")
    for lang in ("zh", "en"):
        page.click(f"[data-act=lang][data-v={lang}]")
        assert page.evaluate(_OVERFLOW) == [], lang
    assert page.evaluate("document.querySelectorAll('svg.sys text[textLength]').length") > 0
    page.evaluate("document.documentElement.style.removeProperty('--sans')")
    page.click("[data-act=lang][data-v=zh]")
    # a stage and its row in the table below
    assert page.evaluate("document.querySelectorAll('.stages tbody tr').length") == 25
    page.click("svg.sys .blk[data-id=mix] rect")
    assert page.evaluate("[...document.querySelectorAll('.stages tr.hl')].map(r => r.dataset.id)") == ["mix"]
    assert page.evaluate("document.querySelectorAll('[data-chart=levels] circle').length") == 10          # now and full power, five points each


def test_a_band_row_can_be_taken_into_the_form(page):
    _set(page, "lo.engine", "response")
    _settled(page)
    ref = {r["id"]: r for r in guiutil.band_tradeoff({"lo.engine": "response"})["rows"]}
    _go(page, "bands")
    page.wait_for_selector(".btable tbody tr", timeout=60000)
    assert page.evaluate("[...document.querySelectorAll('.btable tbody tr')].map(r => r.dataset.band)") == list(ref)
    row = lambda i: page.evaluate(f"document.querySelector('.btable tr[data-band=\"{i}\"]').textContent")   # noqa: E731
    for i, r in ref.items():
        assert f"{r['metrics']['snr_cell_db']:.2f} dB" in row(i) and f"{r['detection_range_m']:.1f} m" in row(i) and f"{r['limit_dbm']:.0f} dBm" in row(i)
    assert "当前" in row("current") and page.evaluate("document.querySelectorAll('[data-chart=bands] svg').length") == 1
    # take the indoor band: the form is on that row's config, and the workbench shows that row's SNR
    page.click('.btable tr[data-band="57_59p4_indoor"] [data-act=useband]')
    page.wait_for_selector(".pnav a.on[data-page=workbench]")
    _settled(page)
    assert _tile(page, 1) == f"{ref['57_59p4_indoor']['metrics']['snr_cell_db']:.2f}dB" and _tile(page, 0) == "通过"
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    assert page.evaluate("document.querySelector('[data-path=\"band.sweep_hz\"]').value") == "2.4"
    assert page.evaluate("document.querySelector('[data-path=\"regulatory.scenario\"]').value") == "indoor"
    assert page.evaluate("document.querySelector('[data-fld=\"frontend.tx_backoff_db\"] .tag').textContent") == "assumed"
    # back on the band page the table is this config's: its first row is where the form now is
    _go(page, "bands")
    page.wait_for_function("(document.querySelector('.btable tr[data-band=current]') || {textContent: ''}).textContent.includes('57–59.4 GHz')", timeout=60000)
    # where the rule does not apply the page says why instead of a table
    _go(page, "workbench")
    _set(page, "band.kind", "77g_automotive")
    _settled(page)
    _go(page, "bands")
    page.wait_for_selector(".bp .empty", timeout=60000)
    assert "57-71 GHz" in page.evaluate("document.querySelector('.bp .empty').textContent") and not page.evaluate("!!document.querySelector('.btable')")


def test_a_sweep_runs_as_a_job_and_a_point_can_be_taken(page):
    _set(page, "lo.engine", "response")
    _settled(page)
    _go(page, "sweep")
    # the form starts at half to twice the current value
    assert page.evaluate("[document.querySelector('[data-sw=lo]').value, document.querySelector('[data-sw=hi]').value]") == ["2.5", "10"]
    page.fill("[data-sw=points]", "4")
    page.press("[data-sw=points]", "Enter")
    page.click("[data-act=sweeprun]")
    page.wait_for_selector("[data-chart=sweep] svg", timeout=60000)
    ref = guiutil.run_sweep({"lo.engine": "response"}, "target.range_m", 2.5, 10.0, 4)
    assert page.evaluate("document.querySelectorAll('[data-chart=sweep] .swp').length") == 4
    cells = page.evaluate("[...document.querySelectorAll('.swtbl tbody tr')].map(r => [r.cells[0].textContent, r.cells[1].textContent])")
    assert cells == [[f"{p['x']:g}", f"{p['metrics']['snr_cell_db']:.2f}"] for p in ref["points"]]
    # a value the config refuses is a cross with the schema's sentence, not a number
    page.select_option("[data-sw=path]", "frontend.tx_backoff_db")
    for k, v in (("lo", "-1"), ("hi", "1"), ("points", "3")):
        page.fill(f"[data-sw={k}]", v)
        page.press(f"[data-sw={k}]", "Enter")
    page.click("[data-act=sweeprun]")
    page.wait_for_selector("[data-chart=sweep] .swx", timeout=60000)
    assert page.evaluate("[document.querySelectorAll('[data-chart=sweep] .swx').length, document.querySelectorAll('[data-chart=sweep] .swp').length]") == [1, 2]
    assert "frontend.tx_backoff_db" in page.evaluate("document.querySelector('.swtbl tr.dim').textContent")
    # take the last point: the form holds it
    page.click(".swtbl tbody tr:last-child [data-act=usepoint]")
    page.wait_for_selector(".pnav a.on[data-page=workbench]")
    _settled(page)
    # (1 dB of backoff where one element's 3.5 dBi on 12 dBm takes 1.5: 14.5 dBm, half a dB over)
    assert page.evaluate("document.querySelector('[data-path=\"frontend.tx_backoff_db\"]').value") == "1"
    assert "EIRP 14.5 / 14 dBm" in page.evaluate("document.querySelector('.kpi .d').textContent") and _tile(page, 0) != "通过"
    # the sweep on screen was made from other settings now, and says so
    _go(page, "sweep")
    assert "上一组参数" in page.evaluate("document.querySelector('.sp-page h2').textContent")


def test_a_pinned_baseline_shows_which_way_the_numbers_moved(page):
    _set(page, "lo.engine", "response")
    _settled(page)
    base = guiutil.run_report({"lo.engine": "response"})
    page.click("[data-act=pin]")
    page.wait_for_selector(".basechg")
    assert not page.evaluate("!!document.querySelector('.basetbl')")                                    # nothing moved yet
    _set(page, "target.range_m", 10)
    page.wait_for_selector(".basetbl")
    _settled(page)
    cmp_ = guiutil.run_report({"lo.engine": "response", "target.range_m": 10.0}, {"values": {"lo.engine": "response"}, "metrics": base["metrics"]})["baseline"]
    moved = [k for k, r in cmp_["metrics"].items() if r["delta"]]
    assert page.evaluate("[...document.querySelectorAll('.basetbl tbody tr')].map(r => r.dataset.metric)") == moved
    snr = cmp_["metrics"]["snr_cell_db"]
    row = page.evaluate("document.querySelector('.basetbl tr[data-metric=snr_cell_db]').textContent")
    assert f"{snr['base']:.2f}" in row and f"{snr['now']:.2f}" in row and f"−{abs(snr['delta']):.2f} dB" in row
    assert page.evaluate("document.querySelector('.basetbl tr[data-metric=snr_cell_db] .pill').dataset.verdict") == "worse" == snr["verdict"]
    assert "5 m → 10 m" in page.evaluate("document.querySelector('.basechg').textContent")
    _set(page, "target.range_m", 3)
    _settled(page)
    assert page.evaluate("document.querySelector('.basetbl tr[data-metric=snr_cell_db] .pill').dataset.verdict") == "better"
    page.click("[data-act=unpin]")
    assert not page.evaluate("!!document.querySelector('.basetbl')") and page.evaluate("!!document.querySelector('[data-act=pin]')")


# ---------------------------------------------------------------- a preview first; a config file out and in

def test_a_loop_knob_shows_a_preview_first_and_the_cycle_accurate_run_after(page):
    """The default config is on the cycle-accurate chirp engine: seconds per
    run.  The page shows the linearised engine's run of the same settings at
    once, says which numbers are not final, and swaps in the real one."""
    _set(page, "chirp.n_chirps", 8)
    _settled(page)
    assert not page.evaluate("!!document.querySelector('.previewbar')")
    values = {"chirp.n_chirps": 8, "lo.loop_bw_hz": 1.5e6}
    final = guiutil.run_report(values)
    ghosts = lambda: _tile(page, 2)                                                   # noqa: E731
    _set(page, "lo.loop_bw_hz", 1.5)
    page.wait_for_selector(".previewbar")
    # the preview: marked, its chirp engine named, the ghost tile flagged, the busy mark saying what is still coming
    bar = page.evaluate("document.querySelector('.previewbar').textContent")
    assert "预览" in bar and "鬼目标每帧期望检出" in bar and "chirp 频率误差 RMS" in bar
    assert page.evaluate("!!document.querySelector('.kpi .pv')") and "逐周期引擎计算中" in page.evaluate("document.getElementById('busy').textContent")
    assert "response" in page.evaluate("document.querySelector('.engrow').textContent") and page.evaluate("document.querySelector('[data-act=pin]').disabled")
    assert _tile(page, 1) == f"{final['metrics']['snr_cell_db']:.2f}dB"              # final already: not the chirp engine's number
    assert page.evaluate("document.querySelector('[data-path=\"lo.engine\"]').value") == "event"   # the form still asks for what it asks for
    # ... and then the real run
    page.wait_for_selector(".previewbar", state="detached", timeout=60000)
    _settled(page)
    assert "event" in page.evaluate("document.querySelector('.engrow').textContent") and not page.evaluate("!!document.querySelector('.kpi .pv')")
    assert ghosts().startswith(f"{final['metrics']['ghost_detections_per_frame']:.2f}") and not page.evaluate("document.querySelector('[data-act=pin]').disabled")
    assert page.evaluate("document.querySelector('.kv').textContent").count(final["repro"]["config_sha256"]) == 1
    # an edit while the full run is on its way: that run is dropped, the page ends on the newest settings
    _set(page, "lo.loop_bw_hz", 0.8)
    page.wait_for_selector(".previewbar")
    _set(page, "lo.loop_bw_hz", 1.2)
    page.wait_for_selector(".previewbar", state="detached", timeout=60000)
    _settled(page)
    last = guiutil.run_report({"chirp.n_chirps": 8, "lo.loop_bw_hz": 1.2e6})
    assert page.evaluate("document.querySelector('.kv').textContent").count(last["repro"]["config_sha256"]) == 1
    assert ghosts().startswith(f"{last['metrics']['ghost_detections_per_frame']:.2f}")
    # on the linearised engine there is nothing to preview
    _set(page, "lo.engine", "response")
    _settled(page)
    assert not page.evaluate("!!document.querySelector('.previewbar')")


def test_a_full_run_of_older_settings_never_reaches_the_screen(browser):
    """The desktop host: the full run comes from the worker process, so the
    preview of a second edit can be on screen while the full run of the
    first is still on its way.  When that one arrives it is not this page's
    any more: the screen stays on the preview of the newer settings, still
    marked as waiting, until their own full run is there."""
    srv, url = _serve("process")
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    p = ctx.new_page()
    try:
        p.goto(url)
        p.wait_for_selector(".kpi")
        _set(p, "chirp.n_chirps", 8)
        p.wait_for_selector(".previewbar", state="detached", timeout=90000)
        _settled(p)
        sha = lambda v: guiutil.run_report({"chirp.n_chirps": 8, **v}, preview=True)["repro"]["config_sha256"]   # noqa: E731
        a, b = sha({"lo.loop_bw_hz": 0.8e6}), sha({"lo.loop_bw_hz": 1.2e6})
        on_screen = "document.querySelector('.kv').textContent"
        # a watch: a preview on screen with nothing said to be coming would be a lie; so would run A's hash under form B
        p.evaluate(f"""() => {{ window.__bad = []; setInterval(() => {{
            const bar = !!document.querySelector('.previewbar'), busy = !document.getElementById('busy').hidden, kv = {on_screen};
            if (bar && !busy) window.__bad.push('a preview with nothing coming');
            if (window.__b && kv.includes('{a}')) window.__bad.push('the older run on screen');
        }}, 15); }}""")
        _set(p, "lo.loop_bw_hz", 0.8)
        p.wait_for_function(f"!!document.querySelector('.previewbar') && {on_screen}.includes('{a}')")       # preview A; full run A now in the worker
        _set(p, "lo.loop_bw_hz", 1.2)
        p.wait_for_function(f"!!document.querySelector('.previewbar') && {on_screen}.includes('{b}')")       # preview B, with A still running
        p.evaluate("window.__b = true")
        p.wait_for_selector(".previewbar", state="detached", timeout=90000)
        assert p.evaluate(on_screen).count(b) == 1 and p.evaluate("window.__bad") == []
        final = guiutil.run_report({"chirp.n_chirps": 8, "lo.loop_bw_hz": 1.2e6})
        assert p.evaluate("document.querySelectorAll('.kpi .v')[2].textContent.trim()").startswith(f"{final['metrics']['ghost_detections_per_frame']:.2f}")
        assert "event" in p.evaluate("document.querySelector('.engrow').textContent")
    finally:
        ctx.close()
        srv.shutdown()
        srv.server_close()


def test_a_config_file_goes_out_of_the_page_and_comes_back(page, tmp_path):
    _set(page, "lo.engine", "response")
    _set(page, "target.range_m", 7)
    _settled(page)
    values = {"lo.engine": "response", "target.range_m": 7.0}
    with page.expect_download() as dl:
        page.click("[data-act=yamlsave]")
    out = guiutil.export_yaml(values)
    got = tmp_path / dl.value.suggested_filename
    dl.value.save_as(got)
    assert dl.value.suggested_filename == out["filename"] and got.read_text(encoding="utf-8") == out["yaml"]
    assert out["filename"] in page.evaluate("document.querySelector('.yamlmsg').textContent")
    # back to the defaults, then the file in again: the form is where it was
    page.click("[data-act=reset]")
    _settled(page)
    assert page.evaluate("document.querySelector('[data-path=\"target.range_m\"]').value") == "5"
    page.set_input_files("#yamlfile", str(got))
    page.wait_for_function("document.querySelector('[data-path=\"target.range_m\"]').value === '7'")
    _settled(page)
    assert page.evaluate("document.querySelector('[data-path=\"lo.engine\"]').value") == "response"
    assert page.evaluate("document.querySelector('.kv').textContent").count(out["config_sha256"]) == 1
    # a file the schema refuses: its sentence, and the form untouched
    bad = tmp_path / "bad.yaml"
    bad.write_text("band: {kind: nope}\n", encoding="utf-8")
    page.set_input_files("#yamlfile", str(bad))
    page.wait_for_selector(".yamlmsg.bad")
    assert "band.kind must be one of" in page.evaluate("document.querySelector('.yamlmsg').textContent")
    assert page.evaluate("document.querySelector('[data-path=\"target.range_m\"]').value") == "7"
    # a bundled config from the menu
    assert page.evaluate("[...document.querySelectorAll('[data-yaml=bundled] option')].map(o => o.value).filter(Boolean)") == guiutil.bundled_configs()
    page.select_option("[data-yaml=bundled]", "radar_60g_mimo")
    page.wait_for_function("document.querySelector('[data-path=\"mimo.n_rx\"]') && document.querySelector('[data-path=\"mimo.n_rx\"]').value === '4'", timeout=60000)
    assert "radar_60g_mimo.yaml" in page.evaluate("document.querySelector('.yamlmsg').textContent")


def test_the_angle_card_is_there_for_a_mimo_array_only(page):
    _set(page, "lo.engine", "response")
    _settled(page)
    assert not page.evaluate("!!document.querySelector('.angcard')")                              # one TX, one RX: no angle to read
    page.select_option("[data-yaml=bundled]", "radar_60g_mimo")
    page.wait_for_function("document.querySelector('[data-path=\"mimo.n_rx\"]') && document.querySelector('[data-path=\"mimo.n_rx\"]').value === '4'", timeout=60000)
    _set(page, "lo.engine", "response")
    _set(page, "chirp.n_chirps", 8)
    _settled(page)
    from fmcw_radar.config import apply_overrides, load_config

    flat = guispec.values_from_config(apply_overrides(load_config("configs/radar_60g_mimo.yaml"), {"lo.engine": "response", "chirp.n_chirps": 8}))
    g = guiutil.run_report(flat)["report"]["angle"]
    page.wait_for_selector(".angcard")
    card = page.evaluate("document.querySelector('.angcard').textContent")
    assert f"{g['theta_est_deg']:.2f}°" in card and f"{g['beamwidth_deg']:.2f}°" in card and f"{g['sigma_expected_deg']:.3f}°" in card
    assert "2 发 × 4 收 = 8 个虚拟阵元" in card and "survey" in card
    # the array: two transmitters, four receivers, eight virtual elements; the spectrum with and without the coupling
    assert page.evaluate("['tx','rx','vx'].map(c => document.querySelectorAll('[data-chart=array] .el.' + c).length)") == [2, 4, 8]
    assert page.evaluate("['an1','an0','an2'].map(c => document.querySelectorAll('[data-chart=angle] .' + c).length)") == [1, 1, 0]
    assert not page.evaluate("!!document.querySelector('.angt')")
    # a frame: the time engine's spectrum joins, and the angle it read at each target's own cell
    page.click("[data-act=frame]")
    page.wait_for_selector("[data-chart=angle] .an2", timeout=120000)
    f = guiutil.run_frame(flat)["angle"]["targets"]
    rows = page.evaluate("[...document.querySelectorAll('.angt tbody tr')].map(r => r.cells[2].textContent)")
    assert rows == [f"{t['angle_read_deg']:.2f}°".replace("-", "−") for t in f]
    # other settings: that frame's spectrum is not this array's any more
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    _set(page, "target.angle_deg", 30)
    _settled(page)
    assert page.evaluate("document.querySelectorAll('[data-chart=angle] .an2').length") == 0 and not page.evaluate("!!document.querySelector('.angt')")
    assert page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0


def test_cancel_stops_the_frame(browser):
    """The desktop backend: the 64-chirp frame takes seconds; cancel ends it
    at once and the page says when."""
    srv, url = _serve("process")
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    p = ctx.new_page()
    try:
        p.goto(url)
        p.wait_for_selector(".kpi")
        _set(p, "lo.engine", "response")
        _settled(p)
        p.click("[data-act=frame]")
        p.wait_for_selector("[data-act=cancel]")
        assert p.evaluate("!!document.querySelector('.bar')")
        p.wait_for_timeout(600)
        p.click("[data-act=cancel]")
        p.wait_for_function("document.getElementById('jobslot').textContent.includes('取消;')", timeout=15000)
        assert p.evaluate("!!document.querySelector('[data-act=frame]')") and not p.evaluate("!!document.querySelector('[data-chart=\"rd\"] svg')")
    finally:
        ctx.close()
        srv.shutdown()
        srv.server_close()


def test_language_theme_and_phone_width(browser):
    srv, url = _serve("thread")
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    p = ctx.new_page()
    try:
        p.goto(url)
        p.wait_for_selector(".kpi")
        assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
        nav = p.evaluate("(() => { const n = document.querySelector('.bnav'); const s = getComputedStyle(n); return [s.display, s.position, n.querySelectorAll('button').length]; })()")
        assert nav == ["flex", "sticky", 4]
        assert p.evaluate("getComputedStyle(document.querySelector('.params')).display") == "none"
        p.click('.bnav [data-tab-to="params"]')
        assert p.evaluate("getComputedStyle(document.querySelector('.params')).display") != "none"
        assert p.evaluate("getComputedStyle(document.querySelector('.kpis')).display") == "none"
        assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
        p.click('.bnav [data-tab-to="budget"]')
        assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
        # the other pages at this width: four links in the header, nothing wider than the screen
        assert p.evaluate("document.querySelectorAll('.pnav a').length") == 4
        for name, sel in (("system", "svg.sys"), ("bands", ".bcards .bcard"), ("sweep", ".swform")):
            p.click(f"a[data-page={name}]")
            p.wait_for_selector(sel, timeout=90000)
            assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0, name
            if name == "bands":
                assert p.evaluate("getComputedStyle(document.querySelector('.btable')).display") == "none"       # cards, not the wide table
        p.click("a[data-page=workbench]")
        p.wait_for_selector(".pnav a.on[data-page=workbench]")
        n = p.evaluate("document.querySelectorAll('.fld').length")
        p.click('[data-act=lang][data-v=en]')
        assert p.evaluate("document.querySelector('.params h2').textContent") == "Parameters" and p.evaluate("document.querySelectorAll('.fld').length") == n
        assert p.evaluate("document.documentElement.lang") == "en"
        light = p.evaluate("getComputedStyle(document.body).backgroundColor")
        p.click('[data-act=theme][data-v=dark]')
        assert p.evaluate("getComputedStyle(document.body).backgroundColor") != light
    finally:
        ctx.close()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 0.2.32: the table of extra targets, previews of the two jobs

def _open_all(p):
    p.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")


def test_extra_targets_are_edited_as_rows(page):
    """The one table control is a block per row, drawn from the spec: a row
    is added as the default target, each cell is the primary target's field
    of that name, the report has a line per target, the RCS a row leaves
    empty shows the source table's number for its kind and the tag beside
    it.  A row the config refuses is marked -- that row, that cell -- with
    the schema's sentence; the primary target's field is not."""
    _set(page, "lo.engine", "response")
    _settled(page)
    _open_all(page)
    n_fld = page.evaluate("document.querySelectorAll('.fld').length")
    assert page.evaluate("document.querySelectorAll('.trow').length") == 0
    page.click("[data-act=trowadd]")
    _settled(page)
    _open_all(page)
    assert json.loads(page.evaluate("JSON.stringify(S.values.extra_targets)")) == [config_to_dict(RadarConfig())["target"]]
    page.select_option('[data-row="0"][data-tcol="kind"]', "car")
    _settled(page)
    _open_all(page)
    page.fill('[data-row="0"][data-tcol="range_m"]', "8")
    page.press('[data-row="0"][data-tcol="range_m"]', "Enter")
    _settled(page)
    _open_all(page)
    ref = guiutil.run_report({"lo.engine": "response", "extra_targets": [{"kind": "car", "range_m": 8.0, "velocity_mps": 2.0, "angle_deg": 0.0, "rcs_dbsm": None}]})
    assert page.evaluate("S.run.repro.config_sha256") == ref["repro"]["config_sha256"] and page.evaluate("S.run.report.targets.length") == 2
    rcs = '[data-row="0"][data-tcol="rcs_dbsm"]'
    assert page.evaluate(f"document.querySelector('{rcs}').value") == "" and page.evaluate(f"document.querySelector('{rcs}').placeholder") == "10"
    assert page.evaluate(f"document.querySelector('{rcs}').parentElement.querySelector('.tag').textContent") == "derived"
    page.fill(rcs, "3")
    page.press(rcs, "Enter")
    _settled(page)
    _open_all(page)
    assert page.evaluate(f"document.querySelector('{rcs}').parentElement.querySelector('.tag').textContent") == "assumed"
    assert page.evaluate("document.querySelectorAll('.fld').length") == n_fld                       # still one field per control
    ids = page.evaluate("[...document.querySelectorAll('[id]')].map(e => e.id)")
    assert len(ids) == len(set(ids))
    # a second row, refused: the row and its cell, not the primary target's range
    page.click("[data-act=trowadd]")
    _settled(page)
    _open_all(page)
    page.fill('[data-row="1"][data-tcol="range_m"]', "-3")
    page.press('[data-row="1"][data-tcol="range_m"]', "Enter")
    _settled(page)
    _open_all(page)
    assert page.evaluate("[...document.querySelectorAll('.trow.bad')].map(e => e.dataset.trow)") == ["1"]
    assert page.evaluate("[...document.querySelectorAll('.tc.bad input, .tc.bad select')].map(e => e.dataset.tcol)") == ["range_m"]
    assert "must be finite and > 0" in page.evaluate("document.querySelector('.trow.bad .why').textContent")
    assert not page.evaluate("document.querySelector('[data-fld=\"target.range_m\"]').classList.contains('bad')")
    assert not page.evaluate("document.querySelector('[data-fld=\"extra_targets\"]').classList.contains('bad')")
    page.click('[data-act=trowdel][data-row="1"]')
    _settled(page)
    assert page.evaluate("S.values.extra_targets.length") == 1 and page.evaluate("S.error") is None
    assert page.evaluate("!document.querySelector('.refusal')")


def test_a_sweep_and_the_band_table_come_as_previews_first(page):
    """On the cycle-accurate chirp engine each step of a sweep or of the band
    table takes seconds.  The page asks for the linearised engine's first --
    the bar says which numbers are not final and whether any of them is on
    screen -- and the cycle-accurate pass follows by itself and replaces it.
    The band table stays on screen meanwhile; its pass can be cancelled and
    asked for again.  On the linearised engine there is nothing to preview."""
    _set(page, "chirp.n_chirps", 8)
    _settled(page)
    _go(page, "sweep")
    page.fill("[data-sw=points]", "2")
    page.press("[data-sw=points]", "Enter")
    page.click("[data-act=sweeprun]")
    page.wait_for_selector("[data-kpre=sweep]", timeout=60000)
    bar = page.evaluate("document.querySelector('[data-kpre=sweep]').textContent")
    assert "预览" in bar and "鬼目标每帧期望检出" in bar and "这里显示的数都不在其中" in bar
    assert page.evaluate("S.sweep.preview.steps") == 2 and page.evaluate("!!S.jobs.sweep")          # the second pass is already running
    page.select_option("[data-sw=metric]", "ghost_detections_per_frame")
    assert "在其中" in page.evaluate("document.querySelector('[data-kpre=sweep]').textContent") and \
        "都不在其中" not in page.evaluate("document.querySelector('[data-kpre=sweep]').textContent")
    pre = page.evaluate("S.sweep.points.map(p => p.metrics.chirp_rms_hz)")
    page.wait_for_function("S.sweep && !S.sweep.preview && !S.jobs.sweep", timeout=120000)
    assert page.evaluate("!document.querySelector('[data-kpre=sweep]')")
    assert page.evaluate("S.sweep.points.map(p => p.metrics.chirp_rms_hz)") != pre                  # the cycle-accurate engine's own numbers
    # the band table: the preview is drawn while the cycle-accurate pass runs; cancel leaves it with the button
    _go(page, "bands")
    page.wait_for_selector("[data-kpre=bands]", timeout=60000)
    assert page.evaluate("document.querySelectorAll('.btable tbody tr').length") == 5 and page.evaluate("!!S.jobs.bands")
    assert "这里显示的数都不在其中" in page.evaluate("document.querySelector('[data-kpre=bands]').textContent")
    page.click("[data-kpre=bands] [data-act=kcancel]")
    page.wait_for_selector("[data-kpre=bands] [data-act=kfinal]", timeout=30000)
    assert page.evaluate("document.querySelectorAll('.btable tbody tr').length") == 5 and page.evaluate("!S.jobs.bands")
    page.click("[data-kpre=bands] [data-act=kfinal]")
    page.wait_for_function("!!S.jobs.bands && S.kbody.bands.preview === false")
    page.click("[data-kpre=bands] [data-act=kcancel]")
    page.wait_for_function("!S.jobs.bands")
    # the linearised engine: one pass, no bar
    _go(page, "workbench")
    _set(page, "lo.engine", "response")
    _settled(page)
    _go(page, "bands")
    page.wait_for_function("S.bands && !S.jobs.bands && S.bandsShown === S.run.repro.config_sha256", timeout=60000)
    assert page.evaluate("!S.bands.preview && !document.querySelector('[data-kpre=bands]')")
    assert page.evaluate("document.querySelectorAll('.btable tbody tr').length") == 5


# ---------------------------------------------------------------- the page as the phone runs it

#: the activity's bridge, stood in for: the same asynchronous contract (host.call(id, route, json), the reply through
#: window.onHostReply), carried over HTTP to a thread-backend host instead of over JNI to appbridge
_BRIDGE = """window.host = { call(id, route, json) {
  const get = ['version', 'spec', 'config', 'sources', 'configs'].includes(route) || /^jobs\\/[0-9]+$/.test(route);
  fetch('api/' + route, get ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: json})
    .then(r => r.text()).then(t => window.onHostReply(id, t)); } };"""


def test_the_page_on_the_phones_bridge(browser):
    """Through the bridge contract the Android activity implements: the page
    comes up, a cycle-accurate run is asked for rather than automatic (on the
    phone it occupies the one Python thread), and a config file is text to
    copy and paste (a WebView has no downloads and no file chooser)."""
    srv, url = _serve("thread")
    ctx = browser.new_context(viewport={"width": 390, "height": 844})
    ctx.add_init_script(_BRIDGE)
    p = ctx.new_page()
    errors = []
    p.on("pageerror", lambda e: errors.append(str(e)))
    try:
        p.goto(url)
        p.wait_for_selector(".kpi")
        assert p.evaluate("typeof ON_DEVICE !== 'undefined' && ON_DEVICE") is True
        p.click('.bnav [data-tab-to="params"]')
        _set(p, "chirp.n_chirps", 8)
        p.click('.bnav [data-tab-to="results"]')
        p.wait_for_selector("[data-act=finalnow]")
        # the preview stays a preview: nothing is computing, the button is the way to the real run
        p.wait_for_timeout(1500)
        assert p.evaluate("!!document.querySelector('.previewbar')") and p.evaluate("document.getElementById('busy').hidden")
        assert "不自动算" in p.evaluate("document.querySelector('.previewbar').textContent")
        p.click("[data-act=finalnow]")
        p.wait_for_selector(".previewbar", state="detached", timeout=60000)
        final = guiutil.run_report({"chirp.n_chirps": 8})
        assert p.evaluate("document.querySelectorAll('.kpi .v')[2].textContent.trim()").startswith(f"{final['metrics']['ghost_detections_per_frame']:.2f}")
        # a sweep on the phone: the preview stays, the cycle-accurate pass is a button
        p.click("a[data-page=sweep]")
        p.fill("[data-sw=points]", "2")
        p.press("[data-sw=points]", "Enter")
        p.click("[data-act=sweeprun]")
        p.wait_for_selector("[data-kpre=sweep] [data-act=kfinal]", timeout=60000)
        p.wait_for_timeout(1000)
        assert p.evaluate("!S.jobs.sweep && S.sweep.preview.steps === 2")
        assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
        p.click("a[data-page=workbench]")
        p.wait_for_selector(".pnav a.on[data-page=workbench]")
        # a config file out: its text, no download
        p.click('.bnav [data-tab-to="params"]')
        p.click("[data-act=yamlsave]")
        p.wait_for_selector(".yamlpanel textarea[readonly]")
        assert p.evaluate("document.getElementById('yamltext').value") == guiutil.export_yaml({"chirp.n_chirps": 8})["yaml"]
        p.click("[data-act=yamlclose]")
        # ... and in: pasted
        p.click("[data-act=yamlopen]")
        p.fill("#yamltext", "target: {range_m: 7.0}\nlo: {engine: response}\n")
        p.click("[data-act=yamltake]")
        p.wait_for_function("document.querySelector('[data-path=\"target.range_m\"]').value === '7'")
        assert p.evaluate("document.querySelector('[data-path=\"lo.engine\"]').value") == "response" and not p.evaluate("!!document.querySelector('.yamlpanel')")
        assert p.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth") == 0
        assert errors == []
    finally:
        ctx.close()
        srv.shutdown()
        srv.server_close()
