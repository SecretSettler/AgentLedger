import contextlib
import gzip
import io
import json
import os
import shutil
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from agentledger import comments as cm
from agentledger.ask import AntigravityStream, ClaudeStream, PiStream, resolve_backend
from agentledger.build import build, render_version
from agentledger.cli import main
from agentledger.markdown import render
from agentledger.modules import split_modules
from agentledger.sanitize import sanitize
from agentledger.server import serve
from agentledger.traces import detect_session, load_trace_state, prepared_dir
from agentledger.store import LedgerError, Store, init_store, stamp_after

DEMO = Path(__file__).resolve().parent.parent / "agentledger" / "demo"


def run(*argv) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = main(list(argv))
    return code, out.getvalue()


def run_err(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


SID = "aaaaaaaa-1111-2222-3333-444444444444"


def fake_claude_session(config_dir: Path, cwd: Path, sid: str = SID, lines=(), entrypoint: str = "cli",
                        age: float = 0) -> Path:
    """A Claude Code transcript for ``cwd`` under ``config_dir/projects`` (as Claude Code lays them out)."""
    proj = config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))
    proj.mkdir(parents=True, exist_ok=True)
    t = proj / f"{sid}.jsonl"
    head = {"type": "user", "sessionId": sid, "cwd": str(cwd), "entrypoint": entrypoint,
            "message": {"role": "user", "content": "start"}}
    t.write_text("\n".join(json.dumps(x) for x in [head, *lines]) + "\n", encoding="utf-8")
    if age:
        os.utime(t, (time.time() - age, time.time() - age))
    return t


def fake_pi_session(agent_dir: Path, cwd: Path, sid: str = SID, lines=(), name: str = "", age: float = 0) -> Path:
    """A Pi transcript for ``cwd`` under ``agent_dir/sessions`` (version 3 JSONL header)."""
    slug = "--" + re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve())).strip("-") + "--"
    proj = agent_dir / "sessions" / slug
    proj.mkdir(parents=True, exist_ok=True)
    t = proj / f"2026-11-14T00-00-00-000Z_{sid}.jsonl"
    rows = [{"type": "session", "version": 3, "id": sid, "timestamp": "2026-11-14T00:00:00Z", "cwd": str(cwd)}]
    if name:
        rows.append({"type": "session_info", "id": "info1", "name": name})
    rows.extend(lines or [{"type": "message", "id": "m1", "message": {"role": "user", "content": "start"}}])
    t.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
    if age:
        os.utime(t, (time.time() - age, time.time() - age))
    return t


def fake_antigravity_session(ag_home: Path, cwd: Path, cid: str = SID, lines=(), full_lines=None,
                             brain_sub: str = "antigravity-cli/brain", user_text: str = "start",
                             age: float = 0) -> Path:
    """An Antigravity brain transcript under ``ag_home/<brain_sub>/<cid>/.system_generated/logs``."""
    logs = ag_home / brain_sub / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    base = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "content": f"<USER_REQUEST>{user_text}</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Checking.",
         "tool_calls": [{"name": "run_command", "args": {"Cwd": str(cwd), "CommandLine": "ls"}}]},
        *lines,
    ]
    t = logs / "transcript.jsonl"
    t.write_text("\n".join(json.dumps(x) for x in base) + "\n", encoding="utf-8")
    if age:
        os.utime(t, (time.time() - age, time.time() - age))
    if full_lines is not None:
        full = logs / "transcript_full.jsonl"
        full.write_text("\n".join(json.dumps(x) for x in [*base, *full_lines]) + "\n", encoding="utf-8")
        if age:
            os.utime(full, (time.time() - age, time.time() - age))
        return full
    return t


class MarkdownTests(unittest.TestCase):
    def test_title_front_matter_and_attrs(self):
        meta, title, html, heads = render("---\nsummary: s\ntags: [a, b]\n---\n# My title\n\nIntro.\n\n## Results {#res status=needs-review}\n\nx\n")
        self.assertEqual(title, "My title")
        self.assertEqual(meta["tags"], ["a", "b"])
        self.assertIn('<h2 id="res" data-status="needs-review">Results</h2>', html)
        self.assertNotIn("My title", html)

    def test_sections_written_with_h1_are_demoted(self):
        _, _, html, _ = render("# Title\n\n# One\n\n## Sub\n")
        self.assertIn('<h2 id="one">One</h2>', html)
        self.assertIn('<h3 id="sub">Sub</h3>', html)

    def test_tables_lists_code(self):
        _, _, html, _ = render("| a | b |\n|:--|--:|\n| `x|y` | 2 |\n\n1. one\n  - nested\n2. two\n\n```py\nif a < b: pass\n```\n")
        self.assertIn('<td style="text-align:left"><code>x|y</code></td>', html)
        self.assertIn("<ol>\n<li>one\n<ul>\n<li>nested</li>\n</ul></li>\n<li>two</li>\n</ol>", html)
        self.assertIn('<pre><code class="language-py">if a &lt; b: pass\n</code></pre>', html)

    def test_generics_in_prose_are_text_not_tags(self):
        _, _, html, _ = render("Returns Option<T> and <kbd>Ctrl</kbd>.")
        self.assertIn("Option&lt;T&gt;", html)
        self.assertIn("<kbd>Ctrl</kbd>", html)


class SanitizeTests(unittest.TestCase):
    def test_strips_scripts_handlers_and_bad_urls(self):
        out = sanitize('<p onclick="x()">a<script>alert(1)</script><a href="javascript:alert(1)">b</a>'
                       '<img src="x" onerror="y"><iframe src="z"></iframe><div id="al-panel" style="position:fixed;color:red"></div></p>')
        self.assertNotIn("script", out)
        self.assertNotIn("onclick", out)
        self.assertNotIn("onerror", out)
        self.assertNotIn("javascript", out)
        self.assertNotIn("iframe", out)
        self.assertNotIn("position", out)
        self.assertIn('id="x-al-panel"', out)
        self.assertIn("color: red", out)

    def test_keeps_svg_and_details(self):
        out = sanitize('<details open><summary>s</summary><svg viewBox="0 0 1 1"><path d="M0 0"/></svg></details>')
        self.assertIn("<details open>", out)
        self.assertIn('<path d="M0 0"/>', out)


class ModuleTests(unittest.TestCase):
    def test_split_on_top_level_h2_only(self):
        _, _, html, _ = render("# T\n\nintro\n\n## A\n\nx\n\n<div>\n<h2>nested</h2>\n</div>\n\n## B {#bee}\n\ny\n")
        mods = split_modules(html)
        self.assertEqual([m.id for m in mods], ["intro", "a", "bee"])
        self.assertIn("nested", mods[1].html)
        self.assertNotIn('id="bee"', mods[2].html)


class CommentTests(unittest.TestCase):
    def test_merge_newest_wins_and_roundtrip(self):
        a = {"id": "c1", "report": "p/r", "version": "v001", "body": "old", "created": "2026-01-01T00:00:00Z"}
        b = dict(a, body="new", updated="2026-01-02T00:00:00Z")
        rows, changed = cm.merge([a], [b])
        self.assertEqual(changed, 1)
        self.assertEqual(rows[0]["body"], "new")
        self.assertEqual(rows[0]["version"], "1")
        self.assertEqual(rows[0]["status"], "open")
        rows2, changed2 = cm.merge(rows, [a])
        self.assertEqual(changed2, 0)
        self.assertEqual(cm.parse(cm.dumps(rows2)), rows2)

    def test_csv_quotes_newlines_and_commas(self):
        row = cm.normalize({"id": "c1", "body": 'line, one\n"two"', "created": "t"})
        self.assertEqual(cm.parse(cm.dumps([row]))[0]["body"], 'line, one\n"two"')


class StoreFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = init_store(self.tmp / "store", name="Test Ledger", repo="o/r")
        self.store = Store(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_publish_comment_revise_resolve(self):
        s = self.store
        v1 = s.publish("demo/benchmark", DEMO / "benchmark-v1.md", author="agent")
        self.assertEqual(v1.path, self.root / "projects/demo/benchmark/v001")
        self.assertTrue((self.root / "projects/demo/project.json").exists())
        self.assertEqual(json.loads((self.root / "projects/demo/benchmark/report.json").read_text())["about"],
                         "Benchmark comparison — harness vs. paper trajectories")
        s.save_rows(cm.parse((DEMO / "comments-v1.csv").read_text()))
        reply = s.reply("c_demo1", "looking", author="agent")
        self.assertEqual(reply["version"], "1")
        v2 = s.publish("demo/benchmark", DEMO / "benchmark-v2.md", resolves=["c_demo1"], changes="explained")
        self.assertEqual(v2.number, 2)
        root = s.find_comment("c_demo1")
        self.assertEqual((root["status"], root["resolved_in"]), ("resolved", "2"))
        s.publish("demo/benchmark/dna", DEMO / "dna-primer.md")
        written = build(s)
        self.assertTrue((self.root / "index.html").exists())
        page = (self.root / "projects/demo/benchmark/v002/index.html").read_text()
        self.assertIn('data-state="changed"', page)
        self.assertIn('data-state="new"', page)
        self.assertIn("What changed in v2", page)
        self.assertIn("../dna/v001/index.html", page)
        self.assertIn('href="../v001/index.html"', page)
        self.assertIn("v002/index.html", (self.root / "projects/demo/benchmark/index.html").read_text())
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["projects"][0]["reports"][0]["children"][0]["id"], "demo/benchmark/dna")
        self.assertTrue(written)
        self.assertEqual(build(s), [], "rebuilding an unchanged store must not rewrite files")

    def test_a_change_in_the_same_second_is_kept(self):
        # Merging keeps the later `updated` and counts whole seconds: an agent that adds and resolves a thread at once
        # used to be told "resolved" while the store kept it open.
        s = self.store
        s.publish("p/r", DEMO / "dna-primer.md")
        with mock.patch("agentledger.store.now_iso", return_value="2026-01-01T00:00:00Z"):
            row = s.add_comment("p/r", "x")
            for status in ("resolved", "open", "wontfix"):
                s.set_status(row["id"], status)
                self.assertEqual(s.find_comment(row["id"])["status"], status)
            other = s.add_comment("p/r", "y")
            s.reply(other["id"], "done", status="resolved")
            self.assertEqual(s.find_comment(other["id"])["status"], "resolved")
            third = s.add_comment("p/r", "z")
            v2 = s.publish("p/r", DEMO / "dna-primer.md", resolves=[third["id"]])
            self.assertEqual(s.find_comment(third["id"])["resolved_in"], str(v2.number))

    def test_a_change_to_a_row_from_a_clock_ahead_is_kept(self):
        self.assertEqual(stamp_after("2999-12-31T23:59:59Z"), "3000-01-01T00:00:00Z")
        self.assertGreater(stamp_after("2020-01-01T00:00:00Z"), "2026")
        self.assertGreater(stamp_after(""), "2026")
        self.assertRegex(stamp_after("zz not a time"), r"^\d{4}-\d\d-\d\dT")

    def test_bad_ids_are_rejected(self):
        for bad in ("demo", "Demo/X", "demo/v001", "demo/assets", "../x/y"):
            with self.assertRaises(LedgerError, msg=bad):
                self.store.publish(bad, DEMO / "dna-primer.md")

    def test_assets_carry_forward(self):
        src = self.tmp / "src"
        (src / "img").mkdir(parents=True)
        (src / "a.md").write_text("# T\n\n![x](img/p.png)\n")
        (src / "img" / "p.png").write_bytes(b"png")
        self.store.publish("p/r", src)
        self.store.publish("p/r", DEMO / "dna-primer.md")
        self.assertTrue((self.root / "projects/p/r/v002/img/p.png").exists())


def page_data(page: str) -> dict:
    raw = re.search(r'id="al-data">(.*?)</script>', page, re.S).group(1)
    return json.loads(raw.replace("<\\/", "</").replace("<\\!--", "<!--"))


FAKE_TRAJ = """
import shutil, sys
from pathlib import Path
argv = sys.argv[1:]
assert argv[0] == "extract" and argv[1] == "-S", argv
store, path, out = Path(argv[2]), argv[3], Path(argv[4])
src = store / "files" / path
if not src.is_file():
    print("no such file in store: " + path, file=sys.stderr); sys.exit(2)
(out / path).parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(src, out / path)
"""


