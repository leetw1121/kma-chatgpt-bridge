"""Exercise the release and fetch shell decisions offline with a stub collector."""
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOW=(Path(__file__).resolve().parents[1]/".github/workflows/update_kma.yml").read_text()


def shell(step):
    body=WORKFLOW.split("        id: "+step+"\n",1)[1].split("        run: |\n",1)[1]
    return textwrap.dedent(body.split("\n      - name:",1)[0])


class CheckpointWorkflowTests(unittest.TestCase):
    def run_step(self,step,*,checkpoint=True,rc=0,**settings):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            output=root/"out"
            output.touch()
            if checkpoint:
                (root/"cache").write_text("test")
            env=dict(PATH=os.environ["PATH"],GITHUB_OUTPUT=str(output),RUNNER_ARCH="X64",
                     KMA_SCHEDULED_ISSUE="2026-12-26T05:00:00+09:00",
                     KMA_GRID_CHECKPOINT=str(root/"cache"),KMA_LIMITED_SOURCE=str(root/"partial"),
                     STATUS=str(rc),**settings)
            stub="""
            function date() {
              if [ "$1" = "+%s" ]; then echo 2580; else echo 0; fi
            }
            function sleep() { exit 98; }
            function python() {
              if [ "$KMA_RESUME_ONLY" != true ] || [ "$KMA_FINAL_PASS" != true ]; then exit 97; fi
              echo 1 >> called
              echo candidate > "$KMA_LIMITED_SOURCE"
              return "$STATUS"
            }
            """
            proc=subprocess.run(["bash","-ec",stub+shell(step)],cwd=root,env=env,
                                text=True,capture_output=True)
            calls=(root/"called").read_text().splitlines() if (root/"called").exists() else []
            return proc.returncode,output.read_text().splitlines(),len(calls)

    def test_partial_handoff_is_pinned_and_does_not_mark_release_complete(self):
        self.assertEqual(self.run_step("release",PARTIAL="true",SAVE_RESULT="success"),
                         (0,["gap_issue=2026-12-26T05:00:00+09:00","gap_arch=X64"],0))

    def test_full_release_does_not_schedule_a_gap_repair(self):
        self.assertEqual(self.run_step("release",PARTIAL="",SAVE_RESULT="skipped"),
                         (0,["complete=true"],0))

    def test_no_cache_never_restarts_full_collection(self):
        self.assertEqual(self.run_step("kma_fetch",checkpoint=False,KMA_GAP_REPAIR="true"),
                         (0,["keep_partial=true"],0))

    def test_cached_repair_uses_only_one_final_pass_and_no_model_fallback(self):
        for rc,outputs in [(0,[]),(3,["keep_partial=true"]),(1,[]),(75,[])]:
            with self.subTest(rc=rc):
                self.assertEqual(self.run_step("kma_fetch",rc=rc,KMA_GAP_REPAIR="true"),
                                 (0 if rc in (0,3) else rc,outputs,1))
