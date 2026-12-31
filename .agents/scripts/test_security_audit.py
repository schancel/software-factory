#!/usr/bin/env python3
"""security_audit.py believes only what it has checked. Agents here are small shell scripts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["AUDIT_QUOTA_WAIT"] = "0"
import security_audit as sa  # noqa: E402

CODE = "#!/bin/bash\n# prints the double of its argument\necho $(( $1 * 3 ))\n"
FIX = "--- a/double.sh\n+++ b/double.sh\n@@ -1,3 +1,3 @@\n #!/bin/bash\n # prints the double of its argument\n-echo $(( $1 * 3 ))\n+echo $(( $1 * 2 ))\n"
POC = 'case $(bash "$SRC/double.sh" 2) in 4) exit 20;; 6) exit 10;; esac\nexit 1\n'
FINDING = {"title": "triples", "severity": "high", "where": ["double.sh:3"], "claim": "3 not 2", "attack": "double.sh 2 gives 6"}

AGENT = r'''
import json, os, re, sys
from pathlib import Path
here, prompt, name = Path.cwd(), sys.argv[1], sys.argv[2]
plan = json.loads(Path(os.environ["HOME"], "plan.json").read_text())
job = here.relative_to(next(p for p in here.parents if (p / "pins.json").exists())).parts[0]
seen = here / "seen"; n = int(seen.read_text()) if seen.exists() else 0; seen.write_text(str(n + 1))
steps = plan.get(f"{job}/{name}") or plan[job]
step = steps[min(n, len(steps) - 1)]
if job == "merge" and step == "ids":
    step = {"groups.json": {"groups": [sorted(set(re.findall(r'"id": "([^"]+)"', prompt)))]}}
for file, content in step.items():
    if file == "say":
        print(json.dumps(content))
    else:
        (here / file).write_text(content if isinstance(content, str) else json.dumps(content))
'''


class Bench:
    def __init__(self, plan: dict, **target) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.root, repo = root, root / "repo"
        repo.mkdir()
        (repo / "double.sh").write_text(CODE)
        (root / "agent.py").write_text(AGENT)
        (root / "plan.json").write_text(json.dumps(plan))
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for a in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run([*git, *a], check=True)
        fake = {n: {"start": [sys.executable, str(root / "agent.py"), "{prompt}", n], "resume": [sys.executable, str(root / "agent.py"), "{prompt}", n]} for n in ("a", "b")}
        self.target = root / "t" / "target.json"
        sa.save(self.target, {"name": "T", "sources": [{"repo": str(repo), "ref": "HEAD"}], "harnesses": fake, "hunters": ["a"], "reviewers": ["a", "b"],
                              "about": "", "counts": "", "proof": "", "auto": [{"globs": ["**/*.sh"]}]} | target)

    def run(self, seeded=False):
        old = os.environ["HOME"]
        os.environ["HOME"] = str(self.root)
        try:
            audit = sa.Audit(self.target, seeded, False)
            code = audit.run([])
        finally:
            os.environ["HOME"] = old
        return audit, code, sa.load(audit.dir / "results.json")

    def close(self):
        subprocess.run(["chmod", "-R", "u+w", str(self.root)], check=False)
        self.tmp.cleanup()


def hunts(*findings):
    return {"findings.json": {"findings": list(findings), "checked": [{"where": "double.sh:1-3", "what": "all"}]}}


STANDS = {"verdict.json": {"verdict": "STANDS", "reason": "it does", "severity": "low"}}
PROOF = {"poc.sh": POC, "fix.diff": FIX, "proof.json": {"result": "PROOF", "why": "6"}}


def status(plan: dict, **target) -> tuple[str, dict]:
    b = Bench(plan, **target)
    try:
        audit, code, results = b.run()
        assert code == 0 and len(results) == 1, (code, results)
        assert not (audit.src / "double.sh").stat().st_mode & 0o222, "the source must be read-only"
        return results[0]["proof"]["status"], results[0]
    finally:
        b.close()


def main() -> None:
    can_confirm = bool(shutil.which("sandbox-exec") or shutil.which("bwrap") and subprocess.run(sa.sandboxed(["true"], Path(tempfile.gettempdir()))).returncode == 0)
    if can_confirm:
        got, r = status({"hunt": [hunts(FINDING)], "refute": [STANDS], "prove": [PROOF]})
        assert got == "PROVEN" and r["verdict"]["by"] == "b" and r["proof"]["by"] == "a", r
        # Proofs that must not be believed: always "shown", a fix that changes nothing, a broken build, writing outside.
        for change in ({"poc.sh": "exit 10\n"}, {"fix.diff": FIX.replace("* 2 ))", "* 3 )) ")}, {"poc.sh": "exit 1\n"},
                       {"poc.sh": 'touch "$HOME/outside" || exit 3\n' + POC}, {"fix.diff": "nonsense"}):
            got, r = status({"hunt": [hunts(FINDING)], "refute": [STANDS], "prove": [PROOF | change]})
            assert got == "UNPROVEN", (change, r)
        # A failed proof goes back to the agent, which may repair it.
        assert status({"hunt": [hunts(FINDING)], "refute": [STANDS], "prove": [PROOF | {"poc.sh": "exit 1\n"}, PROOF]})[0] == "PROVEN"
    else:
        print("no working sandbox here: proofs are not tested")
    # A refutation needs real lines.
    refuted = {"verdict.json": {"verdict": "REFUTED", "reason": "no", "severity": "low", "where": ["double.sh:2"]}}
    assert status({"hunt": [hunts(FINDING)], "refute": [refuted]})[0] == "REFUTED"
    vague = {"verdict.json": {"verdict": "REFUTED", "reason": "no", "severity": "low", "where": ["double.sh:99"]}}
    b = Bench({"hunt": [hunts(FINDING)], "refute": [vague]})
    audit, code, results = b.run()
    assert code == 1 and results == [] and "past the end" in audit.failed[0] and "NOT COVERED" in (audit.dir / "REPORT.md").read_text()
    b.close()
    # Findings must point into the source; an early stop and an exhausted quota are retried; two finders are merged.
    bad = hunts(FINDING | {"where": ["../plan.json:1"]})
    quota = {"say": {"type": "error", "message": "You've hit your usage limit"}}
    no = {"proof.json": {"result": "NO_PROOF", "why": "cannot"}}
    b = Bench({"hunt/a": [bad, {}, hunts(FINDING)], "hunt/b": [*[quota] * 6, hunts(FINDING)], "merge": [{"groups.json": {"groups": []}}, "ids"], "refute": [STANDS], "prove": [no]}, hunters=["a", "b"])
    _, code, results = b.run()
    assert code == 0 and len(results) == 1 and len(results[0]["reports"]) == 2 and results[0]["proof"]["status"] == "UNPROVEN", results
    seen = [p.read_text() for p in b.root.glob("t/runs/*/hunt/*/*/seen")]
    b.run()
    assert seen == [p.read_text() for p in b.root.glob("t/runs/*/hunt/*/*/seen")], "a finished job must not run again"
    b.close()
    # A refusal is a gap in the coverage, never a clean result, and is not argued with.
    b = Bench({"hunt/a": [{"findings.json": {"declined": "will not"}}], "hunt/b": [hunts()]}, hunters=["a", "b"])
    audit, code, results = b.run()
    assert code == 1 and results == [] and "a declined: will not" in (audit.dir / "REPORT.md").read_text()
    assert [p.read_text() for p in b.root.glob("t/runs/*/hunt/*/a/seen")] == ["1"]
    b.close()
    # Text about limits inside a transcript is not a quota problem.
    assert sa.read_output('{"type":"item","thread_id":"x","text":"checks the rate limit"}\n', "") == ("x", "")
    # Planted bugs are matched by place.
    b = Bench({"hunt/a": [hunts(FINDING)], "hunt/b": [hunts()]}, hunters=["a", "b"], auto=[], slices=[{"id": "s", "title": "s", "files": ["double.sh:1-3"]}])
    seeds = b.target.parent / "seeds"
    sa.save(seeds / "seeds.json", [{"id": "x", "slice": "s", "what": "w", "diff": "x.diff"}])
    (seeds / "x.diff").write_text(FIX.replace("* 2 ))", "* 9 ))"))
    audit, code, _ = b.run(seeded=True)
    score = sa.load(audit.dir / "score.json")
    assert code == 0 and list(score["rows"][0]["found"]) == ["a"] and "* 9" in (audit.src / "double.sh").read_text(), score
    b.close()
    print("security_audit: all checks passed")


if __name__ == "__main__":
    main()