class FakeRelease:
    """A trace-store batch release on disk: batch.json, captures, TrajFS parts, checksums; served like GitHub."""

    def __init__(self, root: Path, tag: str, runs: dict):
        import hashlib, io as _io, tarfile as _tar
        self.repo, self.tag, self.assets, self.downloads = "o/trace-store", tag, {}, []
        sha = lambda b: hashlib.sha256(b).hexdigest()
        batch_runs = []
        for rid, (source, files) in runs.items():
            buf = _io.BytesIO()
            with _tar.open(fileobj=buf, mode="w") as tf:
                for name, data in [("trace.trajstore/MANIFEST.json", b"{}")] + [
                        (f"trace.trajstore/files/{p}", d.encode()) for p, d in files.items()]:
                    info = _tar.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, _io.BytesIO(data))
            blob = buf.getvalue()
            parts = {f"{rid}.trace.trajstore.tar.part{i:04d}": blob[i * 4096:(i + 1) * 4096]
                     for i in range((len(blob) + 4095) // 4096)}
            capture = {"schema": 1, "run_id": rid, "source": source, "fingerprint": "fp-" + rid, "trajfs_commit": "abc123",
                       "files": [{"path": p, "sha256": sha(d.encode()), "size": len(d.encode()), "mode": 420, "mtime_ns": 0}
                                 for p, d in files.items()]}
            cap = json.dumps(capture).encode()
            self.assets[f"{rid}.capture.json"] = cap
            self.assets.update(parts)
            batch_runs.append({"id": rid, "source": source, "files": len(files), "fingerprint": "fp-" + rid,
                               "capture_asset": f"{rid}.capture.json", "parts": sorted(parts),
                               "asset_hashes": {n: sha(b) for n, b in [(f"{rid}.capture.json", cap), *parts.items()]}})
        self.assets["batch.json"] = json.dumps({"schema": 1, "id": tag, "runs": batch_runs, "blocked": []}).encode()
        self.assets["checksums.json"] = json.dumps({n: sha(b) for n, b in self.assets.items()}).encode()
        self.ids = {n: i + 1 for i, n in enumerate(sorted(self.assets))}

    def github(self):
        release = self

        class FakeGitHub:
            def __init__(self, token=None):
                pass

            def release(self, repo, tag, release_id=None):
                if (repo, tag) != (release.repo, release.tag):
                    raise tracebatch.BatchError(f"GitHub answered 404 for {repo}")
                return {"id": 7, "html_url": f"https://github.com/{repo}/releases/tag/{tag}", "name": tag, "draft": False,
                        "assets": [{"id": release.ids[n], "name": n, "size": len(b)} for n, b in release.assets.items()]}

            def download(self, repo, asset, dest, expected=None):
                import hashlib
                data = release.assets[asset["name"]]
                release.downloads.append(asset["name"])
                if expected and hashlib.sha256(data).hexdigest() != expected:
                    raise tracebatch.BatchError(f"{asset['name']} failed its SHA256 check")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                return dest

        return FakeGitHub


from agentledger import tracebatch  # noqa: E402


class TraceBatchTests(unittest.TestCase):
    """Citations into a trace-store batch: the raw trace stays in its release until a reader fetches that run."""

    SESSION = "".join(f'{{"n": {i}, "text": "step {i}"}}\n' for i in range(1, 21))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {"AGENTLEDGER_TRACE_CACHE": str(self.tmp / "dl"), "HOME": str(self.tmp / "home")})
        self.env.start()
        self.store = Store(init_store(self.tmp / "store", name="T"))
        self.release = FakeRelease(self.tmp, "2026-11-11-exp-v1", {
            "exp-r1-aaa": ("/data/exp/peer/runs/r1", {"sessions/s1/session.v3.jsonl": self.SESSION, "logs/job.log": "ok r1\n",
                                                      "TASK.md": "the same task\n"}),
            "exp-r2-bbb": ("/data/exp/peer/runs/r2", {"sessions/s2/session.v3.jsonl": "x\n", "logs/job.log": "ok r2\n",
                                                      "TASK.md": "the same task\n"}),
        })
        self.gh = mock.patch.object(tracebatch, "GitHub", self.release.github())
        self.gh.start()
        self.traj = self.tmp / "traj"
        self.traj.write_text(f"#!{sys.executable}\n" + FAKE_TRAJ)
        self.traj.chmod(0o755)
        draft = self.tmp / "r.md"
        draft.write_text("# R\n\n## Results {#results}\n\nThe lead [saw step 3](trace:runs/r1/sessions/s1/session.v3.jsonl#L3), "
                         "[r2's job](trace:runs/r2/logs/job.log#L1), [either job](trace:logs/job.log#L1) and "
                         "[nothing](trace:runs/r1/missing.txt#L1).\n")
        self.v = self.store.publish("p/r", draft)

    def tearDown(self):
        self.gh.stop()
        self.env.stop()
        shutil.rmtree(self.tmp)

    def add(self):
        return run("--store", str(self.store.root), "trace", "batch", "add", "p/r", "o/trace-store@2026-11-11-exp-v1")

    def page_refs(self):
        page = (self.store.report("p/r").latest.path / "index.html").read_text()
        return {e["ref"]: e for e in page_data(page)["traces"]["refs"].values()}, page

    def test_batch_citations_resolve_without_the_raw_trace(self):
        code, out = self.add()
        self.assertEqual(code, 0, out)
        self.assertIn("2 runs, 6 files listed", out)
        self.assertEqual(self.release.downloads.count("exp-r1-aaa.trace.trajstore.tar.part0000"), 0)   # no raw trace
        refs, page = self.page_refs()
        e = refs["trace:runs/r1/sessions/s1/session.v3.jsonl#L3"]
        self.assertEqual((e["kind"], e["batch"]["run"], e["name"]), ("batch", "exp-r1-aaa", "sessions/s1/session.v3.jsonl"))
        self.assertNotIn("lines", e)                                   # the trace's text never goes into the page
        self.assertIn("agentledger trace get p/r 'trace:runs/r1/sessions/s1/session.v3.jsonl#L3'", e["fetch"])
        self.assertEqual(refs["trace:runs/r2/logs/job.log#L1"]["batch"]["run"], "exp-r2-bbb")
        self.assertIn("more than one run", refs["trace:logs/job.log#L1"]["error"])   # different bytes: say which
        from agentledger import tracebatch as tb
        self.store.invalidate()
        report = self.store.report("p/r")
        same = tb.resolve(report, report.latest, "TASK.md")                          # the same bytes in both runs
        cost = lambda r: (sum(p["size"] for p in r["parts"]), r["id"])
        self.assertEqual(same.run["id"], min(same.batch["runs"], key=cost)["id"])    # the cheapest download
        self.assertIn("trace-store batches", refs["trace:runs/r1/missing.txt#L1"]["error"])
        self.assertIn("Trace-store batches", page)
        self.assertNotIn("step 20", page)                              # a line of the trace the report does not quote

    def test_trace_get_fetches_one_run_and_checks_it(self):
        self.add()
        code, out, err = run_err("--store", str(self.store.root), "trace", "get", "p/r",
                                 "trace:runs/r1/sessions/s1/session.v3.jsonl#L3", "-C", "1", "--traj", str(self.traj))
        self.assertEqual(code, 0, err)
        self.assertIn('>3 │ {"n": 3, "text": "step 3"}', out)
        self.assertIn("verified: SHA256 and size match", err)
        self.assertNotIn("exp-r2-bbb.trace.trajstore.tar.part0000", self.release.downloads)       # only that run
        cached = self.store.root / ".cache/trace-store/2026-11-11-exp-v1/exp-r1-aaa/sessions/s1/session.v3.jsonl"
        self.assertEqual(cached.read_text(), self.SESSION)
        self.assertTrue(cached.with_name(cached.name + ".receipt.json").is_file())
        before = len(self.release.downloads)
        run("--store", str(self.store.root), "trace", "get", "p/r", "trace:runs/r1/sessions/s1/session.v3.jsonl#L4",
            "--traj", str(self.traj))
        self.assertEqual(len(self.release.downloads), before)                                      # already verified
        code, out = run("--store", str(self.store.root), "trace", "show", "p/r", "trace:runs/r1/sessions/s1/session.v3.jsonl#L5")
        self.assertIn('>5 │', out)

    def test_bytes_that_do_not_match_are_refused(self):
        self.add()
        part = "exp-r1-aaa.trace.trajstore.tar.part0000"
        self.release.assets[part] = self.release.assets[part][:-1] + b"X"
        code, out, err = run_err("--store", str(self.store.root), "trace", "get", "p/r",
                                 "trace:runs/r1/sessions/s1/session.v3.jsonl#L3", "--traj", str(self.traj))
        self.assertNotEqual(code, 0)
        self.assertIn("SHA256", err)
        raw = self.tmp / "raw"
        (raw / "sessions/s1").mkdir(parents=True)
        (raw / "sessions/s1/session.v3.jsonl").write_text(self.SESSION + "tampered\n")
        code, out, err = run_err("--store", str(self.store.root), "trace", "get", "p/r",
                                 "trace:runs/r1/sessions/s1/session.v3.jsonl#L3", "--raw-root", str(raw))
        self.assertNotEqual(code, 0)
        self.assertIn("does not match the SHA256", err)
        (raw / "sessions/s1/session.v3.jsonl").write_text(self.SESSION)
        code, out, err = run_err("--store", str(self.store.root), "trace", "get", "p/r",
                                 "trace:runs/r1/sessions/s1/session.v3.jsonl#L3", "--raw-root", str(raw))
        self.assertEqual(code, 0, err)

    def test_without_traj_it_says_what_is_needed(self):
        self.add()
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp / "empty"), "AGENTLEDGER_TRAJ": ""}):
            code, out, err = run_err("--store", str(self.store.root), "trace", "get", "p/r",
                                     "trace:runs/r1/sessions/s1/session.v3.jsonl#L3")
        self.assertNotEqual(code, 0)
        self.assertIn("needs `traj`", err)
        self.assertIn("abc123", err)                                   # the TrajFS commit the batch was packed with

    def test_ask_is_told_where_the_lines_are(self):
        from agentledger.ask import build_prompt
        self.add()
        self.store.invalidate()                                        # Ask reloads the store before each question
        row = self.store.add_comment("p/r", "really?", module="results", quote="saw step 3", author="dan")
        prompt, _ = build_prompt(self.store, row["id"])
        self.assertIn("not fetched on this machine", prompt)
        self.assertIn("agentledger trace get p/r 'trace:runs/r1/sessions/s1/session.v3.jsonl#L3'", prompt)
        run("--store", str(self.store.root), "trace", "get", "p/r", "trace:runs/r1/sessions/s1/session.v3.jsonl#L3",
            "--traj", str(self.traj))
        prompt, _ = build_prompt(self.store, row["id"])
        self.assertIn(".cache/trace-store/2026-11-11-exp-v1/exp-r1-aaa/sessions/s1/session.v3.jsonl, line 3", prompt)

    def test_publish_records_the_batch(self):
        fake_claude_session(self.tmp / "claude", self.tmp)
        draft = self.tmp / "v2.md"
        draft.write_text("# R\n\n## Results {#results}\n\n[log](trace:runs/r2/logs/job.log#L1)\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}):
            code, out, err = run_err("--store", str(self.store.root), "publish", "p/r", str(draft), "--link-session", SID,
                                     "--trace-batch", "https://github.com/o/trace-store/releases/tag/2026-11-11-exp-v1")
        self.assertEqual(code, 0, err)
        self.assertIn("trace batch: o/trace-store@2026-11-11-exp-v1", out)
        self.assertNotIn("citation", err)
        code, out = run("--store", str(self.store.root), "trace", "batch", "list", "p/r")
        self.assertIn("v2  o/trace-store@2026-11-11-exp-v1  2 run(s)", out)

    def test_a_shared_report_keeps_its_batches_but_no_raw_trace(self):
        """The reader of a bundle gets the batch's file lists, fetches the run with their own access, and checks it."""
        from agentledger import share
        self.add()
        run("--store", str(self.store.root), "trace", "get", "p/r", "trace:runs/r1/sessions/s1/session.v3.jsonl#L3",
            "--traj", str(self.traj))                                   # the author's own fetched copy must not travel
        bundle = self.tmp / "r.agentledger.zip"
        share.pack(self.store, "p/r", bundle)
        with zipfile.ZipFile(bundle) as z:
            names = z.namelist()
            self.assertIn("projects/p/r/v001/trace-batches/2026-11-11-exp-v1.json", names)
            self.assertFalse([n for n in names if ".cache" in n or ".part" in n])
            index = json.loads(z.read("projects/p/r/v001/trace-batches/2026-11-11-exp-v1.json"))
        mine = json.loads((self.store.root / "projects/p/r/v001/trace-batches/2026-11-11-exp-v1.json").read_text())
        self.assertEqual(index["runs"], mine["runs"])                   # file lists and SHA256s arrive unchanged
        reader, _ = share.unpack(bundle, self.tmp / "reader")
        code, out, err = run_err("--store", str(reader.root), "trace", "get", "p/r",
                                 "trace:runs/r1/sessions/s1/session.v3.jsonl#L3", "-C", "0", "--traj", str(self.traj))
        self.assertEqual(code, 0, err)
        self.assertIn('>3 │ {"n": 3, "text": "step 3"}', out)

    def test_shared_viewers_never_get_the_cache(self):
        self.add()
        run("--store", str(self.store.root), "trace", "get", "p/r", "trace:runs/r1/sessions/s1/session.v3.jsonl#L3",
            "--traj", str(self.traj))
        httpd = serve(self.store, port=0, quiet=True, share=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]
        url = f"http://127.0.0.1:{port}/.cache/trace-store/2026-11-11-exp-v1/exp-r1-aaa/sessions/s1/session.v3.jsonl"
        try:
            with urllib.request.urlopen(urllib.request.Request(url)) as r:
                self.assertEqual(r.read().decode(), self.SESSION)           # this machine
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(urllib.request.Request(url, headers={"Host": "192.168.7.7"}))
            self.assertEqual(caught.exception.code, 403)                    # a teammate on the LAN
        finally:
            httpd.shutdown()
            httpd.server_close()


class TraceCitationTests(unittest.TestCase):
    """A claim points at the trace lines behind it: [4721 us](trace:run.log#L51)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(init_store(self.tmp / "store", name="T"))
        self.log = self.tmp / "run.log"
        self.log.write_text("".join(f"line {i}: step {i}\n" for i in range(1, 51)) + "result: 4721 us\n")
        logs = self.tmp / "logs"
        logs.mkdir()
        (logs / "gpu.txt").write_text("gpu 0 idle\ngpu 1 busy\n")
        self.draft = self.tmp / "r.md"
        self.draft.write_text("# R\n\n## Results {#results}\n\nIt took [4721 us](trace:run.log#L51) after "
                              "[warm-up](trace:run.log#L3-L5) on [a busy gpu](trace:gpu.txt#L2); "
                              "[too far](trace:run.log#L900) and [missing](trace:nope.txt#L1).\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def publish(self, draft=None, **kw):
        return self.store.publish("p/r", draft or self.draft, **kw)

    def test_citations_become_links_to_excerpts(self):
        v = self.publish(traces=[self.log, self.tmp / "logs"])
        build(self.store)
        page = (v.path / "index.html").read_text()
        self.assertIn('data-tref="tr1">4721 us</a>', page)
        self.assertNotIn('href="trace:', page)
        refs = page_data(page)["traces"]["refs"]
        by_ref = {e["ref"]: e for e in refs.values()}
        self.assertIn([51, "result: 4721 us"], by_ref["trace:run.log#L51"]["lines"])
        self.assertEqual(by_ref["trace:run.log#L3-L5"]["lines"][0], [1, "line 1: step 1"])          # 3 lines of context
        self.assertEqual(by_ref["trace:gpu.txt#L2"]["name"], "logs/gpu.txt")                         # found by file name
        self.assertIn("51 lines", by_ref["trace:run.log#L900"]["error"])
        self.assertIn("no trace named nope.txt", by_ref["trace:nope.txt#L1"]["error"])
        self.assertIn('data-tref-error="1">too far</a>', page)
        files = {f["name"]: f for f in page_data(page)["traces"]["files"]}
        self.assertEqual(files["run.log"]["cited"], 2)             # the out-of-range one is not counted
        self.assertIn("trace:run.log</code>", page)                                                 # footer: cite it as
        from agentledger import tracerefs
        self.assertEqual(len(tracerefs.check(self.store, v.report, v)), 2)

    def test_errors_keep_their_lines_and_do_not_count_as_citations(self):
        v = self.publish(traces=[self.log])
        build(self.store)
        page = (v.path / "index.html").read_text()
        refs = {e["ref"]: e for e in page_data(page)["traces"]["refs"].values()}
        bad = refs["trace:run.log#L900"]
        self.assertEqual((bad["start"], bad["end"]), (900, 900))              # the panel title says line 900, not "whole file"
        self.assertEqual(refs["trace:nope.txt#L1"]["start"], 1)
        files = {f["name"]: f for f in page_data(page)["traces"]["files"]}
        self.assertEqual(files["run.log"]["cited"], 2)                          # the L900 one is not a citation of run.log
        self.assertIn("cited 2×", page)

    def test_shared_without_traces_says_so_instead_of_blaming_the_citation(self):
        from agentledger import share
        v = self.publish(traces=[self.log])
        bundle = self.tmp / "lean.agentledger.zip"
        share.pack(self.store, "p/r", bundle, traces=False)
        reader, _ = share.unpack(bundle, self.tmp / "reader")
        page = (reader.report("p/r").latest.path / "index.html").read_text()
        refs = {e["ref"]: e for e in page_data(page)["traces"]["refs"].values()}
        e = refs["trace:run.log#L51"]
        self.assertTrue(e["omitted"])
        self.assertIn("does not include the traces", e["error"])
        self.assertIn('data-tref-omitted="1"', page)
        self.assertNotIn("no trace named run.log", page)
        from agentledger import tracerefs
        self.assertEqual(tracerefs.check(reader, reader.report("p/r"), reader.report("p/r").latest), [])

    def test_later_versions_and_named_versions(self):
        self.publish(traces=[self.log])
        v2 = self.tmp / "v2.md"
        v2.write_text("# R\n\n## Results {#results}\n\n[Still](trace:run.log#L51) and [pinned](trace:v1/run.log#L2).\n")
        v = self.publish(v2)                                                                      # no traces of its own
        build(self.store)
        refs = {e["ref"]: e for e in page_data((v.path / "index.html").read_text())["traces"]["refs"].values()}
        self.assertEqual(refs["trace:run.log#L51"]["version"], 1)
        self.assertEqual(refs["trace:v1/run.log#L2"]["version"], 1)
        self.assertNotIn("error", refs["trace:run.log#L51"])

    def test_only_links_keep_the_trace_scheme(self):
        out = sanitize('<a href="trace:run.log#L2">x</a><img src="trace:run.log"><a href="javascript:alert(1)">y</a>')
        self.assertIn('href="trace:run.log#L2"', out)
        self.assertNotIn('src="trace:', out)
        self.assertNotIn("javascript", out)

    def test_publish_and_check_warn_about_citations_that_do_not_resolve(self):
        fake_claude_session(self.tmp / "claude", self.tmp)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude")}):
            code, out, err = run_err("--store", str(self.store.root), "publish", "p/r", str(self.draft),
                                     "--trace", str(self.log), "--link-session", SID)
        self.assertEqual(code, 0, err)
        self.assertIn("citation trace:run.log#L900", err)
        self.assertIn("cite as trace:run.log#L<first>-L<last>", out)
        code, out = run("--store", str(self.store.root), "check")
        self.assertIn("trace citation trace:nope.txt#L1", out)

    def test_trace_show(self):
        self.publish(traces=[self.log])
        code, out = run("--store", str(self.store.root), "trace", "show", "p/r", "trace:run.log#L3-L4", "-C", "1")
        self.assertEqual(code, 0, out)
        self.assertIn(">3 │ line 3: step 3", out)
        self.assertIn(" 5 │ line 5: step 5", out)
        code, out = run("--store", str(self.store.root), "trace", "show", "p/r")
        self.assertIn("trace:run.log  v1", out)
        code, out, err = run_err("--store", str(self.store.root), "trace", "show", "p/r", "trace:other.log#L1")
        self.assertNotEqual(code, 0)
        self.assertIn("it has: run.log", err)

    def test_ask_sees_what_the_module_cites_and_what_the_reviewer_points_at(self):
        from agentledger.ask import build_prompt
        self.publish(traces=[self.log])
        row = self.store.add_comment("p/r", "compare with trace:run.log#L3-L5.", module="results", quote="It took 4721 us", author="dan")
        prompt, _ = build_prompt(self.store, row["id"])
        self.assertIn('- "4721 us" → trace:run.log#L51 = ', prompt)
        self.assertIn(".cache/projects/p/r/v001/traces/run.log, line 51 (v1)", prompt)
        self.assertIn("the trace has 51 lines", prompt)                        # the citation past the end says so
        self.assertIn("Trace lines the reviewer points at:\n- trace:run.log#L3-L5 = ", prompt)
        self.assertIn("cite it as trace:run.log", prompt)

    def test_text_references(self):
        from agentledger import tracerefs
        refs = tracerefs.find("see trace:run.log#L12-L14, and trace:v2/logs/a.txt. Also trace:x.log#L3")
        self.assertEqual([r.text() for r in refs], ["trace:run.log#L12-L14", "trace:v2/logs/a.txt", "trace:x.log#L3"])
        self.assertIsNone(tracerefs.parse("trace:../etc/passwd#L1"))
        self.assertIsNone(tracerefs.parse("trace:a.log#L5-L2"))

    def test_shared_transcript_keeps_its_line_numbers(self):
        """A raw transcript is trimmed when shared, but a citation's line still points at the same record."""
        from agentledger import share
        raw = self.tmp / "session.jsonl"
        rows = [{"type": "session-owner", "accountUuid": "acct-1", "sessionId": SID},
                {"type": "user", "isMeta": True, "sessionId": SID, "message": {"role": "user", "content": "MEMORY"}},
                {"type": "assistant", "sessionId": SID, "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "measured 4721 us on run 7"}]}}]
        raw.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        draft = self.tmp / "s.md"
        draft.write_text("# S\n\n## Results {#results}\n\n[4721 us](trace:session.jsonl#L3)\n")
        self.publish(draft, traces=[raw])
        bundle = self.tmp / "s.agentledger.zip"
        share.pack(self.store, "p/r", bundle)
        reader, _ = share.unpack(bundle, self.tmp / "reader")
        page = (reader.root / "projects/p/r/v001/index.html").read_text()
        entry = next(iter(page_data(page)["traces"]["refs"].values()))
        hit = [t for n, t in entry["lines"] if n == 3][0]
        self.assertIn("measured 4721 us on run 7", hit)
        self.assertNotIn("acct-1", json.dumps(entry))
        self.assertNotIn("MEMORY", json.dumps(entry))


class HtmlReportTests(unittest.TestCase):
    """HTML reports keep their own CSS and title; the viewer's reading typography is for Markdown only."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(init_store(self.tmp / "store", name="H"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def page(self, rid, source):
        build(self.store)
        v = self.store.report(rid).latest
        return (v.path / "index.html").read_text(encoding="utf-8")

    def test_html_keeps_its_head_css_title_and_width(self):
        src = self.tmp / "r.html"
        src.write_text("""<!doctype html><html><head><title>Pipeline</title>
<meta name="agentledger:width" content="1100">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Noto+Sans+SC">
<style>.al-module .node{flex:1 1 150px}</style></head>
<body><header><div class="eyebrow">task x</div><h1>Pipeline</h1><p>Lede.</p></header>
<h2 id="overview">Overview</h2><div class="node">a</div>
<h2 id="carve">Carve</h2><p>b</p></body></html>""", encoding="utf-8")
        self.store.publish("p/html", src, summary="One line.", allow_scripts=True)
        page = self.page("p/html", src)
        self.assertIn(".al-module .node{flex:1 1 150px}", page)              # <head> CSS survives
        self.assertIn("fonts.googleapis.com", page)
        self.assertIn('<article class="al-article al-html" id="al-article" style="--al-html-width:1100px">', page)
        self.assertNotIn('class="al-title"', page)                           # its own <h1> stands alone
        self.assertNotIn('class="al-summary"', page)
        self.assertIn("<h1>Pipeline</h1>", page)
        self.assertEqual([m.id for m in render_version(self.store.report("p/html").latest).modules],
                         ["intro", "overview", "carve"])

    def test_a_bare_leading_h1_is_still_the_page_title(self):
        src = self.tmp / "s.html"
        src.write_text("<style>.x{color:red}</style><h1>Short</h1><h2>One</h2><p>a</p>", encoding="utf-8")
        self.store.publish("p/short", src, allow_scripts=True)
        page = self.page("p/short", src)
        self.assertIn('<h1 class="al-title">Short</h1>', page)
        self.assertNotIn("<h1>Short</h1>", page)
        self.assertIn('class="al-article al-html"', page)
        self.assertIn(".x{color:red}", page)

    def test_markdown_keeps_the_reading_typography(self):
        self.store.publish("p/md", DEMO / "dna-primer.md")
        page = self.page("p/md", None)
        self.assertIn('<article class="al-article" id="al-article">', page)
        self.assertIn('class="al-title"', page)
        css = (Path(__file__).resolve().parent.parent / "agentledger/assets/viewer.css").read_text()
        self.assertIn(".al-article:not(.al-html) code {", css)                # the code chips stay Markdown-only


class TraceLinkTests(unittest.TestCase):
    """publish links the session that wrote a report (required) and shares only what --trace says: a reviewed,
    redacted copy of that session (auto), or files as they are."""

    SECRET = "s3cr3t-value-from-dotenv-XYZ"
    ENV_SECRET = "envtoken-0123456789abcdef"
    ANTHROPIC = "sk-ant-api03-" + "A" * 40
    GITHUB = "ghp_" + "b" * 36

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.claude = self.tmp / "claude"
        self.pi = self.tmp / "pi"
        self.ag = self.tmp / "antigravity"
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / ".env").write_text(f"MY_API_KEY={self.SECRET}\nDEBUG=1\n")
        self.store = Store(init_store(self.tmp / "store", name="T"))
        self.draft = self.tmp / "r.md"
        self.draft.write_text("# R\n\n## One {#one}\n\nx\n")
        self.env = mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.tmp / "codex"),
            "PI_CODING_AGENT_DIR": str(self.pi), "ANTIGRAVITY_HOME": str(self.ag),
            "DEMO_TOKEN": self.ENV_SECRET,
        })
        self.env.start()
        for k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "PI_SESSION_FILE", "PI_SESSION_ID",
                  "PI_CODING_AGENT_SESSION_DIR", "ANTIGRAVITY_CONVERSATION_ID", "GEMINI_CLI_HOME"):
            os.environ.pop(k, None)
        self.cwd = os.getcwd()
        os.chdir(self.work)

    def tearDown(self):
        os.chdir(self.cwd)
        self.env.stop()
        shutil.rmtree(self.tmp)

    def publish(self, *extra):
        return run_err("--store", str(self.store.root), "publish", "p/r", str(self.draft), *extra)

    def trace(self, *argv):
        return run_err("--store", str(self.store.root), "trace", *argv)

    def session_lines(self):
        return [
            {"type": "session-owner", "accountUuid": "acct-123", "organizationUuid": "org-456", "sessionId": SID},
            {"type": "api-request-blob", "message": {"content": [{"type": "text", "text": "SYSTEM PROMPT TEXT"}]}},
            {"type": "attachment", "attachment": {"type": "file", "content": f"MY_API_KEY={self.SECRET}"}},
            {"type": "user", "isMeta": True, "message": {"role": "user", "content": "MEMORY INDEX TEXT"}},
            {"type": "user", "sessionId": SID, "message": {"role": "user", "content": [
                {"type": "text", "text": "please check <system-reminder>REMINDER TEXT</system-reminder> the logs"}]}},
            {"type": "assistant", "sessionId": SID, "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "PRIVATE REASONING"},
                {"type": "text", "text": "Reading the config."},
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": f"curl -H 'Authorization: Bearer {self.ENV_SECRET}'"}}]}},
            {"type": "user", "sessionId": SID, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": f"key={self.SECRET} anthropic={self.ANTHROPIC} gh={self.GITHUB} tokens: 123456789012"}]}},
        ]

    # ---------------------------------------------------------------- linking
    def test_publish_requires_a_linked_session(self):
        with self.assertRaises(SystemExit):
            self.publish()

    def test_auto_takes_the_session_the_agent_names(self):
        fake_claude_session(self.claude, self.work, sid=SID, age=600)
        fake_claude_session(self.claude, self.work, sid="bbbbbbbb-1111-2222-3333-444444444444")   # newer
        os.environ["CLAUDE_CODE_SESSION_ID"] = SID
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 0, err)
        self.assertIn("CLAUDE_CODE_SESSION_ID", err)
        meta = self.store.report("p/r").latest.meta
        self.assertEqual(meta["session"], {"agent": "claude", "id": SID})
        self.assertNotIn("traces", meta)                                    # linked, not shared

    def test_auto_without_an_id_takes_the_newest_author_session(self):
        fake_claude_session(self.claude, self.work, sid=SID, age=600)
        fake_claude_session(self.claude, self.work, sid="cccccccc-1111-2222-3333-444444444444",
                            entrypoint="agentledger-ask")
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.store.report("p/r").latest.meta["session"]["id"], SID)   # Ask's own session left out
        self.assertIn("most recently active", err)

    def test_auto_takes_the_codex_thread_id(self):
        tid = "01a1c2af-bf61-7ec3-94ba-b54013298128"
        d = self.tmp / "codex" / "sessions" / "2026" / "11" / "09"
        d.mkdir(parents=True)
        (d / f"rollout-2026-11-09T23-41-00-{tid}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.work)}}) + "\n")
        os.environ["CODEX_THREAD_ID"] = tid
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.store.report("p/r").latest.meta["session"], {"agent": "codex", "id": tid})

    def test_auto_links_pi_and_antigravity_sessions(self):
        pi_sid = "11111111-aaaa-bbbb-cccc-222222222222"
        pi_ask = "33333333-aaaa-bbbb-cccc-444444444444"
        pi_file = fake_pi_session(self.pi, self.work, sid=pi_sid, age=120)
        fake_pi_session(self.pi, self.work, sid=pi_ask, name="AgentLedger: p/r v1")   # Ask's own fork: skipped
        # 1. mtime fallback picks the author Pi session and skips Ask's own fork
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.store.report("p/r").latest.meta["session"], {"agent": "pi", "id": pi_sid})
        # 2. PI_SESSION_ID and PI_SESSION_FILE env vars, plus direct ID / path
        with mock.patch.dict(os.environ, {"PI_SESSION_ID": pi_sid}):
            code, out, err = self.publish("--link-session", "auto")
            self.assertEqual(code, 0, err)
            self.assertIn("PI_SESSION_ID", err)
        with mock.patch.dict(os.environ, {"PI_SESSION_FILE": str(pi_file)}):
            code, out, err = self.publish("--link-session", "auto")
            self.assertEqual(code, 0, err)
            self.assertIn("PI_SESSION_FILE", err)
        self.assertEqual(self.publish("--link-session", pi_sid)[0], 0)
        self.assertEqual(self.publish("--link-session", str(pi_file))[0], 0)
        shutil.rmtree(self.pi)

        # 3. Antigravity: nested remote conversation ID under jetski/brain + transcript_full.jsonl preference
        ag_cid = "v1/default/jetski_remote_agents_3p/55555555-6666-7777-8888-999999999999"
        ag_ask = "66666666-7777-8888-9999-000000000000"
        ag_full = fake_antigravity_session(
            self.ag, self.work, cid=ag_cid, brain_sub="jetski/brain", age=60,
            full_lines=[{"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                         "content": f"Full line with {self.SECRET}"}],
        )
        fake_antigravity_session(
            self.ag, self.work, cid=ag_ask,
            user_text="A reviewer is asking about a passage in a report an agent wrote. Answer from evidence.\n"
                      "Reply to the last message of the conversation, as the agent that wrote the report.",
        )
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 0, err)
        self.store.invalidate()
        self.assertEqual(self.store.report("p/r").latest.meta["session"], {"agent": "antigravity", "id": ag_cid})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ag_cid}):
            code, out, err = self.publish("--link-session", "auto")
            self.assertEqual(code, 0, err)
            self.assertIn("ANTIGRAVITY_CONVERSATION_ID", err)
        self.assertEqual(self.publish("--link-session", ag_cid)[0], 0)
        self.assertEqual(self.publish("--link-session", str(ag_full.parent / "transcript.jsonl"))[0], 0)
        # trace prepare upgrades transcript.jsonl to transcript_full.jsonl and uses the leaf id as filename
        code, out, err = self.trace("prepare", "p/r", "--link-session", str(ag_full.parent / "transcript.jsonl"))
        self.assertEqual(code, 0, err)
        state = load_trace_state(self.store.root, "p/r")
        self.assertTrue(state["path"].endswith("/session-antigravity-55555555.jsonl"), state["path"])
        prepared_text = Path(state["path"]).read_text()
        self.assertIn("Full line with [REDACTED:MY_API_KEY]", prepared_text)
        self.assertNotIn(self.SECRET, prepared_text)

    def test_link_by_path_or_id_and_the_errors(self):
        t = fake_claude_session(self.claude, self.work)
        self.assertEqual(self.publish("--link-session", SID)[0], 0)
        self.assertEqual(self.publish("--link-session", str(t))[0], 0)
        copy = self.tmp / "copy.jsonl"
        shutil.copy(t, copy)
        foreign = self.tmp / "foreign.jsonl"
        foreign.write_text('{"hello": "world"}\n')
        for bad in (str(copy), str(foreign), "dddddddd-1111-2222-3333-444444444444"):
            self.assertEqual(self.publish("--link-session", bad)[0], 2, bad)
        shutil.rmtree(self.claude)
        code, out, err = self.publish("--link-session", "auto")
        self.assertEqual(code, 2)
        self.assertIn("found no Claude Code, Codex, Pi or Antigravity session", err)

    # ---------------------------------------------------------------- the shared copy
    def test_prepare_keeps_the_conversation_and_redacts(self):
        fake_claude_session(self.claude, self.work, lines=self.session_lines())
        code, out, err = self.trace("prepare", "p/r", "--link-session", SID)
        self.assertEqual(code, 0, err)
        state = load_trace_state(self.store.root, "p/r")
        text = Path(state["path"]).read_text()
        for gone in (self.SECRET, self.ENV_SECRET, self.ANTHROPIC, self.GITHUB, "acct-123", "org-456", "SYSTEM PROMPT",
                     "MEMORY INDEX", "REMINDER TEXT", "PRIVATE REASONING"):
            self.assertNotIn(gone, text, gone)
        for kept in ("please check", "the logs", "Reading the config.", '"name": "Bash"', "[REDACTED:MY_API_KEY]",
                     "[REDACTED:DEMO_TOKEN]", "[REDACTED:anthropic-key]", "[REDACTED:github-token]",
                     "tokens: 123456789012"):
            self.assertIn(kept, text, kept)
        self.assertIn("known secret MY_API_KEY", state["findings"])
        self.assertIn("dropped assistant thinking blocks", out)

    def test_trace_auto_shares_only_an_approved_copy(self):
        fake_claude_session(self.claude, self.work, lines=self.session_lines())
        code, out, err = self.publish("--link-session", SID, "--trace", "auto")
        self.assertEqual(code, 2)
        self.assertIn("reviewed copy", err)                                 # nothing prepared
        self.trace("prepare", "p/r", "--link-session", SID)
        code, out, err = self.publish("--link-session", SID, "--trace", "auto")
        self.assertEqual(code, 2)
        self.assertIn("not been reviewed and approved", err)
        self.assertEqual(self.trace("approve", "p/r")[0], 0)
        path = Path(load_trace_state(self.store.root, "p/r")["path"])
        with path.open("a") as fh:                                          # edited after approval
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "late edit"}}) + "\n")
        code, out, err = self.publish("--link-session", SID, "--trace", "auto")
        self.assertEqual(code, 2)
        self.assertIn("changed after it was approved", err)
        self.assertEqual(self.trace("approve", "p/r")[0], 0)
        other = fake_claude_session(self.claude, self.work, sid="eeeeeeee-1111-2222-3333-444444444444")
        code, out, err = self.publish("--link-session", str(other), "--trace", "auto")
        self.assertEqual(code, 2)
        self.assertIn("prepare it again for the linked session", err)
        code, out, err = self.publish("--link-session", SID, "--trace", "auto")
        self.assertEqual(code, 0, err)
        v = self.store.report("p/r").latest
        shared = gzip.open(v.path / v.meta["traces"][0]["path"], "rt").read()
        self.assertIn("late edit", shared)
        self.assertNotIn(self.SECRET, shared)
        self.assertEqual(v.meta["session"]["id"], SID)
        self.assertFalse(prepared_dir(self.store.root, "p/r").exists())    # used up: the next version prepares its own

    def test_approve_refuses_a_copy_with_secrets_left(self):
        fake_claude_session(self.claude, self.work, lines=self.session_lines())
        self.trace("prepare", "p/r", "--link-session", SID)
        path = Path(load_trace_state(self.store.root, "p/r")["path"])
        with path.open("a") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": f"oops {self.SECRET}"}}) + "\n")
        code, out, err = self.trace("approve", "p/r")
        self.assertEqual(code, 2)
        self.assertIn("known secret MY_API_KEY", err)

    def test_trace_path_is_shared_as_it_is_with_a_warning(self):
        fake_claude_session(self.claude, self.work)
        log = self.tmp / "run.log"
        log.write_text(f"token={self.ENV_SECRET}\n")
        code, out, err = self.publish("--link-session", SID, "--trace", str(log))
        self.assertEqual(code, 0, err)
        self.assertIn("attached as it is", err)
        v = self.store.report("p/r").latest
        self.assertIn(self.ENV_SECRET, gzip.open(v.path / v.meta["traces"][0]["path"], "rt").read())
        self.assertEqual(run_err("trace", "check", str(log))[0], 1)
        clean = self.tmp / "clean.log"
        clean.write_text("all good\n")
        self.assertEqual(run_err("trace", "check", str(clean))[0], 0)

    def test_redaction_rules_catch_secrets_not_code_or_settings(self):
        from agentledger.redact import Scrubber, known_secrets
        env = self.tmp / "deploy"
        env.mkdir()
        (env / ".env").write_text("BIND_HOST=127.0.0.1\nTZ=Asia/Shanghai\nRUN_MODE=standard\n"
                                  "IMAGE=ghcr.io/acme/app:latest\nDB_PASSWORD=hunter2hunter2\n"
                                  "SESSION_SALT=Zq8vR2kLp9Xw4Tn7Bm3Yc6Hd\n")
        secrets = known_secrets([self.tmp], environ={"HOME": "/home/x", "SSH_AUTH_SOCK": "/run/user/1/ssh",
                                                     "GH_TOKEN": "ghs_" + "c" * 36})
        self.assertEqual(set(secrets.values()), {"DB_PASSWORD", "SESSION_SALT", "GH_TOKEN", "MY_API_KEY"})  # no settings
        scrub = Scrubber(secrets)
        cases = {
            "secrets = known_secrets(roots)": "secrets = known_secrets(roots)",               # code, not a secret
            "data, total_num_tokens = combined_1f1b_schedule_for_x2(": "data, total_num_tokens = combined_1f1b_schedule_for_x2(",
            '"input_tokens": 123456789012': '"input_tokens": 123456789012',                 # a count
            "listen 127.0.0.1 in Asia/Shanghai": "listen 127.0.0.1 in Asia/Shanghai",       # plain settings
            "db hunter2hunter2": "db [REDACTED:DB_PASSWORD]",
            "api_key=abc123def456ghi789": "api_key=[REDACTED:assigned-secret]",
            "postgres://app:pa55word@db:5432/x": "postgres://[REDACTED:url-credentials]@db:5432/x",
            '{"accountUuid":"dba7e5e2-1936-4b70-be2d-97a00e9bb7f8"}': '{"accountUuid":"[REDACTED:account-id]"}',
            "creator_account_id: 01a1c2af-bf61-7ec3-94ba-b54013298128": "creator_account_id: [REDACTED:account-id]",
        }
        for given, want in cases.items():
            self.assertEqual(scrub(given), want, given)
        once = scrub("postgres://app:pa55word@db/x")
        self.assertEqual(scrub(once), once)                                                   # idempotent
        scrub("mail ada@example.org")
        self.assertEqual(scrub.hints["e-mail addresses"], 1)                                # flagged, not redacted
        scrub('"code": "import pytest\\n@pytest.fixture\\ndef gpu():"')                         # a decorator, escaped
        self.assertEqual(scrub.hints["e-mail addresses"], 1)

    def test_codex_sessions_keep_the_conversation_only(self):
        from agentledger.redact import sanitize_session
        src, dest = self.tmp / "rollout.jsonl", self.tmp / "out.jsonl"
        rows = [
            {"type": "session_meta", "payload": {"id": "t1", "cwd": "/w", "base_instructions": "BASE PROMPT",
                                                  "creator_account_id": "acct-9", "creator_user_id": "user-9"}},
            {"type": "turn_context", "payload": {"cwd": "/w", "sandbox_policy": {}}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                   "content": [{"type": "input_text", "text": "DEVELOPER TEXT"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context><cwd>/w</cwd></environment_context>"},
                {"type": "input_text", "text": "count the lines"}]}},
            {"type": "response_item", "payload": {"type": "reasoning", "summary": [{"text": "PRIVATE REASONING"}]}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c1",
                                                   "arguments": json.dumps({"cmd": f"echo {self.ANTHROPIC}"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "403"}},
            {"type": "event_msg", "payload": {"type": "token_count"}},
        ]
        src.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        counts = sanitize_session(src, dest, "codex", {})
        text = dest.read_text()
        for gone in ("BASE PROMPT", "acct-9", "user-9", "DEVELOPER TEXT", "environment_context", "PRIVATE REASONING",
                     self.ANTHROPIC, "token_count", "sandbox_policy"):
            self.assertNotIn(gone, text, gone)
        for kept in ("count the lines", '"call_id": "c1"', "403", "[REDACTED:anthropic-key]", '"cwd": "/w"'):
            self.assertIn(kept, text, kept)
        self.assertEqual(counts["kept records"], 4)

    def test_pi_sessions_keep_the_conversation_only(self):
        from agentledger.redact import sanitize_session
        src, dest, again = self.tmp / "pi.jsonl", self.tmp / "pi-out.jsonl", self.tmp / "pi-again.jsonl"
        rows = [
            {"type": "session", "version": 3, "id": SID, "cwd": "/w", "parentSession": "/secret/parent.jsonl"},
            {"type": "model_change", "provider": "anthropic", "modelId": "claude-sonnet"},
            {"type": "session_info", "id": "i1", "name": "my session"},
            {"type": "message", "id": "s0", "message": {"role": "system", "content": "SYSTEM PROMPT TEXT"}},
            {"type": "message", "id": "u1", "parentId": "s0", "message": {"role": "user", "content": [
                {"type": "text", "text": "inspect <system-reminder>HIDDEN</system-reminder> metrics"},
                {"type": "image", "data": "BASE64IMAGE"}]}},
            {"type": "message", "id": "a1", "parentId": "u1", "message": {
                "role": "assistant", "usage": {"totalTokens": 99},
                "content": [
                    {"type": "thinking", "thinking": "PRIVATE PI REASONING"},
                    {"type": "text", "text": "Running grep."},
                    {"type": "toolCall", "id": "tc1", "name": "grep", "arguments": {"pattern": self.GITHUB, "path": "x"}},
                ]}},
            {"type": "message", "id": "tr1", "message": {
                "role": "toolResult", "toolCallId": "tc1", "toolName": "grep", "isError": False,
                "content": [{"type": "text", "text": f"token={self.ANTHROPIC} ok"}]}},
            {"type": "message", "id": "b_excl", "message": {
                "role": "bashExecution", "command": "cat secret", "output": "PRIVATE BASH", "excludeFromContext": True}},
            {"type": "message", "id": "b_keep", "message": {
                "role": "bashExecution", "command": "wc -l x", "output": "42 x", "exitCode": 0}},
            {"type": "compaction", "id": "c1", "summary": "Summarised earlier turns."},
        ]
        src.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        counts = sanitize_session(src, dest, "pi", {})
        text = dest.read_text()
        for gone in ("parentSession", "model_change", "session_info", "SYSTEM PROMPT", "HIDDEN", "BASE64IMAGE",
                     "PRIVATE PI REASONING", "totalTokens", "PRIVATE BASH", self.GITHUB, self.ANTHROPIC):
            self.assertNotIn(gone, text, gone)
        for kept in ("inspect", "metrics", "Running grep.", '"toolCall"', "[REDACTED:github-token]",
                     "[REDACTED:anthropic-key]", "42 x", "Summarised earlier turns."):
            self.assertIn(kept, text, kept)
        self.assertEqual(counts["kept records"], 6)
        sanitize_session(dest, again, "pi", {})
        self.assertEqual(again.read_text(), text)  # idempotent

    def test_antigravity_sessions_keep_the_conversation_only(self):
        from agentledger.redact import sanitize_session
        src, dest, again = self.tmp / "ag.jsonl", self.tmp / "ag-out.jsonl", self.tmp / "ag-again.jsonl"
        rows = [
            {"step_index": 0, "source": "SYSTEM", "type": "CONVERSATION_HISTORY", "content": "OLD HISTORY"},
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "<ADDITIONAL_METADATA>IDE CURSOR STATE</ADDITIONAL_METADATA>\n"
                        "<USER_REQUEST>check latency logs</USER_REQUEST>\n"
                        "<SYSTEM_MESSAGE>BACKGROUND TASK</SYSTEM_MESSAGE>",
             "media": [{"mime_type": "image/png", "uri": "/secret/screen.png"}]},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "thinking": "PRIVATE ANTIGRAVITY THINKING",
             "content": "Inspecting run.log.",
             "tool_calls": [{"id": "call_1", "name": "run_command",
                             "args": {"Cwd": "/w", "CommandLine": f"Authorization: Bearer {self.GITHUB}"}}]},
            {"step_index": 3, "source": "TOOL", "type": "RUN_COMMAND", "status": "DONE",
             "content": f"key={self.ANTHROPIC}\np99=12ms"},
            {"step_index": 4, "source": "SYSTEM", "type": "CHECKPOINT", "content": "SNAPSHOT"},
        ]
        src.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        counts = sanitize_session(src, dest, "antigravity", {})
        text = dest.read_text()
        for gone in ("OLD HISTORY", "IDE CURSOR STATE", "BACKGROUND TASK", "USER_REQUEST", "screen.png",
                     "PRIVATE ANTIGRAVITY THINKING", "SNAPSHOT", self.GITHUB, self.ANTHROPIC):
            self.assertNotIn(gone, text, gone)
        for kept in ("check latency logs", "Inspecting run.log.", '"run_command"', "[REDACTED:github-token]",
                     "[REDACTED:anthropic-key]", "p99=12ms"):
            self.assertIn(kept, text, kept)
        self.assertEqual(counts["kept records"], 3)
        sanitize_session(dest, again, "antigravity", {})
        self.assertEqual(again.read_text(), text)  # idempotent


REVIEWER = r'''#!/usr/bin/env python3
"""A fake Claude Code / Codex / Pi / Antigravity reviewer: redacts a name when allowed; logs its argv."""
import json, os, re, sys
argv = sys.argv[1:]
prog = os.path.basename(sys.argv[0])
log = os.environ["FAKE_REVIEW_LOG"]
if argv[:2] == ["debug", "prompt-input"]:          # codex: report the profile it was given
    prof = next((a.split("=", 1)[1].strip('"') for a in argv if a.startswith("default_permissions=")), None)
    fs = next((a for a in argv if a.startswith(f"permissions.{prof}.filesystem=")), "")
    writes = re.findall(r'"([^"]+)"="write"', fs)
    deny = " The permission profile denies reading these paths." if '"deny"' in fs else ""
    roots = ", ".join(f"`{w}`" for w in writes)
    word = "root is" if len(writes) == 1 else "roots are"
    print(f"`sandbox_mode` is `workspace-write`. Network access is restricted. The writable {word} {roots}.{deny}")
    sys.exit(0)
with open(log, "a") as f:
    f.write(json.dumps({"prog": prog, "argv": argv}) + "\n")
raw = sys.stdin.read()
prompt = json.loads(raw)["message"]["content"] if prog == "agy" else raw
with open(log + ".prompt", "w") as f:
    f.write(prompt)
copy = re.search(r"The copy: (\S+)", prompt).group(1)
if "cannot change files" not in prompt:
    text = open(copy).read().replace("Ada Lovelace", "[REDACTED:name]")
    if os.environ.get("FAKE_BREAK_JSONL"):
        text += "{not json\n"
    open(copy, "w").write(text)
answer = "- names: 1 replaced with [REDACTED:name]"
if prog == "pi":
    sid = argv[argv.index("--session-id") + 1]
    print(json.dumps({"type": "session", "version": 3, "id": sid}))
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]}}))
elif prog == "agy":
    print(json.dumps({"type": "init", "conversation_id": "agy-review-1"}))
    print(json.dumps({"type": "result", "status": "success", "response": answer}))
elif "-o" in argv:                                 # codex exec
    open(argv[argv.index("-o") + 1], "w").write(answer)
    print(json.dumps({"type": "thread.started", "thread_id": "codex-review-1"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": answer}}))
else:                                              # claude -p
    sid = argv[argv.index("--session-id") + 1]
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": answer}))
'''


class TraceReviewTests(unittest.TestCase):
    """`agentledger trace review` runs an agent over the prepared copy, able to change only its folder."""

    def setUp(self):
        from agentledger import sandbox
        self.tmp = Path(tempfile.mkdtemp())
        self.claude = self.tmp / "claude"
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.store = Store(init_store(self.tmp / "store", name="R"))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name in ("claude", "codex", "pi", "agy"):
            (bin_dir / name).write_text(REVIEWER)
            (bin_dir / name).chmod(0o755)
        self.log = self.tmp / "review.log"
        self.saved_tempdir = tempfile.tempdir
        (self.tmp / "t").mkdir()
        tempfile.tempdir = str(self.tmp / "t")
        self.env = mock.patch.dict(os.environ, {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CLAUDE_CONFIG_DIR": str(self.claude),
            "CODEX_HOME": str(self.tmp / "codex"), "PI_CODING_AGENT_DIR": str(self.tmp / "pi"),
            "ANTIGRAVITY_HOME": str(self.tmp / "antigravity"), "HOME": str(self.tmp / "home"),
            "FAKE_REVIEW_LOG": str(self.log)})
        self.env.start()
        for k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "PI_SESSION_FILE", "PI_SESSION_ID",
                  "ANTIGRAVITY_CONVERSATION_ID", "AGENTLEDGER_ASK_SANDBOX", "FAKE_BREAK_JSONL"):
            os.environ.pop(k, None)
        sandbox._AVAILABLE.clear()
        sandbox._AVAILABLE.update({"claude": True, "codex": True})
        fake_claude_session(self.claude, self.work, lines=[
            {"type": "user", "sessionId": SID, "message": {"role": "user", "content": "ask Ada Lovelace about it"}}])
        self.cwd = os.getcwd()
        os.chdir(self.work)
        code, out, err = run_err("--store", str(self.store.root), "trace", "prepare", "p/r", "--link-session", SID)
        self.assertEqual(code, 0, err)
        self.copy = Path(load_trace_state(self.store.root, "p/r")["path"])
        self.folder = prepared_dir(self.store.root, "p/r").resolve()

    def tearDown(self):
        from agentledger import sandbox
        os.chdir(self.cwd)
        self.env.stop()
        tempfile.tempdir = self.saved_tempdir
        sandbox._AVAILABLE.clear()
        shutil.rmtree(self.tmp)

    def review(self, agent):
        return run_err("--store", str(self.store.root), "trace", "review", "p/r", "--agent", agent)

    def argv(self):
        return json.loads(self.log.read_text().splitlines()[-1])["argv"]

    def test_claude_reviews_in_its_sandbox_and_may_edit_only_the_copy(self):
        code, out, err = self.review("claude")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Ada Lovelace", self.copy.read_text())
        self.assertIn("[REDACTED:name]", self.copy.read_text())
        argv = self.argv()
        self.assertIn("Edit", argv[argv.index("--tools") + 1:argv.index("--allowedTools")])
        self.assertIn("Bash", argv[argv.index("--tools") + 1:argv.index("--allowedTools")])
        self.assertIn(f"Edit(/{self.folder}/**)", argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")])
        denied = argv[argv.index("--disallowedTools") + 1:argv.index("--permission-mode")]
        self.assertNotIn("Edit", denied)
        self.assertIn("Write", denied)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertIn(str(self.folder), settings["sandbox"]["filesystem"]["allowWrite"])
        self.assertIn(f"Edit(/{self.folder}/**)", settings["permissions"]["allow"])
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.folder))     # not the whole store
        state = load_trace_state(self.store.root, "p/r")
        self.assertTrue(state["reviewed"]["changed"])
        self.assertTrue((self.folder / "review.md").is_file())
        self.assertIn("trace approve p/r", out)
        prompt = (self.tmp / "review.log.prompt").read_text()
        self.assertIn("personal data", prompt)
        self.assertIn("Edit only that file", prompt)

    def test_a_review_resets_an_earlier_approval(self):
        self.assertEqual(run_err("--store", str(self.store.root), "trace", "approve", "p/r")[0], 0)
        self.assertEqual(self.review("claude")[0], 0)
        draft = self.tmp / "r.md"
        draft.write_text("# R\n\n## One {#one}\n\nx\n")
        code, out, err = run_err("--store", str(self.store.root), "publish", "p/r", str(draft), "--link-session", SID,
                                 "--trace", "auto")
        self.assertEqual(code, 2)
        self.assertIn("not been reviewed and approved", err)
        self.assertEqual(run_err("--store", str(self.store.root), "trace", "approve", "p/r")[0], 0)
        code, out, err = run_err("--store", str(self.store.root), "publish", "p/r", str(draft), "--link-session", SID,
                                 "--trace", "auto")
        self.assertEqual(code, 0, err)

    def test_codex_reviews_under_a_profile_that_writes_the_copy(self):
        code, out, err = self.review("codex")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Ada Lovelace", self.copy.read_text())
        argv = self.argv()
        fs = next(a for a in argv if a.startswith("permissions.agentledger-ask.filesystem="))
        self.assertIn(f'"{self.folder}"="write"', fs)
        self.assertNotIn("--sandbox", argv)

    def test_without_a_sandbox_claude_still_edits_and_codex_only_lists(self):
        os.environ["AGENTLEDGER_ASK_SANDBOX"] = "off"
        code, out, err = self.review("claude")
        self.assertEqual(code, 0, err)
        argv = self.argv()
        tools = argv[argv.index("--tools") + 1:argv.index("--allowedTools")]
        self.assertEqual(tools, ["Read", "Grep", "Glob", "Edit"])               # no Bash without the sandbox
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("sandbox", json.loads(argv[argv.index("--settings") + 1]))
        self.assertNotIn("Ada Lovelace", self.copy.read_text())
        code, out, err = self.review("codex")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.argv()[self.argv().index("--sandbox") + 1], "read-only")
        self.assertIn("could not change the copy", out)
        self.assertIn("cannot change files", (self.tmp / "review.log.prompt").read_text())

    def test_pi_and_antigravity_review_read_only_and_list_changes(self):
        for agent, expected_flag in (("pi", "--offline"), ("antigravity", "--sandbox"), ("agy", "--sandbox")):
            code, out, err = self.review(agent)
            self.assertEqual(code, 0, err)
            self.assertIn(expected_flag, self.argv())
            self.assertIn("could not change the copy", out)
            self.assertIn("Ada Lovelace", self.copy.read_text())
            self.assertIn("cannot change files", (self.tmp / "review.log.prompt").read_text())

    def test_a_review_that_breaks_the_file_is_an_error(self):
        os.environ["FAKE_BREAK_JSONL"] = "1"
        code, out, err = self.review("claude")
        self.assertEqual(code, 2)
        self.assertIn("is not valid JSON", err)

    def test_nothing_to_review(self):
        shutil.rmtree(self.folder)
        code, out, err = self.review("claude")
        self.assertEqual(code, 2)
        self.assertIn("no prepared trace", err)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "store"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_cli_round_trip(self):
        s = str(self.root)
        self.assertEqual(run("init", s, "--name", "CLI")[0], 0)
        fake_claude_session(self.tmp / "claude", self.tmp)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CLAUDE_CODE_SESSION_ID": SID}):
            self.assertEqual(run("--store", s, "publish", "demo/benchmark", str(DEMO / "benchmark-v1.md"), "--author", "a",
                                 "--link-session", "auto")[0], 0)
        self.assertEqual(run("--store", s, "comments", "import", str(DEMO / "comments-v1.csv"))[0], 0)
        code, out = run("--store", s, "comments", "list")
        self.assertIn("c_demo1", out)
        self.assertIn("report.md:", out)
        self.assertEqual(run("--store", s, "comments", "reply", "c_demo1", "done", "--resolve")[0], 0)
        code, out = run("--store", s, "comments", "list", "--status", "waiting", "--format", "json")
        self.assertEqual({t["root"]["id"] for t in json.loads(out)}, {"c_demo2", "c_demo3"})
        code, out = run("--store", s, "check")
        self.assertEqual(code, 0, out)
        (self.root / "projects/demo/notes.md").write_text("stray")
        code, out = run("--store", s, "check")
        self.assertIn("stray file", out)
        draft = self.tmp / "d.md"
        self.assertEqual(run("--store", s, "draft", "demo/benchmark", "-o", str(draft))[0], 0)
        self.assertTrue(draft.read_text().startswith("---"))
        code, out = run("--store", s, "tree")
        self.assertIn("benchmark", out)


def sh(cwd, *argv):
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True)


class AutomationTests(unittest.TestCase):
    """setup (user-level Claude Code install), sync (git round trip), and recorded provenance."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {k: os.environ.get(k) for k in ("AGENTLEDGER_STORE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")}
        os.environ.pop("AGENTLEDGER_STORE", None)
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            os.environ[k] = "t"
        for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            os.environ[k] = "t@example.com"

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    def test_setup_remembers_store_and_installs_skill(self):
        store = init_store(self.tmp / "store", name="S")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")
        skills = self.tmp / "skills"
        try:
            for _ in range(2):
                self.assertEqual(run("setup", str(store), "--skills-dir", str(skills))[0], 0)
            cwd = os.getcwd()
            os.chdir(self.tmp)  # outside any store: the remembered one is used
            try:
                code, out = run("root")
            finally:
                os.chdir(cwd)
        finally:
            os.environ.pop("XDG_CONFIG_HOME", None)
        self.assertEqual(out.strip(), str(store))
        for agent in ("claude-code", "codex", "pi", "antigravity"):
            skill = (skills / agent / "agentledger" / "SKILL.md").read_text()
            self.assertTrue(skill.startswith("---\nname: agentledger\ndescription: "))

    def test_setup_agent_filter_and_env_overrides(self):
        store = init_store(self.tmp / "store", name="S")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "config")}):
            # 1. Invalid --agent fails cleanly before touching anything
            bad_store = self.tmp / "uncreated"
            code, _, err = run_err("setup", str(bad_store), "--agent", "bogus")
            self.assertEqual(code, 2)
            self.assertIn("unknown --agent", err)
            self.assertFalse(bad_store.exists())

            # 2. --agent selects only requested harnesses (comma-separated, repeatable, aliases)
            only_pi = self.tmp / "only-pi"
            code, out = run("setup", str(store), "--skills-dir", str(only_pi), "--agent", "pi")
            self.assertEqual(code, 0, out)
            self.assertEqual({p.name for p in only_pi.iterdir()}, {"pi"})
            self.assertTrue((only_pi / "pi" / "agentledger" / "SKILL.md").is_file())

            subset = self.tmp / "subset"
            code, out = run("setup", str(store), "--skills-dir", str(subset), "--agent", "agy,codex", "--agent", "pi")
            self.assertEqual(code, 0, out)
            self.assertEqual({p.name for p in subset.iterdir()}, {"antigravity", "codex", "pi"})

            # 3. Default skill paths respect PI_CODING_AGENT_DIR and ANTIGRAVITY_HOME / GEMINI_CLI_HOME
            fake_home = self.tmp / "fake-home"
            pi_dir = self.tmp / "custom-pi"
            ag_dir = self.tmp / "custom-ag"
            with mock.patch.dict(os.environ, {
                "HOME": str(fake_home),
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "ANTIGRAVITY_HOME": str(ag_dir),
            }):
                code, out = run("setup", str(store), "--agent", "pi,antigravity")
                self.assertEqual(code, 0, out)
            self.assertTrue((pi_dir / "skills" / "agentledger" / "SKILL.md").is_file())
            self.assertTrue((ag_dir / "config" / "skills" / "agentledger" / "SKILL.md").is_file())
            self.assertFalse((fake_home / ".claude").exists())

    def test_repo_skill_matches_packaged_skill(self):
        top = Path(__file__).resolve().parent.parent
        self.assertEqual((top / "skills/agentledger/SKILL.md").read_text(), (top / "agentledger/assets/SKILL.md").read_text())
        self.assertEqual((top / "docs/logo.svg").read_text(), (top / "agentledger/assets/logo.svg").read_text())

    def test_publish_records_context_and_sync_pushes(self):
        remote = self.tmp / "remote.git"
        sh(self.tmp, "git", "init", "-q", "--bare", str(remote))
        store = init_store(self.tmp / "store", name="S")
        sh(store, "git", "init", "-q", "-b", "main")
        sh(store, "git", "remote", "add", "origin", str(remote))
        work = self.tmp / "work-repo"
        work.mkdir()
        sh(work, "git", "init", "-q")
        (work / "a.txt").write_text("a")
        sh(work, "git", "add", "-A")
        sh(work, "git", "commit", "-qm", "init")
        os.environ["AGENTLEDGER_STORE"] = str(store)
        cwd = os.getcwd()
        fake_claude_session(self.tmp / "claude", work)
        try:
            os.chdir(work)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CLAUDE_CODE_SESSION_ID": SID}):
                code, out = run("publish", "work-repo/findings", str(DEMO / "dna-primer.md"), "--link-session", "auto")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, out)
        meta = json.loads((store / "projects/work-repo/findings/v001/meta.json").read_text())
        self.assertEqual(meta["context"]["repo"], "work-repo")
        self.assertFalse(meta["context"]["dirty"])
        self.assertIn("work-repo@", (store / "projects/work-repo/findings/v001/index.html").read_text())
        code, out = run("sync", "-m", "first report")
        self.assertEqual(code, 0, out)
        log = subprocess.run(["git", "--git-dir", str(remote), "log", "--oneline", "main"], capture_output=True, text=True).stdout
        self.assertIn("first report", log)
        code, out = run("sync")
        self.assertIn("nothing to commit", out)


