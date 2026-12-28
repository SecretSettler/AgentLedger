// The browser side of saving comments (assets/core.js): change times, the autosave queue and its requests.
import {test} from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const source = fs.readFileSync(new URL("../agentledger/assets/core.js", import.meta.url), "utf8");
function load({fetch, now} = {}) {
  const kept = new Map();
  const localStorage = {getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, v), removeItem: (k) => kept.delete(k)};
  const el = () => ({classList: {add() {}}, setAttribute() {}, removeAttribute() {}, appendChild() {}, addEventListener() {}});
  const window = {localStorage}, document = {documentElement: el(), createElement: el, querySelector: () => null};
  const clock = {at: now};
  class FakeDate extends Date { constructor(...a) { super(...(a.length || !clock.at ? a : [clock.at])); } }
  vm.runInNewContext(source, {window, document, console, TextEncoder, TextDecoder, fetch, Date: FakeDate, location: {protocol: "http:"}, Node: class {}});
  return {AL: window.AL, clock};
}
const T = "2026-01-01T00:00:00Z";
const row = (id, extra = {}) => ({id, report: "p/r", version: "1", body: "text", author: "me", role: "human", status: "open", created: T, updated: T, ...extra});
const ids = (rows) => Array.from(rows, (r) => r.id);
const later = () => { let go; const p = new Promise((ok, fail) => { go = {ok, fail}; }); return Object.assign(p, go); };

// A stand-in for `agentledger serve`: merges by the same rule (a later `updated` wins) and answers with every row.
function server(AL, comments, {refuse = () => null} = {}) {
  const s = {rows: [], requests: [], gate: null};
  s.send = async (rows) => {
    rows = JSON.parse(JSON.stringify(rows));
    s.requests.push(ids(rows));
    if (s.gate) await s.gate;
    const status = refuse(rows);
    if (status) throw Object.assign(new Error("refused"), {status: status === "down" ? undefined : status});
    s.rows = AL.mergeRows(s.rows, rows);
    comments.markSynced(rows);
    comments.addRemote(s.rows, {prune: true});
  };
  s.get = (id) => s.rows.find((r) => r.id === id);
  return s;
}

test("a change is always later than the copy it replaces", () => {
  const {AL, clock} = load({now: T});
  assert.equal(AL.stampAfter(""), T);
  assert.equal(AL.stampAfter("2025-12-31T23:59:59Z"), T);
  assert.equal(AL.stampAfter(T), "2026-01-01T00:00:01Z");
  assert.equal(AL.stampAfter("2026-03-01T10:59:59Z"), "2026-03-01T11:00:00Z");  // the other machine's clock is ahead
  assert.equal(AL.stampAfter("not a time"), T);
  const c = new AL.Comments("s", "p/r");
  c.addRemote([row("c1")]);
  c.put({...c.get("c1"), status: "resolved"});
  assert.equal(c.get("c1").status, "resolved");
  assert.deepEqual(ids(c.dirty()), ["c1"]);
  c.put({...c.get("c1"), status: "open"});
  assert.equal(c.get("c1").updated, "2026-01-01T00:00:02Z");
  clock.at = "2026-01-01T01:00:00Z";
  assert.equal(c.put(c.get("c1")).updated, clock.at);  // back to the real time once it has passed
});

test("deleting a thread saved in the same second deletes every row of it", () => {
  const {AL} = load({now: T});
  const c = new AL.Comments("s", "p/r");
  c.addRemote([row("c1"), row("c2", {reply_to: "c1", status: ""})]);
  c.putAll(c.all().map((r) => ({...r, status: "deleted"})));
  assert.deepEqual(ids(c.dirty()), ["c1", "c2"]);
  assert.equal(AL.threads(c.all()).length, 0);
});

test("autosave sends what it is given, not older drafts", async () => {
  const {AL} = load();
  const c = new AL.Comments("s", "p/r"), s = server(AL, c), auto = new AL.AutoSave(c, s.send);
  c.addLocal([row("old-draft")]);
  c.put(row("c1"));
  await auto.add(["c1"]);
  assert.deepEqual(s.requests, [["c1"]]);
  assert.deepEqual(ids(c.dirty()), ["old-draft"]);
  assert.equal(auto.busy, false);
});

