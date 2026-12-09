"""The browser script's own helpers, run under node with a stub DOM (skipped where node is missing, as on the
CI Python image). DOM output itself is not exercised here; these pin the wording and the decisions."""
import json
import re
import shutil
import subprocess

import pytest

from gamelib.ui import ASSETS

APP = ASSETS / "app.js"

HARNESS = r"""
const vm = require("vm");
const fs = require("fs");
process.on("unhandledRejection", () => {});
function fake() {
  const store = {};
  const target = function () {};
  return new Proxy(target, {
    get(_, key) {
      if (key in store) return store[key];
      if (key === "then") return undefined;
      if (key === Symbol.iterator) return function* () {};
      if (key === "querySelectorAll") return () => [];
      if (key === Symbol.toPrimitive) return () => "";
      return (store[key] = fake());
    },
    set(_, key, value) { store[key] = value; return true; },
    apply() { return fake(); },
  });
}
let script = [];
const context = {
  document: fake(), window: fake(), history: fake(), location: {search: "", pathname: "/ui/", origin: "x"},
  console, URLSearchParams, Intl, AbortController, setTimeout, clearTimeout, Date, Number, Array, Map, Set,
  Promise, Error, TypeError, Object, String, JSON,
  fetch: async (...args) => { const step = script.shift(); return step(...args); },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
const out = {};
(async () => {
  await new Promise(done => setTimeout(done, 100));  // let the load-time render settle first
  const c = context;
  out.caption = c.snapshotCaption({snapshot_only: true, snapshot_as_of: "2026-12-01T01:07:32.000000Z"});
  out.captionCurrent = c.snapshotCaption({snapshot_only: false, snapshot_as_of: null});
  out.captionUndated = c.snapshotCaption({snapshot_only: true, snapshot_as_of: null});
  out.copyDated = c.copyDating({source: "xbox-ta", snapshot: true, as_of: "2026-12-01T01:07:32.000000Z"});
  out.copyCorrected = c.copyDating({source: "xbox-ta", snapshot: false, as_of: null});
  out.copyCurrent = c.copyDating({source: "xbox-microsoft", snapshot: false, as_of: "2026-12-08T13:07:54Z"});
  out.ownedParts = c.ownedCountParts(2667);
  out.unconfirmed = ["resolved", "local_pinned", "local", "needs_review", "pending", undefined]
    .map(s => c.matchUnconfirmed(s));
  const attempt = async steps => {
    script = steps;
    try { await c.fetchData("games?limit=1"); return "ok"; } catch (e) { return e.message; }
  };
  const failed = () => { throw new TypeError("Failed to fetch"); };
  const seen = [];
  out.redirected = await attempt([failed, (url, opts) => { seen.push(opts.redirect); return {type: "opaqueredirect"}; }]);
  out.probe = seen;
  out.offline = await attempt([failed, failed]);
  out.unauthorized = await attempt([() => ({ok: false, status: 401})]);
  out.aborted = await attempt([() => { const e = new Error("aborted"); e.name = "AbortError"; throw e; }]);
  console.log(JSON.stringify(out));
})().catch(e => console.log(JSON.stringify({error: String(e)})));
"""


@pytest.fixture(scope="module")
def helpers(tmp_path_factory):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path_factory.mktemp("web") / "harness.js"
    harness.write_text(HARNESS)
    done = subprocess.run([node, str(harness), str(APP)], capture_output=True, text=True, timeout=30, check=True)
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert "error" not in result, result["error"]
    return result


def test_snapshot_only_answers_get_a_dated_caption(helpers):
    assert helpers["caption"] == "as of Dec 1, 2026" or re.fullmatch(r"as of 1 Dec 2026", helpers["caption"])
    assert helpers["captionCurrent"] == ""
    assert helpers["captionUndated"] == "dated record"


def test_only_unsettled_provisional_games_read_as_unconfirmed(helpers):
    assert helpers["unconfirmed"] == [False, False, True, True, True, False]


def test_a_redirect_to_sign_in_reads_as_an_expired_session(helpers):
    assert helpers["redirected"] == "Session expired — reload to sign in"
    assert helpers["probe"] == ["manual"]
    assert helpers["unauthorized"] == "Session expired — reload to sign in"
    assert helpers["offline"] != "Failed to fetch" and "Session expired" not in helpers["offline"]
    assert helpers["aborted"] == "aborted"  # an abort is passed through untouched


def test_the_script_writes_text_only():
    source = APP.read_text()
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function", source)


def test_only_snapshot_copies_are_described_as_dated_imports(helpers):
    assert helpers["copyDated"] in ("Recorded Dec 1, 2026 by a one-time import",
                                    "Recorded 1 Dec 2026 by a one-time import")
    assert helpers["copyCorrected"] == ""  # a status the owner corrected is not seed evidence
    assert helpers["copyCurrent"] == ""


def test_the_library_tab_reads_its_two_counts_apart(helpers):
    """The tab's accessible name is "Library 3,229 titles, 2,667 owned", not "...titles2,667 owned": the
    separator is visually hidden, the visible text keeps its layout."""
    hidden, visible = helpers["ownedParts"]
    assert hidden == ", " and visible in ("2,667 owned", "2.667 owned", "2 667 owned")
    assert "Library 3,229 titles" + hidden + visible == "Library 3,229 titles, " + visible