FAKE_AGENT = """
import sys
prompt = sys.stdin.read()
trace = next((l for l in prompt.splitlines() if l.startswith("- ") and ".jsonl" in l), "no trace")
quote = next((l for l in prompt.splitlines() if l.startswith("> ")), "no quote")
last = [l for l in prompt.splitlines() if l.startswith("- ") and "(human)" in l][-1]
print("FAKE ANSWER | " + quote + " | " + trace.split()[1].rsplit("/", 1)[-1] + " | " + last)
"""


class AskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = init_store(self.tmp / "store", name="Ask")
        self.store = Store(self.root)
        self.trace = self.tmp / "session.jsonl"
        self.trace.write_text('{"type":"user","message":"how many tokens?"}\n' * 200)
        self.store.publish("demo/benchmark", DEMO / "benchmark-v1.md", traces=[self.trace])
        self.store.save_rows(cm.parse((DEMO / "comments-v1.csv").read_text()))
        build(self.store)
        agent = self.tmp / "fake_agent.py"
        agent.write_text(FAKE_AGENT)
        self.cmd = f"{sys.executable} {agent}"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_trace_stored_compressed_and_not_carried(self):
        v1 = self.root / "projects/demo/benchmark/v001"
        self.assertTrue((v1 / "traces/session.jsonl.gz").exists())
        meta = json.loads((v1 / "meta.json").read_text())
        self.assertEqual(meta["traces"][0]["bytes"], self.trace.stat().st_size)
        self.store.publish("demo/benchmark", DEMO / "benchmark-v2.md")
        self.assertFalse((self.root / "projects/demo/benchmark/v002/traces").exists())
        build(self.store)
        self.assertIn("traces/session.jsonl.gz", (self.root / "projects/demo/benchmark/v002/index.html").read_text())

    def test_print_prompt_and_cli_ask(self):
        saved_path = os.environ["PATH"]
        os.environ["PATH"] = str(self.tmp)  # no claude or codex, as on CI: printing the prompt must not need one
        try:
            code, out = run("--store", str(self.root), "ask", "c_demo1", "--print-prompt")
        finally:
            os.environ["PATH"] = saved_path
        self.assertEqual(code, 0)
        self.assertIn("> Harness out tok", out)
        self.assertIn(".cache/projects/demo/benchmark/v001/traces/session.jsonl", out)
        self.assertIn("alice (human): look at this column", out)
        code, out = run("--store", str(self.root), "ask", "c_demo1", "--cmd", self.cmd)
        self.assertEqual(code, 0, out)
        self.assertIn("FAKE ANSWER | > Harness out tok | session.jsonl", out)
        reply = [r for r in Store(self.root).comments() if r["reply_to"] == "c_demo1"][-1]
        self.assertEqual((reply["role"], reply["version"]), ("agent", "1"))

    def test_claude_stream_parsing(self):
        st = ClaudeStream()
        notes = [st.feed(json.dumps(e)) for e in (
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Grep", "input": {"pattern": "out tok", "path": "/x/s.jsonl"}}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "draft"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "final answer"},
        )]
        self.assertEqual(notes[1], "Grep 'out tok' in s.jsonl")
        self.assertEqual(st.final(), "final answer")
        bad = ClaudeStream()
        bad.feed(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True}))
        self.assertTrue(bad.error)

    def test_pi_and_antigravity_stream_parsing(self):
        pst = PiStream()
        pnotes = [pst.feed(json.dumps(e)) for e in (
            {"type": "session", "version": 3, "id": "pi-s1"},
            {"type": "tool_execution_start", "toolName": "grep", "args": {"pattern": "tok", "path": "/x/a.jsonl"}},
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "pi final"}]}},
        )]
        self.assertEqual(pst.session_id, "pi-s1")
        self.assertEqual(pnotes[1], "grep 'tok' in a.jsonl")
        self.assertEqual(pst.final(), "pi final")
        pbad = PiStream()
        pbad.feed(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "rate limit"}}))
        self.assertEqual(pbad.error, "rate limit")

        ast = AntigravityStream()
        anotes = [ast.feed(json.dumps(e)) for e in (
            {"type": "init", "conversation_id": "ag-c1"},
            {"type": "step_update", "step_type": "tool_call", "tool_name": "grep_search", "args": {"Query": "tok", "SearchPath": "/x/b.jsonl"}},
            {"type": "step_update", "step_type": "assistant", "delta": "streamed "},
            {"type": "result", "status": "success", "response": "agy final"},
        )]
        self.assertEqual(ast.conversation_id, "ag-c1")
        self.assertEqual(anotes[1], "grep_search 'tok' in b.jsonl")
        self.assertEqual(ast.final(), "agy final")
        aenv = AntigravityStream()
        enotes = [aenv.feed(json.dumps(e)) for e in (
            {"event": "step_update", "step_update": {"conversation_id": "ag-c2", "step_index": 1, "step_type": "tool",
             "state": "ACTIVE", "tool_name": "view_file", "tool_info": {"parameters": {"AbsolutePath": "/x/c.md"}}}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "enveloped final"}},
        )]
        self.assertEqual(aenv.session_id, "ag-c2")
        self.assertEqual(enotes[0], "view_file c.md")
        self.assertEqual(aenv.final(), "enveloped final")
        abad = AntigravityStream()
        abad.feed(json.dumps({"type": "result", "status": "error", "error": "auth failed"}))
        self.assertEqual(abad.error, "auth failed")

    def test_detect_claude_session(self):
        work = self.tmp / "work dir"
        work.mkdir()
        proj = self.tmp / "claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(work.resolve()))
        proj.mkdir(parents=True)
        (proj / "old.jsonl").write_text("{}")
        os.utime(proj / "old.jsonl", (time.time() - 600, time.time() - 600))
        (proj / "current.jsonl").write_text("{}")
        with mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
            "CODEX_HOME": str(self.tmp / "no-codex"),
            "PI_CODING_AGENT_DIR": str(self.tmp / "no-pi"),
            "ANTIGRAVITY_HOME": str(self.tmp / "no-ag"),
        }):
            for k in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "PI_SESSION_FILE", "PI_SESSION_ID",
                      "ANTIGRAVITY_CONVERSATION_ID"):
                os.environ.pop(k, None)
            self.assertEqual(detect_session(work).name, "current.jsonl")
            self.assertIsNone(detect_session(self.tmp))

    def test_server_ask_round_trip(self):
        backend = resolve_backend(cmd=self.cmd)
        httpd = serve(self.store, port=0, quiet=True, backend=backend)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}/__agentledger"
        hdr = {"Content-Type": "application/json", "X-AgentLedger": "1"}
        try:
            with urllib.request.urlopen(f"{base}/ping") as r:
                self.assertEqual(json.loads(r.read())["ask"], "fake_agent")
            q = {"id": "c_q1", "report": "demo/benchmark", "version": "1", "module": "results", "kind": "question",
                 "quote": "Recorded env calls", "body": "Where do these come from?", "author": "carol", "role": "human",
                 "created": "2026-10-27T00:00:00Z"}
            req = urllib.request.Request(f"{base}/ask", data=json.dumps({"rows": [q], "thread": "c_q1"}).encode(), headers=hdr, method="POST")
            with urllib.request.urlopen(req) as r:
                job = json.loads(r.read())["job"]
            for _ in range(100):
                with urllib.request.urlopen(urllib.request.Request(f"{base}/ask/{job}", headers=hdr)) as r:
                    st = json.loads(r.read())
                if st["status"] in ("done", "error"):
                    break
                time.sleep(0.05)
            self.assertEqual(st["status"], "done", st)
            self.assertIn("> Recorded env calls", st["reply"]["body"])
            self.assertIn("carol (human): Where do these come from?", st["reply"]["body"])
            csv_text = (self.root / "projects/demo/benchmark/v001/comments.csv").read_text()
            self.assertIn("c_q1", csv_text)
            self.assertIn(st["reply"]["id"], csv_text)
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"{base}/ask/{job}")  # no X-AgentLedger header
        finally:
            httpd.shutdown()
            httpd.server_close()


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_ARGV_LOG"], "a") as f:
    f.write(json.dumps(argv) + "\\n")
