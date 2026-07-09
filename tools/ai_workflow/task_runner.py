#!/usr/bin/env python3
"""Task runner — drives a slice's tasks through the bounded dev loop.

The runner is a state machine, not a judge (see
docs/conventions/task-workflow.md — the canonical contract). Per task, in
order: branch → code-writer → code-tester loop (cap 3) → code-reviewer loop
(cap 2) → ff-merge → checkpoint. Judgment calls go to fresh consult sessions;
anything neither can resolve becomes a bail-out (bailout.json + exit 3) for
the /run-slice session to handle.

Every spawned agent must end by writing the verdict JSON file named in its
dispatch prompt. The runner's own execution state lives in <slice>/state.json
(written atomically; the runner is its only writer) and doubles as the resume
point and the consult sessions' decision substrate.

Usage:
    task_runner.py run <slice-dir> [--resume] [--no-checkpoint] [--dry-run]
    task_runner.py status <slice-dir>

Exit codes: 0 slice complete · 3 bailed (bailout.json written) ·
2 usage/precondition error · 1 unexpected error.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_session import StreamResult, run_claude  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent

# ---------------------------------------------------------------------------
# Configuration (the project-specific customization point)
# ---------------------------------------------------------------------------

PROJECT_DIRS = {
    "root": REPO_ROOT,
    "controller": REPO_ROOT / "controller",
    "worker": REPO_ROOT / "worker",
    "bot": REPO_ROOT / "bot",
    "contracts": REPO_ROOT / "packages" / "kubecoder-contracts",
    "vscode-extension": REPO_ROOT / "vscode-extension",
}

MODELS = {"code-tester": "sonnet", "test-agent": "sonnet", "consult": "opus"}

TIMEOUTS = {
    "code-writer": 7200,
    "code-tester": 7200,
    "code-reviewer": 3600,
    "test-agent": 7200,
    "consult": 1800,
}

TEST_ROUND_CAP = 3
REVIEW_ROUND_CAP = 2
VERIFICATION_ROUND_CAP = 3

# Ephemeral sessions must not pay the 1-hour cache-write premium.
SPAWN_ENV = {"FORCE_PROMPT_CACHING_5M": "1"}

VERDICTS = {
    "code-writer": {"done", "blocked", "missing-task"},
    "code-tester": {"clean", "issues", "blocked"},
    "code-reviewer": {"signoff", "issues", "critical"},
    "test-agent": {"clean", "findings", "blocked"},
}


class Bailout(Exception):
    def __init__(self, reason: str, task: str | None = None,
                 details: str = "", consult: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.task = task
        self.details = details
        self.consult = consult


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _read_json(path: Path) -> dict | None:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Dispatch prompts. Role contracts live in the agent definitions; prompts
# carry only instance data. Consults run bare, so their prompt is the protocol.
# ---------------------------------------------------------------------------

WRITER_PROMPT = """\
You are implementing task {task_id} of slice {slice_name}.
Task folder: {task_dir}

Read task.json and plan.md there, then implement the task in this project.
When done: commit all your work (code in this repo; task-folder artifacts in the
specs repo, staged by name), write {task_dir}/focus_notes.md for the code-tester
(what to exercise, where to focus — hints, not instructions), then write your
verdict to {verdict_path}.
"""

WRITER_RETRY_NOTE = """\
A previous attempt at this task hit the tester-round limit. {prior_state}
Complete the task, and test your own work thoroughly before handing back —
there will be no separate tester round before review.
"""

WRITER_FIX_PROMPT = """\
The code-tester could not close all issues itself. Read {results_path} and fix
the non-trivial issues it reports. Commit your fixes, update focus_notes.md if
the focus changed, then write your verdict to {verdict_path}.
"""

WRITER_REVIEW_FIX_PROMPT = """\
The code-reviewer found issues with the task's branch. Read {review_path} and
resolve every finding (the reviewer describes problems; the fix design is
yours). Commit your fixes, then write your verdict to {verdict_path}.
"""

TESTER_PROMPT = """\
You are testing task {task_id} of slice {slice_name} (branch {branch}, test
round {round}). Task folder: {task_dir}