test("one request at a time; changes made meanwhile go in the next one", async () => {
  const {AL} = load({now: T});
  const c = new AL.Comments("s", "p/r"), s = server(AL, c), auto = new AL.AutoSave(c, s.send);
  s.gate = later();
  c.put(row("c1", {body: "first"}));
  const done = auto.add(["c1"]);
  await new Promise(setImmediate);
  assert.ok(auto.saving("c1"));
  c.put({...c.get("c1"), body: "edited while saving"});  // same second as the copy in flight
  c.put(row("c2"));
  auto.add(["c1"]); auto.add(["c2"]);
  await new Promise(setImmediate);
  assert.deepEqual(s.requests, [["c1"]]);
  s.gate.ok(); s.gate = null;
  await done;
  assert.deepEqual(s.requests, [["c1"], ["c1", "c2"]]);
  assert.equal(s.get("c1").body, "edited while saving");
  assert.equal(c.dirty().length, 0);
});

test("a failed save keeps the comment and goes with the next one", async () => {
  const {AL} = load();
  let down = true;
  const ends = [];
  const c = new AL.Comments("s", "p/r"), s = server(AL, c, {refuse: () => (down ? "down" : null)});
  const auto = new AL.AutoSave(c, s.send, (e) => ends.push(e && e.message));
  c.put(row("c1"));
  await auto.add(["c1"]);
  assert.deepEqual(ids(c.dirty()), ["c1"]);
  assert.deepEqual(ids(new AL.Comments("s", "p/r").dirty()), ["c1"]);  // still there after a reload
  assert.equal(auto.busy, false);
  down = false;
  c.put(row("c2"));
  await auto.add(["c2"]);
  assert.deepEqual(ids(s.rows).sort(), ["c1", "c2"]);
  assert.deepEqual(ends, ["refused", null]);
});

test("a comment the server refuses does not hold back the others", async () => {
  const {AL} = load();
  const c = new AL.Comments("s", "p/r"), s = server(AL, c, {refuse: (rows) => (rows.some((r) => r.body === "too long") ? 400 : null)});
  let last;
  const auto = new AL.AutoSave(c, s.send, (e) => { last = e; });
  c.put(row("bad", {body: "too long"}));
  await auto.add(["bad"]);
  c.put(row("good"));
  await auto.add(["good"]);
  assert.deepEqual(ids(s.rows), ["good"]);
  assert.deepEqual(ids(c.dirty()), ["bad"]);
  assert.equal(last.status, 400);
  c.put({...c.get("bad"), body: "shorter"});
  await auto.add(["bad"]);
  assert.equal(c.dirty().length, 0);
});

test("rows saved another way or discarded are not sent again", async () => {
  const {AL} = load();
  let down = true;
  const c = new AL.Comments("s", "p/r"), s = server(AL, c, {refuse: () => (down ? "down" : null)}), auto = new AL.AutoSave(c, s.send);
  c.put(row("c1"));
  await auto.add(["c1"]);
  c.clearLocal();
  auto.refresh();
  down = false;
  await auto.add([]);
  assert.equal(auto.pending.size, 0);
  assert.deepEqual(s.requests, [["c1"]]);
});

test("saving outlives the page when small enough, and an error carries the server's status", async () => {
  const sent = [];
  let answer = () => Response.json({ok: true, rows: []});
  const {AL} = load({fetch: async (url, o) => { sent.push({url, ...o}); return answer(); }});
  const sync = new AL.Sync({root: "../"});
  await sync.saveServer([row("c1")]);
  await sync.saveServer([row("c2", {body: "汉".repeat(25000)})]);  // 75 KB as UTF-8, 25k characters
  await sync.post("__agentledger/ask", {});
  assert.deepEqual(sent.map((r) => r.keepalive), [true, false, false]);
  assert.equal(sent[0].headers["X-AgentLedger"], "1");
  answer = () => Response.json({ok: false, error: "field body is too long"}, {status: 400});
  await assert.rejects(sync.saveServer([row("c3")]), (e) => e.status === 400 && /too long/.test(e.message));
});