with open(os.environ["FAKE_ARGV_LOG"] + ".entrypoint", "a") as f:
    f.write(str(os.environ.get("CLAUDE_CODE_ENTRYPOINT")) + "\\n")
prompt = sys.stdin.read()
with open(os.environ["FAKE_ARGV_LOG"] + ".prompts", "a") as f:
    f.write(json.dumps(prompt) + "\\n")
if "--resume" in argv and os.environ.get("FAKE_FAIL_RESUME"):
    print("Error: session is busy", file=sys.stderr)
    sys.exit(1)
boxed = "--settings" in argv and '"sandbox"' in argv[argv.index("--settings") + 1]
if boxed and os.environ.get("FAKE_FAIL_SANDBOX"):
    print("Error: sandbox.failIfUnavailable is set but the sandbox could not start (bubblewrap)", file=sys.stderr)
    sys.exit(1)
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--resume") + 1]
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}))
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/x/report.md"}}]}}))
if boxed and os.environ.get("FAKE_SANDBOX_INIT_FAIL"):
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "echo hi"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
          "content": "Sandbox is required but failed to initialize: Failed to create bridge sockets after 5 attempts."}]}}))
if os.environ.get("FAKE_READS_THE_PHRASE"):   # a file the agent reads quotes the message (a test log, a report)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/x/log"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1",
          "content": "92 -> Sandbox is required but failed to initialize: Failed to create bridge sockets"}]}}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "head log"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "is_error": False,
          "content": "Sandbox is required but failed to initialize: quoted by the file, printed by a command that ran"}]}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
                  "result": "fake claude answer" + (" (resumed)" if "--resume" in argv else "")}))