The task's requirements are task.json's summary plus the acceptance criteria in
{slice_dir}/acceptance_criteria.json that touch this project. The writer left
hints in focus_notes.md — treat them as hints only; test from your own reading
of the change (git diff {merge_base}..HEAD shows the branch).

Fix-and-commit what is simple (lint findings, clear stack traces) and report
only a count. Write non-trivial findings to {task_dir}/test_results_r{round}.md.
Then write your verdict to {verdict_path}.
"""

REVIEWER_PROMPT = """\
Review the complete branch diff for task {task_id} of slice {slice_name}
(review round {round}): git diff {merge_base}..HEAD on branch {branch}.

The requirements are {task_dir}/task.json plus the relevant acceptance criteria
in {slice_dir}/acceptance_criteria.json. Do not read plan.md — you review the
change against its requirements, not against the plan.

Write your review to {task_dir}/code_review_r{round}.md and your verdict to
{verdict_path}.
"""

TEST_AGENT_PROMPT = """\
Final verification for slice {slice_name} (round {round}). All tasks are merged
on {base_branch}.

Read {slice_dir}/acceptance_criteria.json and {slice_dir}/verification.json,
then run every affected project's full test suite (each project's CLAUDE.md and
docs state its commands). Verify what the criteria let you verify from the
sandbox — live-deploy checks are out of scope.

Write non-trivial findings to {slice_dir}/test_findings.md (state the owning
project per finding). Then write your verdict to {verdict_path}.
"""

CONSULT_PROMPT = """\
You are the workflow consult for slice {slice_name}. The task runner hit a
decision point it does not decide itself.

Situation: {situation}
{task_line}Slice folder: {slice_dir} (state.json holds the run history)

Investigate as needed — read the material below, the task folder, git log/diff.
{material}

Choose exactly one action:
{actions}

Write {verdict_path} as JSON:
  {{"outcome": "<action>", "summary": "<your reasoning, 1-5 sentences>"}}