"""

FAKE_PI = """#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_ARGV_LOG"] + ".pi", "a") as f:
    f.write(json.dumps(argv) + "\\n")
prompt = sys.stdin.read()
with open(os.environ["FAKE_ARGV_LOG"] + ".prompts", "a") as f:
    f.write(json.dumps(prompt) + "\\n")
sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--session") + 1]
resumed = "--fork" in argv or "--session" in argv
print(json.dumps({"type": "session", "version": 3, "id": sid}))
print(json.dumps({"type": "tool_execution_start", "toolName": "read", "args": {"path": "/x/report.md"}}))
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [
    {"type": "text", "text": "fake pi answer" + (" (resumed)" if resumed else "")}]}}))
"""

FAKE_AGY = """#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_ARGV_LOG"] + ".agy", "a") as f:
    f.write(json.dumps(argv) + "\\n")
event = json.loads(sys.stdin.read())
with open(os.environ["FAKE_ARGV_LOG"] + ".prompts", "a") as f:
    f.write(json.dumps(event["message"]["content"]) + "\\n")
cid = argv[argv.index("--conversation") + 1] if "--conversation" in argv else "agy-fresh-conv-1"
print(json.dumps({"type": "init", "conversation_id": cid}))
print(json.dumps({"type": "step_update", "step_type": "tool_call", "tool_name": "view_file", "args": {"AbsolutePath": "/x/report.md"}}))
print(json.dumps({"type": "result", "status": "success", "conversation_id": cid,
                  "response": "fake agy answer" + (" (resumed)" if "--conversation" in argv else "")}))
"""


class SessionAskTests(unittest.TestCase):
    """Ask continues the session that wrote the report: forked once per thread, then continued."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = {k: os.environ.get(k) for k in ("PATH", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR",
                                                     "ANTIGRAVITY_HOME", "FAKE_ARGV_LOG", "FAKE_FAIL_RESUME",
                                                     "CLAUDE_CODE_ENTRYPOINT", "AGENTLEDGER_ASK_ENTRYPOINT",
                                                     "AGENTLEDGER_ASK_SANDBOX", "FAKE_FAIL_SANDBOX", "HOME")}
        from agentledger import sandbox
        sandbox._AVAILABLE.clear()
        os.environ["AGENTLEDGER_ASK_SANDBOX"] = "off"  # these tests cover sessions; SandboxAskTests covers the sandbox
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name, script in (("claude", FAKE_CLAUDE), ("pi", FAKE_PI), ("agy", FAKE_AGY)):
            (bin_dir / name).write_text(script)
            (bin_dir / name).chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "claude")
        os.environ["PI_CODING_AGENT_DIR"] = str(self.tmp / "pi")
        os.environ["ANTIGRAVITY_HOME"] = str(self.tmp / "antigravity")
        os.environ["FAKE_ARGV_LOG"] = str(self.tmp / "argv.log")
        os.environ.pop("FAKE_FAIL_RESUME", None)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.sid = "11111111-2222-3333-4444-555555555555"
        tdir = self.tmp / "claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.repo))
        tdir.mkdir(parents=True)
        (tdir / f"{self.sid}.jsonl").write_text(json.dumps({"sessionId": self.sid, "cwd": str(self.repo)}) + "\n")
        self.root = init_store(self.tmp / "store", name="S")
        self.store = Store(self.root)
        self.store.publish("p/r", DEMO / "dna-primer.md", session={"agent": "claude", "id": self.sid, "cwd": str(self.repo)})
        self.cid = self.store.add_comment("p/r", "why?", module="outcome", author="carol")["id"]

    def tearDown(self):
        from agentledger import sandbox
        sandbox._AVAILABLE.clear()
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    def argv_log(self):
        return [json.loads(ln) for ln in (self.tmp / "argv.log").read_text().splitlines()]

    def test_session_info_from_transcript(self):
        from agentledger.traces import session_info
        t = next((self.tmp / "claude" / "projects").rglob("*.jsonl"))
        self.assertEqual(session_info(t), {"agent": "claude", "id": self.sid, "cwd": str(self.repo)})

    def test_one_review_session_per_version(self):
        """The first question forks the session that wrote the report; every later one, in any thread, continues it."""
        from agentledger.ask import answer_thread, review_session
        backend = resolve_backend("auto")
        row = answer_thread(self.store, self.cid, backend)
        self.assertEqual((row["body"], row["author"]), ("fake claude answer (resumed)", "claude"))
        first = self.argv_log()[-1]
        self.assertEqual(first[first.index("--resume") + 1], self.sid)
        self.assertIn("--fork-session", first)
        fork = first[first.index("--session-id") + 1]
        self.assertNotEqual(fork, self.sid)
        self.assertIn("Read", first)
        self.assertIn("Bash", first[first.index("--disallowedTools"):])
        self.assertEqual(review_session(self.store, {"report": "p/r", "version": "1"})["id"], fork)
        self.store.reply(self.cid, "and then?", author="carol", role="human")
        answer_thread(self.store, self.cid, backend)
        other = self.store.add_comment("p/r", "and this part?", module="outcome", author="dave")["id"]
        answer_thread(self.store, other, backend)
        for later in self.argv_log()[-2:]:
            self.assertEqual(later[later.index("--resume") + 1], fork)
            self.assertNotIn("--fork-session", later)
            self.assertNotIn("--session-id", later)
        self.assertIn("another question", self.prompts()[-1])

    def test_pi_session_forks_once_then_continues(self):
        from agentledger.ask import answer_thread, review_session
        pi_sid = "22222222-3333-4444-5555-666666666666"
        fake_pi_session(self.tmp / "pi", self.repo, sid=pi_sid)
        self.store.publish("p/pi-report", DEMO / "dna-primer.md",
                           session={"agent": "pi", "id": pi_sid, "cwd": str(self.repo)})
        cid = self.store.add_comment("p/pi-report", "how did pi measure it?", module="outcome", author="carol")["id"]
        backend = resolve_backend("pi")
        self.assertEqual(backend.kind, "pi")
        row = answer_thread(self.store, cid, backend)
        self.assertEqual((row["body"], row["author"]), ("fake pi answer (resumed)", "pi"))
        calls = [json.loads(ln) for ln in (self.tmp / "argv.log.pi").read_text().splitlines()]
        first = calls[-1]
        self.assertEqual(first[first.index("--fork") + 1], pi_sid)
        fork = first[first.index("--session-id") + 1]
        self.assertNotEqual(fork, pi_sid)
        self.assertEqual(first[first.index("--name") + 1], "AgentLedger: p/pi-report v1")
        for flag in ("--offline", "--no-extensions", "--no-mcp", "--no-skills"):
            self.assertIn(flag, first)
        self.assertEqual(first[first.index("--tools") + 1], "read,grep,find,ls")
        self.assertEqual(review_session(self.store, {"report": "p/pi-report", "version": "1"})["id"], fork)
        self.store.reply(cid, "follow-up?", author="carol", role="human")
        answer_thread(self.store, cid, backend)
        second = [json.loads(ln) for ln in (self.tmp / "argv.log.pi").read_text().splitlines()][-1]
        self.assertEqual(second[second.index("--session") + 1], fork)
        self.assertNotIn("--fork", second)
        self.assertNotIn("--name", second)

    def test_antigravity_session_resumes_and_continues(self):
        from agentledger.ask import answer_thread, review_session
        ag_cid = "v1/default/jetski_remote_agents_3p/77777777-8888-9999-aaaa-bbbbbbbbbbbb"
        fake_antigravity_session(self.tmp / "antigravity", self.repo, cid=ag_cid, brain_sub="jetski/brain")
        self.store.publish("p/ag-report", DEMO / "dna-primer.md",
                           session={"agent": "antigravity", "id": ag_cid, "cwd": str(self.repo)})
        cid = self.store.add_comment("p/ag-report", "why this primer?", module="outcome", author="carol")["id"]
        backend = resolve_backend("antigravity")
        self.assertEqual((backend.kind, backend.name), ("antigravity", "antigravity"))
        self.assertEqual(resolve_backend("agy").kind, "antigravity")
        row = answer_thread(self.store, cid, backend)
        self.assertEqual((row["body"], row["author"]), ("fake agy answer (resumed)", "antigravity"))
        first = [json.loads(ln) for ln in (self.tmp / "argv.log.agy").read_text().splitlines()][-1]
        self.assertEqual(first[first.index("--conversation") + 1], ag_cid)
        for flag in ("--sandbox", "--disable-slash-commands"):
            self.assertIn(flag, first)
        self.assertEqual(first[first.index("--add-dir") + 1], str(self.root))
        self.assertEqual(review_session(self.store, {"report": "p/ag-report", "version": "1"})["id"], ag_cid)
        self.store.reply(cid, "another detail?", author="carol", role="human")
        answer_thread(self.store, cid, backend)
        second = [json.loads(ln) for ln in (self.tmp / "argv.log.agy").read_text().splitlines()][-1]
        self.assertEqual(second[second.index("--conversation") + 1], ag_cid)

    def test_questions_at_once_share_one_fork(self):
        from agentledger.ask import answer_thread
        backend = resolve_backend("auto")
        cids = [self.cid] + [self.store.add_comment("p/r", f"q{i}?", module="outcome", author="carol")["id"] for i in range(3)]
        workers = [threading.Thread(target=answer_thread, args=(self.store, c, backend)) for c in cids]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        self.assertEqual(sum("--fork-session" in a for a in self.argv_log()), 1)

    def prompts(self):
        return [json.loads(ln) for ln in (self.tmp / "argv.log.prompts").read_text().splitlines()]

    def entrypoints(self):
        return (self.tmp / "argv.log.entrypoint").read_text().split()

    def test_sessions_are_listed_and_named(self):
        """Claude Code hides sdk-cli sessions from `claude --resume` and the IDE; Ask's are visible and named."""
        from agentledger.ask import answer_thread
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "claude-vscode"   # serve started from inside an IDE session
        backend = resolve_backend("auto")
        answer_thread(self.store, self.cid, backend)
        first = self.argv_log()[-1]
        self.assertEqual(first[first.index("--name") + 1], "AgentLedger: p/r v1")
        self.store.reply(self.cid, "and then?", author="carol", role="human")
        answer_thread(self.store, self.cid, backend)
        self.assertNotIn("--name", self.argv_log()[-1])          # continuing keeps the session and its name
        self.assertEqual(self.entrypoints(), ["agentledger-ask", "agentledger-ask"])
        os.environ["AGENTLEDGER_ASK_ENTRYPOINT"] = "sdk-cli"
        answer_thread(self.store, self.store.add_comment("p/r", "again?", module="outcome", author="carol")["id"], backend)
        self.assertEqual(self.entrypoints()[-1], "sdk-cli")

    def test_falls_back_to_fresh_session(self):
        from agentledger.ask import answer_thread
        os.environ["FAKE_FAIL_RESUME"] = "1"
        progress = []
        row = answer_thread(self.store, self.cid, resolve_backend("auto"), on_progress=progress.append)
        self.assertEqual(row["body"], "fake claude answer")
        self.assertNotIn("--resume", self.argv_log()[-1])
        self.assertTrue(any("could not resume" in p for p in progress))

    def test_shared_server_keeps_ask_local(self):
        backend = resolve_backend("auto")
        httpd = serve(self.store, port=0, quiet=True, backend=backend, share=True)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        def call(path, host, data=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST" if data else "GET",
                                         headers={"Host": host, "X-AgentLedger": "1", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            status, ping = call("/__agentledger/ping", "192.168.1.20")
            self.assertEqual((status, ping["shared"], ping["ask"]), (200, True, None))
            body = json.dumps({"thread": self.cid}).encode()
            self.assertEqual(call("/__agentledger/ask", "192.168.1.20", body)[0], 403)
            self.assertEqual(call("/__agentledger/ping", "evil.example")[0], 403)  # DNS rebinding
            row = {"id": "c_lan", "report": "p/r", "version": "1", "body": "from LAN", "author": "dan", "created": "2026-10-31T00:00:00Z"}
            self.assertEqual(call("/__agentledger/comments", "192.168.1.20", json.dumps({"rows": [row]}).encode())[0], 200)
            self.assertEqual(call("/__agentledger/ping", "localhost")[1]["ask"], "claude")
        finally:
            httpd.shutdown()
            httpd.server_close()


FAKE_CODEX = """#!/usr/bin/env python3
import json, os, re, sys
argv = sys.argv[1:]
if argv[:2] == ["debug", "prompt-input"]:
    with open(os.environ["FAKE_ARGV_LOG"] + ".verify", "a") as f:
        f.write(json.dumps(argv) + "\\n")
    if os.environ.get("FAKE_CODEX_IGNORE_PROFILE"):
        print("`sandbox_mode` is `danger-full-access`: no restrictions. Network access is enabled.")
        sys.exit(0)
    prof = next((a.split("=", 1)[1].strip('"') for a in argv if a.startswith("default_permissions=")), None)
    fs = next((a for a in argv if a.startswith(f"permissions.{prof}.filesystem=")), "")
    writes = re.findall(r'"([^"]+)"="write"', fs)
    deny = " The permission profile denies reading these paths/globs." if '"deny"' in fs else ""
    if writes:
        print(f"`sandbox_mode` is `workspace-write`. Network access is restricted. The writable root is `{writes[0]}`.{deny}")
    else:
        print(f"`sandbox_mode` is `read-only`: The sandbox only permits reading files. Network access is restricted.{deny}")
    sys.exit(0)
with open(os.environ["FAKE_ARGV_LOG"] + ".codex", "a") as f:
    f.write(json.dumps({"argv": argv, "tmpdir": os.environ.get("TMPDIR"), "tmpprefix": os.environ.get("TMPPREFIX")}) + "\\n")
prompt = sys.stdin.read()
with open(os.environ["FAKE_ARGV_LOG"] + ".prompts", "a") as f:
    f.write(json.dumps(prompt) + "\\n")
out = argv[argv.index("-o") + 1]
open(out, "w").write("fake codex answer")
print(json.dumps({"type": "thread.started", "thread_id": "codex-thread-1"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "fake codex answer"}}))
"""


class SandboxAskTests(unittest.TestCase):
    """Ask runs programs in the agent's sandbox when it is available, and reads only when it is not."""

    argv_log = SessionAskTests.argv_log
    prompts = SessionAskTests.prompts

    def tearDown(self):
        tempfile.tempdir = self.saved_tempdir
        SessionAskTests.tearDown(self)

    def setUp(self):
        SessionAskTests.setUp(self)
        self.saved_tempdir = tempfile.tempdir
        (self.tmp / "t").mkdir()
        tempfile.tempdir = str(self.tmp / "t")   # scratch folders stay inside the test's own folder
        from agentledger import sandbox
        os.environ.pop("AGENTLEDGER_ASK_SANDBOX", None)
        sandbox._AVAILABLE.update({"claude": True, "codex": True})   # as if the probe had passed
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "id_ed25519").write_text("secret")
        (home / ".codex").mkdir()
        (home / ".codex" / "auth.json").write_text("{}")
        os.environ["HOME"] = str(home)
        (self.repo / ".env").write_text("KEY=1")
        (self.tmp / "bin" / "codex").write_text(FAKE_CODEX)
        (self.tmp / "bin" / "codex").chmod(0o755)

    def settings(self, argv):
        return json.loads(argv[argv.index("--settings") + 1])

    def test_claude_runs_bash_in_its_sandbox(self):
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        answer_thread(self.store, self.cid, resolve_backend("claude"))
        argv = self.argv_log()[-1]
        self.assertEqual(argv[argv.index("--tools") + 1:argv.index("--allowedTools")], ["Read", "Grep", "Glob", "Bash"])
        self.assertEqual(argv.count("--tools"), 1)
        self.assertIn("--strict-mcp-config", argv)
        allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        denied = argv[argv.index("--disallowedTools") + 1:argv.index("--permission-mode")]
        self.assertEqual(allowed, ["Read", "Grep", "Glob", "Bash"])
        self.assertEqual(denied, ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        box = self.settings(argv)["sandbox"]
        self.assertTrue(box["enabled"] and box["failIfUnavailable"])
        self.assertFalse(box["allowUnsandboxedCommands"])
        scratch = sandbox.scratch_dir(self.root, "p/r@v1").resolve()
        self.assertEqual(box["filesystem"]["allowWrite"], [str(scratch)])
        self.assertTrue({str(self.root.resolve()), str(self.repo.resolve())} <= set(box["filesystem"]["denyWrite"]))
        shared = Path("/tmp") / f"claude-{os.getuid()}"
        self.assertTrue({str(shared), str(shared.resolve())} <= set(box["filesystem"]["denyWrite"]))
        home = Path(os.environ["HOME"]).resolve()
        for secret in (home / ".ssh", home / ".codex" / "auth.json", self.repo.resolve() / ".env"):
            self.assertIn(str(secret), box["filesystem"]["denyRead"])
        rules = self.settings(argv)["permissions"]["deny"]
        self.assertIn(f"Read(/{home}/.ssh/**)", rules)
        self.assertIn(f"Read(/{self.repo.resolve()}/.env)", rules)
        self.assertEqual(box["network"]["allowedDomains"], [])
        prompt = self.prompts()[-1]
        self.assertIn("Find evidence with Read, Grep and Glob first", prompt)
        self.assertIn("Run commands with Bash only when searching does not turn up the evidence", prompt)
        self.assertIn(str(scratch), prompt)

    def test_codex_uses_a_permissions_profile(self):
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        row = answer_thread(self.store, self.cid, resolve_backend("codex"), choice="codex")
        self.assertEqual(row["body"], "fake codex answer")
        call = json.loads((self.tmp / "argv.log.codex").read_text().splitlines()[-1])
        argv = call["argv"]
        self.assertNotIn("--sandbox", argv)
        self.assertIn('default_permissions="agentledger-ask"', argv)
        self.assertIn('web_search="disabled"', argv)
        self.assertIn("permissions.agentledger-ask.network.enabled=false", argv)
        self.assertIn("mcp_servers={}", argv)
        disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
        self.assertTrue({"apps", "browser_use", "plugins"} <= disabled)   # the apps connector can search the web
        fs = next(a for a in argv if a.startswith("permissions.agentledger-ask.filesystem="))
        scratch = sandbox.scratch_dir(self.root, "p/r@v1").resolve()
        home = Path(os.environ["HOME"]).resolve()
        self.assertIn('":root"="read"', fs)
        self.assertIn(f'"{scratch}"="write"', fs)
        self.assertIn(f'"{home / ".ssh"}"="deny"', fs)
        self.assertEqual(call["tmpdir"], str(scratch))
        self.assertEqual(call["tmpprefix"], str(scratch / "zsh"))   # zsh here-documents go there, not under TMPDIR
        prompt = self.prompts()[-1]
        self.assertIn("rg, sed -n, cat", prompt)
        self.assertIn("Run programs (python, scripts) only when", prompt)

    def test_falls_back_to_read_only_when_the_sandbox_will_not_start(self):
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        os.environ["FAKE_FAIL_SANDBOX"] = "1"
        row = answer_thread(self.store, self.cid, resolve_backend("claude"))
        self.assertTrue(row["body"].startswith("fake claude answer"))
        tried, answered = self.argv_log()[-2:]
        self.assertIn("sandbox", self.settings(tried))
        self.assertNotIn("sandbox", self.settings(answered))                  # read-only, secrets still denied:
        self.assertIn(f"Read(/{Path(os.environ['HOME']).resolve()}/.ssh/**)", self.settings(answered)["permissions"]["deny"])
        self.assertIn("Bash", answered[answered.index("--disallowedTools"):])
        self.assertIn("not run programs in this session", self.prompts()[-1])
        self.assertFalse(sandbox.available("claude"))   # later questions go straight to read-only
        self.assertEqual(answered[answered.index("--tools") + 1:answered.index("--allowedTools")], ["Read", "Grep", "Glob"])

    def test_codex_runs_only_a_profile_it_has_verified(self):
        """Before each run, `codex debug prompt-input` shows what Codex resolved from all its config layers plus Ask's
        overrides; a profile that did not take hold is not used, whatever the config files say."""
        from agentledger.ask import answer_thread
        answer_thread(self.store, self.cid, resolve_backend("codex"), choice="codex")
        verify = [json.loads(l) for l in (self.tmp / "argv.log.verify").read_text().splitlines()]
        self.assertIn('default_permissions="agentledger-ask"', verify[-1])
        self.assertIn("--disable", verify[-1])                               # checked with the same flags as the run
        os.environ["FAKE_CODEX_IGNORE_PROFILE"] = "1"   # e.g. a config layer that wins over -c in some Codex version
        try:
            self.store.reply(self.cid, "and now?", author="carol", role="human")
            answer_thread(self.store, self.cid, resolve_backend("codex"), choice="codex")
        finally:
            os.environ.pop("FAKE_CODEX_IGNORE_PROFILE", None)
        argv = json.loads((self.tmp / "argv.log.codex").read_text().splitlines()[-1])["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")    # last resort: writes nothing
        self.assertFalse(any(a.startswith("default_permissions=") for a in argv))
        self.assertIn("cannot write any file", self.prompts()[-1])

    def test_claude_ignores_project_settings_and_widening_user_settings(self):
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        answer_thread(self.store, self.cid, resolve_backend("claude"))
        argv = self.argv_log()[-1]
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")   # no project hooks or exceptions
        (self.tmp / "claude" / "settings.json").write_text(json.dumps({"sandbox": {"excludedCommands": ["docker"]}}))
        self.assertIn("excludedCommands", sandbox.claude_settings_widen())
        self.assertFalse(sandbox.usable("claude", self.repo))
        self.store.reply(self.cid, "and now?", author="carol", role="human")
        answer_thread(self.store, self.cid, resolve_backend("claude"))
        self.assertNotIn("sandbox", self.settings(self.argv_log()[-1]))     # read-only instead
        (self.tmp / "claude" / "settings.json").write_text(json.dumps({"sandbox": {"excludedCommands": []}, "theme": "x"}))
        self.assertIsNone(sandbox.claude_settings_widen())
        # measured: a user's allowRead reopens a denied folder, allowWrite/allowedDomains add to Ask's lists
        for widening in ({"filesystem": {"allowRead": ["~/.ssh"]}}, {"filesystem": {"allowWrite": ["/x"]}},
                         {"network": {"allowedDomains": ["example.com"]}}):
            (self.tmp / "claude" / "settings.json").write_text(json.dumps({"sandbox": widening}))
            self.assertIsNotNone(sandbox.claude_settings_widen(), widening)

    def test_a_sandbox_that_fails_mid_run_means_answering_read_only(self):
        """Commands refused because the sandbox did not initialize: answer again read-only, not without evidence."""
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        os.environ["FAKE_SANDBOX_INIT_FAIL"] = "1"
        try:
            row = answer_thread(self.store, self.cid, resolve_backend("claude"))
        finally:
            os.environ.pop("FAKE_SANDBOX_INIT_FAIL", None)
        tried, answered = self.argv_log()[-2:]
        self.assertIn("sandbox", self.settings(tried))
        self.assertNotIn("sandbox", self.settings(answered))
        self.assertTrue(row["body"].startswith("fake claude answer"))
        self.assertFalse(sandbox.available("claude"))

    def test_quoting_the_failure_message_is_not_a_sandbox_failure(self):
        """Reading a trace or report that quotes Claude Code's sandbox error, even printing it from Bash, is not one."""
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        os.environ["FAKE_READS_THE_PHRASE"] = "1"
        try:
            row = answer_thread(self.store, self.cid, resolve_backend("claude"))
            self.store.reply(self.cid, "and read-only?", author="carol", role="human")
            os.environ["AGENTLEDGER_ASK_SANDBOX"] = "off"
            answer_thread(self.store, self.cid, resolve_backend("claude"))
        finally:
            os.environ.pop("FAKE_READS_THE_PHRASE", None)
        self.assertTrue(row["body"].startswith("fake claude answer"))
        first, second = self.argv_log()[-2:]
        self.assertIn("sandbox", self.settings(first))            # answered in the sandbox, no read-only retry
        self.assertNotIn("sandbox", self.settings(second))
        os.environ.pop("AGENTLEDGER_ASK_SANDBOX", None)
        self.assertTrue(sandbox.available("claude"))              # and the sandbox stays on for later questions

    def test_scratch_paths_stay_short_for_claude_sockets(self):
        from agentledger import sandbox
        long_key = "some-project/a-rather-long-report-name/with-a-part@v123"
        d = sandbox.scratch_dir(self.root, long_key)
        self.assertEqual(len(d.name), sandbox.TAG_LEN)
        self.assertLessEqual(len(str(sandbox.claude_uid_tmp(d.resolve())).encode()), sandbox.MAX_CLAUDE_TMP)
        self.assertTrue(sandbox.claude_paths_fit())
        self.assertNotEqual(d, sandbox.scratch_dir(self.root, "p/r@v1"))
        pol = sandbox.policy(self.root, long_key, self.repo, self.repo)
        self.assertEqual((pol.scratch / ".key").read_text().splitlines()[0], long_key)

    def test_claude_reads_only_when_its_temp_folder_would_not_fit(self):
        """Past 44 bytes Claude Code would hand Bash the shared /tmp/claude-<uid>; Ask reads only instead."""
        from agentledger.ask import answer_thread
        from agentledger import sandbox
        saved = sandbox.MAX_CLAUDE_TMP
        sandbox.MAX_CLAUDE_TMP = 10
        try:
            self.assertFalse(sandbox.claude_paths_fit())
            answer_thread(self.store, self.cid, resolve_backend("claude"))
        finally:
            sandbox.MAX_CLAUDE_TMP = saved
        argv = self.argv_log()[-1]
        self.assertNotIn("sandbox", self.settings(argv))
        self.assertNotIn("Bash", argv[argv.index("--tools") + 1:argv.index("--allowedTools")])

    def test_off_switch_keeps_ask_read_only(self):
        """Read-only still denies the secrets: Codex through a read-only profile, Claude through Read deny rules."""
        from agentledger.ask import answer_thread
        os.environ["AGENTLEDGER_ASK_SANDBOX"] = "off"
        answer_thread(self.store, self.cid, resolve_backend("codex"), choice="codex")
        call = json.loads((self.tmp / "argv.log.codex").read_text().splitlines()[-1])
        argv = call["argv"]
        self.assertNotIn("--sandbox", argv)
        self.assertIn('default_permissions="agentledger-ask-ro"', argv)
        fs = next(a for a in argv if a.startswith("permissions.agentledger-ask-ro.filesystem="))
        self.assertNotIn('"write"', fs)
        self.assertIn(f'"{Path(os.environ["HOME"]).resolve() / ".ssh"}"="deny"', fs)
        self.assertEqual(call["tmpdir"], os.environ.get("TMPDIR"))              # left alone: nothing to write
        self.assertIn("cannot write any file", self.prompts()[-1])
        self.store.reply(self.cid, "and with claude?", author="carol", role="human")
        answer_thread(self.store, self.cid, resolve_backend("claude"), choice="claude")
        argv = self.argv_log()[-1]
        self.assertNotIn("sandbox", self.settings(argv))
        self.assertIn(f"Read(/{Path(os.environ['HOME']).resolve()}/.ssh/**)", self.settings(argv)["permissions"]["deny"])
        self.assertIn("not run programs in this session", self.prompts()[-1])

    def test_secret_paths_resolve_links_and_skip_missing(self):
        from agentledger import sandbox
        home = Path(os.environ["HOME"])
        (home / ".aws-real").mkdir()
        (home / ".aws").symlink_to(home / ".aws-real")
        (home / ".codex" / "state_5.sqlite").write_text("")
        (home / ".pi" / "agent").mkdir(parents=True)
        (home / ".pi" / "agent" / "auth.json").write_text("{}")
        (home / ".gemini").mkdir(parents=True)
        (home / ".gemini" / "oauth_creds.json").write_text("{}")
        (home / ".gemini" / "antigravity-cli").mkdir()
        (home / ".zsh_sessions").mkdir()
        found = sandbox.secret_paths([self.repo])
        self.assertIn((home / ".zsh_sessions").resolve(), found)              # macOS Terminal's per-window history
        self.assertIn((home / ".codex" / "state_5.sqlite").resolve(), found)   # globbed
        self.assertTrue((home / ".codex" / "sessions").is_dir())              # made first, so it is denied from the start
        self.assertIn((home / ".codex" / "sessions").resolve(), found)
        self.assertIn((home / ".pi" / "agent" / "auth.json").resolve(), found)
        self.assertIn((home / ".pi" / "agent" / "sessions").resolve(), found)
        self.assertIn((home / ".gemini" / "oauth_creds.json").resolve(), found)
        self.assertIn((home / ".gemini" / "antigravity-cli").resolve(), found)
        elsewhere = self.tmp / "elsewhere"
        (elsewhere / "claude-cfg").mkdir(parents=True)
        (elsewhere / "codex-home").mkdir()
        (elsewhere / "codex-home" / "auth.json").write_text("{}")
        (elsewhere / "pi-dir").mkdir()
        (elsewhere / "pi-dir" / "auth.json").write_text("{}")
        (elsewhere / "pi-sessions").mkdir()
        (elsewhere / "ag-home" / "jetski").mkdir(parents=True)
        (elsewhere / "ag-home" / "oauth_creds.json").write_text("{}")
        with mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(elsewhere / "claude-cfg"),
            "CODEX_HOME": str(elsewhere / "codex-home"),
            "PI_CODING_AGENT_DIR": str(elsewhere / "pi-dir"),
            "PI_CODING_AGENT_SESSION_DIR": str(elsewhere / "pi-sessions"),
            "ANTIGRAVITY_HOME": str(elsewhere / "ag-home"),
        }):
            moved = sandbox.secret_paths([])
        self.assertIn((elsewhere / "claude-cfg").resolve(), moved)          # where the credentials really are
        self.assertIn((elsewhere / "codex-home" / "auth.json").resolve(), moved)
        self.assertIn((elsewhere / "codex-home" / "sessions").resolve(), moved)
        self.assertIn((elsewhere / "pi-dir" / "auth.json").resolve(), moved)
        self.assertIn((elsewhere / "pi-dir" / "sessions").resolve(), moved)
        self.assertIn((elsewhere / "pi-sessions").resolve(), moved)
        self.assertIn((elsewhere / "ag-home" / "oauth_creds.json").resolve(), moved)
        self.assertIn((elsewhere / "ag-home" / "jetski").resolve(), moved)
        self.assertIn((home / ".aws-real").resolve(), found)
        self.assertNotIn(home / ".gnupg", found)
        self.assertIn((self.repo / ".env").resolve(), found)

    @unittest.skipUnless(shutil.which("codex") and sys.platform.startswith(("linux", "darwin")),
                         "needs the real codex on Linux or macOS")
    def test_real_codex_sandbox_holds(self):
        """The real `codex sandbox` with Ask's profile: scratch writable, everything else not (no model involved)."""
        from agentledger import sandbox
        os.environ["PATH"] = os.environ["PATH"].split(os.pathsep, 1)[1]   # drop the fake codex
        os.environ["HOME"] = self.saved["HOME"]   # codex keeps helpers under its real home, never under /tmp
        sandbox._AVAILABLE.clear()
        self.assertTrue(sandbox._codex_ok())
        pol = sandbox.policy(self.root, "p/r@v1", self.repo, self.repo)
        self.assertTrue(sandbox.codex_verified(self.repo, pol))
        self.assertTrue(sandbox.codex_verified(self.repo, sandbox.readonly_policy(self.root, self.repo, self.repo)))
        # a profile displaced after Ask's overrides (nothing can follow them in a real run): not taken as Ask's
        for later in ('default_permissions=":danger-full-access"', 'default_permissions=":workspace"'):
            r = subprocess.run(["codex", "debug", "prompt-input", *sandbox.codex_overrides(pol), "-c", later, "."],
                               cwd=self.repo, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertFalse(sandbox.profile_holds(r.stdout, pol), later)
        if shutil.which("zsh"):   # macOS's default shell: here-documents need TMPPREFIX inside the scratch
            env = dict(os.environ, TMPDIR=str(pol.scratch), TMPPREFIX=str(pol.scratch / "zsh"))
            r = subprocess.run(["codex", "sandbox", *sandbox.codex_overrides(pol), "-P", sandbox.codex_profile(pol),
                                "-C", str(self.repo), "--", "zsh", "-c", "cat <<'EOF'\nheredoc-ok\nEOF"],
                               cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.stdout.strip(), "heredoc-ok", r.stderr)


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.saved
        shutil.rmtree(self.tmp)

    def test_setup_creates_a_store_and_status_reports_it(self):
        target = self.tmp / "ledger"
        code, out = run("setup", str(target), "--skills-dir", str(self.tmp / "skills"))
        self.assertEqual(code, 0, out)
        self.assertTrue((target / "agentledger.json").exists())
        self.assertIn("--private", out)
        code, out = run()
        self.assertIn(str(target), out)
        busy = self.tmp / "busy"
        busy.mkdir()
        (busy / "x.txt").write_text("x")
        self.assertEqual(run("setup", str(busy), "--skills-dir", str(self.tmp / "skills"))[0], 2)

    def test_demo_builds_and_refuses_foreign_dirs(self):
        code, out = run("demo", "--dir", str(self.tmp / "demo"), "--no-serve")
        self.assertEqual(code, 0, out)
        self.assertTrue((self.tmp / "demo/projects/demo/benchmark/v002/index.html").exists())
        self.assertEqual(run("demo", "--dir", str(self.tmp / "demo"), "--no-serve")[0], 0)  # rebuilds its own
        other = self.tmp / "mine"
        other.mkdir()
        (other / "keep.txt").write_text("keep")
        with self.assertRaises(SystemExit):
            run("demo", "--dir", str(other), "--no-serve")
        self.assertTrue((other / "keep.txt").exists())


class PrivacyTests(unittest.TestCase):
    """Nothing machine-specific (checkout paths, home directory) ends up in committed store files."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home" / "alice"
        self.home.mkdir(parents=True)
        self.saved = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.root = init_store(self.tmp / "store", name="P")
        self.store = Store(self.root)

    def tearDown(self):
        os.environ["HOME"] = self.saved
        shutil.rmtree(self.tmp)

    def committed_text(self) -> str:
        return "\n".join(f.read_text(errors="replace") for f in (self.root / "projects").rglob("*") if f.is_file() and f.suffix != ".gz")

    def test_local_paths_stay_in_the_ignored_cache(self):
        repo = self.home / "code" / "proj"
        repo.mkdir(parents=True)
        trace = self.home / "session.jsonl"
        trace.write_text(json.dumps({"cwd": str(repo), "note": f"read {self.home}/notes.txt and /home/alicex/y"}) + "\n")
        self.store.publish("p/r", DEMO / "dna-primer.md", traces=[trace],
                           context={"repo": "git@github.com:me/proj.git", "path": str(repo), "branch": "main", "commit": "abc1234"},
                           session={"agent": "claude", "id": "11111111-2222-3333-4444-555555555555", "cwd": str(repo)})
        build(self.store)
        self.assertNotIn(str(self.home), self.committed_text())
        meta = json.loads((self.root / "projects/p/r/v001/meta.json").read_text())
        self.assertEqual(meta["context"], {"repo": "git@github.com:me/proj.git", "branch": "main", "commit": "abc1234"})
        self.assertEqual(meta["session"], {"agent": "claude", "id": "11111111-2222-3333-4444-555555555555"})
        self.assertEqual(self.store.local_info("p/r", 1), {"repo_path": str(repo), "session_cwd": str(repo)})
        self.assertIn(".cache/", (self.root / ".gitignore").read_text())
        stored = gzip.decompress((self.root / "projects/p/r/v001/traces/session.jsonl.gz").read_bytes()).decode()
        self.assertIn('"cwd": "~/code/proj"', stored)
        self.assertIn("read ~/notes.txt", stored)
        self.assertIn("/home/alicex/y", stored)  # only whole path components are rewritten
        self.assertEqual(run("--store", str(self.root), "check")[1].count("home directory"), 0)

    def test_answers_cite_relative_paths(self):
        from agentledger.ask import scrub_paths
        repo = self.home / "code" / "proj"
        text = f"See {self.root}/projects/p/r/v001/report.md:5 and {repo}/src/x.py:40 and {self.home}/notes.txt"
        self.assertEqual(scrub_paths(text, self.root, repo),
                         "See projects/p/r/v001/report.md:5 and src/x.py:40 and ~/notes.txt")

    def test_check_flags_a_leaked_path(self):
        self.store.publish("p/r", DEMO / "dna-primer.md")
        self.store.add_comment("p/r", f"log at {self.home}/run.log", author="me")
        code, out = run("--store", str(self.root), "check")
        self.assertIn("comments.csv: contains a path under your home directory", out)


class ShareTests(unittest.TestCase):
    """One report travels as a file: the reader opens it, comments, asks their own agent; feedback comes back as CSV."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = {k: os.environ.get(k) for k in ("HOME",)}
        os.environ["HOME"] = str(self.tmp / "owner-home")
        self.owner = Store(init_store(self.tmp / "owner", name="Owner", repo="me/private-ledger"))
        trace = self.tmp / "session.jsonl"
        trace.write_text('{"note": "measured 4721 us"}\n')
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v1.md", traces=[trace])
        self.owner.publish("demo/benchmark/dna", DEMO / "dna-primer.md")
        self.owner.publish("demo/other", DEMO / "dna-primer.md")          # must not travel
        self.owner.remember_local("demo/benchmark", 1, {"repo_path": "/somewhere/private"})
        self.owner.save_rows(cm.parse((DEMO / "comments-v1.csv").read_text()))
        build(self.owner)
        self.bundle = self.tmp / "out" / "benchmark.agentledger.zip"

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.tmp)

    def test_bundle_holds_only_that_report(self):
        code, out = run("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.bundle))
        self.assertEqual(code, 0, out)
        names = zipfile.ZipFile(self.bundle).namelist()
        self.assertIn("projects/demo/benchmark/v001/traces/session.jsonl.gz", names)
        self.assertIn("projects/demo/benchmark/dna/v001/report.md", names)
        self.assertFalse([n for n in names if n.startswith("projects/demo/other") or n.startswith(".cache")])
        config = json.loads(zipfile.ZipFile(self.bundle).read("agentledger.json"))
        self.assertNotIn("github", config)
        self.assertNotIn("/somewhere/private", zipfile.ZipFile(self.bundle).read("projects/demo/benchmark/v001/meta.json").decode())
        code, out = run("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.tmp / "lean.zip"), "--no-traces", "--no-comments")
        lean = zipfile.ZipFile(self.tmp / "lean.zip")
        self.assertFalse([n for n in lean.namelist() if "/traces/" in n])
        self.assertEqual(cm.parse(lean.read("projects/demo/benchmark/v001/comments.csv").decode()), [])

    def test_reader_comments_asks_and_sends_feedback(self):
        from agentledger import share
        share.pack(self.owner, "demo/benchmark", self.bundle)
        os.environ["HOME"] = str(self.tmp / "reader-home")
        reader, info = share.unpack(self.bundle)
        self.assertTrue(str(reader.root.resolve()).startswith(str((self.tmp / "reader-home").resolve())))
        self.assertEqual(info["report"], "demo/benchmark")
        row = reader.add_comment("demo/benchmark", "Where does this number come from?", module="results",
                                 quote="Harness out tok", author="dan")
        agent = self.tmp / "agent.py"
        agent.write_text("import sys; p = sys.stdin.read(); print('from trace' if '.cache/projects/demo/benchmark/v001/traces/session.jsonl' in p else 'no trace')")
        code, out = run("--store", str(reader.root), "ask", row["id"], "--cmd", f"{sys.executable} {agent}")
        self.assertEqual(code, 0, out)
        self.assertIn("from trace", out)
        feedback = self.tmp / "feedback.csv"
        self.assertEqual(run("--store", str(reader.root), "comments", "export", "demo/benchmark", "-o", str(feedback))[0], 0)
        # back on the owner's machine
        os.environ["HOME"] = str(self.tmp / "owner-home")
        self.assertEqual(run("--store", str(self.owner.root), "comments", "import", str(feedback))[0], 0)
        mine = [r for r in self.owner.comments() if r["id"] == row["id"] or r["reply_to"] == row["id"]]
        self.assertEqual(len(mine), 2)
        # the owner replies and ships a new version; the reader's own thread survives re-opening
        self.owner.reply("c_demo1", "re-tokenized", author="claude-code")
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v2.md")
        share.pack(self.owner, "demo/benchmark", self.bundle)
        os.environ["HOME"] = str(self.tmp / "reader-home")
        local = reader.add_comment("demo/benchmark", "unsent note", author="dan")
        reader, _ = share.unpack(self.bundle)
        ids = {r["id"] for r in reader.comments()}
        self.assertTrue({local["id"], row["id"]} <= ids)
        self.assertEqual(len(reader.report("demo/benchmark").versions), 2)

    def test_hostile_bundles_are_refused_or_defused(self):
        from agentledger import share
        share.pack(self.owner, "demo/benchmark", self.bundle)
        evil = self.tmp / "evil.agentledger.zip"
        with zipfile.ZipFile(self.bundle) as src, zipfile.ZipFile(evil, "w") as z:
            for n in src.namelist():
                z.writestr(n, src.read(n))
            z.writestr("../outside.txt", "x")
        with self.assertRaises(LedgerError):
            share.unpack(evil, self.tmp / "evil-open")
        self.assertFalse((self.tmp / "outside.txt").exists())
        plain = self.tmp / "plain.zip"
        with zipfile.ZipFile(plain, "w") as z:
            z.writestr("hello.txt", "x")
        with self.assertRaises(LedgerError):
            share.unpack(plain, self.tmp / "plain-open")
        scripted = self.tmp / "scripted.agentledger.zip"
        with zipfile.ZipFile(self.bundle) as src, zipfile.ZipFile(scripted, "w") as z:
            for n in src.namelist():
                data = src.read(n)
                if n == "projects/demo/benchmark/v001/meta.json":
                    meta = json.loads(data)
                    meta["allow_scripts"] = True
                    data = json.dumps(meta).encode()
                if n == "projects/demo/benchmark/v001/report.md":
                    data += b"\n<script>alert(1)</script>\n"
                z.writestr(n, data)
        reader, _ = share.unpack(scripted, self.tmp / "scripted-open")
        page = (reader.root / "projects/demo/benchmark/v001/index.html").read_text()
        self.assertNotIn("alert(1)", page)

    DOTENV = "s3cr3t-value-from-dotenv-XYZ"
    ENV_SECRET = "envtoken-0123456789abcdef"
    GITHUB = "ghp_" + "c" * 36
    ANTHROPIC = "sk-ant-api03-" + "B" * 40
    AWS = "AKIA" + "Q" * 16

    def bundle_texts(self, bundle: Path) -> dict:
        out = {}
        with zipfile.ZipFile(bundle) as z:
            for n in z.namelist():
                data = z.read(n)
                out[n] = (gzip.decompress(data) if n.endswith(".gz") else data).decode("utf-8", "replace")
        return out

    def test_bundle_carries_no_credentials(self):
        """Secrets known on this machine and credential formats never leave in a bundle; the store keeps its files."""
        work = self.tmp / "work"
        work.mkdir()
        (work / ".env").write_text(f"MY_API_KEY={self.DOTENV}\n")
        home = os.environ["HOME"]
        log = self.tmp / "run.log"
        log.write_text(f"export MY_API_KEY={self.DOTENV}\ncurl -H 'Authorization: Bearer {self.ENV_SECRET}' ...\n"
                       f"anthropic={self.ANTHROPIC}\nresult: 4721 us\n")
        raw = self.tmp / f"{SID}.jsonl"   # a whole Claude Code transcript, attached as it is (as before 0.4)
        raw.write_text("\n".join(json.dumps(x) for x in [
            {"type": "session-owner", "accountUuid": "acct-123", "organizationUuid": "org-456", "sessionId": SID},
            {"type": "user", "isMeta": True, "sessionId": SID, "message": {"role": "user", "content": "MEMORY INDEX TEXT"}},
            {"type": "user", "sessionId": SID, "message": {"role": "user", "content": [
                {"type": "text", "text": "measure it <system-reminder>REMINDER TEXT</system-reminder> please"}]}},
            {"type": "assistant", "sessionId": SID, "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "PRIVATE REASONING"},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"GH_TOKEN={self.GITHUB} gh api"}}]}},
        ]) + "\n")
        draft = self.tmp / "v2.md"
        draft.write_text(f"# Benchmark\n\n## Results {{#results}}\n\nRan from {home}/proj with token {self.GITHUB}.\n")
        with mock.patch.dict(os.environ, {"DEMO_TOKEN": self.ENV_SECRET}):
            self.owner.publish("demo/benchmark", draft, traces=[log, raw])
            self.owner.remember_local("demo/benchmark", 2, {"repo_path": str(work)})
            self.owner.add_comment("demo/benchmark", f"my key was {self.AWS}", author="me")
            code, out = run("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.bundle))
        self.assertEqual(code, 0, out)
        texts = self.bundle_texts(self.bundle)
        everything = "\n".join(texts.values())
        for gone in (self.DOTENV, self.ENV_SECRET, self.GITHUB, self.ANTHROPIC, self.AWS, "acct-123", "org-456",
                     "MEMORY INDEX", "REMINDER TEXT", "PRIVATE REASONING", home):
            self.assertNotIn(gone, everything, gone)
        log_text = texts["projects/demo/benchmark/v002/traces/run.log.gz"]
        for kept in ("[REDACTED:MY_API_KEY]", "[REDACTED:DEMO_TOKEN]", "[REDACTED:anthropic-key]", "result: 4721 us"):
            self.assertIn(kept, log_text, kept)
        self.assertIn("measure it", texts[f"projects/demo/benchmark/v002/traces/{SID}.jsonl.gz"])
        self.assertIn("~/proj", texts["projects/demo/benchmark/v002/report.md"])
        self.assertIn("credentials: redacted", out)
        self.assertIn("1 raw agent transcript", out)
        self.assertIn("projects/demo/benchmark/v002/traces/run.log.gz", out)
        marker = json.loads(texts["agentledger-share.json"])
        self.assertEqual(marker["redaction"]["sessions_trimmed"], 1)
        self.assertIn("known secret MY_API_KEY", marker["redaction"]["redacted"])
        # only the bundle changed: the store still holds what was published
        stored = gzip.decompress((self.owner.root / "projects/demo/benchmark/v002/traces/run.log.gz").read_bytes()).decode()
        self.assertIn(self.DOTENV, stored)
        # and the reader still gets a working report
        from agentledger import share
        reader, _ = share.unpack(self.bundle, self.tmp / "reader")
        self.assertEqual(len(reader.report("demo/benchmark").versions), 2)

    def test_share_trims_raw_pi_and_antigravity_transcripts(self):
        raw_pi = self.tmp / "pi-raw.jsonl"
        raw_pi.write_text("\n".join(json.dumps(x) for x in [
            {"type": "session", "version": 3, "id": SID, "cwd": "/w", "parentSession": "/secret/p.jsonl"},
            {"type": "message", "id": "s0", "message": {"role": "system", "content": "PI SYSTEM PROMPT"}},
            {"type": "message", "id": "u1", "message": {"role": "user", "content": "check pi bench"}},
            {"type": "message", "id": "a1", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "PI PRIVATE THOUGHTS"},
                {"type": "text", "text": f"pi token {self.GITHUB} -> 4721 us"}]}},
        ]) + "\n")
        raw_ag = self.tmp / "ag-raw.jsonl"
        raw_ag.write_text("\n".join(json.dumps(x) for x in [
            {"step_index": 0, "source": "SYSTEM", "type": "CONVERSATION_HISTORY", "content": "AG OLD HISTORY"},
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "content": "<ADDITIONAL_METADATA>AG CURSOR</ADDITIONAL_METADATA><USER_REQUEST>check ag bench</USER_REQUEST>"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "thinking": "AG PRIVATE THOUGHTS",
             "content": f"ag key {self.ANTHROPIC} -> 4721 us"},
        ]) + "\n")
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v2.md", traces=[raw_pi, raw_ag])
        code, out = run("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.bundle))
        self.assertEqual(code, 0, out)
        texts = self.bundle_texts(self.bundle)
        everything = "\n".join(texts.values())
        for gone in ("parentSession", "PI SYSTEM PROMPT", "PI PRIVATE THOUGHTS", "AG OLD HISTORY", "AG CURSOR",
                     "AG PRIVATE THOUGHTS", self.GITHUB, self.ANTHROPIC):
            self.assertNotIn(gone, everything, gone)
        for kept in ("check pi bench", "check ag bench", "[REDACTED:github-token]", "[REDACTED:anthropic-key]"):
            self.assertIn(kept, everything, kept)
        marker = json.loads(texts["agentledger-share.json"])
        self.assertEqual(marker["redaction"]["sessions_trimmed"], 2)

    def test_clean_bundle_says_so_and_keeps_bytes(self):
        code, out = run("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.bundle))
        self.assertEqual(code, 0, out)
        self.assertIn("credentials: none found", out)
        with zipfile.ZipFile(self.bundle) as z:
            self.assertEqual(z.read("projects/demo/benchmark/v001/report.md"),
                             (self.owner.root / "projects/demo/benchmark/v001/report.md").read_bytes())

    def test_binary_file_with_a_credential_is_not_shared(self):
        blob = self.tmp / "dump.bin"
        blob.write_bytes(b"\x00\x01binary " + self.GITHUB.encode() + b"\x00")
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v2.md", assets=[blob])
        code, out, err = run_err("--store", str(self.owner.root), "share", "demo/benchmark", "-o", str(self.bundle))
        self.assertNotEqual(code, 0)
        self.assertIn("dump.bin", err)
        self.assertIn("github-token", err)
        self.assertNotIn(self.GITHUB, out + err)
        self.assertFalse(self.bundle.exists())

    def test_reader_is_told_how_to_reproduce(self):
        from agentledger import share
        from agentledger.cli import reproduce_lines
        repo = self.tmp / "proj"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "one")
        commit = git("rev-parse", "--short", "HEAD")
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v2.md", context={
            "repo": "https://github.com/me/proj.git", "branch": "main", "commit": commit, "dirty": False,
            "path": str(repo)})
        share.pack(self.owner, "demo/benchmark", self.bundle)
        reader, _ = share.unpack(self.bundle, self.tmp / "reader")
        steps = "\n".join(reproduce_lines(reader, reader.report("demo/benchmark")))
        self.assertIn(f"https://github.com/me/proj.git @ {commit}", steps)
        self.assertIn(f"git clone https://github.com/me/proj.git proj && git -C proj checkout {commit}", steps)
        self.assertIn("link demo/benchmark proj", steps)
        self.assertNotIn(str(repo), steps)
        code, out = run("--store", str(reader.root), "link", "demo/benchmark", str(repo))
        self.assertEqual(code, 0, out)
        self.assertIn("the commit the report describes", out)
        git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "two")
        code, out = run("--store", str(reader.root), "link", "demo/benchmark", str(repo))
        self.assertIn(f"checkout {commit}", out)

    def test_link_points_ask_at_a_checkout(self):
        from agentledger.ask import build_prompt
        repo = self.tmp / "my-checkout"
        repo.mkdir()
        self.assertEqual(run("--store", str(self.owner.root), "link", "demo/benchmark", str(repo))[0], 0)
        _, cwd = build_prompt(self.owner, "c_demo1")
        self.assertEqual(cwd, repo.resolve())

    def test_link_carries_to_later_versions(self):
        from agentledger.ask import build_prompt
        repo = self.tmp / "my-checkout"
        repo.mkdir()
        self.assertEqual(run("--store", str(self.owner.root), "link", "demo/benchmark", str(repo))[0], 0)
        self.owner.publish("demo/benchmark", DEMO / "benchmark-v2.md")  # published after the link, with no checkout
        latest = self.owner.report("demo/benchmark").latest.number
        self.assertEqual(self.owner.local_info("demo/benchmark", latest).get("repo_path"), None)
        row = self.owner.add_comment("demo/benchmark", "on the new version", author="dan")
        _, cwd = build_prompt(self.owner, row["id"])
        self.assertEqual(cwd, repo.resolve())


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        root = init_store(self.tmp / "store", name="Srv")
        self.store = Store(root)
        self.store.publish("p/r", DEMO / "dna-primer.md")
        build(self.store)
        self.httpd = serve(self.store, port=0, quiet=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp)

    def post(self, rows, headers):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/__agentledger/comments", data=json.dumps({"rows": rows}).encode(),
                                     headers={"Content-Type": "application/json", **headers}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_save_requires_header_and_same_origin(self):
        row = {"id": "c_x", "report": "p/r", "version": "1", "body": "hi", "author": "me", "created": "2026-01-01T00:00:00Z"}
        self.assertEqual(self.post([row], {})[0], 403)
        self.assertEqual(self.post([row], {"X-AgentLedger": "1", "Origin": "http://evil.example"})[0], 403)
        status, body = self.post([row], {"X-AgentLedger": "1", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["changed"], 1)
        self.assertIn("c_x", (self.store.root / "projects/p/r/v001/comments.csv").read_text())
        self.assertIn("c_x", (self.store.root / "projects/p/r/v001/index.html").read_text())
        status, body = self.post([dict(row, report="p/nope")], {"X-AgentLedger": "1"})
        self.assertEqual(status, 400)


class SyncButtonTests(unittest.TestCase):
    """The page's Sync button: save, pull, commit and push the store, for the machine that runs it only."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        root = init_store(self.tmp / "store", name="Srv")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "owner@example.com")
        self.git("config", "user.name", "owner")
        self.store = Store(root)
        self.store.publish("p/r", DEMO / "dna-primer.md")
        build(self.store)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.servers = []

    def tearDown(self):
        for httpd in self.servers:
            httpd.shutdown()
            httpd.server_close()
        shutil.rmtree(self.tmp)

    def git(self, *argv, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.tmp / "store"), *argv], capture_output=True, text=True).stdout

    def start(self, **kw):
        httpd = serve(self.store, port=0, quiet=True, **kw)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.servers.append(httpd)
        return httpd.server_address[1]

    def call(self, port, path, body=None, host=None):
        headers = {"X-AgentLedger": "1", "Content-Type": "application/json", **({"Host": host} if host else {})}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def row(self, cid="c_s1", body="please re-check the primer"):
        return {"id": cid, "report": "p/r", "version": "1", "body": body, "author": "dan", "role": "human",
                "created": "2026-01-01T00:00:00Z", "updated": "2026-01-01T00:00:00Z"}

    def test_sync_saves_commits_and_pushes(self):
        port = self.start()
        status, ping = self.call(port, "/__agentledger/ping")
        self.assertTrue(ping["sync"])
        status, body = self.call(port, "/__agentledger/sync", {"rows": [self.row()], "author": "dan", "report": "p/r"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["pushed"])
        self.assertEqual(body["committed"], "review: p/r v1 by dan")
        self.assertIn("c_s1", {r["id"] for r in body["rows"]})
        self.assertIn("review: p/r v1 by dan", self.git("--git-dir", str(self.remote), "log", "--oneline", "main", cwd=self.tmp))
        status, st = self.call(port, "/__agentledger/git")
        self.assertEqual((st["changed"], st["ahead"]), (0, 0))
        status, again = self.call(port, "/__agentledger/sync", {"rows": [], "report": "p/r"})
        self.assertTrue(again.get("up_to_date"))
        self.assertIsNone(again["committed"])

    def test_sync_pulls_what_others_pushed(self):
        other = self.tmp / "teammate"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(other)], check=True)
        mate = Store(other)
        mate.save_rows([self.row("c_mate", "teammate's question")])
        self.git("add", "-A", cwd=other)
        self.git("-c", "user.email=m@example.com", "-c", "user.name=mate", "commit", "-q", "-m", "mate", cwd=other)
        self.git("push", "-q", cwd=other)
        port = self.start()
        status, body = self.call(port, "/__agentledger/sync", {"rows": [self.row()], "author": "dan", "report": "p/r"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["pulled"], 1)
        self.assertTrue(body["pushed"])
        self.assertTrue({"c_mate", "c_s1"} <= {r["id"] for r in body["rows"]})

    def test_only_this_machine_can_sync(self):
        port = self.start(share=True)
        status, ping = self.call(port, "/__agentledger/ping", host="192.168.7.7")   # a teammate on the LAN
        self.assertFalse(ping["sync"])
        status, body = self.call(port, "/__agentledger/sync", {"rows": [self.row()]}, host="192.168.7.7")
        self.assertEqual(status, 403)
        self.assertEqual(self.call(port, "/__agentledger/git", host="192.168.7.7")[0], 403)
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")

    def test_failed_push_keeps_the_comments_and_says_why(self):
        self.git("remote", "set-url", "origin", "https://owner:supersecret123@127.0.0.1:9/nowhere.git")
        self.git("branch", "--unset-upstream")
        port = self.start()
        status, body = self.call(port, "/__agentledger/sync", {"rows": [self.row()], "author": "dan", "report": "p/r"})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["stage"], "push")
        self.assertIn("c_s1", (self.store.root / "projects/p/r/v001/comments.csv").read_text())
        self.assertEqual(body["committed"], "review: p/r v1 by dan")
        self.assertNotIn("supersecret123", json.dumps(body))

    def test_status_shows_the_remote_and_what_waits(self):
        code, out = run("--store", str(self.store.root))
        self.assertIn("remote.git (branch main): nothing waiting to push", out)
        self.store.save_rows([self.row()])
        code, out = run("--store", str(self.store.root))
        self.assertIn("changed file(s), run agentledger sync", out)
        self.git("remote", "remove", "origin")
        self.assertIn("no remote yet", run("--store", str(self.store.root))[1])

    def test_commit_message_names_the_reviewed_reports(self):
        from agentledger.gitsync import remote_label, review_message
        self.assertEqual(review_message(["projects/a/b/v002/comments.csv", "projects/a/b/v002/index.html"], "ann"),
                         "review: a/b v2 by ann")
        self.assertEqual(review_message(["projects/a/v001/report.md"]), "agentledger: update")
        self.assertEqual(remote_label("git@github.com:me/ledger.git"), "me/ledger")
        self.assertEqual(remote_label("https://tok@github.com/me/ledger"), "me/ledger")


if __name__ == "__main__":
    unittest.main()