Optionally write a longer write-up next to it as {consult_md_name}.
"""

CHECKPOINT_SITUATION = """\
Task {task_id} just merged. Do an honest check of where the slice stands: does
the remaining task breakdown still match reality after this merge? If upcoming
tasks need adjusting (premises changed by the merged work, a gap appeared, work
became unnecessary), edit or add task folders directly under {tasks_dir}
(follow the tasks/NNN_slug layout with task.json; commit specs-repo changes by
name) and answer `amend`. If everything holds, answer `proceed`.\
"""


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

class Runner:
    def __init__(self, slice_dir: Path, resume: bool, checkpoint: bool):
        self.slice_dir = slice_dir.resolve()
        self.slice_name = self.slice_dir.name
        self.tasks_dir = self.slice_dir / "tasks"
        self.state_path = self.slice_dir / "state.json"
        self.resume = resume
        self.checkpoint = checkpoint
        self.state: dict = {}

    # -- state ---------------------------------------------------------------

    def _save_state(self) -> None:
        self.state["updated_at"] = _now_iso()
        tmp = self.state_path.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2)
            f.write("\n")
        os.replace(tmp, self.state_path)

    def _task_state(self, task_id: str) -> dict:
        return self.state["tasks"].setdefault(task_id, {
            "status": "pending", "stage": None, "branch": None,
            "writer_session": None, "writer_rounds": 0, "test_rounds": 0,
            "review_rounds": 0, "last_writer_commit": None,
        })

    def _record(self, task: str | None, role: str, round_: int,
                outcome: str, summary: str, session: str | None,
                duration_s: int) -> None:
        self.state["history"].append({
            "ts": _now_iso(), "task": task, "role": role, "round": round_,
            "outcome": outcome, "summary": summary, "session": session,
            "duration_s": duration_s,
        })
        self._save_state()

    def log(self, msg: str) -> None:
        ts = datetime.now(UTC).strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", flush=True)

    # -- git -----------------------------------------------------------------

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
        )
        if check and result.returncode != 0:
            raise Bailout(
                "protocol_failure", details=(
                    f"git {' '.join(args)} failed:\n{result.stderr.strip()}"
                ),
            )
        return result.stdout.strip()

    def _current_branch(self) -> str:
        return self.git("rev-parse", "--abbrev-ref", "HEAD")

    def _worktree_dirty(self) -> bool:
        return bool(self.git("status", "--porcelain"))

    def _auto_commit_strays(self, task_id: str, who: str) -> None:
        if self._worktree_dirty():
            self.git("add", "-A")
            self.git("commit", "-m",
                     f"task {task_id}: auto-commit {who} leftovers (runner)")
            self.log(f"[task {task_id}] auto-committed {who} leftover changes")

    # -- task discovery --------------------------------------------------------

    def discover_tasks(self) -> list[Path]:
        if not self.tasks_dir.is_dir():
            return []
        dirs = sorted(
            d for d in self.tasks_dir.iterdir()
            if d.is_dir() and re.match(r"^\d{3}_", d.name)
        )
        return dirs

    def _load_task_meta(self, task_dir: Path) -> dict:
        meta = _read_json(task_dir / "task.json")
        if not meta or meta.get("project") not in PROJECT_DIRS:
            raise Bailout(
                "protocol_failure", task=task_dir.name,
                details=f"{task_dir}/task.json missing or has an invalid project",
            )
        return meta

    # -- session spawning ------------------------------------------------------

    def _spawn(self, role: str, prompt: str, cwd: Path, verdict_path: Path,
               task_id: str | None, round_: int,
               agent: str | None = None,
               resume_session: str | None = None) -> tuple[dict, str | None]:
        """Run one session; return (verdict, session_id).

        A session failure, timeout, or missing/invalid verdict raises Bailout
        via the caller's policy — here it returns outcome="blocked" with the
        failure described, which callers route to a consult.
        """
        label = f"[task {task_id}] [{role}]" if task_id else f"[{role}]"
        self.log(f"{label} session starting"
                 + (" (resume)" if resume_session else ""))
        verdict_path.unlink(missing_ok=True)

        t0 = time.monotonic()
        try:
            returncode, result = run_claude(
                prompt=prompt,
                cwd=str(cwd),
                timeout=TIMEOUTS[role],
                agent=agent,
                model=MODELS.get(role),
                resume_session=resume_session,
                extra_env=SPAWN_ENV,
                progress=lambda line: print(f"    {label} {line}", flush=True),
            )
        except subprocess.TimeoutExpired:
            raise Bailout(
                "timeout", task=task_id,
                details=f"{role} exceeded {TIMEOUTS[role]}s",
            ) from None
        duration_s = int(time.monotonic() - t0)

        session_id = result.session_id if isinstance(result, StreamResult) else None
        verdict = _read_json(verdict_path)
        if returncode != 0 or verdict is None or (
            role in VERDICTS and verdict.get("outcome") not in VERDICTS[role]
        ):
            detail = (
                f"{role} session ended rc={returncode}; verdict file "
                f"{verdict_path.name} "
                + ("missing/unparseable" if verdict is None
                   else f"invalid outcome {verdict.get('outcome')!r}")
            )
            verdict = {"outcome": "blocked", "summary": detail,
                       "_protocol_failure": True}
        outcome = verdict.get("outcome", "blocked")
        self.log(f"{label} → {outcome}: {verdict.get('summary', '')[:160]}")
        self._record(task_id, role, round_, outcome,
                     verdict.get("summary", ""), session_id, duration_s)
        return verdict, session_id

    def _consult(self, situation: str, actions: dict[str, str],
                 material: list[Path], task_id: str | None) -> dict:
        """Spawn a fresh consult session; return its verdict (validated)."""
        n = self.state["consult_seq"] = self.state.get("consult_seq", 0) + 1
        self._save_state()
        base = (self.tasks_dir / task_id) if task_id else self.slice_dir
        verdict_path = base / f"consult_{n}.json"
        task_line = (
            f"Task: {task_id} — folder {self.tasks_dir / task_id}\n"
            if task_id else ""
        )
        prompt = CONSULT_PROMPT.format(
            slice_name=self.slice_name,
            situation=situation,
            task_line=task_line,
            slice_dir=self.slice_dir,
            material="\n".join(f"- {p}" for p in material) or "- (state.json only)",
            actions="\n".join(f"- `{a}` — {why}" for a, why in actions.items()),
            verdict_path=verdict_path,
            consult_md_name=f"consult_{n}.md",
        )
        verdict, _ = self._spawn(
            "consult", prompt, REPO_ROOT, verdict_path, task_id, n,
        )
        if verdict.get("outcome") not in actions:
            raise Bailout(
                "protocol_failure", task=task_id, consult=str(verdict_path),
                details=f"consult chose {verdict.get('outcome')!r}, "
                        f"offered {sorted(actions)}",
            )
        if verdict["outcome"] == "bail":
            raise Bailout(
                "consult_bail", task=task_id, consult=str(verdict_path),
                details=verdict.get("summary", ""),
            )
        return verdict

    # -- the task loop ---------------------------------------------------------

    def run_task(self, task_dir: Path) -> None:
        task_id = task_dir.name
        meta = self._load_task_meta(task_dir)
        ts = self._task_state(task_id)
        project_dir = PROJECT_DIRS[meta["project"]]
        branch = f"task/{self.slice_name.split('_')[0]}-{meta.get('id', task_id[:3])}"
        base = self.state["base_branch"]

        self.log(f"[task {task_id}] start (project={meta['project']}, "
                 f"branch={branch})")

        # Branch setup (fresh or resume).
        existing = self.git("branch", "--list", branch)
        if ts["status"] == "pending" or not existing:
            if existing:
                self.git("checkout", base)
                self.git("branch", "-D", branch)
            self.git("checkout", "-b", branch, base)
            ts.update(status="in_progress", stage="writer", branch=branch)
        else:
            self.git("checkout", branch)
            self.git("reset", "--hard", "HEAD")
            self.log(f"[task {task_id}] resuming at stage {ts['stage']}")
        self._save_state()

        merge_base = self.git("merge-base", base, branch)

        def writer_verdict_path(r: int) -> Path:
            return task_dir / f"writer_result_r{r}.json"

        def initial_writer_prompt(verdict_path: Path) -> str:
            return WRITER_PROMPT.format(
                task_id=task_id, slice_name=self.slice_name,
                task_dir=task_dir, verdict_path=verdict_path,
            )

        def spawn_writer(build_prompt, fresh: bool) -> dict:
            """build_prompt(verdict_path) → prompt; the round number is
            allocated here so prompt and expected verdict file always agree."""
            ts["writer_rounds"] += 1
            r = ts["writer_rounds"]
            self._save_state()
            verdict, session = self._spawn(
                "code-writer", build_prompt(writer_verdict_path(r)),
                project_dir, writer_verdict_path(r),
                task_id, r, agent="code-writer",
                resume_session=None if fresh else ts["writer_session"],
            )
            if fresh and session:
                ts["writer_session"] = session
            self._auto_commit_strays(task_id, "writer")
            ts["last_writer_commit"] = self.git("rev-parse", "HEAD")
            self._save_state()
            return verdict

        def handle_blocked(verdict: dict, role: str) -> str:
            """Route a blocked/protocol verdict through a consult. Returns
            'retry' (allowed once per role+task) or raises Bailout."""
            key = f"_retried_{role}"
            actions = {"bail": "stop the slice and hand this to the orchestrator"}
            if not ts.get(key):
                actions["retry"] = "run the same agent once more, fresh"
            choice = self._consult(
                f"The {role} reported `blocked`: {verdict.get('summary', '')}",
                actions,
                [task_dir], task_id,
            )
            ts[key] = True
            self._save_state()
            return choice["outcome"]

        # ---- write stage ----
        if ts["stage"] == "writer":
            verdict = spawn_writer(initial_writer_prompt, fresh=True)
            while verdict["outcome"] == "blocked":
                handle_blocked(verdict, "code-writer")  # returns retry or raises
                verdict = spawn_writer(initial_writer_prompt, fresh=True)
            if verdict["outcome"] == "missing-task":
                raise Bailout("missing-task", task=task_id,
                              details=verdict.get("summary", ""))
            ts["stage"] = "testing"
            self._save_state()

        # ---- test loop ----
        skip_test_loop = False
        if ts["stage"] == "testing":
            while not skip_test_loop:
                if ts["test_rounds"] >= TEST_ROUND_CAP:
                    skip_test_loop = self._tester_limit_consult(
                        task_dir, ts, task_id, branch)
                    break
                ts["test_rounds"] += 1
                r = ts["test_rounds"]
                self._save_state()
                verdict, _ = self._spawn(
                    "code-tester",
                    TESTER_PROMPT.format(
                        task_id=task_id, slice_name=self.slice_name,
                        branch=branch, round=r, task_dir=task_dir,
                        slice_dir=self.slice_dir, merge_base=merge_base,
                        verdict_path=task_dir / f"tester_result_r{r}.json",
                    ),
                    project_dir, task_dir / f"tester_result_r{r}.json",
                    task_id, r, agent="code-tester",
                )
                self._auto_commit_strays(task_id, "tester")
                if verdict["outcome"] == "clean":
                    break
                if verdict["outcome"] == "blocked":
                    if handle_blocked(verdict, "code-tester") == "retry":
                        ts["test_rounds"] -= 1  # the retry re-runs this round
                        self._save_state()
                    continue
                # issues → same writer fixes (unless that would exceed the cap)
                if ts["test_rounds"] >= TEST_ROUND_CAP:
                    continue  # loop top handles the limit consult
                fix = spawn_writer(lambda vp, _r=r: WRITER_FIX_PROMPT.format(
                    results_path=task_dir / f"test_results_r{_r}.md",
                    verdict_path=vp,
                ), fresh=False)
                if fix["outcome"] == "blocked":
                    handle_blocked(fix, "code-writer")
                    spawn_writer(initial_writer_prompt, fresh=True)
            ts["stage"] = "review"
            self._save_state()

        # ---- review loop ----
        if ts["stage"] == "review":
            while True:
                if ts["review_rounds"] >= REVIEW_ROUND_CAP:
                    choice = self._consult(
                        f"Review round {REVIEW_ROUND_CAP} did not sign off "
                        f"(see the latest code_review_r*.md).",
                        {
                            "merge_flagged": "merge the task; the findings are "
                                             "surfaced to the operator at slice "
                                             "end for Trello cards / rework",
                            "bail": "stop the slice for the orchestrator",
                        },
                        [task_dir / f"code_review_r{ts['review_rounds']}.md"],
                        task_id,
                    )
                    self.state["flagged_findings"].append({
                        "task": task_id,
                        "review": str(
                            task_dir / f"code_review_r{ts['review_rounds']}.md"),
                        "consult_summary": choice.get("summary", ""),
                    })
                    self._save_state()
                    break
                ts["review_rounds"] += 1
                r = ts["review_rounds"]
                self._save_state()
                verdict, _ = self._spawn(
                    "code-reviewer",
                    REVIEWER_PROMPT.format(
                        task_id=task_id, slice_name=self.slice_name,
                        round=r, merge_base=merge_base, branch=branch,
                        task_dir=task_dir, slice_dir=self.slice_dir,
                        verdict_path=task_dir / f"review_result_r{r}.json",
                    ),
                    project_dir, task_dir / f"review_result_r{r}.json",
                    task_id, r, agent="code-reviewer",
                )
                if verdict["outcome"] == "signoff":
                    break
                if verdict["outcome"] == "blocked" or verdict.get("_protocol_failure"):
                    if handle_blocked(verdict, "code-reviewer") == "retry":
                        ts["review_rounds"] -= 1
                        self._save_state()
                    continue
                # issues / critical → writer fixes, one fresh tester re-test
                fix = spawn_writer(lambda vp, _r=r: WRITER_REVIEW_FIX_PROMPT.format(
                    review_path=task_dir / f"code_review_r{_r}.md",
                    verdict_path=vp,
                ), fresh=False)
                if fix["outcome"] == "blocked":
                    handle_blocked(fix, "code-writer")
                retest_r = ts["test_rounds"] + 1
                ts["test_rounds"] = retest_r
                self._save_state()
                retest, _ = self._spawn(
                    "code-tester",
                    TESTER_PROMPT.format(
                        task_id=task_id, slice_name=self.slice_name,
                        branch=branch, round=retest_r, task_dir=task_dir,
                        slice_dir=self.slice_dir, merge_base=merge_base,
                        verdict_path=task_dir / f"tester_result_r{retest_r}.json",
                    ),
                    project_dir, task_dir / f"tester_result_r{retest_r}.json",
                    task_id, retest_r, agent="code-tester",
                )
                self._auto_commit_strays(task_id, "tester")
                if retest["outcome"] == "issues":
                    spawn_writer(lambda vp, _r=retest_r: WRITER_FIX_PROMPT.format(
                        results_path=task_dir / f"test_results_r{_r}.md",
                        verdict_path=vp,
                    ), fresh=False)
            ts["stage"] = "merging"
            self._save_state()

        # ---- merge ----
        if ts["stage"] == "merging":
            self._auto_commit_strays(task_id, "final")
            self.git("checkout", base)
            self.git("merge", "--ff-only", branch)
            self.git("branch", "-D", branch)
            ts.update(status="merged", stage=None)
            self._save_state()
            self.log(f"[task {task_id}] merged into {base}")

        # ---- checkpoint ----
        if self.checkpoint:
            choice = self._consult(
                CHECKPOINT_SITUATION.format(
                    task_id=task_id, tasks_dir=self.tasks_dir),
                {
                    "proceed": "the remaining breakdown holds",
                    "amend": "you adjusted/added task folders; the runner "
                             "re-scans the task list",
                    "bail": "something is wrong enough to stop the slice",
                },
                [self.slice_dir / "slice.md", self.state_path],
                task_id,
            )
            if choice["outcome"] == "amend":
                self.log(f"[task {task_id}] checkpoint amended the task list")

    def _tester_limit_consult(self, task_dir: Path, ts: dict,
                              task_id: str, branch: str) -> bool:
        """Consult at the 3rd `issues` round. Returns True when the loop should
        be skipped (a fresh writer self-tests → straight to review)."""
        r = ts["test_rounds"]
        choice = self._consult(
            f"The tester-round hard limit ({TEST_ROUND_CAP}) was reached and "
            f"round {r} still reports issues (test_results_r{r}.md). Judge "
            f"whether the writer/tester loop went a bad direction (e.g. far "
            f"too many changes) or is genuinely close.",
            {
                "fresh_writer": "start a fresh code-writer with the original "
                                "task input, told to test its own work; then "
                                "proceed straight to review",
                "fresh_writer_reset": "same, but first drop every commit made "
                                      "after the writer's last round (the "
                                      "tester's changes were bad)",
                "proceed_to_review": "the remaining findings are review-level; "
                                     "continue to the code-reviewer",
                "bail": "stop the slice for the orchestrator",
            },
            [task_dir / f"test_results_r{r}.md", task_dir],
            task_id,
        )
        if choice["outcome"] == "proceed_to_review":
            return True
        if choice["outcome"] == "fresh_writer_reset":
            self.git("reset", "--hard", ts["last_writer_commit"])
            prior = "Its work was dropped; the branch is at its last writer commit."
        else:
            prior = "Its work is committed on the branch."
        prompt = WRITER_PROMPT.format(
            task_id=task_id, slice_name=self.slice_name, task_dir=task_dir,
            verdict_path=task_dir / f"writer_result_r{ts['writer_rounds'] + 1}.json",
        ) + "\n" + WRITER_RETRY_NOTE.format(prior_state=prior)
        ts["writer_session"] = None
        ts["writer_rounds"] += 1
        self._save_state()
        verdict, session = self._spawn(
            "code-writer", prompt, PROJECT_DIRS[
                self._load_task_meta(task_dir)["project"]],
            task_dir / f"writer_result_r{ts['writer_rounds']}.json",
            task_id, ts["writer_rounds"], agent="code-writer",
        )
        ts["writer_session"] = session
        self._auto_commit_strays(task_id, "writer")
        ts["last_writer_commit"] = self.git("rev-parse", "HEAD")
        self._save_state()
        if verdict["outcome"] != "done":
            raise Bailout("tester_limit", task=task_id,
                          details="fresh writer after the tester limit did not "
                                  f"report done: {verdict.get('summary', '')}")
        return True

    # -- final verification ------------------------------------------------------

    def final_verification(self) -> None:
        if self.state["verification_rounds"] >= VERIFICATION_ROUND_CAP:
            raise Bailout(
                "verification_limit",
                details=f"{VERIFICATION_ROUND_CAP} verification rounds "
                        "exhausted with findings still open",
            )
        self.state["verification_rounds"] += 1
        r = self.state["verification_rounds"]
        self.state["phase"] = "final_verification"
        self._save_state()
        verdict_path = self.slice_dir / f"test_agent_result_r{r}.json"
        verdict, _ = self._spawn(
            "test-agent",
            TEST_AGENT_PROMPT.format(
                slice_name=self.slice_name, round=r,
                base_branch=self.state["base_branch"],
                slice_dir=self.slice_dir, verdict_path=verdict_path,
            ),
            REPO_ROOT, verdict_path, None, r, agent="test-agent",
        )
        if verdict["outcome"] == "clean":
            return
        if verdict["outcome"] == "findings":
            findings = self.slice_dir / "test_findings.md"
            if not findings.exists():
                findings.write_text(
                    f"# Test findings (round {r})\n\n"
                    f"{verdict.get('summary', '(no summary)')}\n")
            raise Bailout("test_findings",
                          details=verdict.get("summary", ""))
        raise Bailout("blocked", details=verdict.get("summary", ""))

    # -- top level ----------------------------------------------------------------

    def preflight(self) -> None:
        if not (self.slice_dir / "slice.md").exists() and \
           not (self.slice_dir / "overview.md").exists():
            raise Bailout("protocol_failure",
                          details=f"{self.slice_dir} has no slice.md")
        if not self.discover_tasks():
            raise Bailout("protocol_failure",
                          details=f"{self.tasks_dir} has no NNN_slug task folders")
        for task_dir in self.discover_tasks():
            self._load_task_meta(task_dir)
        if self._worktree_dirty():
            raise Bailout("protocol_failure",
                          details="the working tree is dirty; commit or stash "
                                  "before running a slice")

    def run(self) -> None:
        if self.state_path.exists():
            if not self.resume:
                print(f"Error: {self.state_path} exists. Pass --resume to "
                      "continue, or delete state.json to restart.",
                      file=sys.stderr)
                sys.exit(2)
            self.state = _read_json(self.state_path) or {}
        if not self.state:
            self.state = {
                "slice": self.slice_name,
                "created_at": _now_iso(),
                "phase": "tasks",
                "base_branch": self._current_branch(),
                "verification_rounds": 0,
                "consult_seq": 0,
                "flagged_findings": [],
                "tasks": {},
                "history": [],
            }
        (self.slice_dir / "bailout.json").unlink(missing_ok=True)

        try:
            if not self.resume:
                self.preflight()
                base = self.state["base_branch"]
                if self._current_branch() != base:
                    raise Bailout("protocol_failure",
                                  details=f"not on base branch {base}")
            while True:
                self.state["phase"] = "tasks"
                self._save_state()
                pending = [d for d in self.discover_tasks()
                           if self._task_state(d.name)["status"] != "merged"]
                if not pending:
                    break
                self.run_task(pending[0])
            self.final_verification()
        except Bailout as bail:
            self._bail(bail)
        except KeyboardInterrupt:
            self.log("interrupted — state.json is current; resume with --resume")
            sys.exit(130)

        self.state["phase"] = "done"
        self._save_state()
        self._summary()
        sys.exit(0)

    def _bail(self, bail: Bailout) -> None:
        self.state["phase"] = "bailed"
        self._save_state()
        payload = {
            "reason": bail.reason,
            "task": bail.task,
            "details": bail.details,
            "consult": bail.consult,
            "ts": _now_iso(),
        }
        with open(self.slice_dir / "bailout.json", "w") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        self.log(f"BAIL-OUT ({bail.reason}): {bail.details[:300]}")
        self.log(f"wrote {self.slice_dir / 'bailout.json'}; "
                 "resume with --resume after resolving")
        sys.exit(3)

    def _summary(self) -> None:
        tasks = self.state["tasks"]
        lines = [f"slice {self.slice_name} complete: "
                 f"{len(tasks)} task(s) merged, "
                 f"{self.state['verification_rounds']} verification round(s)"]
        for tid, ts in sorted(tasks.items()):
            lines.append(
                f"  {tid}: writer×{ts['writer_rounds']} "
                f"tester×{ts['test_rounds']} review×{ts['review_rounds']}")
        if self.state["flagged_findings"]:
            lines.append("FLAGGED FOR OPERATOR (merged with open review findings):")
            for f in self.state["flagged_findings"]:
                lines.append(f"  {f['task']}: {f['review']}")
        for line in lines:
            self.log(line)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_run(args) -> None:
    slice_dir = Path(args.slice_dir)
    if not slice_dir.is_dir():
        print(f"Error: slice directory not found: {slice_dir}", file=sys.stderr)
        sys.exit(2)
    runner = Runner(slice_dir, resume=args.resume,
                    checkpoint=not args.no_checkpoint)
    if args.dry_run:
        tasks = runner.discover_tasks()
        print(f"slice {runner.slice_name}: {len(tasks)} task(s)")
        for d in tasks:
            meta = _read_json(d / "task.json") or {}
            print(f"  {d.name}  project={meta.get('project', '?')}  "
                  f"{meta.get('title', '')}")
        return
    runner.run()


def cmd_status(args) -> None:
    slice_dir = Path(args.slice_dir).resolve()
    state = _read_json(slice_dir / "state.json")
    if not state:
        print("no state.json — the runner has not started this slice")
        return
    print(f"slice {state['slice']}  phase={state['phase']}  "
          f"verification_rounds={state['verification_rounds']}")
    for tid, ts in sorted(state["tasks"].items()):
        print(f"  {tid}: {ts['status']}"
              + (f" (stage {ts['stage']})" if ts.get("stage") else "")
              + f"  writer×{ts['writer_rounds']} tester×{ts['test_rounds']} "
                f"review×{ts['review_rounds']}")
    for h in state["history"][-8:]:
        print(f"  {h['ts']}  {h['task'] or '-'}  {h['role']} r{h['round']} "
              f"→ {h['outcome']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="run (or resume) a slice")
    run_p.add_argument("slice_dir", help="path to slices/NNN_slug/")
    run_p.add_argument("--resume", action="store_true",
                       help="continue from state.json")
    run_p.add_argument("--no-checkpoint", action="store_true",
                       help="skip the post-task checkpoint consult")
    run_p.add_argument("--dry-run", action="store_true",
                       help="list the tasks and exit")
    run_p.set_defaults(func=cmd_run)

    status_p = sub.add_parser("status", help="print a slice's runner state")
    status_p.add_argument("slice_dir")
    status_p.set_defaults(func=cmd_status)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
