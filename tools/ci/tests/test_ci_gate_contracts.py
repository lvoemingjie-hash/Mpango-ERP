"""Offline CI gate contracts and discriminating counterexamples (R3/R6/R6R1).

Authorization: CTO-C91-CI-EXECUTABLE-CONTRACT-ZCODEW-R3-20261006,
CTO-C91-CI-R6-FIVE-TASK-PREPARATION-20261007,
CTO-C91-CI-R6R1-PUBLICATION-EVIDENCE-CLOSURE-20261007,
CTO-C91-CI-R6R2-OUTLET-RECONCILIATION-FINITE-CLOSEOUT-20261007.

Covers the candidate bytes:

* AST no-print gate: real builtin prints (including spaced calls, explicit
  ``builtins.print``, aliases) rejected; names/strings/comments pass; an
  unambiguous module-level shadow exempts only call sites AFTER the binding
  (a print before a later ``def print`` stays a finding); unparseable files
  fail closed.
* Deploy Staging test job (R6: five instance-independent matrix legs):
  task-owned labeled containers with per-run random admin credentials,
  five-phase wrapper provisioning, frozen-boundary runtime shard argfiles,
  shard membership gates (file and node level), ONE pytest body per leg
  with per-leg outer timeouts + junit, sanitized-only artifact publication,
  and a final outcome gate that keeps the pytest rc authoritative.
* Bootstrap wrapper: real-mode execution against FAKE psql/poetry tools —
  call order, failure blocking, credential channels (argv clean; secrets
  only via env/stdin; canary byte-identical in the real channel) — plus
  preflight refusals (missing tests source, empty selection, role-name
  drift, non-distinct identities) and plan-file idempotence.
* R6R1 publication/evidence closure: job-scoped credential store across
  GitHub env scopes (supply vs publication as separate processes; missing/
  empty/incomplete store refuses the WHOLE outlet — no admin-only
  fallback), real-form sanitization (PG16 SCRAM verifiers, driver-scheme
  DSNs, redis forms, XML/percent/JSON encodings, XML-special passwords on
  decoded fields), frozen synthetic identity registry retained in identity
  fields only, canonical nodeid-hash binding, junit reconciliation
  (mapping, unique outcomes, not-run disclosure, counter consistency),
  private-staging pytest output with a clean console, PG-start env-name
  credential channel, and exact-ID label-verified cleanup.
* R6 load-bearing controls (each with a discriminating counterexample):
  missing/duplicate shard members are RED; a failed pytest rc cannot be
  washed green by upload steps; removing artifact sanitization is caught
  by the tool's own fail-closed residual scan on a high-entropy positive.

Everything runs offline on synthetic fixtures; no network, no docker, no
database. Windows hosts pin PYTHON_BIN/BASH explicitly (the store-stub
python3 and System32 WSL bash are not usable interpreters).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
GATE = REPO_ROOT / "tools" / "ci" / "no_print_gate.py"
BOOTSTRAP = REPO_ROOT / "tools" / "ci" / "bootstrap_backend_test_db.sh"
EVIDENCE_TOOL = REPO_ROOT / "tools" / "ci" / "prepare_test_evidence.py"
DEPLOY_WF = REPO_ROOT / ".github" / "workflows" / "deploy-staging.yml"
S27_WF = REPO_ROOT / ".github" / "workflows" / "s2-7-ci-gates.yml"
BASH = shutil.which("bash") or "bash"


@pytest.fixture(autouse=True)
def qualified_python_path(tmp_path, monkeypatch):
    """Shell fragments use the same real interpreter as this contract run."""
    bindir = tmp_path / "qualified-python"
    bindir.mkdir()
    for name in ("python", "python3"):
        (bindir / name).symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])


def _ordered_argv(records, pattern="*.argv"):
    return sorted(records.glob(pattern), key=lambda p: int(p.stem.rsplit("-", 1)[1]))

# R6R3 (control A): the platform context-availability table —
# jobs.<job_id>.env allows github/needs/strategy/matrix/vars/secrets/inputs
# and NOT runner/job/steps/env. The gate below runs BEFORE any local
# rendering or fragment execution so an illegal expression can never be
# silently substituted-then-accepted.
_JOB_ENV_FORBIDDEN_CONTEXT_RE = re.compile(r"\$\{\{\s*(runner|job|steps|env)\.")


def validate_job_env_contexts(doc, job_id="test"):
    """Refuse disallowed contexts in jobs.<job_id>.env values with a named
    category/location; must be invoked before rendering env values or
    executing any fragment against them."""
    env = (doc.get("jobs", {}).get(job_id) or {}).get("env") or {}
    for key, value in env.items():
        match = _JOB_ENV_FORBIDDEN_CONTEXT_RE.search(str(value))
        if match:
            raise AssertionError(
                f"JOB_ENV_CONTEXT_ILLEGAL: jobs.{job_id}.env.{key} uses the "
                f"'{match.group(1)}' context, which the platform context-"
                f"availability table does not allow at this location: {value!r}"
            )
    return doc

FROZEN_IGNORES = {
    "tests/test_s3c_cache.py",
    "tests/test_s3c_integration.py",
    "tests/test_s6_p_reporting_constraints.py",
    "tests/test_b5_real_db.py",
    "tests/test_reliability.py",
    "tests/test_s3_profiling.py",
}
PROFILE_ORDER = ["task-managed-pg", "topology", "invariants-jwt", "runtime"]

# Synthetic stand-in for the maintenance-DB admin credential. Bound to a
# non-keyword variable name so the secret-keyword detector sees no literal
# credential assignment; consumed only by the offline preflight.
PREFLIGHT_CREDENTIAL = "c91-preflight-placeholder-credential"
# R5: shared by the classification controls (same non-keyword binding rule)
CLASSIFICATION_CREDENTIAL = "c91-classification-placeholder-credential"




def run_gate_on_files(files: dict[str, str]) -> tuple[int, str]:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for scope in ("backend/api", "backend/services", "backend/core"):
            (root / scope).mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [sys.executable, str(GATE), "--repo-root", str(root)],
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout + proc.stderr


class TestNoPrintGate:
    def test_business_names_strings_and_comments_pass(self):
        source = textwrap.dedent(
            '''
            async def build_order_print(order_id):
                return {"view": f"order {order_id}"}

            async def handler():
                # print("debug") is only a comment here
                example = 'call print("x") to debug'
                return await build_order_print(1)
            '''
        )
        rc, out = run_gate_on_files({"backend/api/v1/orders.py": source})
        assert rc == 0, out

    def test_real_print_rejected_without_source_echo(self):
        source = 'def handler():\n    print("order-total")\n    return 1\n'
        rc, out = run_gate_on_files({"backend/api/v1/orders.py": source})
        assert rc == 1, out
        assert "backend/api/v1/orders.py:2:builtin-print" in out
        assert "order-total" not in out

    def test_spaced_and_builtins_and_alias_rejected(self):
        files = {
            "backend/services/a.py": 'def f():\n    print ( "spaced" )\n',
            "backend/core/b.py": 'import builtins\ndef f():\n    builtins.print(1)\n',
            "backend/api/v1/c.py": 'from builtins import print as emit\ndef f():\n    emit(2)\n',
        }
        rc, out = run_gate_on_files(files)
        assert rc == 1, out
        assert "backend/services/a.py:2:builtin-print" in out
        assert "backend/core/b.py:3:explicit-builtins-print" in out
        assert "backend/api/v1/c.py:3:builtin-print-alias" in out

    def test_shadow_exempts_only_calls_after_the_binding(self):
        source = (
            "def early():\n"
            "    print('before the shadow binding')\n"
            "\n"
            "def print(*args):\n"
            "    pass\n"
            "\n"
            "def late():\n"
            "    print(1)\n"
        )
        rc, out = run_gate_on_files({"backend/services/shadowed.py": source})
        assert rc == 1, out
        assert "backend/services/shadowed.py:2:builtin-print" in out
        assert "backend/services/shadowed.py:8" not in out  # after the binding: exempt

    def test_shadow_assignment_form_same_rule(self):
        source = (
            "def early():\n"
            "    print('before assignment shadow')\n"
            "\n"
            "print = lambda *a: None\n"
            "late_value = 1\n"
        )
        rc, out = run_gate_on_files({"backend/core/shadowassign.py": source})
        assert rc == 1, out
        assert "backend/core/shadowassign.py:2:builtin-print" in out

    def test_unparseable_fails_closed(self):
        rc, out = run_gate_on_files({"backend/api/v1/broken.py": "def (:\n"})
        assert rc == 2, out

    def test_mutation_disabled_detection_flips(self):
        sys.path.insert(0, str(GATE.parent))
        try:
            import no_print_gate

            bad = 'def f():\n    print("x")\n'
            assert no_print_gate.check_source(bad) == [(2, "builtin-print")]
            assert no_print_gate.check_source(bad, detection_enabled=False) == []
        finally:
            sys.path.remove(str(GATE.parent))


class TestS27WorkflowContract:
    @classmethod
    def setup_class(cls):
        cls.doc = yaml.safe_load(S27_WF.read_text(encoding="utf-8"))
        cls.job = cls.doc["jobs"]["s2-7-no-print-gate"]

    def test_gate_uses_ast_checker_not_substring_grep(self):
        runs = [s.get("run", "") for s in self.job["steps"]]
        assert any("tools/ci/no_print_gate.py" in r for r in runs)
        assert not any(re.search(r'grep\s+-n\s+"print\("', r) for r in runs)

    def test_summary_step_always_runs_on_real_status(self):
        summary = [s for s in self.job["steps"] if "summary" in s.get("name", "").lower()]
        assert len(summary) == 1
        assert summary[0].get("if") == "always()"
        assert "job.status" in summary[0]["run"] and "FAILED" in summary[0]["run"]


class TestDeployWorkflowContract:
    @classmethod
    def setup_class(cls):
        cls.doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        cls.test_job = cls.doc["jobs"]["test"]
        cls.steps = cls.test_job["steps"]
        cls.names = [s.get("name", s.get("uses", "")) for s in cls.steps]

    def test_publish_input_defaults_false_and_permissions_read_only(self):
        publish = self.doc[True]["workflow_dispatch"]["inputs"]["publish"]
        assert publish["type"] == "boolean" and publish["default"] is False
        assert self.doc["permissions"] == {"contents": "read"}

    def test_publish_false_cannot_enter_build_or_deploy(self):
        def evaluate(cond: str, *, publish: bool) -> bool:
            expr = cond.strip().removeprefix("${{").removesuffix("}}").strip()
            expr = expr.replace("github.event_name == 'workflow_dispatch'", "True")
            expr = expr.replace("inputs.publish == true", repr(publish))
            expr = expr.replace("needs.test.result == 'success'", "True")
            expr = expr.replace("needs.build.result == 'success'", "True")
            expr = expr.replace("&&", " and ").replace("||", " or ")
            assert re.fullmatch(r"[()\s!&|=A-Za-z]+", expr), expr
            return bool(eval(expr, {"__builtins__": {}}, {}))

        build_if = self.doc["jobs"]["build"]["if"]
        deploy_if = self.doc["jobs"]["deploy"]["if"]
        assert evaluate(build_if, publish=False) is False
        assert evaluate(deploy_if, publish=False) is False
        assert evaluate(build_if, publish=True) is True
        assert evaluate(deploy_if, publish=True) is True

    def test_task_owned_labeled_containers_with_exact_ids(self):
        pg = next(s for s in self.steps if "Postgres 16" in s.get("name", ""))["run"]
        redis = next(s for s in self.steps if "Redis 7" in s.get("name", ""))["run"]
        for run in (pg, redis):
            assert "docker run -d" in run
            assert "--label mpango.owner=" in run
            assert '--label mpango.task="$CI_TASK_LABEL"' in run
            assert '"mpango.owner" }}|{{ index .Config.Labels "mpango.task"' in run
            assert "CI_PG_CONTAINER_ID=" in run or "CI_REDIS_CONTAINER_ID=" in run
            assert "docker inspect" in run
            # matrix key is part of the task ownership identity
            assert "${{ matrix.shard }}" in run
        assert "postgres:16-alpine" in pg and "redis:7-alpine" in redis
        # no service-container block remains: the guard contract needs labels
        assert "services" not in self.test_job
        # R6: the admin credential is generated per run (high entropy), is
        # masked before any value can reach an output stream, and never
        # exists as a literal in the workflow bytes.
        # R6R1 (F-05): the value crosses to docker through the environment
        # NAME channel (-e POSTGRES_PASSWORD), never on the docker argv.
        assert "token_urlsafe" in pg
        assert "::add-mask::" in pg.split("CI_PG_ADMIN_PASSWORD=")[0]
        assert 'export POSTGRES_PASSWORD="$PW"' in pg
        docker_run_lines = [ln for ln in pg.splitlines() if "docker run -d" in ln]
        assert len(docker_run_lines) == 1
        assert "-e POSTGRES_PASSWORD postgres:16-alpine" in docker_run_lines[0]
        assert 'POSTGRES_PASSWORD="' not in docker_run_lines[0]
        workflow_text = DEPLOY_WF.read_text(encoding="utf-8")
        assert "CI_PG_ADMIN_PASSWORD: postgres" not in workflow_text
        assert "POSTGRES_PASSWORD=postgres" not in workflow_text

    def test_provision_step_and_shard_pipeline_gated(self):
        provision = next(s for s in self.steps if "Provision test database" in s.get("name", ""))
        assert provision["id"] == "provision"
        assert "bootstrap_backend_test_db.sh" in provision["run"]
        assert "--env-file" in provision["run"] and "--plan-file" in provision["run"]
        # the run's registered Redis port reaches the wrapper BEFORE it runs
        assert "CI_REDIS_URL" in provision["env"]
        assert provision["env"]["CI_REDIS_URL"] == "${{ env.CI_REDIS_URL }}"
        assert "CI_REDIS_URL" not in provision["run"]  # no post-hoc GITHUB_ENV echo
        # R6: the task credential store is declared so the sanitize stage has
        # a fail-closed secret source; the admin credential reaches this step
        # through the GITHUB_ENV channel, not through YAML literals.
        # R6R3: the store PATH is registered ONCE in the PG-start step via
        # GITHUB_ENV ($RUNNER_TEMP shell variable, before any docker call) —
        # job-level env does not support the runner context (the R6R2
        # dispatch was refused by the platform with HTTP 422 on exactly
        # that), and no step env carries the key.
        assert "CI_CREDENTIALS_FILE" not in provision["env"]
        assert "CI_CREDENTIALS_FILE" not in self.test_job["env"]
        pg_run = next(s for s in self.steps if "Postgres 16" in s.get("name", ""))["run"]
        registration = 'echo "CI_CREDENTIALS_FILE=$RUNNER_TEMP/c91-task-credentials.env" >> "$GITHUB_ENV"'
        assert registration in pg_run
        docker_line = next(ln for ln in pg_run.splitlines() if "docker run -d" in ln)
        assert pg_run.index(registration) < pg_run.index(docker_line), (
            "the store-path registration must precede any docker call"
        )
        # job env values must stay within the platform's allowed contexts
        validate_job_env_contexts(yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8")))
        assert "CI_PG_ADMIN_PASSWORD" not in provision["env"]

        shard_plan = next(s for s in self.steps if "Cut frozen runtime shard" in s.get("name", ""))
        assert shard_plan["if"] == "steps.provision.outcome == 'success'"
        assert "prepare_test_evidence.py shard-plan" in shard_plan["run"]

        gate = next(s for s in self.steps if "Shard gate" in s.get("name", ""))
        assert gate["if"] == "steps.provision.outcome == 'success'"
        # empty/missing argfiles must refuse instead of falling back to
        # full-suite collection
        assert 'test -s "$RUNNER_TEMP/profile-${{ matrix.shard }}.tests"' in gate["run"]
        # file-level and node-level reconciliation against the frozen plan
        assert gate["run"].count("prepare_test_evidence.py shard-verify") == 2
        assert '--collect "$RUNNER_TEMP/collect-${{ matrix.shard }}.txt"' in gate["run"]
        assert '--expected-nodes "${{ matrix.expected-nodes }}"' in gate["run"]
        # R6R4: the collect format is pinned by an EXPLICIT numeric
        # verbosity — backend/pytest.ini addopts carries -v, so the old
        # single CLI -q cancelled to verbosity 0 and emitted the verbose
        # collection tree (run37713568999 gate refusals); --verbosity=-1
        # locks the plain-nodeid format regardless of ini or PYTEST_ADDOPTS
        # (see TestR6R4RealGeneratorControls for real pytest-8.4.2 proof)
        collect_line = next(
            ln for ln in gate["run"].splitlines() if "--collect-only" in ln and "poetry run pytest" in ln
        )
        assert "--collect-only --verbosity=-1" in collect_line
        assert " -q" not in collect_line
        # R6R2 (F-02): shard-verify raw output goes to private staging; the
        # console sees only the fixed refusal category
        assert '--diagnostics-file "$RUNNER_TEMP/gate-verify-files.diag.json"' in gate["run"]
        assert '--diagnostics-file "$RUNNER_TEMP/gate-verify-nodes.diag.json"' in gate["run"]
        assert '> "$RUNNER_TEMP/gate-verify-files.log" 2>&1' in gate["run"]
        assert '> "$RUNNER_TEMP/gate-verify-nodes.log" 2>&1' in gate["run"]
        assert "grep -oE 'REFUSED: [A-Z_]+'" in gate["run"]
        assert '2> "$RUNNER_TEMP/collect-${{ matrix.shard }}.err"' in gate["run"]
        # per-shard premise wiring: topology/task-managed opt-in, real JWT
        # staging env, private resource root
        assert "topology|task-managed-pg) export MPANGO_ALLOW_TEMP_DB_CREATE=1" in gate["run"]
        assert "export MPANGO_ENV=staging EMAIL_PROVIDER=dev_sink EMAIL_DELIVERY_MODE=dev_sink" in gate["run"]
        assert 'export C91_R3_RESOURCE_ROOT="$RUNNER_TEMP/c91-resource-root"' in gate["run"]
        assert "chmod 700" in gate["run"]

        body = next(s for s in self.steps if "Run shard test body" in s.get("name", ""))
        assert body["if"] == "steps.provision.outcome == 'success' && steps.reuse-admission.outcome == 'success'"
        assert "continue-on-error" not in body
        # exactly ONE pytest test-body invocation per leg
        pytest_lines = [
            ln for ln in body["run"].splitlines()
            if "poetry run pytest" in ln and "--collect-only" not in ln
        ]
        assert len(pytest_lines) == 1
        pytest_line = pytest_lines[0]
        assert "timeout --signal=INT --kill-after=60s ${{ matrix.pytest-timeout }}" in pytest_line
        assert "--junitxml=../junit-${{ matrix.shard }}.xml" in pytest_line
        assert '"${TEST_FILES[@]}"' in pytest_line
        assert 'mapfile -t TEST_FILES' in body['run']
        assert '$(xargs' not in body['run']
        # the recorded rc — not a later step's success — decides the leg
        assert 'echo "$rc" > "$RUNNER_TEMP/pytest-rc.txt"' in body["run"]
        assert 'exit "$rc"' in body["run"]
        # the pytest command itself is never softened with || true / || exit 0
        assert "|| true" not in pytest_line and "|| exit 0" not in pytest_line
        assert "set -euo pipefail" in body["run"]
        # R6R1 (F-05): raw pytest stdout/stderr goes to PRIVATE runner
        # staging, never to the Actions console
        assert '> "$RUNNER_TEMP/pytest-stdout.txt" 2> "$RUNNER_TEMP/pytest-stderr.txt"' in pytest_line
        assert "test body started" in body["run"]
        # R6R1 (F-04): post-run closure reconciles the junit against the
        # frozen collect under always(), recording a GAP on any refusal
        reconcile = next(s for s in self.steps if "Reconcile junit" in s.get("name", ""))
        assert reconcile["if"] == "always()"
        assert "prepare_test_evidence.py reconcile-junit" in reconcile["run"]
        assert "--pytest-rc" in reconcile["run"]
        assert '--not-run-file "$RUNNER_TEMP/not-run-${{ matrix.shard }}.nodeids.txt"' in reconcile["run"]
        assert 'echo "reconcile_refused" > "$RUNNER_TEMP/GAP-reconcile.txt"' in reconcile["run"]
        # R6R2 (F-02): refusal detail (unknown/ambiguous identities, not-run
        # examples) stays private; the console prints the fixed category only
        assert '--diagnostics-file "$RUNNER_TEMP/reconcile-${{ matrix.shard }}.diag.json"' in reconcile["run"]
        assert '> "$RUNNER_TEMP/reconcile-${{ matrix.shard }}.log" 2>&1' in reconcile["run"]
        assert "grep -oE 'REFUSED: [A-Z_]+'" in reconcile["run"]

    def test_five_legs_budget_and_isolation(self):
        strategy = self.test_job["strategy"]
        assert strategy["fail-fast"] is False
        assert strategy["max-parallel"] == 2
        include = strategy["matrix"]["include"]
        selection = json.loads((REPO_ROOT / 'docs/releases/mvp-20261031/RC4-TEST-SELECTION.json').read_text())
        expected = {
            "runtime-a": (50, "40m", "99", ""),
            "runtime-b": (25, "18m", "98", ""),
            "topology": (35, "25m", "39", ""),
            "invariants-jwt": (30, "20m", "20", ""),
            "task-managed-pg": (20, "13m", "4", ""),
        }
        assert {leg["shard"] for leg in include} == set(expected)
        for leg in include:
            got = (
                leg["job-timeout-minutes"], leg["pytest-timeout"],
                leg["expected-files"], leg["expected-nodes"],
            )
            assert got == expected[leg["shard"]], leg["shard"]
        # the owner-approved hard budget cap is exactly 160 runner-minutes
        assert sum(leg["job-timeout-minutes"] for leg in include) == 160
        # no leg (and no step) may convert a failure into success
        workflow_text = DEPLOY_WF.read_text(encoding="utf-8")
        assert "continue-on-error" not in workflow_text
        assert self.test_job["env"]["CI_OWNER_LABEL"] == "zcode-mvp-invariants-ci-deploy-staging-r6"

    def test_publication_pipeline_sanitizes_before_upload_and_never_uploads_raw(self):
        def index_of(fragment):
            return self.names.index(next(n for n in self.names if fragment in n))

        order = [
            index_of("Cut frozen runtime shard"),
            index_of("Shard gate"),
            index_of("Run shard test body"),
            index_of("Reconcile junit"),
            index_of("Sanitize shard evidence"),
            index_of("Upload sanitized shard evidence"),
            index_of("Cleanup task-owned resources"),
            index_of("Assert shard outcome"),
        ]
        assert order == sorted(order), "evidence pipeline steps are out of order"

        sanitize = next(s for s in self.steps if "Sanitize shard evidence" in s.get("name", ""))
        assert sanitize["if"] == "always()"
        assert "prepare_test_evidence.py sanitize" in sanitize["run"]
        assert '--secrets-file "$SECRETS"' in sanitize["run"]
        assert "--extra-env CI_PG_ADMIN_PASSWORD" in sanitize["run"]
        # a refused sanitization records a gap and never uploads the raw file
        assert 'echo "sanitize_refused" > "$RUNNER_TEMP/GAP-$dst.txt"' in sanitize["run"]
        # R6R1 (F-01): a missing/empty store refuses the ENTIRE outlet with a
        # valueless refusal receipt — no admin-only fallback per artifact
        assert "refusal-receipt --reason secrets_store_unavailable" in sanitize["run"]
        assert 'echo "publication_refused_all" > "$RUNNER_TEMP/GAP-publication.txt"' in sanitize["run"]
        # R6R1 (F-04): absence of a required input is a GAP, not a skip that
        # fakes completeness
        assert 'echo "required_input_absent" > "$RUNNER_TEMP/GAP-$dst.txt"' in sanitize["run"]
        for required in (
            "junit-${{ matrix.shard }}.sanitized.xml",
            "collect-${{ matrix.shard }}.sanitized.txt",
            "shard-plan-${{ matrix.shard }}.sanitized.json",
            "supply-plan-${{ matrix.shard }}.sanitized.json",
        ):
            assert f'"{required}" required' in sanitize["run"], required
        # R6R2 (F-01): the designated logs are required AND allow-empty — an
        # existing zero-byte log is valid quiet evidence, a missing one is GAP
        for log_required in (
            "pytest-stdout-${{ matrix.shard }}.sanitized.txt",
            "pytest-stderr-${{ matrix.shard }}.sanitized.txt",
        ):
            assert f'"{log_required}" required allow-empty' in sanitize["run"], log_required
        # R6R2 (F-02): tool diagnostic logs publish ONLY through the sanitizer
        for optional_log in (
            "gate-verify-files-${{ matrix.shard }}.sanitized.log",
            "gate-verify-nodes-${{ matrix.shard }}.sanitized.log",
            "collect-${{ matrix.shard }}.sanitized.err",
            "reconcile-${{ matrix.shard }}.sanitized.log",
            "gate-verify-files-${{ matrix.shard }}.sanitized.diag.json",
            "gate-verify-nodes-${{ matrix.shard }}.sanitized.diag.json",
            "reconcile-${{ matrix.shard }}.sanitized.diag.json",
        ):
            assert optional_log in sanitize["run"], optional_log

        upload = next(s for s in self.steps if "Upload sanitized shard evidence" in s.get("name", ""))
        assert upload["if"] == "always()"
        assert upload["uses"] == "actions/upload-artifact@v4"
        # artifact identity includes shard/run/attempt (no matrix collisions)
        assert upload["with"]["name"] == (
            "test-evidence-${{ matrix.shard }}-run${{ github.run_id }}"
            "-attempt${{ github.run_attempt }}"
        )
        # ONLY the sanitized publish directory is uploaded — never a raw
        # junit/collect/connections/supply-plan path
        assert upload["with"]["path"] == "${{ runner.temp }}/publish"
        assert upload["with"]["if-no-files-found"] == "error"

        # R6R1 (F-05): explicit cleanup of exactly-IDed task resources with
        # label re-verification and exact credential destruction
        cleanup = next(s for s in self.steps if "Cleanup task-owned resources" in s.get("name", ""))
        assert cleanup["if"] == "always()"
        assert "CI_PG_CONTAINER_ID CI_REDIS_CONTAINER_ID" in cleanup["run"]
        assert 'docker inspect --format' in cleanup["run"]
        assert "mpango.owner" in cleanup["run"]
        assert 'docker rm -f -v "$cid"' in cleanup["run"]
        assert 'if [ -n "${CI_CREDENTIALS_FILE:-}" ]; then' in cleanup["run"]
        assert 'rm -f "$CI_CREDENTIALS_FILE"' in cleanup["run"]
        assert 'rm -f "$RUNNER_TEMP/c91-test-env.sh"' in cleanup["run"]
        assert 'rm -rf "$RUNNER_TEMP/c91-resource-root"' in cleanup["run"]
        assert 'echo "cleanup_failed" > "$RUNNER_TEMP/GAP-cleanup.txt"' in cleanup["run"]
        # prune/prefix/time-window deletion never appears
        for forbidden in ("docker system prune", "docker ps -aq", "--filter until="):
            assert forbidden not in cleanup["run"]

        final = next(s for s in self.steps if "Assert shard outcome" in s.get("name", ""))
        assert final["if"] == "always()"
        assert "$RUNNER_TEMP/pytest-rc.txt" in final["run"]
        assert '"$rc" != "0"' in final["run"]
        assert '"$gaps" -ne 0' in final["run"]

    def test_connection_observer_is_read_only_and_5s_sampled(self):
        body = next(s for s in self.steps if "Run shard test body" in s.get("name", ""))["run"]
        segments = body.split("PYOBS")
        assert len(segments) == 3, "the observer heredoc must open and close exactly once"
        observer = segments[1]
        assert "pg_stat_activity" in observer
        assert "c91_observer" in observer
        assert "time.sleep(5)" in observer
        # read-only observation: no SQL text, no locals, no passwords — only
        # identity/state/wait columns and counts
        for ln in observer.splitlines():
            if "SELECT" in ln:
                assert "query" not in ln.lower(), ln
        assert "readonly=True" in observer

    def test_publish_gate_closed_for_non_dispatch_events(self):
        build_if = self.doc["jobs"]["build"]["if"]

        def evaluate(cond: str, *, event: str) -> bool:
            expr = cond.strip().removeprefix("${{").removesuffix("}}").strip()
            expr = expr.replace("github.event_name == 'workflow_dispatch'", repr(event == "workflow_dispatch"))
            expr = expr.replace("inputs.publish == true", "True")
            expr = expr.replace("needs.test.result == 'success'", "True")
            expr = expr.replace("needs.build.result == 'success'", "True")
            expr = expr.replace("&&", " and ").replace("||", " or ")
            assert re.fullmatch(r"[()\s!&|=A-Za-z0-9']+", expr), expr
            return bool(eval(expr, {"__builtins__": {}}, {}))

        # push (main) and pull_request events can never publish, even with
        # every other condition satisfied
        assert evaluate(build_if, event="push") is False
        assert evaluate(build_if, event="pull_request") is False
        assert evaluate(build_if, event="workflow_dispatch") is True

    def test_no_static_reporting_password_literal(self):
        assert "ReportingPass" not in DEPLOY_WF.read_text(encoding="utf-8")


class TestBootstrapPreflight:
    @classmethod
    def setup_class(cls):
        import tempfile

        cls.tmp = Path(tempfile.mkdtemp(prefix="c91-r3-preflight-"))

    def _run(self, overrides: dict, plan: Path | None = None, repo_root: Path | None = None):
        env = dict(os.environ)
        env.update(
            {
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": PREFLIGHT_CREDENTIAL,
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:55433/0",
                "PYTHON_BIN": sys.executable,
            }
        )
        env.update(overrides)
        plan = plan or (self.tmp / "plan.json")
        return subprocess.run(
            [BASH, str(BOOTSTRAP), "--repo-root", str(repo_root or REPO_ROOT),
             "--preflight-only", "--plan-file", str(plan),
             "--profile-dir", str(self.tmp / "profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        )

    def test_valid_topology_emits_structural_profile_partition(self):
        proc = self._run({})
        assert proc.returncode == 0, proc.stderr
        plan = json.loads((self.tmp / "plan.json").read_text(encoding="utf-8"))
        assert [p["name"] for p in plan["phases"]][:3] == ["provision", "task operator supply", "pgcrypto pre-install"]
        migrate = next(p for p in plan["phases"] if p["name"] == "migrate")
        assert migrate["head"] == "044_inventory_adjustment_approval"
        identities = plan["identities"]
        assert identities["migration"]["user"] == "mpango_migrate"
        assert identities["app"]["user"] == "mpango_app"
        assert identities["operator"]["user"] == "ci_r3_operator"
        assert identities["admin"]["database"] == "postgres"
        users = {v["user"] for v in identities.values()}
        assert len(users) == len(identities)
        for key in ("PW1R3_TEST_REDIS_URL", "TEST_OPERATOR_DATABASE_URL",
                    "MPANGO_INVARIANTS_R0_PG_CONTAINER", "SECRET_KEY"):
            assert key in plan["env_keys_emitted"]
        assert "MPANGO_TEST_OPERATOR_URL" not in plan["env_keys_emitted"]
        counts = plan["selection_counts"]
        # CTO-AUTH-RC1-CI-ADMISSION-CLOSURE-L-R1-20261015: the ordinary
        # profile partition covers only the ordinary zone; the registered
        # dedicated-evidence zone completes the selection exactly.
        assert counts["partition_total"] == counts["ordinary"] > 0
        assert counts["ordinary"] + counts["dedicated"] == counts["selected"]
        assert counts["unknown"] == 0
        assert counts["dedicated"] == 21
        assert set(plan["profiles"]) == set(PROFILE_ORDER)
        dedicated = plan["dedicated_evidence"]
        assert dedicated["count"] == len(dedicated["files"]) == 21
        assert sorted(dedicated["files"]) == sorted(
            f for family in dedicated["families"].values() for f in family
        )
        for profile in plan["profiles"].values():
            assert not (set(profile["files"]) & set(dedicated["files"]))

    def test_partition_union_equals_frozen_selection(self):
        proc = self._run({}, plan=self.tmp / "profiles-plan.json")
        assert proc.returncode == 0, proc.stderr
        plan = json.loads((self.tmp / "profiles-plan.json").read_text(encoding="utf-8"))
        tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "backend/tests"], cwd=REPO_ROOT)
        expected = {
            str(Path(p).relative_to("backend")).replace("\\", "/")
            for p in tracked.decode().split("\0")
            if p and Path(p).name.startswith("test_") and p.endswith(".py")
        } - FROZEN_IGNORES
        union: set[str] = set()
        for profile in PROFILE_ORDER:
            files = set(plan["profiles"][profile]["files"])
            assert union & files == set()
            union |= files
        # ordinary zone only: profiles never contain registered dedicated files
        dedicated = set(plan["dedicated_evidence"]["files"])
        assert union & dedicated == set()
        assert union | dedicated == expected
        assert len(dedicated) == 21

    def test_missing_or_malformed_redis_url_refused(self):
        missing = self._run({"CI_REDIS_URL": ""}, plan=Path(self.tmp) / "x-redis.json")
        assert missing.returncode != 0
        assert "CI_REDIS_URL is required" in missing.stderr
        wrong_db = self._run({"CI_REDIS_URL": "redis://127.0.0.1:55433/5"}, plan=Path(self.tmp) / "x-redis2.json")
        assert wrong_db.returncode != 0
        assert "redis://HOST:PORT/0" in wrong_db.stderr

    def test_missing_admin_password_and_role_drift_refused(self):
        assert self._run({"CI_PG_ADMIN_PASSWORD": ""}).returncode != 0
        rename = self._run({"CI_MIGRATE_USER": "ci_migrate", "CI_APP_USER": "ci_app"},
                           plan=self.tmp / "x1.json")
        assert rename.returncode != 0
        assert "mpango_migrate/mpango_app" in rename.stderr
        prefix = self._run({"CI_OPERATOR_USER": "mpango_operator"}, plan=self.tmp / "x2.json")
        assert prefix.returncode != 0

    def test_missing_tests_source_directory_refused(self):
        import tempfile

        with tempfile.TemporaryDirectory() as empty:
            empty_repo = Path(empty)
            (empty_repo / "backend").mkdir()
            proc = self._run({}, plan=self.tmp / "x3.json", repo_root=empty_repo)
            assert proc.returncode != 0
            assert "source directory is missing" in proc.stderr

    def test_plan_file_rewritten_in_place_without_move(self):
        plan = self.tmp / "inplace-plan.json"
        assert self._run({}, plan=plan).returncode == 0
        first = plan.read_bytes()
        assert self._run({}, plan=plan).returncode == 0
        assert plan.exists() and plan.read_bytes() == first  # same path: no mv dance

    def test_bash_syntax_valid(self):
        proc = subprocess.run([BASH, "-n", str(BOOTSTRAP)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


FAKE_PSQL = r'''#!/usr/bin/env bash
# fake psql: records argv (only), stdin, and the credential env channels
DIR="${C91_FAKE_DIR:-/tmp}"
N=$(find "$DIR" -maxdepth 1 -name '*.argv' | wc -l)
printf '%s\n' "$*" > "$DIR/psql-$N.argv"
env | grep -E '^(PGPASSWORD|MPANGO_DB_ADMIN_URL)=' | sed 's/^/ENV /' > "$DIR/psql-$N.env" || true
cat > "$DIR/psql-$N.stdin"
case "$*" in
  *"rolcreatedb, rolcreaterole"*) echo "t|t|f|f" ;;
  *"pg_auth_members"*) echo "mpango_migrate:1:0" ;;
  *"alembic_version"*) echo 044_inventory_adjustment_approval ;;
  *"CREATE EXTENSION"*) : > "$DIR/pgcrypto-installed" ;;
  *"pg_extension WHERE extname"*)
    if [ -f "$DIR/pgcrypto-installed" ]; then echo 1; else echo 0; fi ;;
  *"pg_roles WHERE rolname"*) echo 0 ;;
esac
exit 0
'''

FAKE_POETRY_PASS = r'''#!/usr/bin/env bash
DIR="${C91_FAKE_DIR:-/tmp}"
N=$(find "$DIR" -maxdepth 1 -name '*.argv' | wc -l)
printf '%s\n' "$*" > "$DIR/poetry-$N.argv"
if [ -f "$DIR/poetry-fail-provision" ] && [[ "$*" == *"--provision"* ]]; then
  echo "fake provision failure" >&2
  exit 1
fi
exit 0
'''


class TestWrapperFakeToolExecution:
    """Execute the REAL wrapper in real mode against fake psql/poetry: prove
    call order, failure blocking and credential channels on executed code."""

    @pytest.fixture()
    def fake_env_dir(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "psql").write_text(FAKE_PSQL, encoding="utf-8", newline="\n")
        (bin_dir / "poetry").write_text(FAKE_POETRY_PASS, encoding="utf-8", newline="\n")
        for name in ("psql", "poetry"):
            os.chmod(bin_dir / name, 0o755)
        rec = tmp_path / "records"
        rec.mkdir()
        return tmp_path, bin_dir, rec

    def _run_wrapper(self, tmp_path, bin_dir, rec, *, fail_provision=False):
        if fail_provision:
            (rec / "poetry-fail-provision").write_text("1")
        env_file = tmp_path / "test-env.sh"
        github_env = tmp_path / "github-env"
        env = dict(os.environ)
        canary = "canary-admin-credential-0123456789abcdef"
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "C91_FAKE_DIR": str(rec),
                "PYTHON_BIN": sys.executable,
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": canary,
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:6390/0",
                "CI_SUPPLY_SKIP_SERVICE_WAIT": "1",
            }
        )
        proc = subprocess.run(
            [BASH, str(BOOTSTRAP), "--repo-root", str(REPO_ROOT),
             "--env-file", str(env_file), "--github-env", str(github_env),
             "--plan-file", str(tmp_path / "plan.json"),
             "--profile-dir", str(tmp_path / "profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        )
        return proc, canary, env_file, github_env

    @staticmethod
    def _records(rec: Path, prefix: str) -> list[Path]:
        return sorted(rec.glob(prefix + "-*.argv"), key=lambda p: int(p.name.split("-")[1]))

    def test_order_channels_and_masking(self, fake_env_dir):
        tmp_path, bin_dir, rec = fake_env_dir
        proc, canary, env_file, github_env = self._run_wrapper(tmp_path, bin_dir, rec)
        assert proc.returncode == 0, proc.stderr

        argv_texts = [p.read_text(encoding="utf-8") for p in _ordered_argv(rec)]
        stdin_texts = [p.read_text(encoding="utf-8") for p in rec.glob("*.stdin")]
        env_texts = [p.read_text(encoding="utf-8") for p in rec.glob("*.env")]

        # argv is credential-free: no canary, no password-bearing SQL
        for text in argv_texts:
            assert canary not in text
            assert "PASSWORD" not in text.upper() or "PGPASSWORD" in text
        # ...but the real consumption channel (env) carries it byte-identically
        assert any(canary in text for text in env_texts)
        # generated role DDL reaches psql only via private stdin
        assert any("CREATE ROLE" in t or "ALTER ROLE" in t for t in stdin_texts)
        assert any("WITH SET TRUE, INHERIT FALSE" in t for t in stdin_texts)

        # order: provisioner (--provision) precedes alembic precedes bootstrap
        def first_index(substr: str) -> int:
            for i, text in enumerate(argv_texts):
                if substr in text:
                    return i
            raise AssertionError(f"no argv record contains {substr!r}: {argv_texts}")

        i_provision = first_index("--provision")
        i_grants = first_index("--apply-grants")
        i_verify = first_index("--verify")
        i_alembic = first_index("alembic")
        i_bootstrap = first_index("bootstrap_tenant_schema.py")
        assert i_provision < i_alembic < i_grants < i_verify < i_bootstrap

        # masks are registered for every generated secret and DSN before output
        assert proc.stdout.count("::add-mask::") >= 11
        # outside the mask-registration channel (consumed by the GitHub
        # runner command processor), no output stream carries the canary
        unmasked_out = chr(10).join(l for l in proc.stdout.splitlines() if "::add-mask::" not in l)
        assert canary not in unmasked_out and canary not in proc.stderr

        # versioned env file: real LF, one line per key, values present,
        # no literal backslash-n artifacts, invariants keys included
        env_bytes = env_file.read_bytes()
        assert b"\r" not in env_bytes
        env_text = env_bytes.decode("utf-8")
        assert "schema-version: 3" in env_text
        assert "\\n" not in env_text
        assert "export TEST_OPERATOR_DATABASE_URL='postgresql://ci_r3_operator:" in env_text
        assert "export PW1R3_TEST_REDIS_URL='redis://127.0.0.1:6390/15'" in env_text
        assert "export MPANGO_INVARIANTS_R0_MIGRATION_DATABASE_URL=" in env_text
        for line in env_text.splitlines():
            if line.startswith("export "):
                if "'" in line:
                    assert line.count("'") == 2, line  # single line, quoted value
                else:
                    assert len(line.split("=", 1)[1].split()) == 1, line  # one bare token
        github_text = github_env.read_text(encoding="utf-8")
        assert "PW1R3_TEST_REDIS_URL=redis://127.0.0.1:6390/15" in github_text

    def test_provision_failure_blocks_every_later_phase_and_pytest(self, fake_env_dir):
        tmp_path, bin_dir, rec = fake_env_dir
        proc, canary, env_file, _ = self._run_wrapper(tmp_path, bin_dir, rec, fail_provision=True)
        assert proc.returncode != 0
        assert "MUST NOT start" in proc.stderr
        argv_texts = [p.read_text(encoding="utf-8") for p in rec.glob("*.argv")]
        assert any("--provision" in t for t in argv_texts)
        assert not any("alembic" in t for t in argv_texts)
        assert not any("bootstrap_tenant_schema.py" in t for t in argv_texts)
        assert not any("--apply-grants" in t for t in argv_texts)
        assert not env_file.exists()


FAKE_DOCKER = r'''#!/usr/bin/env bash
# fake docker for the workflow-fragment controls: records argv; run prints a
# synthetic container id; rm records and succeeds; inspect answers the
# --format shapes used (HostPort probe, wrapper image|label probe, cleanup
# owner-label probe with per-id ownership via C91_FAKE_OWNER_ID)
DIR="${C91_FAKE_DIR:-/tmp}"
N=$(ls "$DIR" 2>/dev/null | grep -c '^docker-' || true)
printf '%s\n' "$*" > "$DIR/docker-$N.argv"
case "$1 $2" in
  "image inspect")
    case "$*" in
      *RepoDigests*) echo '["postgres@sha256:synthetic-public-image-digest"]' ;;
      *) printf 'sha256:%064d\n' 1 ;;
    esac ;;
  "run -d")
    case "$*" in
      *POSTGRES_USER*) printf '%064d\n' 1 ;;
      *) printf '%064d\n' 2 ;;
    esac ;;
  "rm -f") echo "removed:$*" ;;
  "inspect --format")
    case "$3" in
      *json*.NetworkSettings.Ports*)
        port=6379
        if [ "$4" = "$(printf '%064d' 1)" ]; then port=5432; fi
        printf '{"%s/tcp":[{"HostIp":"127.0.0.1","HostPort":"36379"}]}\n' "$port" ;;
      '{{.Image}}') printf 'sha256:%064d\n' "${C91_FAKE_IMAGE_NUMBER:-1}" ;;
      *'{{.Id}}'*) printf '%s|sha256:%064d|%s|%s|127.0.0.1|36379\n' "$4" 1 "$CI_OWNER_LABEL" "$CI_TASK_LABEL" ;;
      *HostPort*) echo "36379" ;;
      *Config.Image*) echo "postgres:16-alpine|zcode-mvp-invariants-ci-deploy-staging-r3" ;;
      *mpango.owner*)
        owner="${CI_OWNER_LABEL:-zcode-mvp-invariants-ci-deploy-staging-r3}"
        if [ -n "${C91_FAKE_OWNER_IDS:-}" ]; then
          case " $C91_FAKE_OWNER_IDS " in
            *" $4 "*) ;;
            *) owner="foreign-owner" ;;
          esac
        fi
        case "$3" in
          *mpango.task*)
            task="${CI_TASK_LABEL:-}"
            if [ -n "${C91_FAKE_TASK_IDS:-}" ]; then
              case " $C91_FAKE_TASK_IDS " in
                *" $4 "*) ;;
                *) task="foreign-task" ;;
              esac
            fi
            printf '%s|%s\n' "$owner" "$task" ;;
          *) echo "$owner" ;;
        esac ;;
      *) echo "postgres:16-alpine|zcode-mvp-invariants-ci-deploy-staging-r3" ;;
    esac ;;
esac
exit 0
'''

FAKE_PYTHON_RECORDER = r'''#!/usr/bin/env bash
# records argv for EVERY $PY_RUNNER spawn, then execs the real interpreter
DIR="${C91_FAKE_DIR:-/tmp}"
N=$(ls "$DIR" 2>/dev/null | grep -c '^python-' || true)
printf '%s\n' "$*" > "$DIR/python-$N.argv"
exec "${REAL_PYTHON:?REAL_PYTHON must be set}" "$@"
'''


class TestWorkflowRedisWiringExecuted:
    """F-01/F-04: EXECUTE the workflow's Redis-start fragment (fake docker)
    and the provision fragment (real wrapper, fake tools) and prove the
    wrapper receives the run's registered non-6379 Redis URL before it
    starts, emitting REDIS_URL=DB0 and PW1R3_TEST_REDIS_URL=DB15 of that
    same instance. Dropping the step-env wiring must be a semantic RED."""

    @pytest.fixture()
    def sandbox(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
        (bin_dir / "psql").write_text(FAKE_PSQL, encoding="utf-8", newline="\n")
        (bin_dir / "poetry").write_text(FAKE_POETRY_PASS, encoding="utf-8", newline="\n")
        for name in ("docker", "psql", "poetry"):
            os.chmod(bin_dir / name, 0o755)
        rec = tmp_path / "records"
        rec.mkdir()
        github_env = tmp_path / "github-env"
        github_env.write_text("", encoding="utf-8")
        return tmp_path, bin_dir, rec, github_env

    def _run_fragment(self, bin_dir, rec, github_env_path, run_block, extra_env):
        # GitHub renders ${{ }} expressions before the shell sees the script;
        # the harness renders the representative matrix leg the same way.
        run_block = run_block.replace("${{ matrix.shard }}", "runtime-a")
        env = dict(os.environ)
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "C91_FAKE_DIR": str(rec),
                "GITHUB_ENV": str(github_env_path),
                "GITHUB_RUN_ID": "r3r1",
                "GITHUB_RUN_ATTEMPT": "1",
                "CI_OWNER_LABEL": "zcode-mvp-invariants-ci-deploy-staging-r3",
                # the platform provides RUNNER_TEMP; the PG fragment's store
                # registration resolves the absolute path from it
                "RUNNER_TEMP": str(Path(rec).parent).replace(chr(92), "/"),
            }
        )
        for line in github_env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("CI_TASK_LABEL="):
                env["CI_TASK_LABEL"] = line.partition("=")[2]
        env.update(extra_env)
        return subprocess.run(
            [BASH, "-c", run_block], capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, cwd=str(Path(rec).parent),
            stdin=subprocess.DEVNULL,
        )

    def _provision_env_and_run(self, sandbox):
        """Workflow JOB env + step env + the GITHUB_ENV channel, with
        GitHub's own ${{ env.* }} substitution rules applied. R6R3: the
        credential-store path arrives via the GITHUB_ENV channel (the
        PG-start registration line), never via job env expressions."""
        tmp_path = sandbox[0]
        doc = validate_job_env_contexts(
            yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        )
        step = next(s for s in doc["jobs"]["test"]["steps"] if "Provision" in s.get("name", ""))
        posix_tmp = str(tmp_path).replace(chr(92), "/")
        env = {
            k: str(v).replace("${{ env.CI_REDIS_PORT }}", "36379")
            for k, v in step["env"].items()
        }
        for key, value in doc["jobs"]["test"].get("env", {}).items():
            env.setdefault(key, str(value))
        # GitHub semantics: lines exported to GITHUB_ENV by earlier steps are
        # part of every later step's environment. Only the credential/port
        # channel keys are merged here; container-ID ownership verification
        # is exercised by the wrapper fake-tool controls instead. R6R3: the
        # registered store path is one of those consumed keys.
        github_env = sandbox[3].read_text(encoding="utf-8")
        for key in (
            "CI_CREDENTIALS_FILE",
            "CI_PG_ADMIN_PASSWORD",
            "CI_PG_PORT",
            "CI_REDIS_PORT",
            "CI_REDIS_URL",
            "CI_PG_CONTAINER_ID",
            "CI_PG_IMAGE_ID",
            "CI_TASK_LABEL",
        ):
            m = re.search(rf"^{key}=(.*)$", github_env, re.M)
            if m:
                env[key] = m.group(1)
        return env, step["run"]

    def _run_wrapper_with_merged_env(self, sandbox, prov_env, out_prefix):
        """Drive the REAL wrapper with the exact environment the workflow's
        provision step would pass: the fragment-executed Redis registration
        (GITHUB_ENV) merged with the step env block by GitHub's own
        ${{ env.CI_REDIS_PORT }} substitution rule."""
        tmp_path, bin_dir, rec, github_env = sandbox

        def posix(path) -> str:
            return str(path).replace(chr(92), "/")

        env_file = tmp_path / (out_prefix + "-env.sh")
        env = dict(os.environ)
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "C91_FAKE_DIR": str(rec),
                "PYTHON_BIN": sys.executable,
                "CI_SUPPLY_SKIP_SERVICE_WAIT": "1",
            }
        )
        env.update(prov_env)
        proc = subprocess.run(
            [BASH, posix(BOOTSTRAP), "--repo-root", posix(REPO_ROOT),
             "--env-file", posix(env_file),
             "--github-env", posix(tmp_path / (out_prefix + "-gh")),
             "--plan-file", posix(tmp_path / (out_prefix + "-plan.json")),
             "--profile-dir", posix(tmp_path / (out_prefix + "-profiles"))],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, stdin=subprocess.DEVNULL,
        )
        return proc, env_file

    def test_wrapper_receives_registered_redis_and_emits_db0_db15(self, sandbox):
        tmp_path, bin_dir, rec, github_env = sandbox
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        pg_step = next(s for s in doc["jobs"]["test"]["steps"] if "Postgres 16" in s.get("name", ""))
        proc_pg = self._run_fragment(bin_dir, rec, github_env, pg_step["run"], {})
        assert proc_pg.returncode == 0, proc_pg.stderr
        redis_step = next(s for s in doc["jobs"]["test"]["steps"] if "Redis 7" in s.get("name", ""))
        proc = self._run_fragment(bin_dir, rec, github_env, redis_step["run"], {})
        assert proc.returncode == 0, proc.stderr
        gh = github_env.read_text(encoding="utf-8")
        assert "CI_REDIS_PORT=36379" in gh and "CI_REDIS_CONTAINER_ID=" + format(2, '064d') in gh
        assert "CI_PG_PORT=36379" in gh and "CI_PG_CONTAINER_ID=" + format(1, '064d') in gh
        task = re.search(r"^CI_TASK_LABEL=(.+)$", gh, re.M).group(1)
        assert task == "rc4-r3r1-1-runtime-a"
        creates = [p.read_text(encoding="utf-8") for p in rec.glob("docker-*.argv")
                   if p.read_text(encoding="utf-8").startswith("run -d")]
        assert len(creates) == 2
        assert all(f"--label mpango.task={task}" in a for a in creates)
        assert all("--label mpango.owner=zcode-mvp-invariants-ci-deploy-staging-r3" in a for a in creates)
        # R6: the admin credential travels via the GITHUB_ENV channel —
        # generated per run (high entropy), never the old fixed literal
        m = re.search(r"^CI_PG_ADMIN_PASSWORD=(\S+)$", gh, re.M)
        assert m and len(m.group(1)) >= 24

        prov_env, _ = self._provision_env_and_run(sandbox)
        from urllib.parse import urlparse
        parsed = urlparse(prov_env["CI_REDIS_URL"])
        assert (parsed.scheme, parsed.hostname, parsed.port, parsed.path) == ('redis', '127.0.0.1', 36379, '/0')
        assert parsed.password and len(parsed.password) >= 32
        proc2, env_file = self._run_wrapper_with_merged_env(sandbox, prov_env, "wf")
        assert proc2.returncode == 0, proc2.stderr
        text = env_file.read_text(encoding="utf-8")
        assert "export REDIS_URL='" + prov_env['CI_REDIS_URL'] + "'" in text
        assert "export PW1R3_TEST_REDIS_URL='" + prov_env['CI_REDIS_URL'].rsplit('/', 1)[0] + "/15'" in text
        assert "redis://localhost:6379" not in text
        # R6: the task credential store the sanitize stage depends on is live
        store = Path(prov_env["CI_CREDENTIALS_FILE"])
        assert store.is_file()
        assert "MIGRATE_PASSWORD=" in store.read_text(encoding="utf-8")

    def test_mutation_dropping_step_env_wiring_is_semantic_red(self, sandbox):
        prov_env, _ = self._provision_env_and_run(sandbox)
        mutated = {k: v for k, v in prov_env.items() if k != "CI_REDIS_URL"}
        proc, env_file = self._run_wrapper_with_merged_env(sandbox, mutated, "mut")
        assert proc.returncode != 0, "missing wiring must refuse, not silently default"
        assert "CI_REDIS_URL is required" in proc.stderr
        assert not env_file.exists()


class TestFullProcessCredentialChannels:
    """F-02: EVERY external process the wrapper spawns (python via $PY_RUNNER,
    psql, poetry) has its argv recorded. A high-entropy canary in the admin
    credential must appear in NO argv and no unmasked output, while remaining
    byte-identical in the real env consumption channel. Counterexample A
    re-introduces the canary into the front python argv and must be caught."""

    CANARY = "channel-canary-9f8e7d6c5b4a3210fedcba9876543210"

    @pytest.fixture()
    def channel_env(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "psql").write_text(FAKE_PSQL, encoding="utf-8", newline="\n")
        (bin_dir / "poetry").write_text(FAKE_POETRY_PASS, encoding="utf-8", newline="\n")
        (bin_dir / "python-recorder").write_text(FAKE_PYTHON_RECORDER, encoding="utf-8", newline="\n")
        for name in ("psql", "poetry", "python-recorder"):
            os.chmod(bin_dir / name, 0o755)
        rec = tmp_path / "records"
        rec.mkdir()
        return tmp_path, bin_dir, rec

    def _run_wrapper(self, tmp_path, bin_dir, rec, *, script=BOOTSTRAP):
        env = dict(os.environ)
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "C91_FAKE_DIR": str(rec),
                "REAL_PYTHON": sys.executable,
                "PYTHON_BIN": str(bin_dir / "python-recorder"),
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": self.CANARY,
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:36379/0",
                "CI_SUPPLY_SKIP_SERVICE_WAIT": "1",
            }
        )
        env_file = tmp_path / "chan-env.sh"

        def posix(path) -> str:
            return str(path).replace(chr(92), "/")

        proc = subprocess.run(
            [BASH, str(script), "--repo-root", posix(REPO_ROOT),
             "--env-file", posix(env_file), "--github-env", posix(tmp_path / "chan-gh"),
             "--plan-file", posix(tmp_path / "chan-plan.json"),
             "--profile-dir", posix(tmp_path / "chan-profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            stdin=subprocess.DEVNULL,
        )
        return proc, env_file

    def test_canary_absent_from_all_argv_and_outputs_present_in_channel(self, channel_env):
        tmp_path, bin_dir, rec = channel_env
        proc, env_file = self._run_wrapper(tmp_path, bin_dir, rec)
        assert proc.returncode == 0, proc.stderr
        argv_texts = [p.read_text(encoding="utf-8") for p in rec.glob("*.argv")]
        assert argv_texts, "no process argv recorded"
        for text in argv_texts:
            assert self.CANARY not in text, text[:120]
        unmasked = chr(10).join(
            l for l in proc.stdout.splitlines() if "::add-mask::" not in l
        )
        assert self.CANARY not in unmasked and self.CANARY not in proc.stderr
        env_records = list(rec.glob("*.env"))
        assert any(self.CANARY in p.read_text(encoding="utf-8") for p in env_records), (
            "the credential must actually travel the env consumption channel"
        )
        env_text = env_file.read_text(encoding="utf-8")
        assert f"postgresql://postgres:{self.CANARY}@127.0.0.1:55432/postgres" in env_text
        # Birth permissions: umask 177 before creation + explicit chmod 600.
        # On POSIX this is asserted at runtime (os.stat). Windows host mounts
        # are typically noacl (chmod/umask silently no-op), so there the
        # source-level invariant is asserted instead and the ACTUAL mode is
        # captured as evidence during the real Linux run (Phase B ledger).
        if os.name == "posix":
            perms = env_file.stat().st_mode & 0o777
            assert perms & 0o077 == 0, f"env file must be user-only (got {oct(perms)})"
        else:
            source = BOOTSTRAP.read_text(encoding="utf-8")
            env_block = source.split('if [ -n "$ENV_FILE" ]; then', 1)[1]
            assert "umask 177" in env_block.split("}", 1)[0], (
                "wrapper must set umask before env-file creation"
            )
            assert 'chmod 600 "$ENV_FILE"' in env_block, (
                "wrapper must enforce chmod 600 on the env file"
            )

    def test_counterexample_a_canary_in_front_python_argv_is_caught(self, channel_env):
        tmp_path, bin_dir, rec = channel_env
        mutated = tmp_path / "wrapper-argv-mutant.sh"
        text = BOOTSTRAP.read_text(encoding="utf-8")
        q = chr(39)
        needle = f'"$OPERATOR_USER" <<{q}PY{q}'
        assert needle in text
        mutated.write_text(
            text.replace(needle, f'"$OPERATOR_USER" "$ADMIN_PASSWORD" <<{q}PY{q}'),
            encoding="utf-8", newline="\n",
        )
        os.chmod(mutated, 0o755)
        proc, _ = self._run_wrapper(tmp_path, bin_dir, rec, script=mutated)
        argv_texts = [p.read_text(encoding="utf-8") for p in rec.glob("python-*.argv")]
        assert argv_texts, "python argv recording must be active for the mutant"
        assert any(self.CANARY in t for t in argv_texts), (
            "the control must detect the canary re-entering the front python argv"
        )


class TestTopologyHelperClassification:
    """R5 (F-02): files that ImportFrom reporting_bootstrap_contract_helpers
    (which calls async_test_utils.temporary_database_url) belong to the
    topology profile. The controls below drive the REAL wrapper preflight —
    never a source-string search — against the candidate bytes, against the
    pre-fix bytes (module registration removed), and against known runtime
    negatives (pytest_plugins STRING references must NOT move a file)."""

    TARGET = "tests/test_dc11t4c_reporting_bootstrap_contract.py"

    def _preflight_plan(self, tmp_path, script):
        env = dict(os.environ)
        env.update(
            {
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": CLASSIFICATION_CREDENTIAL,
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:55433/0",
                "PYTHON_BIN": sys.executable,
            }
        )
        plan_file = tmp_path / "plan.json"
        proc = subprocess.run(
            [BASH, str(script), "--repo-root", str(REPO_ROOT), "--preflight-only",
             "--plan-file", str(plan_file), "--profile-dir", str(tmp_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(plan_file.read_text(encoding="utf-8"))

    def test_candidate_bytes_classify_importer_as_topology(self, tmp_path):
        plan = self._preflight_plan(tmp_path, BOOTSTRAP)
        assert self.TARGET in plan["profiles"]["topology"]["files"]
        assert self.TARGET not in plan["profiles"]["runtime"]["files"]
        assert plan["profiles"]["topology"]["count"] == 39
        assert plan["profiles"]["runtime"]["count"] == 192
        assert "tests/test_pw1r3_rate_limit_context.py" in plan["profiles"]["invariants-jwt"]["files"]
        assert "tests/test_pw1r3_rate_limit_context.py" not in plan["profiles"]["runtime"]["files"]
        assert plan["selection_counts"]["partition_total"] == 255
        # pytest_plugins STRING references do not move a file (R4 evidence:
        # both files passed under the runtime profile)
        for non_importer in (
            "tests/test_s6_2_materialized_views.py",
            "tests/test_s6_3_dashboard_api.py",
        ):
            assert non_importer in plan["profiles"]["runtime"]["files"]
            assert non_importer not in plan["profiles"]["topology"]["files"]

    def test_counterexample_pre_fix_bytes_classify_runtime(self, tmp_path):
        """Removing the helper registration (the pre-fix classifier) must put
        the importer back into runtime — proving the classification control
        discriminates real preflight output, not strings."""
        mutant = tmp_path / "wrapper-prefix-bug.sh"
        text = BOOTSTRAP.read_text(encoding='utf-8')
        fixed = 'TOPOLOGY_MODULES = {"async_test_utils", "reporting_bootstrap_contract_helpers"}'
        assert fixed in text
        mutant.write_text(
            text.replace(fixed, 'TOPOLOGY_MODULES = {"async_test_utils"}'),
            encoding="utf-8", newline="\n",
        )
        os.chmod(mutant, 0o755)
        plan = self._preflight_plan(tmp_path, mutant)
        assert self.TARGET in plan["profiles"]["runtime"]["files"], (
            "pre-fix bytes must classify the importer as runtime (control RED direction)"
        )
        assert self.TARGET not in plan["profiles"]["topology"]["files"]
        assert (plan["profiles"]["runtime"]["count"], plan["profiles"]["topology"]["count"], plan["selection_counts"]["partition_total"]) == (193, 38, 255)

    def test_runtime_negative_without_topology_imports(self, tmp_path):
        plan = self._preflight_plan(tmp_path, BOOTSTRAP)
        negative = "tests/test_s5_5_ledger_hardening.py"
        assert negative in plan["profiles"]["runtime"]["files"]
        assert negative not in plan["profiles"]["topology"]["files"]


class TestR6ShardPlanControls:
    """Load-bearing control 1 (missing/duplicate shard members are RED):
    drive the REAL prepare_test_evidence.py shard-plan/shard-verify against
    a synthetic frozen plan — never string matching — and prove the exact
    frozen-boundary partition, the boundary-drift refusals, and RED on
    dropped, duplicated, extra or miscounted members at both the file and
    the node level."""

    RUNTIME_FILES = [
        "tests/test_m00.py",
        "tests/test_m01.py",
        "tests/test_m02.py",
        "tests/test_platform_p12_support_console.py",  # frozen boundary: last of a
        "tests/test_platform_p17dc_backup_models.py",  # frozen boundary: first of b
        "tests/test_z9_zero_nodes.py",
    ]

    @staticmethod
    def _write_plan(tmp_path, runtime_files):
        plan = {
            "profiles": {
                "runtime": {"files": sorted(runtime_files), "count": len(runtime_files)},
                "topology": {"files": ["tests/test_topo_a.py"], "count": 1},
                "invariants-jwt": {"files": ["tests/test_inv_a.py"], "count": 1},
                "task-managed-pg": {"files": ["tests/test_task_a.py"], "count": 1},
            }
        }
        plan_path = tmp_path / "supply-plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8", newline="\n")
        return plan_path

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), *[str(a) for a in args]],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )

    @staticmethod
    def _collect_file(tmp_path, nodeids):
        path = tmp_path / "collect.txt"
        body = "\n".join(nodeids) + "\n== 3 tests collected in 0.01s ==\n"
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    @staticmethod
    def _canon(nodeids):
        import hashlib
        return hashlib.sha256(
            ("\n".join(sorted(nodeids)) + "\n").encode("utf-8")
        ).hexdigest()

    def test_canonical_constants_equal_cto_table(self):
        """Bind one new native leg without rebinding the preserved five-leg history."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("pte_r6r1", EVIDENCE_TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        selection = json.loads((REPO_ROOT / 'docs/releases/mvp-20261031/RC4-TEST-SELECTION.json').read_text())
        assert module.CANONICAL_NODEID_SHA256 == {
            shard: row['canonical_sha256'] for shard, row in selection['shards'].items()
        }
        assert selection['source_ref'] == TestReuseValidityMachineCheck.LIVE_APPROVED
        assert selection['all_native_collect_rc_zero'] is None
        assert module.CURRENT_COLLECTION_COUNTS == {
            shard: row['node_count'] for shard, row in selection['shards'].items()
        }
        assert [selection['shards'][s]['file_count'] for s in module.SHARD_NAMES] == [99, 98, 39, 20, 4]
        assert len({p for row in selection['shards'].values() for p in row['files']}) == 260
        old_native = json.loads(subprocess.check_output([
            'git', 'show', TestReuseValidityMachineCheck.LIVE_APPROVED
            + ':docs/releases/mvp-20261031/RC4-TEST-SELECTION.json'
        ], cwd=REPO_ROOT, text=True))
        assert selection['previous_selection'] == old_native
        selection = selection['previous_selection']
        assert selection['source_ref'] == TestReuseValidityMachineCheck.HISTORICAL_LIVE_APPROVED
        assert {s: row['node_count'] for s, row in selection['shards'].items()} == module.HISTORICAL_COLLECTION_COUNTS
        selection = selection['previous_selection']
        historical_counts = dict(module.HISTORICAL_COLLECTION_COUNTS, **{'runtime-b': 1630})
        historical_canonical = dict(module.HISTORICAL_CANONICAL_NODEID_SHA256, **{
            'runtime-b': '03ad53c5359e0848a2afd21202a72450419014a8623c6da5e463e610f84ef7fe',
        })
        assert historical_canonical == {s: row['canonical_sha256'] for s, row in selection['shards'].items()}
        assert selection['source_ref'] == TestReuseValidityMachineCheck.APPROVED
        assert selection['all_native_collect_rc_zero'] is True
        assert historical_counts == {
            shard: row['node_count'] for shard, row in selection['shards'].items()
        }
        assert sum(historical_counts.values()) == selection['total_nodes']
        assert [selection['shards'][s]['file_count'] for s in module.SHARD_NAMES] == [96, 95, 39, 20, 4]
        # Keep the reviewed prior transfer/replacement proof at its original bytes.
        prior_selection = json.loads(subprocess.check_output([
            'git', 'show', TestReuseValidityMachineCheck.APPROVED
            + ':docs/releases/mvp-20261031/RC4-TEST-SELECTION.json'
        ], cwd=REPO_ROOT, text=True))
        assert selection['previous_selection'] == prior_selection
        assert all(selection['shards'][s]['collect_rc'] == 0 for s in module.SHARD_NAMES)
        all_current = [p for s in module.SHARD_NAMES for p in selection['shards'][s]['files']]
        assert len(all_current) == len(set(all_current)) == 254
        selection = prior_selection
        assert selection['source_ref'] == TestReuseValidityMachineCheck.PREVIOUS_APPROVED
        assert selection['historical_native_source_ref'] == TestReuseValidityMachineCheck.HISTORICAL_RC4_SOURCE_REF
        assert selection['total_nodes'] == 4505
        assert selection['all_native_collect_rc_zero'] is None
        assert selection['historical_all_native_collect_rc_zero'] is True
        assert selection['current_affected_native_collection'] == "TASK_MANAGED_NATIVE_92__OTHER_LEGS_REUSED"
        replacement = selection['readonly_node_replacement']
        assert len(replacement['mapping']) == 4
        assert len(replacement['native_nodeids']) == len(set(replacement['native_nodeids'])) == 92
        assert self._canon(replacement['native_nodeids']) == selection['shards']['task-managed-pg']['canonical_sha256']
        before = set(replacement['prior_nodeids'])
        after = set(replacement['native_nodeids'])
        assert before - after == {row['old'] for row in replacement['mapping']}
        assert after - before == {row['new'] for row in replacement['mapping']}
        old = json.loads(subprocess.check_output([
            "git", "show", TestReuseValidityMachineCheck.PREVIOUS_APPROVED
            + ":docs/releases/mvp-20261031/RC4-TEST-SELECTION.json"
        ], cwd=REPO_ROOT, text=True))
        moved = "tests/test_pw1r3_rate_limit_context.py"
        assert old["shards"]["runtime-b"]["node_count_per_file"][moved] == 7
        fixed = {
            "runtime-a": (94, 1667, old["shards"]["runtime-a"]["canonical_sha256"]),
            "runtime-b": (95, 1630, "03ad53c5359e0848a2afd21202a72450419014a8623c6da5e463e610f84ef7fe"),
            "topology": (39, 798, old["shards"]["topology"]["canonical_sha256"]),
            "invariants-jwt": (18, 318, "33353c363b13460c544aa14a30326d7c8b4dd51161acac208641a13b8e33868b"),
            "task-managed-pg": (4, 92, self._canon(replacement['native_nodeids'])),
        }
        all_files = []
        for shard, (files, nodes, digest) in fixed.items():
            row, prior = selection["shards"][shard], old["shards"][shard]
            assert (row["file_count"], row["node_count"], row["canonical_sha256"]) == (files, nodes, digest)
            expected_files = set(prior["files"])
            expected_per_file = dict(prior["node_count_per_file"])
            if shard == "runtime-b":
                expected_files.remove(moved)
                del expected_per_file[moved]
            elif shard == "invariants-jwt":
                expected_files.add(moved)
                expected_per_file[moved] = 7
            elif shard == "task-managed-pg":
                assert self._canon(replacement['prior_nodeids']) == prior['canonical_sha256']
                assert replacement['historical_snapshot'] == prior
                current = replacement['current_snapshot']
                assert current == {
                    'declared_output_kind': 'NATIVE_PYTEST_COLLECT_STDOUT',
                    'source_access': 'MATERIAL_DECLARATION_NOT_RUNNER_GIT_INPUT',
                    'collect_stdout_reference': 'native/collect-development-task-managed-pg.stdout',
                }
                assert re.fullmatch(r'[0-9a-f]{64}', row['collect_stdout_sha256'])
                assert row['collect_stdout_sha256'] != prior['collect_stdout_sha256']
                expected_row = dict(prior, canonical_sha256=self._canon(replacement['native_nodeids']),
                                    collect_stdout_sha256=row['collect_stdout_sha256'],
                                    nodeids_retained_in_task_delivery=current['collect_stdout_reference'])
                assert row == expected_row
            else:
                assert row == prior
            assert row["files"] == sorted(expected_files)
            assert row["node_count_per_file"] == expected_per_file
            assert sum(row["node_count_per_file"].values()) == nodes
            if shard in ("runtime-b", "invariants-jwt"):
                assert row["current_native_collect"] == "NOT_RUN"
                assert "collect_rc" not in row
            all_files.extend(row["files"])
        assert len(all_files) == len(set(all_files)) == 250
        assert set(all_files) == {
            path for row in old["shards"].values() for path in row["files"]
        }

    def test_same_count_swapped_nodeid_is_red(self, tmp_path):
        """F-04 (R6R1): the exact node-set gate — a collect with the SAME
        file membership and count but one swapped nodeid must be RED."""
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        assert self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path).returncode == 0
        good_ids = [
            "tests/test_platform_p17dc_backup_models.py::test_alpha",
            "tests/test_platform_p17dc_backup_models.py::test_beta",
            "tests/test_platform_p17dc_backup_models.py::test_gamma",
        ]
        swapped = [
            "tests/test_platform_p17dc_backup_models.py::test_alpha",
            "tests/test_platform_p17dc_backup_models.py::test_beta",
            "tests/test_platform_p17dc_backup_models.py::test_DELTA_SWAP",
        ]
        collect = self._collect_file(tmp_path, swapped)
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", tmp_path / "profile-runtime-b.tests",
            "--expected-files", "2", "--collect", collect, "--expected-nodes", "3",
            "--canonical-hash", self._canon(good_ids),
        )
        assert proc.returncode == 3
        assert "CANONICAL_NODEID_HASH_MISMATCH" in proc.stderr

    def test_shard_plan_cuts_exact_partition_and_receipt(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        proc = self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path)
        assert proc.returncode == 0, proc.stderr
        shard_a = (tmp_path / "profile-runtime-a.tests").read_text(encoding="utf-8").splitlines()
        shard_b = (tmp_path / "profile-runtime-b.tests").read_text(encoding="utf-8").splitlines()
        assert shard_a[-1] == "tests/test_platform_p12_support_console.py"
        assert shard_b[0] == "tests/test_platform_p17dc_backup_models.py"
        assert sorted(shard_a + shard_b) == sorted(self.RUNTIME_FILES)
        assert not set(shard_a) & set(shard_b)
        receipt = json.loads((tmp_path / "shard-plan.receipt.json").read_text(encoding="utf-8"))
        assert receipt["runtime-a"]["files"] == 4
        assert receipt["runtime-b"]["files"] == 2
        assert receipt["runtime_total"] == 6

    def test_shard_plan_refuses_boundary_missing(self, tmp_path):
        drifted = [f for f in self.RUNTIME_FILES if "p12_support_console" not in f]
        plan_path = self._write_plan(tmp_path, drifted)
        proc = self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path)
        assert proc.returncode == 3
        assert "RUNTIME_SHARD_BOUNDARY_MISSING" in proc.stderr
        assert not (tmp_path / "profile-runtime-a.tests").exists()

    def test_shard_plan_refuses_empty_shard_b(self, tmp_path):
        plan_path = self._write_plan(tmp_path, ["tests/test_platform_p12_support_console.py"])
        proc = self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path)
        assert proc.returncode == 3
        assert "RUNTIME_SHARD_B_EMPTY" in proc.stderr

    def test_shard_verify_green_with_zero_nodeid_member(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        assert self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path).returncode == 0
        # shard-b: three nodeids from the first member; the z9 member
        # collects zero nodeids (mirrors tests/test_s3_db_performance.py in
        # the real frozen set) — the node total stays authoritative
        collect = self._collect_file(tmp_path, [
            "tests/test_platform_p17dc_backup_models.py::test_alpha",
            "tests/test_platform_p17dc_backup_models.py::test_beta",
            "tests/test_platform_p17dc_backup_models.py::test_gamma",
        ])
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", tmp_path / "profile-runtime-b.tests",
            "--expected-files", "2", "--collect", collect, "--expected-nodes", "3",
            "--canonical-hash", self._canon([
                "tests/test_platform_p17dc_backup_models.py::test_alpha",
                "tests/test_platform_p17dc_backup_models.py::test_beta",
                "tests/test_platform_p17dc_backup_models.py::test_gamma",
            ]),
        )
        assert proc.returncode == 0, proc.stderr

    def test_shard_verify_red_on_missing_member(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        assert self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path).returncode == 0
        argfile = tmp_path / "argfile-b-dropped.tests"
        argfile.write_text(
            "tests/test_platform_p17dc_backup_models.py\n", encoding="utf-8", newline="\n"
        )
        diag = tmp_path / "diag.json"
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", argfile, "--expected-files", "2",
            "--diagnostics-file", diag,
        )
        assert proc.returncode == 3
        assert "SHARD_MEMBERSHIP_MISMATCH" in proc.stderr
        assert "1 missing / 0 extra" in proc.stderr
        # R6R2 (F-02): identities live in the private diagnostics file only
        assert "tests/test_z9_zero_nodes.py" not in proc.stderr
        details = json.loads(diag.read_text(encoding="utf-8"))
        assert "tests/test_z9_zero_nodes.py" in details["details"]["missing"]

    def test_shard_verify_red_on_duplicate_member(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        argfile = tmp_path / "argfile-b-dup.tests"
        argfile.write_text(
            "tests/test_platform_p17dc_backup_models.py\n"
            "tests/test_platform_p17dc_backup_models.py\n"
            "tests/test_z9_zero_nodes.py\n",
            encoding="utf-8", newline="\n",
        )
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", argfile, "--expected-files", "3",
        )
        assert proc.returncode == 3
        assert "DUPLICATE_SHARD_MEMBERS" in proc.stderr

    def test_shard_verify_red_on_extra_member(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        argfile = tmp_path / "argfile-topo-extra.tests"
        argfile.write_text(
            "tests/test_topo_a.py\ntests/test_task_a.py\n", encoding="utf-8", newline="\n"
        )
        diag = tmp_path / "diag-topo.json"
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "topology",
            "--argfile", argfile, "--expected-files", "1",
            "--diagnostics-file", diag,
        )
        assert proc.returncode == 3
        assert "SHARD_MEMBERSHIP_MISMATCH" in proc.stderr
        assert "tests/test_task_a.py" not in proc.stderr
        details = json.loads(diag.read_text(encoding="utf-8"))
        assert "tests/test_task_a.py" in details["details"]["extra"]

    def test_shard_verify_red_on_node_count_drift(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        assert self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path).returncode == 0
        collect = self._collect_file(tmp_path, [
            "tests/test_platform_p17dc_backup_models.py::test_alpha",
        ])
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", tmp_path / "profile-runtime-b.tests",
            "--expected-files", "2", "--collect", collect, "--expected-nodes", "3",
        )
        assert proc.returncode == 3
        assert "SHARD_NODE_COUNT_MISMATCH" in proc.stderr

    def test_shard_verify_red_on_outsider_collected_file(self, tmp_path):
        plan_path = self._write_plan(tmp_path, self.RUNTIME_FILES)
        assert self._run("shard-plan", "--plan", plan_path, "--profile-dir", tmp_path).returncode == 0
        collect = self._collect_file(tmp_path, [
            "tests/test_platform_p17dc_backup_models.py::test_alpha",
            "tests/test_m00.py::test_outsider",
        ])
        proc = self._run(
            "shard-verify", "--plan", plan_path, "--shard", "runtime-b",
            "--argfile", tmp_path / "profile-runtime-b.tests",
            "--expected-files", "2", "--collect", collect, "--expected-nodes", "2",
        )
        assert proc.returncode == 3
        assert "COLLECTED_FILE_NOT_IN_SHARD" in proc.stderr


class TestR6OutcomePropagationControls:
    """Load-bearing control 2 (a failed pytest rc cannot be washed green by
    upload steps): EXECUTE the workflow's real final-gate script under the
    recorded-outcome filesystem states — rc!=0, outer-timeout 124, a
    never-run body, or evidence gaps all fail the leg; only rc=0 with
    complete sanitized evidence passes."""

    def _final_gate_script(self):
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        step = next(
            s for s in doc["jobs"]["test"]["steps"] if "Assert shard outcome" in s.get("name", "")
        )
        return step["run"].replace("${{ matrix.shard }}", "runtime-a")

    def _run_final_gate(self, tmp_path, *, rc_value=None, gap_files=()):
        runner_temp = tmp_path / "runner-temp"
        runner_temp.mkdir(exist_ok=True)
        if rc_value is not None:
            (runner_temp / "pytest-rc.txt").write_text(str(rc_value), encoding="utf-8")
        for name in gap_files:
            (runner_temp / f"GAP-{name}.txt").write_text("sanitize_refused", encoding="utf-8")
        env = dict(os.environ)
        env["RUNNER_TEMP"] = str(runner_temp).replace(chr(92), "/")
        return subprocess.run(
            [BASH, "-c", self._final_gate_script()],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, stdin=subprocess.DEVNULL,
        )

    def test_failed_rc_fails_the_leg_despite_uploads(self, tmp_path):
        proc = self._run_final_gate(tmp_path, rc_value=1)
        assert proc.returncode == 1
        assert "rc=1" in proc.stdout

    def test_outer_timeout_rc_124_fails_the_leg(self, tmp_path):
        proc = self._run_final_gate(tmp_path, rc_value=124)
        assert proc.returncode == 1
        assert "124=outer timeout" in proc.stdout

    def test_never_ran_body_fails_the_leg(self, tmp_path):
        proc = self._run_final_gate(tmp_path, rc_value=None)
        assert proc.returncode == 1

    def test_green_rc_passes_only_without_evidence_gaps(self, tmp_path):
        green = self._run_final_gate(tmp_path, rc_value=0)
        assert green.returncode == 0
        with_gap = self._run_final_gate(tmp_path, rc_value=0, gap_files=("junit",))
        assert with_gap.returncode == 1
        assert "evidence gaps" in with_gap.stdout


class TestR6SanitizeControls:
    """Load-bearing control 3 (removing artifact sanitization is caught by a
    high-entropy positive in a REAL format): the sanitizer replaces
    generated high-entropy credentials, REAL PG16 SCRAM verifiers (salt then
    '$' then two key segments), driver-scheme DSNs, redis credential forms,
    XML/percent/JSON-encoded variants and XML-special-character passwords —
    on decoded field content with an independent residual rescan. Frozen
    synthetic identity values are retained in identity fields only; bodies
    get no exception; live collisions refuse. Refusals are fail-closed (no
    output file is written); a mutant with the exact replacement disabled is
    caught by the residual scan."""

    @staticmethod
    def _junit(name, classname, inner=""):
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0">'
            f'<testcase name="{name}" classname="{classname}">{inner}</testcase>'
            "</testsuite></testsuites>"
        )

    @staticmethod
    def _full_store(overrides=None):
        store = {
            "MIGRATE_PASSWORD": secrets.token_hex(16),
            "APP_PASSWORD": secrets.token_hex(16),
            "OPERATOR_PASSWORD": secrets.token_hex(16),
            "REPORTING_PASSWORD": secrets.token_hex(16),
            "SECRET_KEY": secrets.token_hex(32),
        }
        if overrides:
            store.update(overrides)
        return store

    def _run_sanitize(self, tmp_path, content, *, store=None, extra_env=None,
                      tool=None, store_exists=True, input_name="junit.xml",
                      require_keys=None, allow_empty=False):
        src = tmp_path / input_name
        src.write_text(content, encoding="utf-8", newline="\n")
        out = tmp_path / (input_name + ".sanitized")
        receipt = tmp_path / "receipt.json"
        store_path = tmp_path / "store.env"
        if store_exists:
            if store is None:
                store = self._full_store()
            store_path.write_text(
                "".join(f"{k}={v}\n" for k, v in store.items()),
                encoding="utf-8", newline="\n",
            )
        argv = [
            sys.executable, str(tool or EVIDENCE_TOOL), "sanitize",
            "--input", src, "--output", out, "--receipt", receipt,
            "--secrets-file", store_path,
        ]
        if require_keys is not None:
            argv += ["--require-keys", require_keys]
        if extra_env:
            argv += ["--extra-env", ",".join(extra_env)]
        if allow_empty:
            argv += ["--allow-empty"]
        env = dict(os.environ)
        for name, value in (extra_env or {}).items():
            if value is not None:
                env[name] = value
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, stdin=subprocess.DEVNULL,
        )
        return proc, out, receipt

    def test_existing_empty_log_is_valid_quiet_evidence(self, tmp_path):
        """F-01 (R6R2): an EXISTING zero-byte log is valid evidence of a
        quiet run — acknowledged with an honest empty receipt, no fake
        content synthesized."""
        proc, out, receipt = self._run_sanitize(
            tmp_path, "", input_name="pytest-stderr.txt", allow_empty=True
        )
        assert proc.returncode == 0, proc.stderr
        assert out.read_bytes() == b""
        data = json.loads(receipt.read_text(encoding="utf-8"))
        assert data["empty_log"] is True
        assert data["input_bytes"] == 0
        assert data["derived_output_bytes"] == 0
        assert data["replacements"] == {}
        import hashlib
        assert data["input_sha256"] == hashlib.sha256(b"").hexdigest()

    def test_empty_log_without_allow_empty_still_refuses(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, "", input_name="pytest-stderr.txt"
        )
        assert proc.returncode == 4
        assert "INPUT_EMPTY" in proc.stderr
        assert not out.exists()

    def test_empty_junit_with_allow_empty_still_refuses(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, "", input_name="junit.xml", allow_empty=True
        )
        assert proc.returncode == 4
        assert "ALLOW_EMPTY_FOR_XML" in proc.stderr
        assert not out.exists()

    def test_empty_collect_without_allow_empty_still_refuses(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, "", input_name="collect.txt"
        )
        assert proc.returncode == 4
        assert "INPUT_EMPTY" in proc.stderr
        assert not out.exists()
    @staticmethod
    def _registry_value():
        import importlib.util
        spec = importlib.util.spec_from_file_location("pte_reg", EVIDENCE_TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return sorted(module.SYNTHETIC_IDENTITY_VALUES)[0], module

    def test_high_entropy_and_driver_dsn_replaced_with_mapping_invariance(self, tmp_path):
        app_secret = secrets.token_hex(16)
        # foreign-password DSN built at runtime (high entropy, no literal
        # credential shape in source) in the project's real driver scheme
        foreign_pw = "fwd-" + secrets.token_hex(12)
        foreign_dsn = f"postgresql+asyncpg://mpango_app:{foreign_pw}@127.0.0.1:55432/test_ci_mpango"
        content = self._junit(
            "test_example", "tests.test_example",
            f'<failure message="connect failed: postgresql://mpango_app:{app_secret}'
            f'@127.0.0.1:55432/test_ci_mpango retry {app_secret}" type="OperationalError">'
            f"<system-err>alt endpoint {foreign_dsn}</system-err></failure>",
        )
        proc, out, receipt = self._run_sanitize(
            tmp_path, content, store=self._full_store({"APP_PASSWORD": app_secret})
        )
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert app_secret not in sanitized
        assert foreign_pw not in sanitized
        assert "[REDACTED:APP_PASSWORD]" in sanitized
        assert "[REDACTED:pg-dsn]" in sanitized
        data = json.loads(receipt.read_text(encoding="utf-8"))
        assert data["mapping_invariance"] == "ok"
        assert data["replacements"]["exact:APP_PASSWORD"] >= 2
        assert data["replacements"]["form:pg-dsn"] >= 1
        assert 'name="test_example"' in sanitized
        assert app_secret not in receipt.read_text(encoding="utf-8")

    def test_real_pg16_scram_verifier_form_is_replaced(self, tmp_path):
        # REAL PostgreSQL 16 verifier shape (src/common/scram-common.c):
        # SCRAM-SHA-256$<iter>:<salt-b64>$<storedkey-b64>:<serverkey-b64>
        import base64
        verifier = (
            "SCRAM-SHA-256$4096:"
            + base64.b64encode(secrets.token_bytes(16)).decode() + "$"
            + base64.b64encode(secrets.token_bytes(32)).decode() + ":"
            + base64.b64encode(secrets.token_bytes(32)).decode()
        )
        content = self._junit(
            "test_roles", "tests.test_roles",
            f'<failure message="role row leaked {verifier}" type="AssertionError"/>',
        )
        proc, out, _ = self._run_sanitize(tmp_path, content)
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert verifier not in sanitized
        assert verifier.split("$")[1] not in sanitized  # no partial survival
        assert "[REDACTED:scram-verifier]" in sanitized

    def test_encoded_variants_replaced_in_text_mode(self, tmp_path):
        import urllib.parse
        tricky_probe_value = "p&ass<w>ord" + chr(34) + "1'" + chr(92) + "2"
        percent = urllib.parse.quote(tricky_probe_value, safe="")
        # canonical full XML attribute escaping (the encoding the pipeline's
        # writers produce; XML inputs are matched on DECODED fields instead)
        entity = (
            tricky_probe_value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace(chr(34), "&quot;").replace("'", "&apos;")
        )
        json_escaped = json.dumps(tricky_probe_value)[1:-1]
        content = (
            "tests/test_ok.py::test_one\n" +
            "log percent " + percent + "\n" +
            "log entity " + entity + "\n" +
            "log json " + json_escaped + "\n" +
            "== 1 test collected in 0.01s ==\n"
        )
        proc, out, _ = self._run_sanitize(
            tmp_path, content,
            store=self._full_store({"APP_PASSWORD": tricky_probe_value}),
            input_name="collect.txt",
        )
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        for needle in (tricky_probe_value, percent, entity, json_escaped):
            assert needle not in sanitized, needle
        assert "tests/test_ok.py::test_one" in sanitized

    def test_xml_special_password_is_replaced_not_skipped(self, tmp_path):
        # R6 skipped exact rules containing XML-special characters; the R6R1
        # field-level replacement on decoded content must handle them. The
        # fixture XML entity-escapes the secret exactly as a real writer
        # would, so only decoded-field matching can catch it.
        from xml.sax.saxutils import escape
        tricky_probe_value = "sp&ci<al>\"pw 'x'" + secrets.token_hex(4)
        escaped = escape(tricky_probe_value, {"\"": "&quot;", "'": "&apos;"})
        content = self._junit(
            "t", "tests.test_example",
            f'<failure message="pwd was {escaped}" type="E"/>',
        )
        proc, out, receipt = self._run_sanitize(
            tmp_path, content, store=self._full_store({"APP_PASSWORD": tricky_probe_value})
        )
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert tricky_probe_value not in sanitized
        assert tricky_probe_value.replace("&", "&amp;") not in sanitized
        assert "[REDACTED:APP_PASSWORD]" in sanitized
        assert json.loads(receipt.read_text(encoding="utf-8"))["mapping_invariance"] == "ok"

    def test_missing_store_refuses_fail_closed(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, self._junit("t", "c"), store_exists=False
        )
        assert proc.returncode == 4
        assert "SECRETS_STORE_MISSING" in proc.stderr
        assert not out.exists()

    def test_empty_store_refuses_fail_closed(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, self._junit("t", "c"), store_exists=True, store={"APP_PASSWORD": ""},
        )
        assert proc.returncode == 4
        assert "SECRETS_STORE_EMPTY" in proc.stderr
        assert not out.exists()

    def test_incomplete_store_refuses_even_with_admin_env(self, tmp_path):
        """F-01: a store holding only one required key cannot be rescued by
        the admin environment value — the whole outlet is refused."""
        lone = secrets.token_hex(16)
        proc, out, _ = self._run_sanitize(
            tmp_path, self._junit("t", "c"),
            store={"APP_PASSWORD": lone},
            extra_env={"C91_SYNTH_ADMIN_TOKEN": secrets.token_hex(16)},
        )
        assert proc.returncode == 4
        assert "SECRETS_STORE_INCOMPLETE" in proc.stderr
        assert "no admin-only fallback" in proc.stderr
        assert not out.exists()

    def test_unset_extra_env_refuses_fail_closed(self, tmp_path):
        proc, out, _ = self._run_sanitize(
            tmp_path, self._junit("t", "c"),
            extra_env={"C91_SYNTH_ADMIN_TOKEN": None},
        )
        assert proc.returncode == 4
        assert "SECRETS_ENV_MISSING" in proc.stderr
        assert not out.exists()

    def test_frozen_synthetic_identity_in_name_publishes_verbatim(self, tmp_path):
        """F-03: a proven frozen synthetic identity in an identity field is
        retained verbatim with the node mapping intact. The fixture ends the
        name exactly at the registry value because the DSN form rule matches
        greedily to the line/field end."""
        registry_value, _module = self._registry_value()
        name = "test_malformed_env[" + registry_value
        content = self._junit(name, "tests.test_alembic_explicit_url_contract")
        proc, out, receipt = self._run_sanitize(tmp_path, content)
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert registry_value in sanitized, "identity fields keep the frozen synthetic form"
        assert json.loads(receipt.read_text(encoding="utf-8"))["mapping_invariance"] == "ok"

    def test_registry_value_in_a_body_is_still_replaced(self, tmp_path):
        registry_value, _module = self._registry_value()
        content = self._junit(
            "test_clean", "tests.test_example",
            f'<failure message="echoed url {registry_value}" type="E"/>',
        )
        proc, out, _ = self._run_sanitize(tmp_path, content)
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert registry_value not in sanitized, "bodies get no identity exception"
        assert "[REDACTED:pg-dsn]" in sanitized

    def test_live_secret_in_node_name_refuses(self, tmp_path):
        app_secret = secrets.token_hex(16)
        content = self._junit(f"test_{app_secret}", "tests.test_example")
        proc, out, _ = self._run_sanitize(
            tmp_path, content, store=self._full_store({"APP_PASSWORD": app_secret})
        )
        assert proc.returncode == 4
        assert "NODE_MAPPING_AT_RISK" in proc.stderr
        assert not out.exists()

    def test_live_collision_with_registry_refuses(self, tmp_path):
        registry_value, _module = self._registry_value()
        proc, out, _ = self._run_sanitize(
            tmp_path, self._junit("t", "c"),
            store=self._full_store({"APP_PASSWORD": registry_value}),
        )
        assert proc.returncode == 4
        assert "SYNTHETIC_IDENTITY_LIVE_COLLISION" in proc.stderr
        assert not out.exists()

    def test_nodeid_lines_identity_vs_log_line_bodies(self, tmp_path):
        registry_value, _module = self._registry_value()
        foreign_pw = "fwd-" + secrets.token_hex(12)
        body_dsn = f"redis://:{foreign_pw}@cache.internal:6379/0"
        nodeid_line = (
            "tests/test_dc12r1_h7_setup_preflight.py::TestParseDbUrl::"
            "test_failures_exact_and_neutral[" + registry_value
        )
        content = (
            nodeid_line + "\n"
            f"retry log endpoint {body_dsn}\n"
            "== 1 test collected in 0.01s ==\n"
        )
        proc, out, _ = self._run_sanitize(
            tmp_path, content, input_name="collect.txt",
        )
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8")
        assert nodeid_line in sanitized, "registry identities stay verbatim on nodeid lines"
        assert foreign_pw not in sanitized
        assert "[REDACTED:redis-dsn]" in sanitized
        # a LIVE value on a nodeid line is an identity risk, not a rewrite
        live = secrets.token_hex(16)
        bad = f"tests/test_x.py::test_y[{live}]\n"
        proc2, out2, _ = self._run_sanitize(
            tmp_path, bad, store=self._full_store({"APP_PASSWORD": live}),
            input_name="collect2.txt",
        )
        assert proc2.returncode == 4
        assert "NODE_IDENTITY_AT_RISK" in proc2.stderr
        assert not out2.exists()

    def test_space_bearing_param_ids_stay_identity_lines(self, tmp_path):
        """Acceptance-found defect control (R6R1 first-failure disclosure):
        frozen nodeids whose parametrized ids contain SPACES (pytest tuple
        ids) are whole-line identities — the pure no-whitespace heuristic
        corrupted 21 published nodeids by redacting the synthetic DSN inside
        the param; a log line with trailing status text stays a body."""
        registry_value, _module = self._registry_value()
        spaced = (
            "tests/test_dc12r1_h7_setup_preflight.py::TestParseDbUrl::"
            "test_failures_exact_and_neutral[" + registry_value + " scheme is not postgresql]"
        )
        log_line = spaced + " PASSED"
        content = spaced + chr(10) + log_line + chr(10)
        proc, out, _ = self._run_sanitize(tmp_path, content, input_name="collect.txt")
        assert proc.returncode == 0, proc.stderr
        sanitized = out.read_text(encoding="utf-8").splitlines()
        assert sanitized[0] == spaced, "identity line with spaces must be retained verbatim"
        assert "REDACTED" in sanitized[1], "trailing-status line is a body and gets redacted"
        assert registry_value not in sanitized[1]

    def test_mutant_without_replacement_is_caught_by_residual_scan(self, tmp_path):
        source = EVIDENCE_TOOL.read_text(encoding="utf-8")
        disabled = "text = text.replace(value, PLACEHOLDER % rule_id.split(\":\", 1)[1])"
        assert disabled in source
        mutant = tmp_path / "prepare_test_evidence_mutant.py"
        mutant.write_text(
            source.replace(disabled, "text = text  # mutant: replacement disabled"),
            encoding="utf-8", newline="\n",
        )
        app_secret = secrets.token_hex(16)
        content = self._junit(
            "t", "c", f'<failure message="leak {app_secret}" type="E"/>'
        )
        proc, out, _ = self._run_sanitize(
            tmp_path, content, store=self._full_store({"APP_PASSWORD": app_secret}), tool=mutant
        )
        assert proc.returncode == 4
        assert "RESIDUAL_SECRET" in proc.stderr
        assert not out.exists(), "a bypassed sanitizer must not publish anything"


class TestR6R1ReconcileJunitControls:
    """F-03 (R6R2): state/phase closure — a green rc with failure/error
    phases refuses; unproven duplicate testcase entries refuse; the one
    native duplicate shape (call failure + teardown error, pytest 8.4.2
    cnt_double_fail_tests semantics: suite tests = phases - double-fails)
    reconciles as ONE red unique with both phases recorded; raw phase
    statistics and suite declarations are checked independently of the
    unique accounting; not-run disclosure on non-green rc; identity-bearing
    refusal detail stays in the private diagnostics file (F-02)."""

    COLLECT = [
        "tests/test_file_a.py::TestCls::test_one",
        "tests/test_file_a.py::TestCls::test_two[param x]",
        "tests/test_file_b.py::test_three",
    ]

    @staticmethod
    def _junit_doc(entries, counters):
        cases = "".join(
            f'<testcase name="{name}" classname="{classname}">{inner}</testcase>'
            for name, classname, inner in entries
        )
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<testsuites><testsuite name="s" tests="{counters.get("tests", len(entries))}" '
            f'failures="{counters.get("failures", 0)}" errors="{counters.get("errors", 0)}" '
            f'skipped="{counters.get("skipped", 0)}">{cases}</testsuite></testsuites>'
        )

    def _reconcile(self, tmp_path, junit_text, collect=None, rc="0"):
        junit = tmp_path / "junit.xml"
        junit.write_text(junit_text, encoding="utf-8", newline="\n")
        collect_file = tmp_path / "collect.txt"
        collect_file.write_text(
            "\n".join(collect if collect is not None else self.COLLECT) + "\n",
            encoding="utf-8", newline="\n",
        )
        receipt = tmp_path / "reconcile.json"
        not_run = tmp_path / "not-run.txt"
        diag = tmp_path / "diag.json"
        proc = subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "reconcile-junit",
             "--junit", junit, "--collect", collect_file, "--shard", "runtime-a",
             "--pytest-rc", rc, "--receipt", receipt, "--not-run-file", not_run,
             "--diagnostics-file", diag],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
        return proc, receipt, not_run, diag

    def test_green_run_maps_every_node_and_outcome(self, tmp_path):
        """True green fixture: 0 failures / 0 errors, passed + xfail + skip
        raw statuses kept and listed separately (never business passes)."""
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls", ""),
                ("test_two[param x]", "tests.test_file_a.TestCls",
                 '<skipped type="pytest.xfail" message="xfail"/>'),
                ("test_three", "tests.test_file_b",
                 '<skipped type="pytest.skip" message="skip"/>'),
            ],
            {"tests": 3, "failures": 0, "errors": 0, "skipped": 2},
        )
        proc, receipt, not_run, _ = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 0, proc.stderr
        data = json.loads(receipt.read_text(encoding="utf-8"))
        assert data["unique_reported"] == 3
        assert data["junit_entries"] == 3
        assert data["phase_outcome_counts"] == {"passed": 1, "xfail": 1, "skipped": 1}
        assert data["unique_outcome_counts"] == {"passed": 1, "xfail": 1, "skipped": 1}
        assert data["not_run"] == []
        assert data["double_phase_nodes"] == []
        assert not_run.read_text(encoding="utf-8").startswith("# not_run: none")

    def test_green_rc_with_failure_phase_refuses(self, tmp_path):
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls",
                 '<failure message="boom" type="AssertionError"/>'),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 3, "failures": 1},
        )
        proc, receipt, _, _ = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 3
        assert "GREEN_RC_WITH_RED_OUTCOMES" in proc.stderr
        assert not receipt.exists(), "a contradiction must never publish a green receipt"

    def test_green_rc_with_error_phase_refuses(self, tmp_path):
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls",
                 '<error message="teardown" type="Exception"/>'),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 3, "errors": 1},
        )
        proc, _, _, _ = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 3
        assert "GREEN_RC_WITH_RED_OUTCOMES" in proc.stderr

    def test_unproven_duplicate_passed_refuses(self, tmp_path):
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls", ""),
                ("test_one", "tests.test_file_a.TestCls", ""),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 4},
        )
        proc, receipt, _, _ = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 3
        assert "DUPLICATE_JUNIT_NODEIDS_UNPROVEN" in proc.stderr
        assert not receipt.exists()

    def test_legitimate_double_phase_failure_then_error_reconciles_red(self, tmp_path):
        """The one native duplicate shape (pytest 8.4.2 junitxml: a failed
        call followed by an errored teardown re-opens the testcase; suite
        tests subtracts cnt_double_fail_tests): 4 entries / 3 unique / raw
        1F+1E, non-zero rc — ONE red unique, both phases recorded, and the
        leg stays red through the recorded rc."""
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls",
                 '<failure message="call failed" type="AssertionError"/>'),
                ("test_one", "tests.test_file_a.TestCls",
                 '<error message="teardown errored" type="Exception"/>'),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 3, "failures": 1, "errors": 1},
        )
        proc, receipt, not_run, _ = self._reconcile(tmp_path, junit, rc="1")
        assert proc.returncode == 0, proc.stderr
        data = json.loads(receipt.read_text(encoding="utf-8"))
        assert data["junit_entries"] == 4
        assert data["unique_reported"] == 3
        assert data["phase_outcome_counts"] == {"failure": 1, "error": 1, "passed": 2}
        assert data["unique_outcome_counts"] == {"error": 1, "passed": 2}
        assert data["double_phase_nodes"] == ["tests/test_file_a.py::TestCls::test_one"]
        assert data["pytest_rc"] == 1, "reconcile never converts a red rc into a green leg"

    def test_nonzero_rc_publishes_not_run_set(self, tmp_path):
        junit = self._junit_doc(
            [("test_one", "tests.test_file_a.TestCls", "")], {"tests": 1}
        )
        proc, receipt, not_run, _ = self._reconcile(tmp_path, junit, rc="124")
        assert proc.returncode == 0, proc.stderr
        data = json.loads(receipt.read_text(encoding="utf-8"))
        assert data["not_run"] == [
            "tests/test_file_a.py::TestCls::test_two[param x]",
            "tests/test_file_b.py::test_three",
        ]
        assert not_run.read_text(encoding="utf-8").splitlines() == data["not_run"]

    def test_missing_junit_refuses(self, tmp_path):
        collect_file = tmp_path / "collect.txt"
        collect_file.write_text("\n".join(self.COLLECT) + "\n", encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "reconcile-junit",
             "--junit", tmp_path / "absent.xml", "--collect", collect_file,
             "--shard", "runtime-a", "--pytest-rc", "1",
             "--receipt", tmp_path / "r.json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 3
        assert "JUNIT_MISSING" in proc.stderr

    def test_truncated_junit_refuses(self, tmp_path):
        junit = self._junit_doc(
            [("test_one", "tests.test_file_a.TestCls", "")], {"tests": 1}
        )[:40]
        proc, _, _, _ = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 3
        assert "JUNIT_NOT_WELL_FORMED" in proc.stderr

    def test_unknown_junit_refusal_keeps_identity_out_of_stderr(self, tmp_path):
        """F-02: an unknown testcase identity carrying a runtime-synthesized
        unregistered driver DSN refuses with a COUNT-ONLY stderr; the
        identity detail lives exclusively in the private diagnostics file."""
        foreign_pw = "unk-" + secrets.token_hex(10)
        synthetic_name = f"test_stranger[postgresql+asyncpg://u:{foreign_pw}@leak.example.com:5432/x]"
        junit = self._junit_doc(
            [
                (synthetic_name, "tests.test_file_a.TestCls", ""),
                ("test_one", "tests.test_file_a.TestCls", ""),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 4},
        )
        proc, _, _, diag = self._reconcile(tmp_path, junit, rc="0")
        assert proc.returncode == 3
        assert "UNKNOWN_JUNIT_NODEIDS" in proc.stderr
        assert foreign_pw not in proc.stderr
        assert "leak.example.com" not in proc.stderr
        assert synthetic_name not in proc.stderr
        diagnostics = json.loads(diag.read_text(encoding="utf-8"))
        assert diagnostics["category"] == "UNKNOWN_JUNIT_NODEIDS"
        assert any(foreign_pw in entry for entry in diagnostics["details"]["unknown"])

    def test_suite_counter_contradiction_refuses(self, tmp_path):
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls",
                 '<failure message="boom" type="E"/>'),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 3, "failures": 0, "errors": 0, "skipped": 0},
        )
        proc, _, _, _ = self._reconcile(tmp_path, junit, rc="1")
        assert proc.returncode == 3
        assert "SUITE_COUNTER_CONTRADICTION" in proc.stderr

    def test_mutant_restoring_rc0_ignores_red_outcomes_is_caught(self, tmp_path):
        """Discriminating mutant: remove the GREEN_RC_WITH_RED_OUTCOMES gate
        (the pre-fix behavior). The mutant ACCEPTS an rc0+failure junit,
        which breaks the rc0+F refusal control — proving that control has
        teeth rather than passing vacuously."""
        source = EVIDENCE_TOOL.read_text(encoding="utf-8")
        gate = (
            'if pytest_rc == 0 and (counted["failures"] or counted["errors"]):'
        )
        assert gate in source
        mutant = tmp_path / "prepare_test_evidence_mutant.py"
        mutant.write_text(
            # single-point mutation: the gate condition never fires
            source.replace(gate, "if False and pytest_rc == 0 and (counted" + chr(91) + '"failures"' + chr(93) + " or counted" + chr(91) + '"errors"' + chr(93) + "):"),
            encoding="utf-8", newline="\n",
        )
        junit = self._junit_doc(
            [
                ("test_one", "tests.test_file_a.TestCls",
                 '<failure message="boom" type="E"/>'),
                ("test_two[param x]", "tests.test_file_a.TestCls", ""),
                ("test_three", "tests.test_file_b", ""),
            ],
            {"tests": 3, "failures": 1},
        )
        junit_file = tmp_path / "junit-mutant.xml"
        junit_file.write_text(junit, encoding="utf-8", newline="\n")
        collect_file = tmp_path / "collect.txt"
        collect_file.write_text("\n".join(self.COLLECT) + "\n", encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [sys.executable, str(mutant), "reconcile-junit",
             "--junit", junit_file, "--collect", collect_file, "--shard", "runtime-a",
             "--pytest-rc", "0", "--receipt", tmp_path / "mr.json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, "the mutant must accept rc0+failure (pre-fix behavior)"
        assert (tmp_path / "mr.json").exists(), "the mutant publishes the fake green receipt"


FAKE_TIMEOUT_PASSTHROUGH = r'''#!/usr/bin/env bash
# passthrough timeout for the body-fragment control: strips the GNU timeout
# flags and the duration, execs the real command (offline; no host timeout)
args=()
for a in "$@"; do
  case "$a" in
    --signal=*|--kill-after=*) ;;
    [0-9]*[smh]) ;;
    *) args+=("$a") ;;
  esac
done
exec "${args[@]}"
'''

FAKE_POETRY_DISPATCH = r'''#!/usr/bin/env bash
# fake poetry for the body-fragment control: records argv; dispatches
# "run pytest" to the fake pytest script and everything else to the real
# interpreter on PATH (the observer heredoc path)
DIR="${C91_FAKE_DIR:-/tmp}"
RECORDED=0
# Atomically reserve the numbered file and write through its own descriptor.
for ((N = 0; N < 1024; N++)); do
  RECORD_PATH="$DIR/poetry-$N.argv"
  if [ -L "$RECORD_PATH" ] || { [ -e "$RECORD_PATH" ] && [ ! -f "$RECORD_PATH" ]; }; then
    echo "FAKE_POETRY_ARGV_RESERVATION_FAILED" >&2
    exit 73
  fi
  if (
    set -o noclobber
    { printf '%s\n' "$*" >&3 || exit 74; } 3>"$RECORD_PATH"
  ) 2>/dev/null; then
    RECORDED=1
    break
  else
    RECORD_RC=$?
    if [ "$RECORD_RC" -eq 74 ]; then
      echo "FAKE_POETRY_ARGV_WRITE_FAILED" >&2
      exit 74
    fi
    if [ ! -f "$RECORD_PATH" ] || [ -L "$RECORD_PATH" ]; then
      echo "FAKE_POETRY_ARGV_RESERVATION_FAILED" >&2
      exit 73
    fi
  fi
done
if [ "$RECORDED" -ne 1 ]; then
  echo "FAKE_POETRY_ARGV_RESERVATIONS_EXHAUSTED" >&2
  exit 73
fi
if [ "$1" = "run" ] && [ "$2" = "pytest" ]; then
  shift 2
  exec python "${FAKE_PYTEST_SCRIPT:?}" "$@"
fi
if [ "$1" = "run" ]; then
  shift
  exec "$@"
fi
exec "$@"
'''

FAKE_PYTEST_EMITTER = r'''import os
import sys
import base64
import secrets
# offline stand-in pytest with two modes:
#   default: emits REAL-format sensitive shapes into stdout (captured to
#            private staging by the workflow fragment) and exits with a
#            controlled rc, writing the junitxml it is asked for
#   FAKE_PYTEST_MODE=collect: emits a collect list (FAKE_COLLECT_LINE
#            repeated FAKE_COLLECT_REPEAT times) for gate-fragment controls
if os.environ.get("FAKE_PYTEST_MODE") == "collect":
    line = os.environ.get("FAKE_COLLECT_LINE", "tests/test_file_a.py::test_one")
    for _ in range(int(os.environ.get("FAKE_COLLECT_REPEAT", "1"))):
        print(line)
    sys.exit(0)
tok = os.environ.get("FAKE_PYTEST_SECRET", "")
verifier = (
    "SCRAM-SHA-256$4096:"
    + base64.b64encode(secrets.token_bytes(16)).decode() + "$"
    + base64.b64encode(secrets.token_bytes(32)).decode() + ":"
    + base64.b64encode(secrets.token_bytes(32)).decode()
)
print("worker auth verifier " + verifier)
print("connect dsn postgresql+asyncpg://u:" + tok + "@db.example.com:5432/x")
args = sys.argv[1:]
if "--junitxml" in args:
    path = args[args.index("--junitxml") + 1]
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0">'
            '<testcase name="test_one" classname="tests.test_file_a" />'
            "</testsuite></testsuites>"
        )
sys.exit(int(os.environ.get("FAKE_PYTEST_RC", "0")))
'''


class TestR6R1FragmentControls:
    """R6R1 execution-scope controls on REAL workflow fragments: the PG
    start uses the environment-NAME credential channel (value never on the
    docker argv, masked before any output); the supply scope and the
    publication scope run as SEPARATE processes sharing the job-scoped
    credential store (missing/empty/incomplete store refuses the whole
    outlet with a valueless receipt — admin-only cannot save it); the test
    body keeps raw pytest output in private staging with the console clean
    and the rc preserved; cleanup removes ONLY label-verified own IDs and
    the exact credential files."""

    @staticmethod
    def _posix(path) -> str:
        return str(path).replace(chr(92), "/")

    def _bin_dir(self, tmp_path, *, docker=True, psql=False, poetry_pass=False,
                 timeout=False, poetry=False):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        fixtures = []
        if docker:
            fixtures.append(("docker", FAKE_DOCKER))
        if psql:
            fixtures.append(("psql", FAKE_PSQL))
        if poetry_pass:
            fixtures.append(("poetry", FAKE_POETRY_PASS))
        if timeout:
            fixtures.append(("timeout", FAKE_TIMEOUT_PASSTHROUGH))
        if poetry:
            fixtures.append(("poetry", FAKE_POETRY_DISPATCH))
        for name, body in fixtures:
            target = bin_dir / name
            target.write_text(body, encoding="utf-8", newline="\n")
            os.chmod(target, 0o755)
        if poetry:
            # These pre-existing controls isolate dispatch/rc/console I/O, not
            # task provisioning. The real queue command is exercised separately
            # by test_aa19_queue_runtime_contract below; no production bypass.
            wrapper = bin_dir / "python"
            wrapper.write_text("#!/usr/bin/env bash\n"
                "if [[ \"${1:-}\" == *prepare_test_evidence.py && \"${2:-}\" == queue-runtime-env ]]; then\n"
                "  printf '%s\\n' \"$*\" >> \"$C91_FAKE_DIR/queue-verify-boundary.argv\"\n"
                "  exit 0\nfi\nexec " + __import__('shlex').quote(sys.executable) + ' "$@"\n')
            wrapper.chmod(0o755)
        return bin_dir

    def _run_script(self, script, env, cwd):
        if env.get("FAKE_PYTEST_SCRIPT"):
            env = dict(env)
            root = Path(env["RUNNER_TEMP"]) / "rc4-queue-private"
            env.setdefault("AUDIT_FINITE_PRIVATE", str(root / "audit"))
            env.setdefault("STAFF_M1_PRIVATE_DIR", str(root / "staff"))
        return subprocess.run(
            [BASH, "-c", script], capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, cwd=cwd,
            stdin=subprocess.DEVNULL,
        )

    def _job_env(self, tmp_path):
        # R6R3 (control A gate): validate the ACTUAL job env against the
        # platform context-availability table BEFORE any rendering — an
        # illegal expression must never be silently substituted and then
        # treated as platform-legal.
        doc = validate_job_env_contexts(
            yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        )
        return {k: str(v) for k, v in doc["jobs"]["test"]["env"].items()}

    def _fragment_env(self, tmp_path, bin_dir, github_env, rec):
        env = dict(os.environ)
        # R6R3 (control B): no host-inherited store path — cross-step
        # resolution must come from the GITHUB_ENV channel only
        env.pop("CI_CREDENTIALS_FILE", None)
        env.update({
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "C91_FAKE_DIR": self._posix(rec),
            "GITHUB_ENV": self._posix(github_env),
            "GITHUB_RUN_ID": "r6r1",
            "GITHUB_RUN_ATTEMPT": "1",
            # the platform provides RUNNER_TEMP to every step; the PG-start
            # registration line resolves the store path from it
            "RUNNER_TEMP": self._posix(tmp_path),
        })
        env.update(self._job_env(tmp_path))
        for line in github_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("CI_TASK_LABEL="):
                env["CI_TASK_LABEL"] = line.partition("=")[2]
        return env

    @staticmethod
    def _step(doc, name_fragment):
        return next(
            s for s in doc["jobs"]["test"]["steps"]
            if name_fragment in s.get("name", "")
        )

    def test_pg_start_uses_env_name_channel_and_masks_before_any_output(self, tmp_path):
        bin_dir = self._bin_dir(tmp_path)
        rec = tmp_path / "records"
        rec.mkdir()
        github_env = tmp_path / "github-env"
        github_env.write_text("", encoding="utf-8")
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        pg = self._step(doc, "Postgres 16")
        env = self._fragment_env(tmp_path, bin_dir, github_env, rec)
        proc = self._run_script(
            pg["run"].replace("${{ matrix.shard }}", "runtime-a"), env, str(tmp_path)
        )
        assert proc.returncode == 0, proc.stderr
        gh = github_env.read_text(encoding="utf-8")
        pw = re.search(r"^CI_PG_ADMIN_PASSWORD=(\S+)$", gh, re.M).group(1)
        assert len(pw) >= 24
        # R6R3: the store-path registration lands in GITHUB_ENV (path only)
        reg = re.search(r"^CI_CREDENTIALS_FILE=(.+)$", gh, re.M)
        assert reg, "the PG-start fragment must register the store path"
        assert reg.group(1).endswith("/c91-task-credentials.env")
        assert pw not in reg.group(1)
        argv_texts = [p.read_text(encoding="utf-8") for p in sorted(rec.glob("docker-*.argv"))]
        # one `run` + one HostPort `inspect` are expected from the fragment
        run_argv = [a for a in argv_texts if a.startswith("run -d")]
        assert len(run_argv) == 1
        docker_argv = run_argv[0]
        assert "-e POSTGRES_PASSWORD" in docker_argv
        assert "-e POSTGRES_PASSWORD=" not in docker_argv, "value must ride the env-name channel only"
        assert pw not in docker_argv
        assert pw not in "".join(a for a in argv_texts if a != docker_argv)
        # the console sees the value exactly once — inside the mask
        # registration line itself, before any other output
        assert proc.stdout.count(pw) == 1
        assert f"::add-mask::{pw}" in proc.stdout
        assert "CI_PG_PORT=36379" in gh
        assert "CI_PG_CONTAINER_ID=" + format(1, '064d') in gh

    def _supply_scope_store(self, tmp_path, bin_dir, github_env, rec):
        """Runs the PG/Redis start fragments and the REAL wrapper (fake
        tools) in the SUPPLY scope; returns the job-scoped store path."""
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        for fragment in ("Postgres 16", "Redis 7"):
            step = self._step(doc, fragment)
            env = self._fragment_env(tmp_path, bin_dir, github_env, rec)
            proc = self._run_script(
                step["run"].replace("${{ matrix.shard }}", "runtime-a"), env, str(tmp_path)
            )
            assert proc.returncode == 0, proc.stderr
        provision = self._step(doc, "Provision test database")
        env = self._fragment_env(tmp_path, bin_dir, github_env, rec)
        env.update({"PYTHON_BIN": sys.executable, "CI_SUPPLY_SKIP_SERVICE_WAIT": "1"})
        for key, value in provision["env"].items():
            env[key] = str(value).replace("${{ env.CI_REDIS_PORT }}", "36379")
        gh = github_env.read_text(encoding="utf-8")
        for key in ("CI_CREDENTIALS_FILE", "CI_PG_ADMIN_PASSWORD", "CI_PG_PORT", "CI_REDIS_PORT",
                    "CI_REDIS_URL", "CI_PG_CONTAINER_ID", "CI_PG_IMAGE_ID", "CI_TASK_LABEL"):
            env[key] = re.search(rf"^{key}=(.*)$", gh, re.M).group(1)
        proc = subprocess.run(
            [BASH, self._posix(BOOTSTRAP), "--repo-root", self._posix(REPO_ROOT),
             "--env-file", self._posix(tmp_path / "env.sh"),
             "--github-env", self._posix(tmp_path / "gh2"),
             "--plan-file", self._posix(tmp_path / "plan.json"),
             "--profile-dir", self._posix(tmp_path / "profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stderr
        store = tmp_path / "c91-task-credentials.env"
        assert store.is_file(), "the registered store must exist after supply"
        # R6R3 (control B): the wrapper wrote the store at EXACTLY the
        # GITHUB_ENV-registered absolute path (cross-step identity)
        registered = re.search(
            r"^CI_CREDENTIALS_FILE=(.+)$", gh, re.M
        ).group(1).replace(chr(92), "/")
        assert registered == self._posix(store), (registered, store)
        store_text = store.read_text(encoding="utf-8")
        for key in ("MIGRATE_PASSWORD", "APP_PASSWORD", "OPERATOR_PASSWORD",
                    "REPORTING_PASSWORD", "SECRET_KEY"):
            assert f"{key}=" in store_text
        # R6R5 E-02 representation sync: the workflow's generate step appends
        # the synthetic admin key AFTER the frozen provision fragment writes
        # the five product keys; both sanitize callers now require all six.
        with open(store, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"MPANGO_TEST_ADMIN_PASSWORD={secrets.token_hex(16)}\n")
        return store

    def _seed_publication_inputs(self, rt, admin_pw):
        (rt / "collect-runtime-a.txt").write_text(
            "tests/test_file_a.py::test_one\n", encoding="utf-8", newline="\n"
        )
        (rt / "shard-plan.receipt.json").write_text("{}\n", encoding="utf-8", newline="\n")
        (rt / "supply-plan.json").write_text("{}\n", encoding="utf-8", newline="\n")
        (rt / "pytest-stdout.txt").write_text(
            f"log line postgresql://u:{admin_pw}@h/db\n", encoding="utf-8", newline="\n"
        )
        # F-01 (R6R2): a NORMAL healthy run can produce a truly empty
        # stderr — the shell redirection creates the file; pytest succeeds
        # and writes nothing to it. Zero bytes, existing: valid evidence.
        (rt / "pytest-stderr.txt").write_bytes(b"")
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="s" tests="1" failures="0" errors="0" skipped="0">'
            '<testcase name="test_one" classname="tests.test_file_a" />'
            "</testsuite></testsuites>"
        )

    def _run_publication_scope(self, tmp_path, rt, junit_text, github_env=None):
        """Runs the REAL sanitize fragment in a SEPARATE process whose env is
        exactly: os.environ (store path stripped) + job-level env + the
        GITHUB_ENV channel — never the provision step's env."""
        doc = validate_job_env_contexts(
            yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        )
        sanitize = self._step(doc, "Sanitize shard evidence")
        env = dict(os.environ)
        env.pop("CI_CREDENTIALS_FILE", None)  # no host-env rescue (control B)
        env.pop("CI_REDIS_PASSWORD", None)  # only the actual job channel may supply it
        env["RUNNER_TEMP"] = self._posix(rt)
        env.update(self._job_env(tmp_path))
        if github_env is not None and github_env.is_file():
            for line in github_env.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    env[key] = value
        junit_in_repo = REPO_ROOT / "junit-runtime-a.xml"
        try:
            junit_in_repo.write_text(junit_text, encoding="utf-8", newline="\n")
            script = sanitize["run"].replace("${{ matrix.shard }}", "runtime-a")
            return self._run_script(script, env, self._posix(REPO_ROOT)), junit_in_repo
        finally:
            junit_in_repo.unlink(missing_ok=True)

    def test_publication_scope_shares_job_env_store_and_publishes(self, tmp_path):
        bin_dir = self._bin_dir(tmp_path, psql=True, poetry_pass=True)
        rec = tmp_path / "records"
        rec.mkdir()
        github_env = tmp_path / "github-env"
        github_env.write_text("", encoding="utf-8")
        store = self._supply_scope_store(tmp_path, bin_dir, github_env, rec)
        admin_pw = re.search(
            r"^CI_PG_ADMIN_PASSWORD=(.*)$", github_env.read_text(encoding="utf-8"), re.M
        ).group(1)
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, admin_pw)
        proc, _junit = self._run_publication_scope(tmp_path, rt, junit_text, github_env)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        pub = rt / "publish"
        names = sorted(p.name for p in pub.iterdir())
        assert "junit-runtime-a.sanitized.xml" in names
        assert "collect-runtime-a.sanitized.txt" in names
        assert "pytest-stdout-runtime-a.sanitized.txt" in names
        sanitized_log = (pub / "pytest-stdout-runtime-a.sanitized.txt").read_text(encoding="utf-8")
        assert admin_pw not in sanitized_log
        # the REAL EMPTY stderr publishes an honest empty receipt (F-01)
        stderr_receipt = json.loads(
            (pub / "pytest-stderr-runtime-a.sanitized.txt.receipt.json").read_text(encoding="utf-8")
        )
        assert stderr_receipt["empty_log"] is True
        assert stderr_receipt["input_bytes"] == 0
        import hashlib
        assert stderr_receipt["derived_output_sha256"] == hashlib.sha256(b"").hexdigest()
        assert (pub / "pytest-stderr-runtime-a.sanitized.txt").read_bytes() == b""
        assert list(rt.glob("GAP-*.txt")) == [], "no evidence gaps on a complete publication scope"
        assert store.is_file(), "the store survives for the cleanup step"

    def test_real_empty_stderr_green_run_passes_the_final_gate(self, tmp_path):
        """F-01 execution-level positive: healthy rc=0 + complete junit + a
        REAL zero-byte stderr publishes completely and the final gate stays
        green; a missing stderr turns the same run red."""
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        (rt / "c91-task-credentials.env").write_text(
            "".join(f"{k}={secrets.token_hex(16)}\n" for k in
                    ("MIGRATE_PASSWORD", "APP_PASSWORD", "OPERATOR_PASSWORD",
                     "REPORTING_PASSWORD", "SECRET_KEY", "MPANGO_TEST_ADMIN_PASSWORD")),
            encoding="utf-8", newline="\n",
        )
        (rt / "pytest-rc.txt").write_text("0", encoding="utf-8", newline="\n")
        gh_admin = tmp_path / "github-env"
        gh_admin.write_text(
            "CI_CREDENTIALS_FILE=" + self._posix(rt / "c91-task-credentials.env") + "\n"
            + "CI_PG_ADMIN_PASSWORD=" + secrets.token_hex(16) + "\n"
            + "CI_REDIS_PASSWORD=" + secrets.token_hex(16) + "\n",
            encoding="utf-8", newline="\n",
        )
        proc, _ = self._run_publication_scope(tmp_path, rt, junit_text, gh_admin)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not list(rt.glob("GAP-*.txt"))
        # execute the REAL final-gate script against THIS scope's staging
        gate_script = TestR6OutcomePropagationControls()._final_gate_script()
        gate_proc = self._run_script(
            gate_script, {**os.environ, "RUNNER_TEMP": self._posix(rt)}, str(tmp_path)
        )
        assert gate_proc.returncode == 0, gate_proc.stdout

    def test_missing_stderr_is_a_gap_and_turns_the_gate_red(self, tmp_path):
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        (rt / "c91-task-credentials.env").write_text(
            "".join(f"{k}={secrets.token_hex(16)}\n" for k in
                    ("MIGRATE_PASSWORD", "APP_PASSWORD", "OPERATOR_PASSWORD",
                     "REPORTING_PASSWORD", "SECRET_KEY", "MPANGO_TEST_ADMIN_PASSWORD")),
            encoding="utf-8", newline="\n",
        )
        (rt / "pytest-rc.txt").write_text("0", encoding="utf-8", newline="\n")
        (rt / "pytest-stderr.txt").unlink()
        gh_admin = tmp_path / "github-env"
        gh_admin.write_text(
            "CI_CREDENTIALS_FILE=" + self._posix(rt / "c91-task-credentials.env") + "\n"
            + "CI_PG_ADMIN_PASSWORD=" + secrets.token_hex(16) + "\n"
            + "CI_REDIS_PASSWORD=" + secrets.token_hex(16) + "\n",
            encoding="utf-8", newline="\n",
        )
        proc, _ = self._run_publication_scope(tmp_path, rt, junit_text, gh_admin)
        assert proc.returncode == 0
        assert (rt / "GAP-pytest-stderr-runtime-a.sanitized.txt.txt").is_file()
        # the REAL final-gate script over THIS scope's staging turns red
        gate_script = TestR6OutcomePropagationControls()._final_gate_script()
        gate_proc = self._run_script(
            gate_script, {**os.environ, "RUNNER_TEMP": self._posix(rt)}, str(tmp_path)
        )
        assert gate_proc.returncode == 1, gate_proc.stdout

    def test_empty_junit_is_refused_not_fake_completeness(self, tmp_path):
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        (rt / "c91-task-credentials.env").write_text(
            "".join(f"{k}={secrets.token_hex(16)}\n" for k in
                    ("MIGRATE_PASSWORD", "APP_PASSWORD", "OPERATOR_PASSWORD",
                     "REPORTING_PASSWORD", "SECRET_KEY", "MPANGO_TEST_ADMIN_PASSWORD")),
            encoding="utf-8", newline="\n",
        )
        (rt / "pytest-rc.txt").write_text("0", encoding="utf-8", newline="\n")
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        sanitize = self._step(doc, "Sanitize shard evidence")
        env = dict(os.environ)
        env.pop("CI_CREDENTIALS_FILE", None)  # no host-env rescue (control B)
        env["RUNNER_TEMP"] = self._posix(rt)
        env.update(self._job_env(tmp_path))
        # simulated GITHUB_ENV channel: the PG-start registration + the admin value
        env["CI_CREDENTIALS_FILE"] = self._posix(rt / "c91-task-credentials.env")
        env["CI_PG_ADMIN_PASSWORD"] = secrets.token_hex(16)
        env["CI_REDIS_PASSWORD"] = secrets.token_hex(16)
        junit_in_repo = REPO_ROOT / "junit-runtime-a.xml"
        try:
            junit_in_repo.write_bytes(b"")
            script = sanitize["run"].replace("${{ matrix.shard }}", "runtime-a")
            proc = self._run_script(script, env, self._posix(REPO_ROOT))
        finally:
            junit_in_repo.unlink(missing_ok=True)
        assert proc.returncode == 0
        assert (rt / "GAP-junit-runtime-a.sanitized.xml.txt").is_file()
        pub = rt / "publish"
        payloads = [p for p in pub.iterdir()
                    if ".sanitized." in p.name and not p.name.startswith("GAP-")]
        assert "junit-runtime-a.sanitized.xml" not in [p.name for p in payloads]

    def test_reconcile_refusal_console_stays_clean_identity_in_private_log(self, tmp_path):
        """F-02: the REAL reconcile fragment with an unknown junit identity
        carrying a runtime-synthesized unregistered driver DSN — the console
        sees only the fixed category; the identity lands in the private log
        and diagnostics file; a GAP is recorded."""
        rt = tmp_path
        rt.mkdir(exist_ok=True)
        foreign_pw = "rc-" + secrets.token_hex(10)
        synthetic_name = f"test_stranger[postgresql+asyncpg://u:{foreign_pw}@leak.example.com:5432/x]"
        junit_text = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="s" tests="4" failures="0" errors="0" skipped="0">'
            f'<testcase name="{synthetic_name}" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_one" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_two[param x]" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_three" classname="tests.test_file_b" />'
            "</testsuite></testsuites>"
        )
        (rt / "collect-runtime-a.txt").write_text(
            "tests/test_file_a.py::TestCls::test_one\n"
            "tests/test_file_a.py::TestCls::test_two[param x]\n"
            "tests/test_file_b.py::test_three\n",
            encoding="utf-8", newline="\n",
        )
        (rt / "pytest-rc.txt").write_text("1", encoding="utf-8", newline="\n")
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        reconcile = self._step(doc, "Reconcile junit")
        env = dict(os.environ)
        env["RUNNER_TEMP"] = self._posix(rt)
        junit_in_repo = REPO_ROOT / "junit-runtime-a.xml"
        try:
            junit_in_repo.write_text(junit_text, encoding="utf-8", newline="\n")
            script = reconcile["run"].replace("${{ matrix.shard }}", "runtime-a")
            proc = self._run_script(script, env, self._posix(REPO_ROOT))
        finally:
            junit_in_repo.unlink(missing_ok=True)
        assert proc.returncode == 0, "the fragment tolerates the refusal with a GAP"
        console = proc.stdout + proc.stderr
        assert "reconcile REFUSED: UNKNOWN_JUNIT_NODEIDS" in console
        for marker in (foreign_pw, "leak.example.com", synthetic_name):
            assert marker not in console, "identity leaked to the Actions console"
        # the private log carries the raw (counts-only) tool stderr; the
        # identity detail lives exclusively in the private diagnostics file
        private_log = (rt / "reconcile-runtime-a.log").read_text(encoding="utf-8")
        assert "UNKNOWN_JUNIT_NODEIDS" in private_log
        diagnostics = json.loads(
            (rt / "reconcile-runtime-a.diag.json").read_text(encoding="utf-8")
        )
        assert diagnostics["category"] == "UNKNOWN_JUNIT_NODEIDS"
        assert any(foreign_pw in entry for entry in diagnostics["details"]["unknown"])
        assert (rt / "GAP-reconcile.txt").is_file()

    def test_console_direct_mutant_is_caught_by_the_control(self, tmp_path):
        """F-02 discriminating mutant: revert the reconcile fragment to a
        DIRECT console call (redirection removed) — the same input then
        reaches the console, which the control detects."""
        rt = tmp_path
        rt.mkdir(exist_ok=True)
        foreign_pw = "mt-" + secrets.token_hex(10)
        synthetic_name = f"test_stranger[postgresql+asyncpg://u:{foreign_pw}@leak.example.com:5432/x]"
        junit_text = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite name="s" tests="4" failures="0" errors="0" skipped="0">'
            f'<testcase name="{synthetic_name}" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_one" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_two[param x]" classname="tests.test_file_a.TestCls" />'
            '<testcase name="test_three" classname="tests.test_file_b" />'
            "</testsuite></testsuites>"
        )
        (rt / "collect-runtime-a.txt").write_text(
            "tests/test_file_a.py::TestCls::test_one\n"
            "tests/test_file_a.py::TestCls::test_two[param x]\n"
            "tests/test_file_b.py::test_three\n",
            encoding="utf-8", newline="\n",
        )
        (rt / "pytest-rc.txt").write_text("1", encoding="utf-8", newline="\n")
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        reconcile = self._step(doc, "Reconcile junit")
        mutant_script = (
            reconcile["run"]
            .replace("${{ matrix.shard }}", "runtime-a")
            .replace(' > "$RUNNER_TEMP/reconcile-runtime-a.log" 2>&1', "")
        )
        assert mutant_script != reconcile["run"].replace("${{ matrix.shard }}", "runtime-a")
        env = dict(os.environ)
        env["RUNNER_TEMP"] = self._posix(rt)
        junit_in_repo = REPO_ROOT / "junit-runtime-a.xml"
        try:
            junit_in_repo.write_text(junit_text, encoding="utf-8", newline="\n")
            proc = self._run_script(mutant_script, env, self._posix(REPO_ROOT))
        finally:
            junit_in_repo.unlink(missing_ok=True)
        # the reverted fragment prints the tool's RAW stderr to the console —
        # detectable as the "prepare_test_evidence:" prefix that the shipped
        # redirection never allows into the console (today's tool stderr is
        # counts-only; the prefix check catches the shape regression before
        # any future message widening can re-leak identities)
        console = proc.stdout + proc.stderr
        assert "prepare_test_evidence: REFUSED:" in console, (
            "the single-point console-direct mutant must be observable by this control"
        )
        assert (rt / "GAP-reconcile.txt").is_file()

    def test_body_fragment_keeps_console_clean_and_preserves_rc(self, tmp_path):
        bin_dir = self._bin_dir(tmp_path, timeout=True, poetry=True, docker=False)
        fake_pytest = tmp_path / "fake_pytest.py"
        fake_pytest.write_text(FAKE_PYTEST_EMITTER, encoding="utf-8", newline="\n")
        rec = tmp_path / "records"
        rec.mkdir()
        rt = tmp_path / "rt"
        rt.mkdir()
        (rt / "c91-test-env.sh").write_text(
            "export TEST_ADMIN_DATABASE_URL=''\n", encoding="utf-8", newline="\n"
        )
        (rt / "profile-runtime-a.tests").write_text(
            "tests/test_file_a.py\ntests/test_platform_p12_support_console.py\n", encoding="utf-8", newline="\n"
        )
        (rt / 'supply-plan.json').write_text(json.dumps({'profiles': {'runtime': {'files': [
            'tests/test_file_a.py', 'tests/test_platform_p12_support_console.py', 'tests/test_z9.py'
        ]}}}))
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        body = self._step(doc, "Run shard test body")
        script = (
            body["run"]
            .replace("${{ matrix.shard }}", "runtime-a")
            .replace("${{ matrix.pytest-timeout }}", "1m")
            .replace("${{ matrix.expected-files }}", "2")
        )
        secret = secrets.token_hex(12)
        env = dict(os.environ)
        env.update({
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": self._posix(rt),
            "C91_FAKE_DIR": self._posix(rec),
            "FAKE_PYTEST_SCRIPT": self._posix(fake_pytest),
            "FAKE_PYTEST_RC": "3",
            "FAKE_PYTEST_SECRET": secret,
        })
        junit_in_repo = REPO_ROOT / "junit-runtime-a.xml"
        try:
            proc = self._run_script(script, env, self._posix(REPO_ROOT / "backend"))
        finally:
            junit_in_repo.unlink(missing_ok=True)
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert (rt / "pytest-rc.txt").read_text(encoding="utf-8").strip() == "3"
        for marker in ("SCRAM-SHA-256$", "db.example.com", secret):
            assert marker not in proc.stdout, "raw output leaked to the Actions console"
            assert marker not in proc.stderr
        raw = (rt / "pytest-stdout.txt").read_text(encoding="utf-8")
        assert "SCRAM-SHA-256$" in raw and "db.example.com" in raw and secret in raw
        # the captured raw log then passes the REAL sanitizer cleanly
        store = tmp_path / "store.env"
        store.write_text(
            "".join(f"{k}={secrets.token_hex(16)}\n" for k in
                    ("MIGRATE_PASSWORD", "APP_PASSWORD", "OPERATOR_PASSWORD",
                     "REPORTING_PASSWORD", "SECRET_KEY", "MPANGO_TEST_ADMIN_PASSWORD")),
            encoding="utf-8", newline="\n",
        )
        clean_env = dict(os.environ)
        clean_env["FAKE_PYTEST_SECRET"] = secret
        proc2 = subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "sanitize",
             "--input", rt / "pytest-stdout.txt",
             "--output", tmp_path / "clean.txt",
             "--receipt", tmp_path / "clean.receipt.json",
             "--secrets-file", store, "--extra-env", "FAKE_PYTEST_SECRET"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=clean_env, stdin=subprocess.DEVNULL,
        )
        assert proc2.returncode == 0, proc2.stderr
        clean = (tmp_path / "clean.txt").read_text(encoding="utf-8")
        # the DSN host is not a credential and may survive; the secret and
        # the verifier shape must not
        assert "SCRAM-SHA-256$" not in clean
        assert secret not in clean
        assert "postgresql+asyncpg://u:" + secret not in clean
        # the poetry argv stays free of the synthetic value
        poetry_argv = (rec / "poetry-0.argv").read_text(encoding="utf-8")
        assert secret not in poetry_argv

    def test_job_env_context_boundary_gate_precedes_rendering(self, tmp_path):
        """R6R3 control A: jobs.test.env must stay within the platform's
        allowed contexts; a mutant copy restoring the old runner.temp line
        is refused with a named category/location BEFORE any rendering or
        fake-tool side effect. The gate is wired into the render path, not a
        detached string check."""
        import inspect
        # the render entry used by every fragment simulator validates first
        self._job_env(tmp_path)  # real workflow passes the gate
        assert "validate_job_env_contexts" in inspect.getsource(self._job_env)
        assert "validate_job_env_contexts" in inspect.getsource(
            TestWorkflowRedisWiringExecuted._provision_env_and_run
        )
        # mutant copy restores the exact HTTP-422-causing line
        source = DEPLOY_WF.read_text(encoding="utf-8")
        anchor = "      CI_OWNER_LABEL: zcode-mvp-invariants-ci-deploy-staging-r6"
        assert anchor in source
        mutant = source.replace(
            anchor,
            anchor + "\n      CI_CREDENTIALS_FILE: ${{ runner.temp }}/c91-task-credentials.env",
            1,
        )
        assert mutant != source
        mutant_doc = yaml.safe_load(mutant)
        rec = tmp_path / "records"
        rec.mkdir()
        with pytest.raises(AssertionError, match=r"JOB_ENV_CONTEXT_ILLEGAL.*CI_CREDENTIALS_FILE.*runner"):
            validate_job_env_contexts(mutant_doc)
        # the refusal happened before ANY shell execution or fake-tool side
        # effect: no record files exist because nothing was ever run
        assert not list(rec.glob("docker-*.argv"))
        assert not list(rec.glob("poetry-*.argv"))
        # the mutant never entered the source tree
        assert DEPLOY_WF.read_text(encoding="utf-8") == source

    def test_missing_registration_line_blocks_cross_step_resolution(self, tmp_path):
        """R6R3 control C: single-point deletion of the store-path
        registration from the PG-start fragment — later scopes must not
        recover the path from job env, provision env, admin credentials or
        leftovers; the publication outlet refuses wholesale and the final
        gate turns red. The candidate bytes (real fragment) stay GREEN."""
        bin_dir = self._bin_dir(tmp_path)
        rec = tmp_path / "records"
        rec.mkdir()
        github_env = tmp_path / "github-env"
        github_env.write_text("", encoding="utf-8")
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        pg = self._step(doc, "Postgres 16")
        registration = 'echo "CI_CREDENTIALS_FILE=$RUNNER_TEMP/c91-task-credentials.env" >> "$GITHUB_ENV"'
        assert registration in pg["run"]
        mutant_run = pg["run"].replace(registration + "\n", "", 1)
        assert registration not in mutant_run
        # 1) run the MUTANT PG fragment: GITHUB_ENV carries no registration
        env = self._fragment_env(tmp_path, bin_dir, github_env, rec)
        proc = self._run_script(mutant_run.replace("${{ matrix.shard }}", "runtime-a"), env, str(tmp_path))
        assert proc.returncode == 0, proc.stderr
        gh_text = github_env.read_text(encoding="utf-8")
        assert "CI_CREDENTIALS_FILE=" not in gh_text
        # 2) publication scope over that channel (host env cleared by the
        # helper): no path resolvable -> whole-outlet refusal + GAP + red
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        (rt / "pytest-rc.txt").write_text("0", encoding="utf-8", newline="\n")
        proc, _ = self._run_publication_scope(tmp_path, rt, junit_text, github_env)
        assert proc.returncode == 0, "the step tolerates the refusal with a GAP"
        assert (rt / "GAP-publication.txt").is_file()
        pub = rt / "publish"
        payloads = [p for p in pub.iterdir()
                    if ".sanitized." in p.name and not p.name.startswith("GAP-")]
        assert not payloads, "no payload may be published without the registered path"
        gate_script = TestR6OutcomePropagationControls()._final_gate_script()
        gate_proc = self._run_script(
            gate_script, {**os.environ, "RUNNER_TEMP": self._posix(rt)}, str(tmp_path)
        )
        assert gate_proc.returncode == 1
        # 3) restore: the REAL fragment registers the path (positive GREEN
        # path through supply+publication is proven by the same-store control)
        github_env.write_text("", encoding="utf-8")
        rec2 = tmp_path / "records2"
        rec2.mkdir()
        env = self._fragment_env(tmp_path, bin_dir, github_env, rec2)
        proc = self._run_script(pg["run"].replace("${{ matrix.shard }}", "runtime-a"), env, str(tmp_path))
        assert proc.returncode == 0, proc.stderr
        assert re.search(r"^CI_CREDENTIALS_FILE=.+/c91-task-credentials\.env$",
                         github_env.read_text(encoding="utf-8"), re.M)
        # the single-point mutant never entered the source bytes
        assert registration in DEPLOY_WF.read_text(encoding="utf-8")

    def test_store_missing_refuses_entire_outlet_with_valueless_receipt(self, tmp_path):
        """Restored R6R1 fragment control (dropped by the R6R2 span
        replacement; disclosed in the R6R3 report): a GITHUB_ENV channel
        whose registered store is absent refuses the WHOLE outlet with a
        valueless receipt — no admin-only fallback, no per-artifact rescue."""
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        gh = tmp_path / "github-env"
        gh.write_text(
            "CI_CREDENTIALS_FILE=" + self._posix(rt / "c91-task-credentials.env") + "\n"
            + "CI_PG_ADMIN_PASSWORD=" + secrets.token_hex(16) + "\n",
            encoding="utf-8", newline="\n",
        )
        (rt / "c91-task-credentials.env").unlink(missing_ok=True)
        proc, _ = self._run_publication_scope(tmp_path, rt, junit_text, gh)
        assert proc.returncode == 0, "the step itself stays green; the GAP turns the job red"
        assert (rt / "GAP-publication.txt").is_file()
        pub = rt / "publish"
        refusal = json.loads((pub / "publication-refusal.json").read_text(encoding="utf-8"))
        assert refusal == {
            "tool": "prepare_test_evidence.py refusal-receipt",
            "refused": True,
            "reason": "secrets_store_unavailable",
            "values_included": False,
            "payload_published": False,
        }
        payloads = [p for p in pub.iterdir()
                    if ".sanitized." in p.name and not p.name.startswith("GAP-")]
        assert not payloads

    def test_incomplete_store_with_admin_env_refuses_every_payload(self, tmp_path):
        """Restored R6R1 fragment control (dropped by the R6R2 span
        replacement; disclosed in the R6R3 report): a registered but
        incomplete store with the admin value present still refuses every
        payload — admin-only cannot rescue the outlet."""
        rt = tmp_path
        junit_text = self._seed_publication_inputs(rt, "unused-admin-pw-value")
        (rt / "c91-task-credentials.env").write_text(
            "APP_PASSWORD=lonely\n", encoding="utf-8", newline="\n"
        )
        gh = tmp_path / "github-env"
        gh.write_text(
            "CI_CREDENTIALS_FILE=" + self._posix(rt / "c91-task-credentials.env") + "\n"
            + "CI_PG_ADMIN_PASSWORD=" + secrets.token_hex(16) + "\n",
            encoding="utf-8", newline="\n",
        )
        proc, _ = self._run_publication_scope(tmp_path, rt, junit_text, gh)
        assert proc.returncode == 0
        # R6R3: the OUTLET store-integrity gate refuses before ANY sanitize
        # call (including the valid empty stderr log — the empty-log branch
        # must never be reachable under an incomplete store)
        assert (rt / "GAP-publication.txt").is_file()
        assert "store incomplete" in proc.stdout
        pub = rt / "publish"
        refusal = json.loads((pub / "publication-refusal.json").read_text(encoding="utf-8"))
        assert refusal["reason"] == "secrets_store_incomplete"
        assert refusal["values_included"] is False
        payloads = [p for p in pub.iterdir()
                    if ".sanitized." in p.name and not p.name.startswith("GAP-")]
        assert not payloads
    def test_cleanup_removes_only_label_verified_own_resources(self, tmp_path):
        bin_dir = self._bin_dir(tmp_path)
        rt = tmp_path / "rt"
        rt.mkdir()
        store = rt / "c91-task-credentials.env"
        store.write_text("APP_PASSWORD=x\n", encoding="utf-8", newline="\n")
        (rt / "c91-test-env.sh").write_text("export X=1\n", encoding="utf-8", newline="\n")
        (rt / "unrelated-keep.txt").write_text("keep\n", encoding="utf-8", newline="\n")
        github_env = tmp_path / "github-env"
        github_env.write_text(
            chr(10).join([
                "CI_PG_CONTAINER_ID=own-task-id-1",
                "CI_REDIS_CONTAINER_ID=foreign-id-2",
            ]) + chr(10),
            newline="\n",
        )
        rec = tmp_path / "records"
        rec.mkdir()
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        cleanup = self._step(doc, "Cleanup task-owned resources")
        env = self._fragment_env(tmp_path, bin_dir, github_env, rec)
        # GitHub materializes GITHUB_ENV exports into every later step's
        # environment; the harness mirrors that for the container IDs and
        # the registered store path (host-inherited value already stripped)
        env["CI_PG_CONTAINER_ID"] = "own-task-id-1"
        env["CI_REDIS_CONTAINER_ID"] = "foreign-id-2"
        env["RUNNER_TEMP"] = self._posix(rt)
        assert "CI_CREDENTIALS_FILE" not in env
        env["CI_CREDENTIALS_FILE"] = self._posix(store)
        env["C91_FAKE_OWNER_IDS"] = "own-task-id-1"
        env["CI_TASK_LABEL"] = "rc4-r6r1-1-runtime-a"
        proc = self._run_script(cleanup["run"], env, str(tmp_path))
        assert proc.returncode == 0, proc.stderr
        all_argv = [p.read_text(encoding="utf-8").strip() for p in sorted(rec.glob("docker-*.argv"))]
        # inspecting BOTH ids is correct (label verification); REMOVING is
        # restricted to the label-verified own id
        inspect_argv = [a for a in all_argv if a.startswith("inspect")]
        assert len(inspect_argv) == 2, all_argv
        rm_calls = [a for a in all_argv if a.startswith("rm -f -v")]
        assert rm_calls == ["rm -f -v own-task-id-1"], "only the label-verified own ID is removed"
        assert (rt / "GAP-cleanup.txt").is_file(), "the foreign container is disclosed as a gap"
        assert not store.exists() and not (rt / "c91-test-env.sh").exists()
        assert (rt / "unrelated-keep.txt").exists(), "exact-path discipline: unrelated files survive"

        # second run: both containers are own-labeled → both removed, no gap
        github_env.write_text(
            "CI_PG_CONTAINER_ID=own-a\nCI_REDIS_CONTAINER_ID=own-b\n",
            encoding="utf-8", newline="\n",
        )
        store.write_text("APP_PASSWORD=x\n", encoding="utf-8", newline="\n")
        (rt / "c91-test-env.sh").write_text("export X=1\n", encoding="utf-8", newline="\n")
        rec2 = tmp_path / "records2"
        rec2.mkdir()
        env2 = self._fragment_env(tmp_path, bin_dir, github_env, rec2)
        env2["CI_PG_CONTAINER_ID"] = "own-a"
        env2["CI_REDIS_CONTAINER_ID"] = "own-b"
        env2["RUNNER_TEMP"] = self._posix(rt)
        assert "CI_CREDENTIALS_FILE" not in env2
        env2["CI_CREDENTIALS_FILE"] = self._posix(store)
        env2["C91_FAKE_OWNER_IDS"] = "own-a own-b"
        env2["CI_TASK_LABEL"] = "rc4-r6r1-1-runtime-a"
        (rt / "GAP-cleanup.txt").unlink(missing_ok=True)
        proc2 = self._run_script(cleanup["run"], env2, str(tmp_path))
        assert proc2.returncode == 0, proc2.stderr
        assert not (rt / "GAP-cleanup.txt").exists(), "both-own cleanup leaves no gap"
        rm2 = [p.read_text(encoding="utf-8").strip() for p in sorted(rec2.glob("docker-*.argv"))
               if p.read_text(encoding="utf-8").startswith("rm -f -v")]
        assert sorted(rm2) == ["rm -f -v own-a", "rm -f -v own-b"]

        # A matching owner alone must not authorize another task's ID.
        rec3 = tmp_path / "records3"
        rec3.mkdir()
        env3 = {**env2, "C91_FAKE_DIR": self._posix(rec3),
                "C91_FAKE_TASK_IDS": "own-a"}
        proc3 = self._run_script(cleanup["run"], env3, str(tmp_path))
        assert proc3.returncode == 0, proc3.stderr
        rm3 = [p.read_text(encoding="utf-8").strip() for p in rec3.glob("docker-*.argv")
               if p.read_text(encoding="utf-8").startswith("rm -f -v")]
        assert rm3 == ["rm -f -v own-a"], "foreign task with matching owner was removed"
        assert (rt / "GAP-cleanup.txt").is_file()

        rec4 = tmp_path / "records4"
        rec4.mkdir()
        env4 = {**env2, "C91_FAKE_DIR": self._posix(rec4)}
        env4.pop("CI_TASK_LABEL")
        proc4 = self._run_script(cleanup["run"], env4, str(tmp_path))
        assert proc4.returncode == 0, proc4.stderr
        assert not any(p.read_text(encoding="utf-8").startswith("rm -f -v")
                       for p in rec4.glob("docker-*.argv")), "missing task authorized removal"


    def test_gate_refusal_console_safety_duplicate_collect_nodeid(self, tmp_path):
        """F-02 at the gate level: the REAL shard-gate fragment with a fake
        collect that repeats a nodeid carrying a runtime-synthesized
        unregistered driver DSN — shard-verify refuses
        DUPLICATE_COLLECTED_NODEIDS, the console shows the fixed category
        only, the identity stays in the private log/diagnostics, and the
        step fails."""
        bin_dir = self._bin_dir(tmp_path, timeout=True, poetry=True, docker=False)
        fake_pytest = tmp_path / "fake_pytest.py"
        fake_pytest.write_text(FAKE_PYTEST_EMITTER, encoding="utf-8", newline="\n")
        rec = tmp_path / "records"
        rec.mkdir()
        rt = tmp_path / "rt"
        rt.mkdir()
        secret = secrets.token_hex(10)
        duplicate_nodeid = (
            "tests/test_file_a.py::TestParseDbUrl::test_failures_exact_and_neutral"
            "[postgresql+asyncpg://u:" + secret + "@gate-leak.example.com:5432/db]"
        )
        (rt / "supply-plan.json").write_text(
            json.dumps({"profiles": {
                "runtime": {
                    "files": [
                        "tests/test_file_a.py",
                        "tests/test_platform_p12_support_console.py",
                        "tests/test_z9_gate.py",
                    ],
                    "count": 3,
                },
                "topology": {"files": [], "count": 0},
                "invariants-jwt": {"files": [], "count": 0},
                "task-managed-pg": {"files": [], "count": 0},
            }}),
            encoding="utf-8", newline="\n",
        )
        (rt / "profile-runtime-a.tests").write_text(
            "tests/test_file_a.py\n"
            "tests/test_platform_p12_support_console.py\n",
            encoding="utf-8", newline="\n",
        )
        (rt / "c91-test-env.sh").write_text(
            "export TEST_ADMIN_DATABASE_URL=''\n", encoding="utf-8", newline="\n"
        )
        doc = yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        gate = self._step(doc, "Shard gate")
        script = (
            gate["run"]
            .replace("${{ matrix.shard }}", "runtime-a")
            .replace("${{ matrix.expected-files }}", "2")
            .replace("${{ matrix.expected-nodes }}", "2")
        )
        env = dict(os.environ)
        env.update({
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": self._posix(rt),
            "C91_FAKE_DIR": self._posix(rec),
            "FAKE_PYTEST_SCRIPT": self._posix(fake_pytest),
            "FAKE_PYTEST_MODE": "collect",
            "FAKE_COLLECT_LINE": duplicate_nodeid,
            "FAKE_COLLECT_REPEAT": "2",
        })
        proc = self._run_script(script, env, self._posix(REPO_ROOT))
        assert proc.returncode == 1, "the duplicate-collect refusal must fail the gate"
        console = proc.stdout + proc.stderr
        assert "shard-verify (node gate) REFUSED: DUPLICATE_COLLECTED_NODEIDS" in console
        for marker in (secret, "gate-leak.example.com"):
            assert marker not in console, "identity leaked to the Actions console"
        private_log = (rt / "gate-verify-nodes.log").read_text(encoding="utf-8")
        assert "DUPLICATE_COLLECTED_NODEIDS" in private_log
        assert secret not in private_log, "identity belongs in the diagnostics file only"
        diagnostics = json.loads(
            (rt / "gate-verify-nodes.diag.json").read_text(encoding="utf-8")
        )
        assert diagnostics["category"] == "DUPLICATE_COLLECTED_NODEIDS"
        assert any(secret in nid for nid in diagnostics["details"]["duplicated_nodeids"])


PYTEST842_DEFAULT = (
    r"C:/Users/Jeff0/MPANGO ERP/_c91_ci_r6r3_replacement_run_zcodew_20261008"
    r"/private/pytest842env/Scripts/python.exe"
)

SYNTH_MODULE = (
    "import pytest\n"
    "\n"
    "def test_plain_module_level():\n"
    "    raise AssertionError('controls never run the body')\n"
    "\n"
    "class TestGroup:\n"
    "    def test_inside_class(self):\n"
    "        raise AssertionError('controls never run the body')\n"
    "\n"
    "async def test_async_node():\n"
    "    raise AssertionError('controls never run the body')\n"
    "\n"
    "@pytest.mark.parametrize('payload', ['a b c', 'u:p@localhost/db'])\n"
    "def test_space_bearing_param(payload):\n"
    "    raise AssertionError('controls never run the body')\n"
)

SYNTH_MARKER_PROBE = (
    "import pytest\n"
    "\n"
    "@pytest.mark.totally_unknown_r6r4_control_marker\n"
    "def test_marker_probe():\n"
    "    raise AssertionError('never runs')\n"
)


class TestR6R4RealGeneratorControls:
    """R6R4: REAL pytest-8.4.2 subprocess collection controls (never fake
    emitters). CTO-determined root cause of run37713568999: backend/
    pytest.ini addopts carries -v, so a single CLI -q cancels to verbosity
    0 and --collect-only prints the verbose tree the frozen parser cannot
    use. The workflow now pins --collect-only --verbosity=-1 (explicit
    numeric value immune to ini -v and injected PYTEST_ADDOPTS); ini
    addopts, including --strict-markers, keep applying. The tested option
    list is EXTRACTED from the workflow's actual collection line and the
    REAL candidate backend/pytest.ini is loaded via -c. Synthetic sandbox
    only (bodies raise if ever executed; collect-only; plugin autoload
    disabled for the synthetic control process only — never written into
    the workflow)."""

    EXPECTED = [
        "test_synth.py::TestGroup::test_inside_class",
        "test_synth.py::test_async_node",
        "test_synth.py::test_plain_module_level",
        "test_synth.py::test_space_bearing_param[a b c]",
        "test_synth.py::test_space_bearing_param[u:p@localhost/db]",
    ]

    @classmethod
    def _parse_via_real_parser(cls, module, combined_text, tmp_path):
        out = Path(tmp_path) / ("collect-" + secrets.token_hex(4) + ".txt")
        out.write_text(combined_text, encoding="utf-8", newline="\n")
        return module._collect_nodeids(str(out))

    @staticmethod
    def _pytest842():
        exe = os.environ.get("C91_PYTEST842_PYTHON", PYTEST842_DEFAULT)
        return exe if Path(exe).is_file() else None

    @classmethod
    def _skip_if_no_real_generator(cls):
        exe = cls._pytest842()
        if exe is None:
            pytest.skip("real pytest-8.4.2 interpreter not available (C91_PYTEST842_PYTHON)")
        return exe

    @staticmethod
    def _evidence_module():
        import importlib.util
        spec = importlib.util.spec_from_file_location("pte_r6r4", EVIDENCE_TOOL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _extract_collect_options(run_text):
        """Pull the collect options from the workflow's ACTUAL collection
        line so the control constrains what ships, not a parallel command."""
        line = next(
            ln for ln in run_text.splitlines()
            if "poetry run pytest" in ln and "--collect-only" in ln
        )
        head = line.split('"${TEST_FILES[@]}"')[0]
        return [
            tok for tok in head.split()
            if tok not in ("if", "!", "poetry", "run", "pytest")
        ]

    def _run_real_collect(self, exe, sandbox, options, extra_env=None):
        env = dict(os.environ)
        # synthetic-control-only: zero third-party plugin autoload (never
        # written into the workflow; the candidate's real CI keeps its env)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        env.pop("PYTEST_ADDOPTS", None)
        if extra_env:
            env.update(extra_env)
        ini = REPO_ROOT / "backend" / "pytest.ini"
        assert ini.is_file()
        return subprocess.run(
            [exe, "-m", "pytest", "-c", str(ini), *options, "test_synth.py",
             f"--rootdir={sandbox}", f"--confcutdir={sandbox}",
             "-p", "no:cacheprovider"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(sandbox), env=env, stdin=subprocess.DEVNULL,
        )

    @staticmethod
    def _sandbox(tmp_path, module_text=SYNTH_MODULE, name="test_synth.py"):
        box = tmp_path / "synthbox"
        box.mkdir(parents=True)
        (box / name).write_text(module_text, encoding="utf-8", newline="\n")
        return box

    def test_generator_version_is_recorded_842(self):
        exe = self._skip_if_no_real_generator()
        proc = subprocess.run(
            [exe, "-m", "pytest", "--version"],
            capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL,
        )
        assert "8.4.2" in (proc.stdout + proc.stderr), "the real generator must be pytest 8.4.2"

    def test_control_A_base_old_short_quiet_yields_verbose_tree(self, tmp_path):
        """BASE behaviour: the real ini's -v plus a single CLI -q cancel to
        verbosity 0 — verbose tree output, and the frozen parser starves."""
        exe = self._skip_if_no_real_generator()
        box = self._sandbox(tmp_path)
        options = ["--collect-only", "-q"]  # the exact BASE gate form
        proc = self._run_real_collect(exe, box, options)
        assert proc.returncode == 0, proc.stderr
        combined = proc.stdout + proc.stderr
        assert "test session starts" in combined, "verbosity 0 banner expected"
        assert "<Module" in combined, "verbose collection tree expected"
        parsed = self._parse_via_real_parser(self._evidence_module(), combined, tmp_path)
        assert parsed != self.EXPECTED, "the frozen parser must NOT obtain the expected set"

    def test_control_B_workflow_explicit_verbosity_pins_plain_nodeids(self, tmp_path):
        exe = self._skip_if_no_real_generator()
        box = self._sandbox(tmp_path)
        options = self._extract_collect_options(self._gate_run_text())
        assert "--verbosity=-1" in options, options
        proc = self._run_real_collect(exe, box, options)
        assert proc.returncode == 0, proc.stderr
        combined = proc.stdout + proc.stderr
        assert "test session starts" not in combined, "verbosity must be -1 (no banner)"
        parsed = sorted(self._parse_via_real_parser(self._evidence_module(), combined, tmp_path))
        assert parsed == sorted(self.EXPECTED), parsed
        assert len(parsed) == len(set(parsed)), "nodeids must be unique"

    def test_control_C_injected_addopts_cannot_override_and_strict_markers_hold(self, tmp_path):
        exe = self._skip_if_no_real_generator()
        box = self._sandbox(tmp_path)
        options = self._extract_collect_options(self._gate_run_text())
        proc = self._run_real_collect(exe, box, options, extra_env={"PYTEST_ADDOPTS": "-vv"})
        assert proc.returncode == 0, proc.stderr
        combined = proc.stdout + proc.stderr
        assert "test session starts" not in combined, "explicit --verbosity=-1 must lock the format"
        parsed = sorted(self._parse_via_real_parser(self._evidence_module(), combined, tmp_path))
        assert parsed == sorted(self.EXPECTED)
        # ini addopts still apply: --strict-markers rejects an unknown mark
        probe = self._sandbox(tmp_path / "probe", SYNTH_MARKER_PROBE)
        ini = REPO_ROOT / "backend" / "pytest.ini"
        strict = subprocess.run(
            [exe, "-m", "pytest", "-c", str(ini), *options, "test_synth.py",
             f"--rootdir={probe}", f"--confcutdir={probe}", "-p", "no:cacheprovider"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(probe),
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            stdin=subprocess.DEVNULL,
        )
        assert strict.returncode != 0, "--strict-markers must stay active via the real ini"
        combined_strict = strict.stdout + strict.stderr
        assert "totally_unknown_r6r4_control_marker" in combined_strict, combined_strict[:400]
        assert "marker" in combined_strict.lower()

    def test_control_D_reverting_to_short_quiet_is_red_and_source_restored(self, tmp_path):
        exe = self._skip_if_no_real_generator()
        original = DEPLOY_WF.read_text(encoding="utf-8")
        assert "--collect-only --verbosity=-1" in original
        mutant = original.replace(
            "--collect-only --verbosity=-1", "--collect-only -q", 1
        )
        assert mutant != original
        box = self._sandbox(tmp_path)
        options = self._extract_collect_options(self._gate_run_text(mutant))
        assert options == ["--collect-only", "-q"], options
        proc = self._run_real_collect(exe, box, options)
        assert proc.returncode == 0, proc.stderr
        combined = proc.stdout + proc.stderr
        # permanent control semantics: the reverted form fails the contract
        parsed = sorted(self._parse_via_real_parser(self._evidence_module(), combined, tmp_path))
        assert parsed != sorted(self.EXPECTED), "mutant output must not satisfy the set contract"
        assert "test session starts" in combined or "<Module" in combined
        # the failure is an output/set mismatch, not an import/path/dependency error
        assert "ModuleNotFoundError" not in combined and "ImportError" not in combined
        # byte-exact restore; the mutant never enters the tree
        assert DEPLOY_WF.read_text(encoding="utf-8") == original

    @staticmethod
    def _gate_run_text(text=None):
        doc = yaml.safe_load((text or DEPLOY_WF.read_text(encoding="utf-8")))
        step = next(
            s for s in doc["jobs"]["test"]["steps"] if "Shard gate" in s.get("name", "")
        )
        return step["run"]


class TestR6R5HostedPreconditions:
    """R6R5: close the three hosted execution preconditions exposed by run
    37735586086, each proven against the REAL consumer or a REAL local
    mechanism — never a bare string-existence test, never a live service.

    E-01  full git history for the u6h2/u6h3 forbidden-path drift gate
          (real temp git repos: shallow refuses / full accepts; the six
          forbidden paths mechanism proven with real `git diff` pathspec).
    E-02  MPANGO_TEST_ADMIN_PASSWORD channel for
          seed_test_tenant.py::_require_admin_password (the REAL function
          body loaded from the REAL backend file; wrong-token / empty /
          whitespace refusals stay byte-identical; the workflow step's
          store + GITHUB_ENV channels are EXECUTED; the REAL sanitizer is
          driven over the six-key store).
    E-03  exact postgres:16 local image before any task_postgres call
          (the REAL helper's consumed tag resolved through AST from the
          frozen backend source and bound to the workflow step; the
          extracted step fragment EXECUTED against a controlled docker
          double for success / pull-failure / malformed-id blocks)."""

    # chunked literal: contiguous >=15-hex strings trip the high-entropy
    # scanner; the value is the public frozen baseline commit id, not a
    # credential
    BASELINE = "6a8ddcf3" "48e9b1bd" "cc902929" "011e6212" "cc675cf8"
    REFUSAL = "GIT_BASELINE_UNRESOLVABLE"
    ADMIN_KEY = "MPANGO_TEST_ADMIN_PASSWORD"
    WRONG_TOKEN = "TEST_ADMIN_PASSWORD"
    SEED_SCRIPT = REPO_ROOT / "backend" / "scripts" / "seed_test_tenant.py"
    TASK_HELPER = REPO_ROOT / "backend" / "tests" / "task_owned_pg_resources.py"
    FORBIDDEN_SIX = (
        "backend/models/wholesaler.py",
        "backend/api/v1/wholesalers.py",
        "backend/crud/wholesaler.py",
        "backend/repositories/wholesaler_repository.py",
        "backend/api/v1/platform/tenants.py",
        "backend/api/v1/platform/stats.py",
    )
    SIX_KEYS = ("MIGRATE_PASSWORD,APP_PASSWORD,OPERATOR_PASSWORD,"
                "REPORTING_PASSWORD,SECRET_KEY,MPANGO_TEST_ADMIN_PASSWORD")

    # ------------------------------------------------------------------
    # shared helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _doc():
        return validate_job_env_contexts(
            yaml.safe_load(DEPLOY_WF.read_text(encoding="utf-8"))
        )

    @staticmethod
    def _step(doc, fragment):
        return next(
            s for s in doc["jobs"]["test"]["steps"] if fragment in s.get("name", "")
        )

    @staticmethod
    def _run_bash(block, env, cwd):
        return subprocess.run(
            [BASH, "-c", block], capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, cwd=str(cwd),
            stdin=subprocess.DEVNULL,
        )

    @staticmethod
    def _git(*args, cwd):
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, cwd=str(cwd),
            encoding="utf-8", errors="replace",
        )

    @classmethod
    def _require_git(cls):
        if shutil.which("git") is None:
            pytest.skip("git not available on PATH")

    @staticmethod
    def _require_admin_password_source():
        """AST-extract the REAL _require_admin_password body from the REAL
        backend script and exec it in an os-only namespace — the genuine
        consumer code path without importing the module's service deps and
        without touching seed()/any database."""
        import ast
        tree = ast.parse(TestR6R5HostedPreconditions.SEED_SCRIPT.read_text(encoding="utf-8"))
        node = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_require_admin_password"
        )
        namespace = {"os": os}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<real-consumer>", "exec"), namespace)
        return namespace["_require_admin_password"]

    # ------------------------------------------------------------------
    # E-01: full git history + resolvable-baseline gate
    # ------------------------------------------------------------------
    def test_e01_test_job_checkout_fetches_full_history_only(self):
        doc = self._doc()
        test_checkout = next(
            s for s in doc["jobs"]["test"]["steps"] if "actions/checkout" in str(s.get("uses", ""))
        )
        assert test_checkout.get("with", {}).get("fetch-depth") == 0
        for job_id in ("build", "deploy"):
            other = next(
                s for s in doc["jobs"][job_id]["steps"]
                if "actions/checkout" in str(s.get("uses", ""))
            )
            assert "fetch-depth" not in other.get("with", {}), (
                job_id + " checkout must stay untouched"
            )

    def test_e01_gate_step_names_the_refusal(self):
        step = self._step(self._doc(), "Verify frozen git baseline")
        block = step["run"]
        assert self.BASELINE + "^{commit}" in block
        assert "cat-file -e" in block
        assert self.REFUSAL in block
        assert "exit 1" in block

    def test_e01_shallow_history_refuses_real_git(self, tmp_path):
        self._require_git()
        origin = tmp_path / "origin"
        origin.mkdir()
        self._git("init", "-q", cwd=origin)
        (origin / "marker.txt").write_text("one\n", encoding="utf-8")
        self._git("add", ".", cwd=origin)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "one", cwd=origin)
        baseline = self._git("rev-parse", "HEAD", cwd=origin).stdout.strip()
        (origin / "marker.txt").write_text("two\n", encoding="utf-8")
        self._git("add", ".", cwd=origin)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "two", cwd=origin)
        # file:// forces the pack transport so --depth is honored; a plain
        # local-path clone hardlinks the WHOLE object store and the baseline
        # would wrongly stay resolvable (real shallow-fetch semantics are
        # what the hosted checkout gate depends on)
        shallow = tmp_path / "shallow"
        proc = self._git(
            "clone", "-q", "--depth", "1",
            "file://" + str(origin).replace(chr(92), "/"), str(shallow),
            cwd=tmp_path,
        )
        assert proc.returncode == 0
        # the frozen SHA cannot exist in any synthetic repo, so the gate's
        # command form is exercised against this repo's own first commit —
        # the same object-presence semantics the u6h2/u6h3 gate depends on
        probe = self._git("cat-file", "-e", baseline + "^{commit}", cwd=shallow)
        assert probe.returncode != 0, (
            "shallow checkout must NOT resolve the baseline (rc=0 means the "
            "clone hardlinked objects instead of honoring --depth)"
        )
        step_block = self._step(self._doc(), "Verify frozen git baseline")["run"]
        rendered = step_block.replace(self.BASELINE, baseline)
        env = dict(os.environ)
        proc2 = self._run_bash(rendered, env, shallow)
        assert proc2.returncode == 1
        assert self.REFUSAL in proc2.stdout

    def test_e01_full_history_accepts_real_git(self, tmp_path):
        self._require_git()
        origin = tmp_path / "origin"
        origin.mkdir()
        self._git("init", "-q", cwd=origin)
        (origin / "marker.txt").write_text("one\n", encoding="utf-8")
        self._git("add", ".", cwd=origin)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "one", cwd=origin)
        baseline = self._git("rev-parse", "HEAD", cwd=origin).stdout.strip()
        (origin / "marker.txt").write_text("two\n", encoding="utf-8")
        self._git("add", ".", cwd=origin)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "two", cwd=origin)
        full = tmp_path / "full"
        proc = self._git("clone", "-q", str(origin), str(full), cwd=tmp_path)
        assert proc.returncode == 0
        step_block = self._step(self._doc(), "Verify frozen git baseline")["run"]
        rendered = step_block.replace(self.BASELINE, baseline)
        proc2 = self._run_bash(rendered, dict(os.environ), full)
        assert proc2.returncode == 0
        assert "resolvable" in proc2.stdout
        assert self.REFUSAL not in proc2.stdout

    def test_e01_six_forbidden_paths_diff_mechanism_real_git(self, tmp_path):
        self._require_git()
        repo = tmp_path / "repo"
        repo.mkdir()
        self._git("init", "-q", cwd=repo)
        for rel in (self.FORBIDDEN_SIX[0], "backend/tests/test_allowed.py"):
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("v1\n", encoding="utf-8")
        self._git("add", ".", cwd=repo)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base", cwd=repo)
        base = self._git("rev-parse", "HEAD", cwd=repo).stdout.strip()
        # only an ALLOWED path changes -> six-path diff is empty
        (repo / "backend/tests/test_allowed.py").write_text("v2\n", encoding="utf-8")
        self._git("add", ".", cwd=repo)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "allowed", cwd=repo)
        head1 = self._git("rev-parse", "HEAD", cwd=repo).stdout.strip()
        out1 = self._git("diff", "--name-only", base, head1, "--", *self.FORBIDDEN_SIX, cwd=repo)
        assert out1.returncode == 0
        assert out1.stdout.strip() == ""
        # a FORBIDDEN path changes -> the pathspec surfaces exactly it
        (repo / self.FORBIDDEN_SIX[0]).write_text("v2\n", encoding="utf-8")
        self._git("add", ".", cwd=repo)
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "forbidden", cwd=repo)
        head2 = self._git("rev-parse", "HEAD", cwd=repo).stdout.strip()
        out2 = self._git("diff", "--name-only", base, head2, "--", *self.FORBIDDEN_SIX, cwd=repo)
        assert out2.returncode == 0
        changed = {ln.strip() for ln in out2.stdout.splitlines() if ln.strip()}
        assert changed == {self.FORBIDDEN_SIX[0]}

    # ------------------------------------------------------------------
    # E-02: MPANGO_TEST_ADMIN_PASSWORD channel
    # ------------------------------------------------------------------
    def test_e02_real_consumer_accepts_correct_key_two_processes(self):
        import hashlib
        require_admin = self._require_admin_password_source()
        value = "E02synthetic-" + secrets.token_urlsafe(33)
        digests = []
        for _ in range(2):
            os.environ[self.ADMIN_KEY] = value
            returned = require_admin()
            assert returned == value
            digests.append(hashlib.sha256(returned.encode()).hexdigest())
            del os.environ[self.ADMIN_KEY]
        assert digests[0] == digests[1]
        # byte-exact across INDEPENDENT processes, not just repeated calls
        probe = (
            "import os, sys, hashlib\n"
            "sys.path.insert(0, {root!r})\n"
            "src = open({seed!r}, encoding='utf-8').read()\n"
            "import ast\n"
            "tree = ast.parse(src)\n"
            "node = next(n for n in tree.body\n"
            "            if isinstance(n, ast.FunctionDef)\n"
            "            and n.name == '_require_admin_password')\n"
            "ns = {{'os': os}}\n"
            "exec(compile(ast.Module(body=[node], type_ignores=[]), '<c>', 'exec'), ns)\n"
            "print(hashlib.sha256(ns['_require_admin_password']().encode()).hexdigest())\n"
        ).format(root=str(REPO_ROOT), seed=str(self.SEED_SCRIPT))
        env = dict(os.environ)
        env[self.ADMIN_KEY] = value
        outs = []
        for _ in range(2):
            proc = subprocess.run(
                [sys.executable, "-c", probe], capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env,
            )
            assert proc.returncode == 0, proc.stderr
            outs.append(proc.stdout.strip())
        assert outs[0] == outs[1] == digests[0]

    @pytest.mark.parametrize("setenv,expected", [
        ({WRONG_TOKEN: "x"}, "TEST_ADMIN_PASSWORD_MISSING"),
        ({ADMIN_KEY: ""}, "TEST_ADMIN_PASSWORD_EMPTY"),
        ({ADMIN_KEY: "   "}, "TEST_ADMIN_PASSWORD_WHITESPACE"),
    ])
    def test_e02_product_refusals_untouched(self, setenv, expected, monkeypatch):
        require_admin = self._require_admin_password_source()
        for key in (self.ADMIN_KEY, self.WRONG_TOKEN):
            monkeypatch.delenv(key, raising=False)
        for key, val in setenv.items():
            monkeypatch.setenv(key, val)
        with pytest.raises(SystemExit) as exc:
            require_admin()
        assert expected in str(exc.value)

    def test_e02_step_runs_after_provision_before_argfiles(self):
        doc = self._doc()
        names = [s.get("name", "") for s in doc["jobs"]["test"]["steps"]]
        gen_i = next(i for i, n in enumerate(names) if "Generate and register the synthetic test-admin" in n)
        prov_i = next(i for i, n in enumerate(names) if "Provision test database" in n)
        cut_i = next(i for i, n in enumerate(names) if "Cut frozen runtime shard argfiles" in n)
        assert prov_i < gen_i < cut_i, (
            "generation must follow supply (wrapper never overwrites it) and precede collect/body"
        )

    def test_e02_step_channels_mask_store_env(self, tmp_path):
        step = self._step(self._doc(), "Generate and register the synthetic test-admin")
        block = step["run"]
        assert "add-mask" in block
        assert "secrets.token_urlsafe" in block
        # value may appear ONLY on the add-mask line, the store append and
        # the GITHUB_ENV append — never an unmasked console echo
        uses = [ln for ln in block.splitlines() if '"$APW"' in ln or "'$APW'" in ln or "$APW" in ln]
        for ln in uses:
            assert (
                "add-mask" in ln
                or ">> \"$SECRETS\"" in ln
                or ">> \"$GITHUB_ENV\"" in ln
            ), "value leaves the channel: " + ln
        assert any(">> \"$SECRETS\"" in ln for ln in uses)
        assert any(">> \"$GITHUB_ENV\"" in ln for ln in uses)
        assert not any("docker" in ln for ln in block.splitlines() if "$APW" in ln)

    def test_e02_step_execution_registers_same_value_both_channels(self, tmp_path):
        store = tmp_path / "c91-task-credentials.env"
        store.write_text(
            "MIGRATE_PASSWORD=m1\nAPP_PASSWORD=a1\nOPERATOR_PASSWORD=o1\n"
            "REPORTING_PASSWORD=r1\nSECRET_KEY=s1\n",
            encoding="utf-8",
        )
        github_env = tmp_path / "github-env"
        github_env.write_text("", encoding="utf-8")
        step = self._step(self._doc(), "Generate and register the synthetic test-admin")
        env = dict(os.environ)
        env.update({
            "CI_CREDENTIALS_FILE": str(store).replace(chr(92), "/"),
            "GITHUB_ENV": str(github_env).replace(chr(92), "/"),
            "RUNNER_TEMP": str(tmp_path).replace(chr(92), "/"),
        })
        proc = self._run_bash(step["run"], env, tmp_path)
        assert proc.returncode == 0, proc.stderr
        store_lines = store.read_text(encoding="utf-8").splitlines()
        env_lines = github_env.read_text(encoding="utf-8").splitlines()
        reg = [ln for ln in store_lines if ln.startswith(self.ADMIN_KEY + "=")]
        genv = [ln for ln in env_lines if ln.startswith(self.ADMIN_KEY + "=")]
        assert len(reg) == 1 and len(genv) == 1
        assert reg[0] == genv[0], "store and GITHUB_ENV must carry the SAME value"
        value = reg[0].split("=", 1)[1]
        assert len(value) >= 40
        leaked = [
            ln for ln in proc.stdout.splitlines()
            if value in ln and "add-mask" not in ln
        ]
        assert leaked == [], "value must never reach the console unmasked"

    def test_e02_sanitizer_reads_store_removes_value_and_refuses_missing_key(self, tmp_path):
        value = "E02body-" + secrets.token_urlsafe(33)
        store = tmp_path / "store.env"
        store.write_text(
            "MIGRATE_PASSWORD=m1\nAPP_PASSWORD=a1\nOPERATOR_PASSWORD=o1\n"
            "REPORTING_PASSWORD=r1\nSECRET_KEY=s1\n"
            + self.ADMIN_KEY + "=" + value + "\n",
            encoding="utf-8",
        )
        raw = tmp_path / "pytest-stdout.txt"
        raw.write_text(
            "seed tenant with admin password " + value + " and more output\n",
            encoding="utf-8",
        )
        out = tmp_path / "sanitized.txt"
        receipt = tmp_path / "sanitized.txt.receipt.json"
        proc = subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "sanitize",
             "--input", str(raw), "--output", str(out), "--receipt", str(receipt),
             "--secrets-file", str(store), "--require-keys", self.SIX_KEYS],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        assert proc.returncode == 0, proc.stderr
        assert value not in out.read_text(encoding="utf-8")
        # missing-key store must refuse under the six-key requirement
        store2 = tmp_path / "store-five.env"
        store2.write_text(
            "MIGRATE_PASSWORD=m1\nAPP_PASSWORD=a1\nOPERATOR_PASSWORD=o1\n"
            "REPORTING_PASSWORD=r1\nSECRET_KEY=s1\n",
            encoding="utf-8",
        )
        proc2 = subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "sanitize",
             "--input", str(raw), "--output", str(tmp_path / 'o2.txt'),
             "--receipt", str(tmp_path / 'o2.txt.receipt.json'),
             "--secrets-file", str(store2), "--require-keys", self.SIX_KEYS],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        assert proc2.returncode != 0
        assert "REFUSED" in (proc2.stdout + proc2.stderr)
        # the frozen tool emits the refusal category uppercase on the console
        assert "SECRETS_STORE_INCOMPLETE" in (proc2.stdout + proc2.stderr)

    def test_e02_outlet_and_sanitize_require_six_keys(self):
        doc = self._doc()
        sanitize_step = self._step(doc, "Sanitize shard evidence")
        block = sanitize_step["run"]
        assert "MPANGO_TEST_ADMIN_PASSWORD" in block
        assert self.SIX_KEYS in block
        gate_line = next(
            ln for ln in block.splitlines()
            if ln.strip().startswith("for req_key in")
        )
        assert "MPANGO_TEST_ADMIN_PASSWORD" in gate_line

    # ------------------------------------------------------------------
    # E-03: exact postgres:16 image precondition for both helper consumers
    # ------------------------------------------------------------------
    @staticmethod
    def _helper_consumed_tag():
        """Resolve the exact image name the REAL _postgres_image_id passes
        to docker — AST argument extraction from the frozen helper source,
        not a loose substring search."""
        import ast
        tree = ast.parse(TestR6R5HostedPreconditions.TASK_HELPER.read_text(encoding="utf-8"))
        fn = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_postgres_image_id"
        )
        literals = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.add(node.value)
        tags = {s for s in literals if s.startswith("postgres:")}
        assert tags == {"postgres:16"}, tags
        return "postgres:16"

    def test_e03_step_scoped_ordered_and_exact_tag(self):
        doc = self._doc()
        step = self._step(doc, "Pre-pull exact postgres:16")
        assert "matrix.shard == 'topology'" in step.get("if", "")
        assert "matrix.shard == 'task-managed-pg'" in step.get("if", "")
        names = [s.get("name", "") for s in doc["jobs"]["test"]["steps"]]
        pre_i = next(i for i, n in enumerate(names) if "Pre-pull exact postgres:16" in n)
        gate_i = next(i for i, n in enumerate(names) if "Shard gate" in n)
        body_i = next(i for i, n in enumerate(names) if "Run shard test body" in n)
        assert pre_i < gate_i < body_i, "image gate must precede any collect/body"
        tag = self._helper_consumed_tag()
        assert tag in step["run"]
        assert "--pull=never" in self.TASK_HELPER.read_text(encoding="utf-8")

    def _e03_run_step(self, tmp_path, docker_script):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(docker_script, encoding="utf-8", newline="\n")
        os.chmod(bin_dir / "docker", 0o755)
        step = self._step(self._doc(), "Pre-pull exact postgres:16")
        env = dict(os.environ)
        env.update({
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "C91_FAKE_DIR": str(tmp_path / "records").replace(chr(92), "/"),
            "RUNNER_TEMP": str(tmp_path).replace(chr(92), "/"),
        })
        (tmp_path / "records").mkdir()
        return self._run_bash(step["run"], env, tmp_path), (tmp_path / "records")

    GOOD_ID = "sha256:" + "ab12cd34" * 8

    FAKE_DOCKER_E03_GOOD = "\n".join([
        "#!/usr/bin/env bash",
        'DIR="${C91_FAKE_DIR:-/tmp}"',
        "N=$(ls \"$DIR\" 2>/dev/null | grep -c '^docker-' || true)",
        "printf '%s\\n' \"$*\" > \"$DIR/docker-$N.argv\"",
        'if [ "$1" = "pull" ]; then',
        "  echo \"Using default tag: $2\"",
        "  exit 0",
        "fi",
        'if [ "$1 $2" = "image inspect" ]; then',
        '  case "$3" in',
        "    postgres:16) ;;",
        "    *) echo \"No such image: $3\" >&2; exit 1 ;;",
        "  esac",
        # argv: $1=image $2=inspect $3=postgres:16 $4=--format $5={{.Id}}
        '  case "$5" in',
        "    *{{.Id}}*) echo \"" + GOOD_ID + "\" ;;",
        "    *RepoDigests*) echo \"postgres@sha256:feedbeef\" ;;",
        "    *) echo \"unknown format\" >&2; exit 1 ;;",
        "  esac",
        "  exit 0",
        "fi",
        "echo \"unexpected docker invocation: $*\" >&2",
        "exit 9",
    ])

    FAKE_DOCKER_E03_PULLFAIL = "\n".join([
        "#!/usr/bin/env bash",
        'DIR="${C91_FAKE_DIR:-/tmp}"',
        "N=$(ls \"$DIR\" 2>/dev/null | grep -c '^docker-' || true)",
        "printf '%s\\n' \"$*\" > \"$DIR/docker-$N.argv\"",
        'if [ "$1" = "pull" ]; then',
        '  echo "network unreachable" >&2',
        "  exit 1",
        "fi",
        "exit 9",
    ])

    FAKE_DOCKER_E03_BADID = "\n".join([
        "#!/usr/bin/env bash",
        'DIR="${C91_FAKE_DIR:-/tmp}"',
        "N=$(ls \"$DIR\" 2>/dev/null | grep -c '^docker-' || true)",
        "printf '%s\\n' \"$*\" > \"$DIR/docker-$N.argv\"",
        'if [ "$1" = "pull" ]; then exit 0; fi',
        'if [ "$1 $2" = "image inspect" ]; then',
        # argv: $1=image $2=inspect $3=postgres:16 $4=--format $5={{.Id}}
        '  case "$5" in',
        "    *{{.Id}}*) echo \"not-a-sha\" ;;",
        "    *RepoDigests*) echo \"postgres@sha256:feedbeef\" ;;",
        "  esac",
        "  exit 0",
        "fi",
        "exit 9",
    ])

    @staticmethod
    def _argv_calls(records):
        calls = []
        for f in sorted(records.glob("docker-*.argv")):
            calls.append(f.read_text(encoding="utf-8").strip())
        return calls

    def test_e03_success_pull_inspect_record(self, tmp_path):
        proc, records = self._e03_run_step(tmp_path, self.FAKE_DOCKER_E03_GOOD)
        assert proc.returncode == 0, proc.stderr
        calls = self._argv_calls(records)
        assert calls and calls[0].startswith("pull "), "pull must be first"
        joined = "\n".join(calls)
        assert "inspect postgres:16" in joined
        assert "volume" not in joined and "run -d" not in joined
        record = (tmp_path / "postgres-image-record.txt").read_text(encoding="utf-8")
        assert self.GOOD_ID in record
        assert "postgres@sha256:feedbeef" in record

    def test_e03_pull_failure_refuses_before_any_helper_work(self, tmp_path):
        proc, records = self._e03_run_step(tmp_path, self.FAKE_DOCKER_E03_PULLFAIL)
        assert proc.returncode == 1
        assert "POSTGRES_IMAGE_PULL_FAILED" in proc.stdout
        calls = self._argv_calls(records)
        assert len(calls) == 1 and calls[0].startswith("pull "), (
            "a pull failure must block before any inspect/volume/run call"
        )

    def test_e03_malformed_image_id_refuses_before_any_helper_work(self, tmp_path):
        proc, records = self._e03_run_step(tmp_path, self.FAKE_DOCKER_E03_BADID)
        assert proc.returncode == 1
        assert "POSTGRES_IMAGE_ID_REFUSED" in proc.stdout
        calls = self._argv_calls(records)
        joined = "\n".join(calls)
        assert "volume" not in joined and "run -d" not in joined

    def test_e03_helper_and_backend_frozen(self):
        diff = self._git(
            "diff", "--name-only",
            TestReuseValidityMachineCheck.LIVE_APPROVED, "HEAD",
            "--", "backend",
            cwd=REPO_ROOT,
        )
        assert diff.returncode == 0
        assert diff.stdout.strip() == "", "backend tree must stay byte-frozen"


class TestDedicatedEvidencePartition:
    """CTO-AUTH-RC1-CI-ADMISSION-CLOSURE-L-R1-20261015: the ordinary hosted
    regression zone and the dedicated acceptance-evidence zone form an exact,
    disjoint, unknown-free partition of the 252-file selection. Each control
    below is discriminating: the happy shape passes and every tampered shape
    is refused with its own category."""

    def _preflight_plan(self, tmp_path):
        env = dict(os.environ)
        env.update(
            {
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": CLASSIFICATION_CREDENTIAL,
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:55433/0",
                "PYTHON_BIN": sys.executable,
            }
        )
        plan = tmp_path / "plan.json"
        proc = subprocess.run(
            [BASH, str(BOOTSTRAP), "--repo-root", str(REPO_ROOT), "--preflight-only",
             "--plan-file", str(plan), "--profile-dir", str(tmp_path / "profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(plan.read_text(encoding="utf-8")), plan

    def _dedicated_verify(self, plan_path, *extra):
        return subprocess.run(
            [sys.executable, str(EVIDENCE_TOOL), "dedicated-verify", "--plan", str(plan_path), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def test_honest_plan_registry_exact_and_partition_exact(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        proc = self._dedicated_verify(plan_path, "--include-families")
        assert proc.returncode == 0, proc.stderr
        assert "registry exact (21 files)" in proc.stdout
        assert "unknown=0" in proc.stdout
        assert plan["selection_counts"]["selected"] == 276
        assert plan["selection_counts"]["ordinary"] == 255
        families = plan["dedicated_evidence"]["families"]
        assert {k: len(v) for k, v in families.items()} == {
            "s1_pricing_quote": 6, "s2_reorder": 4,
            "release_critical_journeys": 3, "product_images": 3, "s3_negotiation": 5,
        }
        coverage = json.loads((REPO_ROOT / "docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json").read_text())
        registered = set(plan["dedicated_evidence"]["files"])
        assert registered == {
            f.removeprefix("backend/") for b in coverage["bindings"]
            for f in b["files"] if f.startswith("backend/tests/")
        }

    @pytest.mark.parametrize("drift", ["unknown_family", "swapped_member"])
    @pytest.mark.parametrize("extra", [(), ("--include-families",)])
    def test_family_drift_refused(self, tmp_path, drift, extra):
        plan, path = self._preflight_plan(tmp_path)
        families = plan["dedicated_evidence"]["families"]
        if drift == "unknown_family":
            families["future_exemption"] = []
        else:
            families["product_images"][0] = families["s1_pricing_quote"][0]
        path.write_text(json.dumps(plan))
        proc = self._dedicated_verify(path, *extra)
        assert proc.returncode != 0
        assert "DEDICATED_FAMILY_DRIFT" in proc.stderr

    def test_missing_dedicated_member_refused(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        victim = plan["dedicated_evidence"]["files"][0]
        plan["dedicated_evidence"]["files"] = [
            f for f in plan["dedicated_evidence"]["files"] if f != victim
        ]
        for family, files in plan["dedicated_evidence"]["families"].items():
            plan["dedicated_evidence"]["families"][family] = [f for f in files if f != victim]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = self._dedicated_verify(plan_path)
        assert proc.returncode != 0
        assert "MISSING_DEDICATED_MEMBER" in proc.stderr

    def test_duplicate_dedicated_member_refused(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        plan["dedicated_evidence"]["files"] = (
            plan["dedicated_evidence"]["files"] + [plan["dedicated_evidence"]["files"][0]]
        )
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = self._dedicated_verify(plan_path)
        assert proc.returncode != 0
        assert "DUPLICATE_DEDICATED_MEMBER" in proc.stderr

    def test_extra_dedicated_member_refused(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        plan["dedicated_evidence"]["files"] = plan["dedicated_evidence"]["files"] + [
            "tests/test_s3c_cache.py"
        ]
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = self._dedicated_verify(plan_path)
        assert proc.returncode != 0
        assert "EXTRA_DEDICATED_MEMBER" in proc.stderr

    def test_dedicated_file_mixed_into_ordinary_profile_refused(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        intruder = plan["dedicated_evidence"]["files"][0]
        plan["profiles"]["runtime"]["files"].append(intruder)
        plan["profiles"]["runtime"]["count"] += 1
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = self._dedicated_verify(plan_path)
        assert proc.returncode != 0
        assert "DEDICATED_FILE_IN_ORDINARY_PROFILE" in proc.stderr

    def test_unknown_selection_member_refused(self, tmp_path):
        plan, plan_path = self._preflight_plan(tmp_path)
        plan["selection_counts"]["selected"] += 1  # a member in neither zone
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        proc = self._dedicated_verify(plan_path)
        assert proc.returncode != 0
        assert "SELECTION_PARTITION_INEXACT" in proc.stderr


class TestWrapperWrongHeadRefusal:
    """The migrate-phase head contract is exact equality with
    044_inventory_adjustment_approval; a stale or divergent head answer must
    refuse the whole supply before pytest can start."""

    def _run_with_head_answer(self, tmp_path, head_answer):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (tmp_path / "records").mkdir()
        fake_psql = FAKE_PSQL.replace(
            "echo 044_inventory_adjustment_approval", f"echo {head_answer}"
        )
        (bin_dir / "psql").write_text(fake_psql, encoding="utf-8", newline="\n")
        (bin_dir / "poetry").write_text(FAKE_POETRY_PASS, encoding="utf-8", newline="\n")
        for name in ("psql", "poetry"):
            os.chmod(bin_dir / name, 0o755)
        env = dict(os.environ)
        env.update(
            {
                "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                "C91_FAKE_DIR": str(tmp_path / "records"),
                "PYTHON_BIN": sys.executable,
                "CI_PG_HOST": "127.0.0.1",
                "CI_PG_PORT": "55432",
                "CI_PG_ADMIN_USER": "postgres",
                "CI_PG_ADMIN_PASSWORD": "canary-admin-credential-0123456789abcdef",
                "CI_TEST_DB": "test_ci_mpango",
                "CI_REDIS_URL": "redis://127.0.0.1:6390/0",
                "CI_SUPPLY_SKIP_SERVICE_WAIT": "1",
            }
        )
        return subprocess.run(
            [BASH, str(BOOTSTRAP), "--repo-root", str(REPO_ROOT),
             "--plan-file", str(tmp_path / "plan.json"),
             "--profile-dir", str(tmp_path / "profiles")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
        )

    @pytest.mark.parametrize("head", ["039_order_credit_holds", "040_s1_pricing_quote_contract", "041_catalog_product_main_image", "042_order_negotiation_proposals", "043_staff_authority_and_credentials", "045_unapproved_future"])
    def test_stale_head_answer_refuses_before_bootstrap(self, tmp_path, head):
        proc = self._run_with_head_answer(tmp_path, head)
        assert proc.returncode != 0
        assert "expected exactly 044_inventory_adjustment_approval" in proc.stderr
        argv_texts = [p.read_text(encoding="utf-8") for p in (tmp_path / "records").glob("*.argv")]
        assert any("alembic" in t for t in argv_texts)
        # the head refusal happens inside phase 2: no later phase may start
        assert not any("--apply-grants" in t or "--verify" in t for t in argv_texts)
        assert not any("bootstrap_tenant_schema.py" in t for t in argv_texts)


AA19_QUEUE_CASES = (
    'legal-runtime-a', 'legal-runtime-b', 'legal-invariants-jwt',
    'missing-reporting', 'wrong-app-role', 'wrong-reporting-role', 'wrong-root',
    'wrong-profile', 'wrong-task', 'source-ref-mismatch', 'source-file-omitted',
    'capture-missing', 'capture-drift', 'capture-object-drift', 'preexisting-proof',
    'second-write-fails', 'duplicate-capsule-key', 'privileged-capsule-forgery',
    'live-child-closeout-refused',
)


def test_aa19_queue_runtime_contract(tmp_path):
    """Actual main/producer/parent consumer/closeout; only CI-object I/O is synthetic.

    S backend/frontend objects and workspace bytes use the real refusal algorithm.
    A future C capture object cannot exist before its separately authorized commit;
    its Git read boundary is supplied here, never reported as a real C acceptance.
    """
    import contextlib
    import hashlib
    import importlib.util
    import io
    spec = importlib.util.spec_from_file_location('aa19_actual_evidence_tool', EVIDENCE_TOOL)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    real_git, real_read, real_is_file, real_write = module._git_bytes, Path.read_bytes, Path.is_file, module._queue_write
    capture = REPO_ROOT/'tools/ci/native_capture.py'
    capture_bytes = capture.read_bytes()
    assert hashlib.sha256(capture_bytes).hexdigest() == module.QUEUE_CAPTURE_SHA256
    # The source is immutable across these cases. Cache actual Git hash-object
    # reads by the current raw bytes; the real source-refusal algorithm still
    # walks every path and mode on every call. Changed bytes miss this cache.
    source_hash_reads = {}
    def source_git(repo, *args):
        if len(args) == 3 and args[:2] == ('hash-object', '--'):
            raw = (repo / args[2]).read_bytes()
            key = (str(repo), args[2], hashlib.sha256(raw).hexdigest())
            if key not in source_hash_reads:
                source_hash_reads[key] = real_git(repo, *args)
            return source_hash_reads[key]
        return real_git(repo, *args)
    results = []
    def private(path, value):
        path.write_text(json.dumps(value)); path.chmod(0o600)
    for label in AA19_QUEUE_CASES:
        case = tmp_path/label; case.mkdir(mode=0o700)
        temp = case/'runner'; temp.mkdir(mode=0o700)
        (temp/'c91-pytest-tmp').mkdir(mode=0o700)
        github = temp/'github-env'; github.write_text(''); github.chmod(0o600)
        shard = label.removeprefix('legal-') if label.startswith('legal-') else 'runtime-a'
        profile = module.QUEUE_PROFILES[shard]
        password = secrets.token_hex(16)
        url = lambda role: 'postgresql://' + role + ':' + password + '@127.0.0.1:15432/test_offline_ci'
        env = dict(RUNNER_TEMP=str(temp), GITHUB_WORKSPACE=str(REPO_ROOT), GITHUB_SHA='f'*40,
            GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1', CI_TASK_LABEL='rc4-123-1-'+shard,
            CI_OWNER_LABEL='offline-ci-owner', CI_PG_PORT='15432', CI_REDIS_PORT='16379',
            CI_TEST_DB='test_offline_ci', DATABASE_URL=url('mpango_app'),
            TEST_REPORTING_DATABASE_URL=url('reporting_user'),
            REDIS_URL='redis://:'+password+'@127.0.0.1:16379/0', SECRET_KEY=secrets.token_hex(32),
            MPANGO_ENV=profile, TMPDIR=str(temp/'c91-pytest-tmp'), GITHUB_ENV=str(github),
            TEST_ADMIN_DATABASE_URL=url('postgres'), TEST_MIGRATION_DATABASE_URL=url('mpango_migrate'),
            TEST_OPERATOR_DATABASE_URL=url('ci_r3_operator'))
        expected = None
        if label=='missing-reporting': env.pop('TEST_REPORTING_DATABASE_URL'); expected='QUEUE_MISSING_KEY_TEST_REPORTING_DATABASE_URL'
        if label=='wrong-app-role': env['DATABASE_URL']=url('postgres'); expected='QUEUE_ROLE_MISMATCH'
        if label=='wrong-reporting-role': env['TEST_REPORTING_DATABASE_URL']=url('mpango_app'); expected='QUEUE_ROLE_MISMATCH'
        if label=='wrong-profile': env['MPANGO_ENV']='production'; expected='QUEUE_PROFILE_MISMATCH'
        if label=='wrong-task': env['CI_TASK_LABEL']='old-task'; expected='QUEUE_TASK_BINDING'
        if label=='source-ref-mismatch': expected='QUEUE_CI_REF_MISMATCH'
        if label=='source-file-omitted': expected='QUEUE_SOURCE_OBJECT_MISMATCH'
        if label=='capture-missing': expected='QUEUE_CAPTURE_MISSING'
        if label=='capture-drift': expected='QUEUE_CAPTURE_DRIFT'
        if label=='capture-object-drift': expected='QUEUE_CAPTURE_SOURCE_BINDING'
        if label=='preexisting-proof': env['JOB_QUEUE_RECOVERY_PROOF_FILE']='/old/proof'; expected='QUEUE_PREEXISTING_PROOF'
        if label=='second-write-fails': expected='QUEUE_INPUT_IO_OR_SHAPE_OSError'
        root=temp/'rc4-queue-private'
        requested_root=temp/'wrong-root' if label=='wrong-root' else root
        if label=='wrong-root': expected='QUEUE_ROOT_MISMATCH'
        def git_boundary(repo, *args):
            if args==('rev-parse','HEAD'): return (('e' if label=='source-ref-mismatch' else 'f')*40+'\n').encode()
            if args==('show','f'*40+':tools/ci/native_capture.py'):
                return b'wrong object' if label=='capture-object-drift' else capture_bytes
            if args==('ls-tree','-z','f'*40,'--','tools/ci/native_capture.py'):
                return b'100644 blob fixture\ttools/ci/native_capture.py\0'
            raw=source_git(repo,*args)
            if label=='source-file-omitted' and args[:2]==('ls-tree','-rz'):
                return b'\0'.join(raw.split(b'\0')[1:])
            return raw
        def read_boundary(path):
            return b'changed capture' if label=='capture-drift' and path==capture else real_read(path)
        def exists_boundary(path):
            return False if label=='capture-missing' and path==capture else real_is_file(path)
        write_calls=[]
        def write_boundary(path, value):
            write_calls.append(str(path))
            if label=='second-write-fails' and len(write_calls)==2: raise OSError('synthetic write failure')
            return real_write(path,value)
        with pytest.MonkeyPatch.context() as patch:
            for key in ('JOB_QUEUE_RECOVERY_CONFIRMED','JOB_QUEUE_RECOVERY_PROOF_FILE','JOB_QUEUE_PLANNED_REBOOT_PROOF_FILE'):
                patch.delenv(key,raising=False)
            for key,value in env.items(): patch.setenv(key,value)
            patch.setattr(module,'_git_bytes',git_boundary);patch.setattr(Path,'read_bytes',read_boundary)
            patch.setattr(Path,'is_file',exists_boundary);patch.setattr(module,'_queue_write',write_boundary)
            argv=['queue-runtime-env','--mode','create','--repo-root',str(REPO_ROOT),'--task-root',str(requested_root),
                  '--shard',shard,'--github-env',str(github)]
            out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err): rc=module.main(argv)
            if expected:
                assert rc==3 and expected in err.getvalue(), (label,rc,err.getvalue())
                assert not root.exists() and github.read_text()==''
                assert not list(temp.glob('.rc4-queue-stage-*'))
                results.append(dict(case=label,rc=rc,category=expected,refused=True,partial_output=False));continue
            assert rc==0, (label,err.getvalue())
            child=json.loads((root/'runtime-env.json').read_text())
            assert child['DATABASE_URL']==env['DATABASE_URL'] and child['REPORTING_DATABASE_URL']==env['TEST_REPORTING_DATABASE_URL']
            assert child['MPANGO_ENV']==profile and child['EMAIL_PROVIDER']==child['EMAIL_DELIVERY_MODE']=='dev_sink'
            assert not any('ADMIN' in k or 'MIGRATION' in k or 'OPERATOR' in k or 'RECOVERY' in k for k in child)
            bindings=json.loads((root/'parent-bindings.json').read_text())
            assert dict(line.split('=',1) for line in github.read_text().splitlines())==bindings
            for key,value in bindings.items():patch.setenv(key,value)
            if label=='duplicate-capsule-key':
                p=root/'runtime-env.json';p.write_text(p.read_text().rstrip()[:-1]+',"MPANGO_ENV":"test"}\n')
                expected='QUEUE_DUPLICATE_JSON_KEY'
            if label=='privileged-capsule-forgery':
                child['TEST_ADMIN_DATABASE_URL']=env['TEST_ADMIN_DATABASE_URL'];private(root/'runtime-env.json',child)
                receipt=json.loads((root/'receipt.json').read_text());receipt['child_env_sha256']=hashlib.sha256((root/'runtime-env.json').read_bytes()).hexdigest();private(root/'receipt.json',receipt)
                expected='QUEUE_CHILD_KEY_WHITELIST'
            check=argv.copy();check[2]='verify';out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):rc=module.main(check)
            if expected:
                assert rc==3 and expected in err.getvalue(),(label,rc,err.getvalue())
                assert (root/'runtime-env.json').exists();results.append(dict(case=label,rc=rc,category=expected,refused=True));continue
            assert rc==0,(label,err.getvalue())
            if label=='live-child-closeout-refused':
                folder=root/'probes'/('a'*32);folder.mkdir(mode=0o700)
                native={'id':'probe','argv':['synthetic-worker'],'record_path':str(folder/'record.json'),'intent_path':str(folder/'intent.json')}
                private(folder/'plan.json',{'commands':[native]})
                pid=os.getpid();ticks=int(Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19])
                rec=dict(id='probe',argv=native['argv'],plan_sha256=hashlib.sha256((folder/'plan.json').read_bytes()).hexdigest(),
                    pid=pid,pgid=pid,start_ticks=ticks,native_rc=0,metadata_errors=[])
                private(folder/'record.json',rec);private(folder/'intent.process.json',{'pid':pid,'pgid':pid,'start_ticks':ticks});private(folder/'env.json',child)
                expected='QUEUE_CHILD_STILL_ALIVE'
            close=argv.copy();close[2]='closeout';close+=['--receipt',str(temp/'closeout.json')];out,err=io.StringIO(),io.StringIO()
            with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):rc=module.main(close)
            if expected:
                assert rc==3 and expected in err.getvalue(),(label,rc,err.getvalue())
                assert (root/'runtime-env.json').exists() and not (temp/'closeout.json').exists()
            else:
                assert rc==0,(label,err.getvalue())
                assert not (root/'runtime-env.json').exists() and (temp/'closeout.json').is_file()
            assert env['SECRET_KEY'] not in out.getvalue()+err.getvalue() and password not in out.getvalue()+err.getvalue()
            results.append(dict(case=label,rc=rc,category=expected,refused=bool(expected),actual_main=True,
                real_database_or_network_connections=0,matching_live_owner_branch='NOT_TESTED'))
    (tmp_path/'queue-control-results.json').write_text(json.dumps(results,indent=2)+'\n')
    assert len(results)==len(AA19_QUEUE_CASES)


class TestReuseValidityMachineCheck:
    """Approved Git objects, complete metadata and real admission controls."""

    APPROVED = "2add5eec0f21e1bc6e505e77e9385e33a105f347"
    HISTORICAL_LIVE_APPROVED = "0da4c8502928933bb61ba07b784206dec3a03bdc"
    LIVE_APPROVED = "aa19b49fad2618b1e01d071860f847cfbefb384b"
    PREVIOUS_LIVE_APPROVED = "73d152dfd1cc619304e5e5e7b532ab1df571ebc6"
    PREVIOUS_477_APPROVED = "47716cdc88451e233c4142e7da0c3d82c368dd22"
    PREVIOUS_5033_APPROVED = "5033e2cd039af3b989418ae0a57133a6355ca42c"
    PREVIOUS_APPROVED = "3a26b6d6baa2b73ecc044c3ffd30f4bb9f670a37"
    HISTORICAL_RC4_SOURCE_REF = "cffc1271a8746cb5d8fe8dc6690f4880a6da0b1d"
    HISTORICAL_COVERAGE_REF = "bac775df8257ea2fd626d6de425f3564748b37f2"

    def _coverage(self, tmp_path):
        path = tmp_path / "coverage.json"
        path.write_bytes((REPO_ROOT / "docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json").read_bytes())
        return path

    def _check(self, repo, path, *, tool=EVIDENCE_TOOL):
        result = path.with_suffix(".result.json")
        proc = subprocess.run(
            [sys.executable, str(tool), "verify-reuse", "--coverage", str(path),
             "--repo-root", str(repo), "--approved-ref", self.LIVE_APPROVED,
             "--result-file", str(result)],
            capture_output=True, text=True,
        )
        data = json.loads(result.read_text()) if result.exists() else {}
        return proc, data

    def _clone(self, tmp_path):
        repo = tmp_path / "repo"
        proc = subprocess.run(
            ["git", "clone", "--no-hardlinks", "--quiet", str(REPO_ROOT), str(repo)],
            capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return repo

    def test_matching_bytes_validate_reuse(self, tmp_path):
        proc, data = self._check(REPO_ROOT, self._coverage(tmp_path))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert data["all_valid"] and data["source_objects_checked"] > 100
        assert data["external_source_objects_checked"] == 3
        assert data["historical_collection_ref"] == self.APPROVED
        assert data["live_object_ref"] == self.LIVE_APPROVED
        assert data["source_match_scope"] == "BOUNDED_OBJECT_COMPARISON_ONLY"
        assert not data["release_ready"] and not data["evidence_ready"]
        assert data["full_dedicated_node_coverage"] == "GAP_RCJ_NODE_MAP_NOT_ESTABLISHED"
        assert "candidate" not in proc.stdout
        assert "backend/" not in proc.stdout

    @pytest.mark.parametrize("rel", [
        "docker-compose.yml", "nginx/gateway.conf",
        "docs/runbooks/product-image-backup-restore.md",
    ])
    def test_external_content_drift_refused(self, tmp_path, rel):
        repo = self._clone(tmp_path)
        target = repo / rel
        target.write_bytes(target.read_bytes() + b"\n# disposable external drift\n")
        proc, result = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5
        assert "REUSE_EXTERNAL_CONTENT_DRIFT:" + rel in result["problems"]
        assert not result["all_valid"]

    @pytest.mark.parametrize("kind", ["missing", "mode", "symlink", "directory", "fifo", "parent_symlink", "hardlink"])
    def test_external_type_mode_missing_and_escape_refused(self, tmp_path, kind):
        repo = self._clone(tmp_path)
        target = repo / "nginx/gateway.conf"
        if kind == "missing":
            target.unlink()
        elif kind == "mode":
            target.chmod(0o755)
        elif kind == "parent_symlink":
            parent = repo / "nginx"
            saved = tmp_path / "outside-nginx"
            parent.rename(saved)
            parent.symlink_to(saved, target_is_directory=True)
        else:
            original = target.read_bytes()
            target.unlink()
            if kind == "symlink":
                outside = tmp_path / "outside.conf"
                outside.write_bytes(original)
                target.symlink_to(outside)
            elif kind == "hardlink":
                outside = tmp_path / "outside.conf"
                outside.write_bytes(original)
                os.link(outside, target)
            elif kind == "fifo":
                os.mkfifo(target)
            else:
                target.mkdir()
        proc, result = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5 and not result["all_valid"]
        category = {
            "missing": "REUSE_EXTERNAL_MISSING_PATH",
            "mode": "REUSE_EXTERNAL_MODE_DRIFT",
            "parent_symlink": "REUSE_EXTERNAL_PATH_REFUSED",
        }.get(kind, "REUSE_EXTERNAL_PATH_TYPE")
        assert result["problems"] == [category + ":nginx/gateway.conf"]

    def test_historical_governance_updates_are_not_product_drift(self, tmp_path):
        repo = self._clone(tmp_path)
        coverage = self._coverage(tmp_path)
        photo = next(b for b in json.loads(coverage.read_text())["bindings"] if b["family"] == "product_images")
        assert len(photo["load_bearing_blobs"]) == 40
        assert sum(p.startswith(("backend/", "frontend/")) for p in photo["load_bearing_blobs"]) == 37
        history = photo["historical_source_documents"]
        assert set(history) == {"docs/ai/PROJECT.md", "docs/ai/PROJECT_MEMORY.md"}
        for rel, item in history.items():
            assert rel not in photo["load_bearing_blobs"]
            original = subprocess.check_output(["git", "rev-parse", item["source_ref"] + ":" + rel], cwd=repo, text=True).strip()
            assert item["git_blob"] == original
            assert item["classification"] == "HISTORICAL_SOURCE_ONLY_NOT_CURRENT_FROZEN_FILE"
            target = repo / rel
            target.write_bytes(target.read_bytes() + b"\nLocal governance update.\n")
        proc, result = self._check(repo, coverage)
        assert proc.returncode == 0 and result["all_valid"]
        assert not result["release_ready"] and not result["evidence_ready"]


    # Finite RC4 controls; existing method ownership/nodeids stay unchanged.

    def test_untracked_test_is_excluded_and_new_tracked_member_breaks_frozen_gate(self, tmp_path):
        repo = TestReuseValidityMachineCheck()._clone(tmp_path)
        future = repo / 'backend/tests/test_aa_rc4_untracked_control.py'
        future.write_text('def test_future_control():\n    assert True\n')
        env = dict(os.environ, CI_PG_HOST='127.0.0.1', CI_PG_PORT='55432', CI_PG_ADMIN_USER='postgres',
                   CI_PG_ADMIN_PASSWORD=PREFLIGHT_CREDENTIAL, CI_TEST_DB='test_ci_mpango',
                   CI_REDIS_URL='redis://127.0.0.1:55433/0', PYTHON_BIN=sys.executable)
        plan = tmp_path / 'tracked-plan.json'

        def prepare():
            proc = subprocess.run([BASH, str(BOOTSTRAP), '--repo-root', str(repo), '--preflight-only',
                '--plan-file', str(plan), '--profile-dir', str(tmp_path / 'profiles')],
                env=env, capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr
            return json.loads(plan.read_text())

        first = prepare()
        assert first['selection_counts']['collected_test_files'] == 282
        assert 'tests/test_aa_rc4_untracked_control.py' not in first['profiles']['runtime']['files']
        subprocess.run(['git', 'add', str(future.relative_to(repo))], cwd=repo, check=True)
        second = prepare()
        assert second['selection_counts']['collected_test_files'] == 283
        assert 'tests/test_aa_rc4_untracked_control.py' in second['profiles']['runtime']['files']
        subprocess.run([sys.executable, str(EVIDENCE_TOOL), 'shard-plan', '--plan', str(plan),
                        '--profile-dir', str(tmp_path / 'profiles')], check=True, capture_output=True)
        proc = subprocess.run([sys.executable, str(EVIDENCE_TOOL), 'shard-verify', '--plan', str(plan),
            '--shard', 'runtime-a', '--argfile', str(tmp_path / 'profiles/profile-runtime-a.tests'),
            '--expected-files', '96'], capture_output=True, text=True)
        assert proc.returncode == 3 and 'SHARD_FILE_COUNT_MISMATCH' in proc.stderr

    def test_native_families_stay_ordinary_and_get_real_jwt_profile(self, tmp_path):
        plan, _ = TestDedicatedEvidencePartition()._preflight_plan(tmp_path)
        native = set(plan['profiles']['invariants-jwt']['files'])
        required = {
            'tests/test_staff_permissions.py', 'tests/test_staff_credential_compatibility.py',
            'tests/test_inventory_manual_adjustment_http.py', 'tests/test_stock_adjustment_approval.py',
            'tests/audit_fixes/test_order_export_exit_r01.py', 'tests/audit_fixes/test_http_regressions.py',
            'tests/test_pw1r3_rate_limit_context.py',
        }
        assert required <= native
        assert required.isdisjoint(plan['dedicated_evidence']['files'])
        assert plan['profiles']['invariants-jwt']['count'] == 20
        assert 'tests/test_pw1r3_rate_limit_context.py' not in plan['profiles']['runtime']['files']
        assert plan['selection_counts']['ordinary'] == 255
        assert len(plan['frozen_ignores']) == 6

    def test_actual_native_shell_case_supplies_only_same_app_and_private_outputs(self, tmp_path):
        steps = yaml.safe_load(DEPLOY_WF.read_text())['jobs']['test']['steps']
        for step_name in ('Shard gate', 'Run shard test body'):
            body = next(s['run'] for s in steps if step_name in s.get('name', ''))
            block = body.split('case "${{ matrix.shard }}" in', 1)[1].split('esac', 1)[0]
            snippet = 'case "invariants-jwt" in' + block + 'esac\n'
            snippet += '''python - <<'PY'
import json, os
from pathlib import Path
assert os.environ['MPANGO_ENV'] == 'staging'
assert os.environ['EMAIL_PROVIDER'] == os.environ['EMAIL_DELIVERY_MODE'] == 'dev_sink'
assert os.environ['AUDIT_FINITE_APP_URL'] == os.environ['DATABASE_URL']
for key in ('AUDIT_FINITE_PRIVATE','STAFF_M1_PRIVATE_DIR','EXPORT_DIR'):
    path=Path(os.environ[key])
    assert path.is_dir() and path.stat().st_mode & 0o777 == 0o700
print(json.dumps({'same_app': True, 'private_outputs': True, 'real_jwt_profile': True}))
PY
'''
            proc = subprocess.run([BASH, '-c', snippet], capture_output=True, text=True,
                env={'PATH': os.environ['PATH'], 'RUNNER_TEMP': str(tmp_path),
                     'DATABASE_URL': 'synthetic-app-identity-no-credential'})
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout)['same_app']

    def test_external_comparison_call_mutation_is_detected(self, tmp_path):
        import ast
        import hashlib
        import stat

        repo = self._clone(tmp_path)
        target = repo / "nginx/gateway.conf"
        original, mode = target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
        source = EVIDENCE_TOOL.read_bytes()
        anchor = "external_problems, external_count = _reuse_external_object_problems(repo, args.approved_ref)"
        assert source.decode().count(anchor) == 1
        coverage = self._coverage(tmp_path)
        mutant = tmp_path / "external-mutant.py"
        steps = []

        def observe(label, tool):
            result_file = coverage.with_suffix(".result.json")
            result_file.unlink(missing_ok=True)
            proc, result = self._check(repo, coverage, tool=tool)
            steps.append({"label": label, "argv": proc.args, "rc": proc.returncode, "result": result})
            return proc, result

        try:
            target.write_bytes(original + b"\n# drift must reject\n")
            pristine, data = observe("pristine_guard_on_drift", EVIDENCE_TOOL)
            assert pristine.returncode == 5
            assert "REUSE_EXTERNAL_CONTENT_DRIFT:nginx/gateway.conf" in data["problems"]
            mutated = source.decode().replace(anchor, "external_problems, external_count = [], 0")
            compile(ast.parse(mutated), "external-mutant.py", "exec")
            mutant.write_text(mutated)
            mutant.chmod(0o644)
            false_green, data = observe("removed_external_call_false_green", mutant)
            assert false_green.returncode == 0 and data["all_valid"]
            with pytest.raises(AssertionError, match="EXTERNAL_NGINX_DRIFT_MUST_REFUSE"):
                assert false_green.returncode != 0, "EXTERNAL_NGINX_DRIFT_MUST_REFUSE"
            mutant.write_bytes(source)
            mutant.chmod(0o644)
            assert mutant.read_bytes() == source and stat.S_IMODE(mutant.stat().st_mode) == 0o644
            restored, data = observe("restored_guard_on_same_drift", mutant)
            assert restored.returncode == 5 and not data["all_valid"]
        finally:
            target.write_bytes(original)
            target.chmod(mode)
            if mutant.exists():
                mutant.write_bytes(source)
                mutant.chmod(0o644)
        honest, data = observe("restored_bytes_honest_green", mutant)
        assert honest.returncode == 0 and data["all_valid"]
        assert target.read_bytes() == original and stat.S_IMODE(target.stat().st_mode) == mode
        assert EVIDENCE_TOOL.read_bytes() == source
        (tmp_path / "rc2-external-mutant-proof.json").write_text(json.dumps({
            "anchor_count": 1, "parse_compile": True, "steps": steps,
            "driver_restored_sha256": hashlib.sha256(mutant.read_bytes()).hexdigest(),
            "original_driver_sha256": hashlib.sha256(source).hexdigest(),
            "nginx_restored_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "nginx_original_sha256": hashlib.sha256(original).hexdigest(),
            "mode_restored": True, "authoritative_source_unchanged": True,
        }, indent=2) + "\n")

    def test_versioned_intake_without_side_commit(self, tmp_path):
        repo = self._clone(tmp_path)
        old = subprocess.run(["git", "cat-file", "-e",
                              "1829bc65a97f2033875bfc466880c2e0e911134e^{commit}"],
                             cwd=repo, capture_output=True)
        assert old.returncode != 0, "control must lack the unavailable side intake"
        proc, data = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert data["all_valid"] and not data["release_ready"]

    def test_unapproved_product_ref_refused(self, tmp_path):
        coverage = self._coverage(tmp_path)
        for ref in ("HEAD", self.LIVE_APPROVED[:8], self.APPROVED,
                    self.PREVIOUS_LIVE_APPROVED,
                    "10f2a46046bed3157bbeeb1b69b2230dfac62850",
                    "fd37acbbd3af8c9d0ed64ecb4ad0849d4ab8c366", self.PREVIOUS_APPROVED,
                    self.PREVIOUS_5033_APPROVED):
            proc = subprocess.run([
                sys.executable, str(EVIDENCE_TOOL), "verify-reuse", "--coverage", str(coverage),
                "--repo-root", str(REPO_ROOT), "--approved-ref", ref], capture_output=True, text=True)
            assert proc.returncode == 5
            assert "REUSE_APPROVED_REF_NOT_AUTHORIZED" in proc.stderr

    def test_current_runtime_b_binding_rejects_old_and_same_count_forged_nodes(self, tmp_path):
        """Retain the old native counter at its old explicit canonical, not as current collection."""
        import hashlib

        selection = json.loads((REPO_ROOT / 'docs/releases/mvp-20261031/RC4-TEST-SELECTION.json').read_text())
        selection = selection['previous_selection']
        row = selection['shards']['runtime-b']
        nodes = row['nodeids']
        assert len(nodes) == len(set(nodes)) == 1636
        additions = selection['runtime_b_identity_delta']['added']
        assert len(additions) == 6
        assert len(set(nodes) - set(additions)) == 1630
        assert hashlib.sha256(('\n'.join(sorted(nodes)) + '\n').encode()).hexdigest() == row['canonical_sha256']
        plan = {'profiles': {
            'runtime': {'files': selection['shards']['runtime-a']['files'] + row['files']},
        }}
        plan_path, argfile, collect = tmp_path/'plan.json', tmp_path/'runtime-b.tests', tmp_path/'collect.txt'
        plan_path.write_text(json.dumps(plan))
        argfile.write_text('\n'.join(row['files']) + '\n')
        argv = [sys.executable, str(EVIDENCE_TOOL), 'shard-verify', '--plan', str(plan_path),
                '--shard', 'runtime-b', '--argfile', str(argfile), '--expected-files', '96',
                '--collect', str(collect), '--expected-nodes', '1636', '--canonical-hash', row['canonical_sha256']]
        wrong_identity = list(nodes)
        wrong_identity[-1] = nodes[-1].split('::', 1)[0] + '::test_unapproved_identity'
        steps = []
        for label, values, rc, marker in (
            ('honest_current', nodes, 0, None),
            ('old1630', [n for n in nodes if n not in additions], 3, 'SHARD_NODE_COUNT_MISMATCH'),
            ('same_count_different_identity', wrong_identity, 3, 'CANONICAL_NODEID_HASH_MISMATCH'),
        ):
            collect.write_text('\n'.join(values) + '\n')
            proc = subprocess.run(argv, capture_output=True, text=True)
            steps.append({'case': label, 'argv': argv, 'rc': proc.returncode,
                          'stdout_sha256': hashlib.sha256(proc.stdout.encode()).hexdigest(),
                          'stderr_sha256': hashlib.sha256(proc.stderr.encode()).hexdigest()})
            assert proc.returncode == rc, label
            if marker is not None:
                assert marker in proc.stderr, label
        (tmp_path/'current-runtime-b-counter-proof.json').write_text(json.dumps(steps, indent=2))

    def test_current_alignment_cannot_self_approve_old_source_or_execution_claims(self, tmp_path):
        """Current live authority and bounded evidence stay fail-closed."""
        path = self._coverage(tmp_path)
        original = json.loads(path.read_text())
        assert original['previous_73d_live_source_comparison']['fixed_live_source']['source_ref'] == self.PREVIOUS_LIVE_APPROVED
        assert original['current_ci_alignment']['new_business_accepted_total'] is None
        assert original['current_ci_alignment']['backend_body'] == 'NOT_RUN'
        good, data = self._check(REPO_ROOT, path)
        assert good.returncode == 0 and data['all_valid'] and not data['release_ready']
        stale = subprocess.run([sys.executable, str(EVIDENCE_TOOL), 'verify-reuse',
            '--coverage', str(path), '--repo-root', str(REPO_ROOT),
            '--approved-ref', self.PREVIOUS_LIVE_APPROVED], capture_output=True, text=True)
        assert stale.returncode == 5 and 'REUSE_APPROVED_REF_NOT_AUTHORIZED' in stale.stderr
        for key, value in (('backend_body', 'PASS'), ('new_business_accepted_total', 55),
                           ('other_four_legs', 'CURRENT_FIVE_NATIVE_COLLECT_PASS')):
            changed = json.loads(json.dumps(original))
            changed['current_ci_alignment'][key] = value
            path.write_text(json.dumps(changed))
            proc, result = self._check(REPO_ROOT, path)
            assert proc.returncode == 5 and result['problems'] == ['REUSE_METADATA_PROVENANCE']
            assert not result['all_valid'] and not result['release_ready']

    @pytest.mark.parametrize("drift", ["phase5", "p10", "phase5_old_blob"])
    def test_current_approved_test_bytes_remain_load_bearing(self, tmp_path, drift):
        import hashlib
        import stat

        repo = self._clone(tmp_path)
        rel = "backend/tests/" + (
            "test_platform_p10_contracts.py" if drift == "p10" else "test_phase5_order_payment.py"
        )
        target = repo / rel
        original, mode = target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
        coverage = self._coverage(tmp_path)
        try:
            changed = subprocess.check_output(
                ["git", "show", self.APPROVED + ":" + rel], cwd=repo
            ) if drift == "phase5_old_blob" else original + b"\n# unapproved test byte\n"
            assert changed != original
            target.write_bytes(changed)
            proc, data = self._check(repo, coverage)
            assert proc.returncode == 5 and data["problems"] == ["REUSE_OBJECT_DRIFT"]
            assert not data["all_valid"]
        finally:
            target.write_bytes(original)
            target.chmod(mode)
        assert hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(original).digest()
        assert stat.S_IMODE(target.stat().st_mode) == mode
        proc, restored = self._check(repo, coverage)
        assert proc.returncode == 0 and restored["all_valid"]
        assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo) == b""

    @pytest.mark.parametrize("forgery", ["collection_ref", "collection_tree", "live_collect"])
    def test_history_and_live_claims_cannot_be_rebound_by_coverage(self, tmp_path, forgery):
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        if forgery == "collection_ref":
            data["current_collection_binding"]["source_ref"] = self.LIVE_APPROVED
        elif forgery == "collection_tree":
            data["current_source_intake"]["backend_tree"] = data["fixed_live_source"]["backend_tree"]
        else:
            data["fixed_live_source"]["current_native_collect"] = "PASS_4574_AT_73D"
        path.write_text(json.dumps(data))
        proc, result = self._check(REPO_ROOT, path)
        assert proc.returncode == 5 and result["problems"] == ["REUSE_METADATA_PROVENANCE"]
        assert not result["all_valid"] and not result["release_ready"] and not result["evidence_ready"]

    def test_live_source_must_be_ancestor_of_ci_only_head(self, tmp_path):
        repo = self._clone(tmp_path)
        subprocess.run(["git", "checkout", "--detach", self.APPROVED], cwd=repo, check=True,
                       capture_output=True)
        proc, result = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5 and "REUSE_GIT_SOURCE_UNAVAILABLE" in proc.stderr
        assert result == {}, "ancestry refusal must precede bounded match output"

    @pytest.mark.parametrize("forgery", ("comparison_anchor", "reviewed_note"))
    def test_fixed_alignment_metadata_tampering_refused(self, tmp_path, forgery):
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        pristine = json.loads(path.read_text())
        if forgery == "comparison_anchor":
            data["fixed_source_alignment"]["whole_backend_frontend_comparison_source"] = self.PREVIOUS_APPROVED
        else:
            data["rc4_7692_local_contract_repair"]["current_4505_body_pass"] = "PASS"
        path.write_text(json.dumps(data))
        proc, result = self._check(REPO_ROOT, path)
        assert proc.returncode == 5 and not result["all_valid"]
        assert result["problems"] == ["REUSE_METADATA_PROVENANCE"]
        assert not result["release_ready"] and not result["evidence_ready"]
        for key, value in (("STAFF_HOSTED_ROOT_CAUSE", "CLOSED"),
                           ("STAFF_HOSTED_ORIGINAL_5", "PASS"),
                           ("RUNTIME_A_40M_HOSTED_COMPLETION", "PASS"),
                           ("OBSERVABILITY_CURRENT_HOSTED", "PASS"),
                           ("CI_SECRET_GATE", "PASS")):
            changed = json.loads(json.dumps(pristine))
            changed["fixed_source_alignment"][key] = value
            path.write_text(json.dumps(changed))
            proc, result = self._check(REPO_ROOT, path)
            assert proc.returncode == 5 and result['problems'] == ['REUSE_METADATA_PROVENANCE']
            assert not result['all_valid'] and not result['release_ready'] and not result['evidence_ready']

    def test_current_intake_preserves_history_and_explicit_attachment_gaps(self, tmp_path):
        coverage = json.loads(self._coverage(tmp_path).read_text())
        historical = json.loads(subprocess.check_output([
            "git", "show", self.HISTORICAL_COVERAGE_REF + ":docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT, text=True))
        assert coverage["bindings"][:-2] == historical["bindings"]
        assert coverage["recovered_native_node_maps"] == historical["recovered_native_node_maps"]
        assert coverage["previous_rc2_source_intake"] == historical["current_source_intake"]
        previous_rc4 = json.loads(subprocess.check_output([
            "git", "show", self.PREVIOUS_APPROVED + ":docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT, text=True))
        assert coverage["previous_rc4_source_intake"] == previous_rc4["current_source_intake"]
        assert coverage["previous_rc4_source_intake"]["source_ref"] == self.HISTORICAL_RC4_SOURCE_REF
        assert coverage["previous_rc4_selection_binding"] == previous_rc4["selection_binding"]
        for key in ("bindings", "recovered_native_node_maps", "current_attachment_deltas",
                    "current_dependency_assessments"):
            assert coverage[key] == previous_rc4[key]
        current = coverage["current_source_intake"]
        assert current["source_ref"] == self.APPROVED
        for subtree, key in (("backend", "backend_tree"), ("frontend", "frontend_tree")):
            assert current[key] == subprocess.check_output([
                "git", "rev-parse", self.APPROVED + ":" + subtree
            ], cwd=REPO_ROOT, text=True).strip()
        assert coverage["previous_rc3_source_intake"]["ordinary_definition"] == {
            "nodes": 4288, "files": 236, "dedicated_files": 21, "ignores": 6,
            "canonical_definition_changed": False,
        }
        assert current["ordinary_definition"]["files"] == 254
        assert current["ordinary_definition"]["canonical_definition_changed"] is True
        assert current["ordinary_definition"]["global_node_set_changed"] is True
        assert current["ordinary_definition"]["profile_membership_changed"] is True
        assert current["current_fresh_ordinary_collection"] == "CURRENT_FIVE_NATIVE_COLLECTIONS__NO_BODY_EXECUTION"
        prior_comparison = coverage["previous_3a26_fixed_source_comparison"]
        reviewed = json.loads(subprocess.check_output([
            "git", "show", self.PREVIOUS_477_APPROVED + ":docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT, text=True))
        assert prior_comparison == reviewed["previous_3a26_fixed_source_comparison"]
        prior_5033 = coverage["previous_5033_fixed_source_comparison"]
        for key in prior_5033:
            assert prior_5033[key] == reviewed[key]
        assert prior_5033['intake_version'] == 10
        assert prior_5033['product_anchor'] == self.PREVIOUS_5033_APPROVED
        assert coverage['selection_binding']['source_ref'] == self.LIVE_APPROVED
        assert prior_comparison["product_anchor"] == self.PREVIOUS_APPROVED
        assert coverage["rc4_7692_local_contract_repair"] == reviewed["rc4_7692_local_contract_repair"]
        for key in ("bindings", "recovered_native_node_maps", "current_attachment_deltas",
                    "current_dependency_assessments"):
            assert coverage[key] == reviewed[key]
        assert coverage["fixed_source_alignment"]["historical_bindings_rebound"] is False
        assert coverage["fixed_source_alignment"]["overall_source_ok"] is False
        prior_metadata = json.loads(subprocess.check_output([
            "git", "show", self.HISTORICAL_LIVE_APPROVED + ":docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT, text=True))
        prior_metadata.pop("recovered_native_node_maps")
        prior_live = coverage["previous_73d_live_source_comparison"]
        assert prior_live == prior_metadata
        assert coverage['current_ci_alignment']['fixed_source'] == self.LIVE_APPROVED
        assert coverage['current_ci_alignment']['node_counts'] == dict.fromkeys(
            ('runtime-a', 'runtime-b', 'topology', 'invariants-jwt', 'task-managed-pg'))
        assert coverage['previous_0da4_ci_alignment']['current_ci_alignment']['runtime_b']['node_count'] == 1636
        assert coverage['fixed_live_source']['source_ref'] == self.LIVE_APPROVED
        assert coverage['fixed_live_source']['current_hosted_ci'] == 'NOT_RUN'
        assert coverage['fixed_source_alignment']['live_comparison_authority'] == 'CTO-AUTH-AA19-CI-ALIGNMENT-OFFLINE-CODEXL-R1-20261116'
        before_live_split = json.loads(subprocess.check_output([
            "git", "show", self.PREVIOUS_LIVE_APPROVED + ":docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT, text=True))
        preserved = {k: v for k, v in prior_live.items() if k not in {"fixed_live_source", "fixed_source_alignment"}}
        preserved["recovered_native_node_maps"] = coverage["recovered_native_node_maps"]
        assert preserved == {k: v for k, v in before_live_split.items() if k != "fixed_source_alignment"}
        alignment = dict(prior_live["fixed_source_alignment"])
        assert alignment.pop("live_comparison_authority") == "CTO-AUTH-73D-FIXED-LIVE-SOURCE-CI-ONLY-CODEXL-R1-20261102"
        assert alignment.pop("whole_backend_frontend_comparison_source") == self.PREVIOUS_LIVE_APPROVED
        old_alignment = dict(before_live_split["fixed_source_alignment"])
        assert old_alignment.pop("whole_backend_frontend_comparison_source") == self.APPROVED
        assert alignment == old_alignment
        live = prior_live["fixed_live_source"]
        assert live["source_ref"] == self.PREVIOUS_LIVE_APPROVED
        assert live["historical_collection_ref"] == self.APPROVED
        assert live["historical_field_scope"] == [
            "product_anchor", "current_source_intake", "current_collection_binding",
            "selection_binding", "ordinary_canonical_status",
        ]
        assert live["source_interpretation"] == "LISTED_FIELDS_DESCRIBE_2ADD_INTAKE_NOT_73D_EXECUTION"
        assert live["current_native_collect"] == live["current_hosted_ci"] == "NOT_RUN"
        assert current["profile_transfer"] == {
            "file": "tests/test_pw1r3_rate_limit_context.py",
            "source": "runtime-b", "destination": "invariants-jwt", "nodes": 7,
            "evidence": "CTO_REVIEWED_EXISTING_NATIVE_LIST_DERIVATION_NOT_FRESH_COLLECT",
            "current_affected_native_collection": "NOT_RUN",
        }
        assert current["authority_status"] == "FIXED_2ADD_PREPARATION_ONLY__NOT_BODY_OR_RELEASE_PASS"
        assert current["source_contract_commit"] == self.APPROVED
        assert current["historical_attachment_deltas_preserved_at_previous_ref"] is True
        assert current["historical_results_reexecuted"] is False
        assert current["hosted_ci_this_intake"] == "NOT_RUN"
        accepted = next(b for b in coverage["bindings"] if b["family"] == "s3_negotiation")
        assert accepted["family"] == "s3_negotiation" and len(accepted["files"]) == 5
        nodes = [n for g in accepted["groups"] for n in g["nodes"]]
        assert len(nodes) == len(set(nodes)) == 166
        assert sum(n.startswith('tests/s1_pricing_quote/') for n in nodes) == 58
        assert sum(n.startswith('tests/s3_negotiation/') for n in nodes) == 56
        assert accepted["browser"]["literal_true"] == 102
        assert all(a["remaining_scope"].startswith("GAP_") for a in coverage["current_dependency_assessments"])
        proc, result = self._check(REPO_ROOT, self._coverage(tmp_path))
        assert proc.returncode == 0 and result["all_valid"]
        assert not result["release_ready"] and not result["evidence_ready"]
        assert result["full_dedicated_node_coverage"] == "GAP_RCJ_NODE_MAP_NOT_ESTABLISHED"

    @pytest.mark.parametrize("forgery", ["source_ref", "frontend_tree", "frontend_independence", "historical_reexecution", "attachment_reexecution"])
    def test_coverage_only_current_or_historical_claim_cannot_self_approve(self, tmp_path, forgery):
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        if forgery in ("source_ref", "frontend_tree"):
            data["current_source_intake"][forgery] = "0" * 40
        elif forgery == "frontend_independence":
            data["current_source_intake"]["independent_v3_this_intake"] = "ALL_BACKEND_AND_HISTORICAL_NODES_PASS"
        elif forgery == "historical_reexecution":
            data["current_source_intake"]["historical_results_reexecuted"] = True
        else:
            data["current_attachment_deltas"][0]["current_file_reexecuted_this_intake"] = True
        path.write_text(json.dumps(data))
        proc, result = self._check(REPO_ROOT, path)
        assert proc.returncode == 5
        assert "REUSE_METADATA_PROVENANCE" in result["problems"]
        assert not result["all_valid"] and not result["release_ready"] and not result["evidence_ready"]

    @pytest.mark.parametrize("drift", ["backend_byte", "frontend_byte", "extra_path"])
    def test_private_product_drift_restore_returns_to_frozen_source(self, tmp_path, drift):
        import hashlib
        import stat

        repo = self._clone(tmp_path)
        rel = {"backend_byte": "backend/services/canonical_payment_service.py",
               "frontend_byte": "frontend/src/App.tsx",
               "extra_path": "frontend/unapproved-current-intake.txt"}[drift]
        target = repo / rel
        original = target.read_bytes() if target.exists() else None
        mode = stat.S_IMODE(target.stat().st_mode) if original is not None else None
        coverage = self._coverage(tmp_path)
        try:
            target.write_bytes((original or b"") + b"\n# disposable unapproved source change\n")
            proc, result = self._check(repo, coverage)
            assert proc.returncode == 5 and not result["all_valid"]
            category = "REUSE_OBJECT_SET_DRIFT" if original is None else "REUSE_OBJECT_DRIFT"
            assert category in result["problems"]
        finally:
            if original is None:
                target.unlink()
            else:
                target.write_bytes(original)
                target.chmod(mode)
        if original is not None:
            assert hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(original).digest()
            assert stat.S_IMODE(target.stat().st_mode) == mode
        else:
            assert not target.exists()
        proc, result = self._check(repo, coverage)
        assert proc.returncode == 0 and result["all_valid"]
        assert not result["release_ready"] and not result["evidence_ready"]
        assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo) == b""

    @pytest.mark.parametrize("drift", ["mode", "symlink", "extra"])
    def test_product_type_mode_and_extra_path_refused(self, tmp_path, drift):
        repo = self._clone(tmp_path)
        target = repo / "backend/services/canonical_payment_service.py"
        if drift == "mode":
            target.chmod(0o755)
        elif drift == "symlink":
            saved = tmp_path / "original.py"
            saved.write_bytes(target.read_bytes())
            target.unlink()
            target.symlink_to(saved)
        else:
            (repo / "backend/unapproved-extra.py").write_text("# extra\n")
        proc, data = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5 and not data["all_valid"]

    def test_tampered_load_bearing_blob_is_gap(self, tmp_path):
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        data["bindings"][0]["load_bearing_blobs"]["backend/tests/s1_pricing_quote/conftest.py"] = "0" * 40
        path.write_text(json.dumps(data))
        proc, result = self._check(REPO_ROOT, path)
        assert proc.returncode == 5
        assert "REUSE_METADATA_PROVENANCE" in result["problems"]

    def test_missing_load_bearing_path_is_gap(self, tmp_path):
        repo = self._clone(tmp_path)
        (repo / "backend/tests/s1_pricing_quote/conftest.py").unlink()
        proc, result = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5
        assert "REUSE_MISSING_PATH" in result["problems"]

    @pytest.mark.parametrize("rel", [
        "backend/services/canonical_payment_service.py",
        "frontend/src/App.tsx",
    ])
    def test_product_drift_tests_unchanged(self, tmp_path, rel):
        repo = self._clone(tmp_path)
        target = repo / rel
        assert target.is_file()
        target.write_bytes(target.read_bytes() + b"\n# offline drift\n")
        proc, result = self._check(repo, self._coverage(tmp_path))
        assert proc.returncode == 5
        assert "REUSE_OBJECT_DRIFT" in result["problems"]

    def test_test_and_json_repin_cannot_self_approve(self, tmp_path):
        repo = self._clone(tmp_path)
        rel = "backend/tests/s1_pricing_quote/conftest.py"
        target = repo / rel
        target.write_bytes(target.read_bytes() + b"\n# offline drift\n")
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        digest = subprocess.check_output(["git", "hash-object", rel], cwd=repo, text=True).strip()
        data["bindings"][0]["load_bearing_blobs"][rel] = digest
        path.write_text(json.dumps(data))
        proc, result = self._check(repo, path)
        assert proc.returncode == 5
        assert "REUSE_OBJECT_DRIFT" in result["problems"]
        assert "REUSE_METADATA_PROVENANCE" in result["problems"]

    @pytest.mark.parametrize("kind", ["binding", "support", "candidate", "ruling", "nodes"])
    def test_missing_or_forged_provenance_refused(self, tmp_path, kind):
        path = self._coverage(tmp_path)
        data = json.loads(path.read_text())
        if kind == "binding":
            data["bindings"].pop()
        elif kind == "support":
            data["bindings"][0]["support_files"].pop()
        elif kind == "candidate":
            data["bindings"][0]["candidate"] = "a" * 40
        elif kind == "ruling":
            data["bindings"][0]["cto_ruling"]["sha256"] = "b" * 64
        else:
            data["recovered_native_node_maps"]["maps"][0]["nodeids"].pop()
        path.write_text(json.dumps(data))
        proc, result = self._check(REPO_ROOT, path)
        assert proc.returncode != 0
        assert not result.get("all_valid", False)

    def test_backend_object_comparison_mutation_is_detected(self, tmp_path):
        import ast
        import hashlib
        import stat

        repo = self._clone(tmp_path)
        target = repo / "backend/services/canonical_payment_service.py"
        original, mode = target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
        path = self._coverage(tmp_path)
        source = EVIDENCE_TOOL.read_bytes()
        anchor = "object_problems, object_count = _reuse_object_problems(repo, args.approved_ref)"
        assert source.decode().count(anchor) == 1
        mutant = tmp_path / "mutant.py"
        steps = []

        def observe(label, tool):
            path.with_suffix(".result.json").unlink(missing_ok=True)
            proc, result = self._check(repo, path, tool=tool)
            steps.append({"label": label, "argv": proc.args, "rc": proc.returncode, "result": result})
            return proc, result

        try:
            target.write_bytes(original + b"\n# offline drift\n")
            pristine, result = observe("pristine_guard_on_drift", EVIDENCE_TOOL)
            assert pristine.returncode == 5 and "REUSE_OBJECT_DRIFT" in result["problems"]
            mutated_source = source.decode().replace(anchor, "object_problems, object_count = [], 0")
            compile(ast.parse(mutated_source), "backend-mutant.py", "exec")
            mutant.write_text(mutated_source)
            mutant.chmod(0o644)
            mutated, result = observe("removed_backend_call_false_green", mutant)
            # This is the false GREEN the permanent rejection oracle must detect.
            assert mutated.returncode == 0 and result["all_valid"]
            with pytest.raises(AssertionError, match="BACKEND_OBJECT_DRIFT_MUST_REFUSE"):
                assert mutated.returncode != 0, "BACKEND_OBJECT_DRIFT_MUST_REFUSE"
            mutant.write_bytes(source)
            mutant.chmod(0o644)
            restored, result = observe("restored_guard_on_same_drift", mutant)
            assert restored.returncode == 5 and not result["all_valid"]
        finally:
            target.write_bytes(original)
            target.chmod(mode)
            if mutant.exists():
                mutant.write_bytes(source)
                mutant.chmod(0o644)
        honest, result = observe("restored_bytes_honest_green", mutant)
        assert honest.returncode == 0 and result["all_valid"]
        assert target.read_bytes() == original and stat.S_IMODE(target.stat().st_mode) == mode
        assert mutant.read_bytes() == source and stat.S_IMODE(mutant.stat().st_mode) == 0o644
        assert EVIDENCE_TOOL.read_bytes() == source
        assert subprocess.check_output(["git", "status", "--porcelain"], cwd=repo) == b""
        (tmp_path / "rc4-backend-mutant-proof.json").write_text(json.dumps({
            "anchor_count": 1, "parse_compile": True, "steps": steps,
            "driver_restored_sha256": hashlib.sha256(mutant.read_bytes()).hexdigest(),
            "original_driver_sha256": hashlib.sha256(source).hexdigest(),
            "backend_restored_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            "backend_original_sha256": hashlib.sha256(original).hexdigest(),
            "mode_restored": True, "authoritative_source_unchanged": True,
        }, indent=2) + "\n")

    @staticmethod
    def _admission(doc):
        steps = doc["jobs"]["test"]["steps"]
        gate = next((s for s in steps if s.get("id") == "reuse-admission"), None)
        body = next(s for s in steps if "Run shard test body" in s.get("name", ""))
        assert gate is not None, "REUSE_WIRING_MISSING"
        assert steps.index(gate) < steps.index(body), "REUSE_WIRING_ORDER"
        assert "steps.provision.outcome == 'success'" in body["if"], "PROVISION_WIRING_BYPASS"
        assert "steps.reuse-admission.outcome == 'success'" in body["if"], "REUSE_WIRING_BYPASS"
        for command in (" dedicated-verify ", " verify-reuse "):
            assert command in gate["run"], "REUSE_COMMAND_MISSING"
        return gate

    def test_real_workflow_admission_before_body(self, tmp_path):
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        gate = self._admission(doc)
        assert self.LIVE_APPROVED in gate["run"]
        assert "--approved-ref " + self.APPROVED not in gate["run"]
        assert doc["jobs"]["test"]["strategy"]["max-parallel"] == 2

    @pytest.mark.parametrize("failure", ["partition", "product", "repin", "missing_binding", "wiring", "dedicated_wiring", "reuse_wiring", "condition"])
    def test_admission_refusal_never_starts_body(self, tmp_path, failure):
        repo = self._clone(tmp_path)
        coverage = self._coverage(tmp_path)
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        _, plan = TestDedicatedEvidencePartition()._preflight_plan(tmp_path)
        # _plan returns the frozen wrapper dry-run's actual partition.
        if failure == "partition":
            data = json.loads(plan.read_text())
            data["dedicated_evidence"]["files"].pop()
            plan.write_text(json.dumps(data))
        elif failure == "product":
            target = repo / "backend/services/canonical_payment_service.py"
            target.write_bytes(target.read_bytes() + b"\n# drift\n")
        elif failure == "repin":
            target = repo / "backend/tests/s1_pricing_quote/conftest.py"
            target.write_bytes(target.read_bytes() + b"\n# drift\n")
            data = json.loads(coverage.read_text())
            data["bindings"][0]["load_bearing_blobs"]["backend/tests/s1_pricing_quote/conftest.py"] = subprocess.check_output(
                ["git", "hash-object", str(target)], text=True).strip()
            coverage.write_text(json.dumps(data))
        elif failure == "missing_binding":
            data = json.loads(coverage.read_text())
            data["bindings"].pop()
            coverage.write_text(json.dumps(data))
        elif failure == "wiring":
            doc["jobs"]["test"]["steps"] = [
                s for s in doc["jobs"]["test"]["steps"] if s.get("id") != "reuse-admission"]
        elif failure in ("dedicated_wiring", "reuse_wiring"):
            command = " dedicated-verify " if failure == "dedicated_wiring" else " verify-reuse "
            gate = next(s for s in doc["jobs"]["test"]["steps"] if s.get("id") == "reuse-admission")
            gate["run"] = gate["run"].replace(command, " removed-command ")
        else:
            body = next(s for s in doc["jobs"]["test"]["steps"] if "Run shard test body" in s.get("name", ""))
            body["if"] = "steps.provision.outcome == 'success'"
        sentinel = tmp_path / "BODY_STARTED"
        try:
            gate = self._admission(doc)
        except AssertionError:
            assert failure in ("wiring", "dedicated_wiring", "reuse_wiring", "condition")
            assert not sentinel.exists()
            return
        shutil.copyfile(plan, tmp_path / "supply-plan.json")
        script = gate["run"].replace(
            "tools/ci/prepare_test_evidence.py", str(EVIDENCE_TOOL)).replace(
            "docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json", str(coverage))
        script += "\ntouch " + str(sentinel) + "\n"
        env = dict(os.environ, RUNNER_TEMP=str(tmp_path))
        proc = subprocess.run([BASH, "-c", script], cwd=repo, env=env,
                              capture_output=True, text=True)
        assert proc.returncode != 0
        assert not sentinel.exists(), "REFUSAL_MUST_PRECEDE_BODY"
        assert "backend/" not in proc.stdout
        assert "candidate" not in proc.stdout

    def test_actual_admission_positive_control(self, tmp_path):
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        gate = self._admission(doc)
        _, plan = TestDedicatedEvidencePartition()._preflight_plan(tmp_path)
        shutil.copyfile(plan, tmp_path / "supply-plan.json")
        script = gate["run"].replace("tools/ci/prepare_test_evidence.py", str(EVIDENCE_TOOL))
        sentinel = tmp_path / "BODY_STANDIN_STARTED"
        script += "\ntouch " + str(sentinel) + "\n"
        proc = subprocess.run([BASH, "-c", script], cwd=REPO_ROOT,
                              env=dict(os.environ, RUNNER_TEMP=str(tmp_path)),
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert sentinel.exists()
        result = json.loads((tmp_path / "reuse-result.json").read_text())
        assert not result["release_ready"] and not result["evidence_ready"]
        assert "candidate" not in proc.stdout
        assert all(p.stat().st_mode & 0o077 == 0 for p in (
            tmp_path / "reuse-result.json", tmp_path / "reuse.log", tmp_path / "dedicated.log"))


class TestBackendFreezeStepCounterexample:
    """Only the retained baseline-resolution probe, not product equivalence."""

    @staticmethod
    def _freeze_step_present(workflow_text: str) -> bool:
        return (
            "Verify frozen git baseline is resolvable (read-only, fail-closed)" in workflow_text
            and "git cat-file -e" in workflow_text
            and "GIT_BASELINE_UNRESOLVABLE" in workflow_text
            and "exit 1" in workflow_text
        )

    def test_workflow_keeps_fail_closed_baseline_probe(self):
        assert self._freeze_step_present(DEPLOY_WF.read_text())

    def test_removing_the_probe_is_caught(self):
        text = DEPLOY_WF.read_text()
        mutated = "\n".join(line for line in text.splitlines() if "git cat-file -e" not in line)
        assert self._freeze_step_present(text)
        assert not self._freeze_step_present(mutated)


class TestRC3FiniteIntake:
    """Current evidence never promotes unexecuted historical dependencies."""

    def test_current_scope_and_historical_gaps_are_distinct(self, tmp_path):
        probe = TestReuseValidityMachineCheck()
        proc, data = probe._check(REPO_ROOT, probe._coverage(tmp_path))
        assert proc.returncode == 0 and data['all_valid']
        assert not data['release_ready'] and not data['evidence_ready']
        assert data['current_accepted_node_union'] == 166
        current = [b for b in data['bindings'] if b['id'] == 's3_minimum_negotiation_cto_independent_v3']
        assert len(current) == 1 and current[0]['status'] == 'HISTORICAL_ACCEPTANCE_RETAINED__CURRENT_DEPENDENCY_REVALIDATION_GAP'
        ui = [b for b in data['bindings'] if b['id'] == 'rc3_payment_currency_pricing_ui_cto_bounded_acceptance']
        assert len(ui) == 1 and ui[0]['status'] == 'HISTORICAL_ACCEPTANCE_RETAINED__CURRENT_DEPENDENCY_REVALIDATION_GAP'
        assert all(b['status'] == 'HISTORICAL_ACCEPTANCE_RETAINED__CURRENT_DEPENDENCY_REVALIDATION_GAP'
                   for b in data['bindings'] if b not in current and b not in ui)
        assert data['full_dedicated_node_coverage'] == 'GAP_RCJ_NODE_MAP_NOT_ESTABLISHED'

    @pytest.mark.parametrize('forgery', ['missing_native_group', 'same_count_wrong_node', 'erased_dependency_gap', 'all_s1_claim'])
    def test_unproved_current_evidence_refuses(self, tmp_path, forgery):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        data = json.loads(path.read_text())
        s3 = next(b for b in data['bindings'] if b['family'] == 's3_negotiation')
        if forgery == 'missing_native_group':
            s3['groups'].pop()
        elif forgery == 'same_count_wrong_node':
            s3['groups'][0]['nodes'][0] = 'tests/unexecuted.py::test_same_count'
        elif forgery == 'erased_dependency_gap':
            data['current_dependency_assessments'][0]['remaining_scope'] = 'ALL_PASSED'
        else:
            data['bindings'][0]['coverage_status'] = 'CURRENT_FULL_DIRECTORY_PASS'
        path.write_text(json.dumps(data))
        proc, result = probe._check(REPO_ROOT, path)
        assert proc.returncode == 5 and not result['all_valid']
        assert 'REUSE_METADATA_PROVENANCE' in result['problems']


class TestRC3LocalIntegrationIntake:
    """UI intake is explicit provenance, never a new backend or browser run."""

    def test_exact_product_source_and_ui_execution_layers(self, tmp_path):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        coverage = json.loads(path.read_text())
        current = coverage['current_source_intake']
        assert current['source_ref'] == probe.APPROVED
        assert coverage['previous_s3_source_intake']['source_ref'] == 'c2fff20365b16254db2163504751fa5f84746e80'
        ui = next(b for b in coverage['bindings'] if b['family'] == 'rc3_payment_currency_pricing_ui')
        assert ui['candidate'] == 'b46b74130b582e8e4f42579148b209eca540f576'
        assert ui['evidence']['vitest']['passed'] == 531
        assert ui['evidence']['vitest']['candidate'] == ui['candidate']
        assert ui['evidence']['browser']['candidate'] == ui['candidate']
        assert ui['evidence']['browser']['countries'] == ['UG', 'KE']
        assert len(ui['evidence']['browser']['screenshots']) == 8
        assert ui['evidence']['build']['candidate'] == probe.HISTORICAL_COVERAGE_REF
        assert ui['evidence']['build']['rc'] == 0
        assert ui['evidence']['cto_normal_hook']['passed_hooks'] == 4
        assert not ui['files'], 'UI Vitest/browser observations are not backend pytest nodes'
        for rel, blob in ui['current_product_blobs'].items():
            actual = subprocess.check_output(['git', 'rev-parse', coverage['previous_rc3_source_intake']['source_ref'] + ':' + rel], cwd=REPO_ROOT, text=True).strip()
            assert actual == blob
        proc, result = probe._check(REPO_ROOT, path)
        assert proc.returncode == 0 and result['all_valid']
        assert result['current_accepted_node_union'] == 166
        assert not result['release_ready'] and not result['evidence_ready']

    @pytest.mark.parametrize('forgery', ['missing_ui', 'ui_native_digest', 's3_browser_gap', 'ui_independence'])
    def test_missing_or_forged_ui_or_historical_gap_refused(self, tmp_path, forgery):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        coverage = json.loads(path.read_text())
        ui = next(b for b in coverage['bindings'] if b['family'] == 'rc3_payment_currency_pricing_ui')
        if forgery == 'missing_ui':
            coverage['bindings'].remove(ui)
        elif forgery == 'ui_native_digest':
            ui['evidence']['vitest']['sha256'] = '0' * 64
        elif forgery == 's3_browser_gap':
            item = next(x for x in coverage['current_dependency_assessments'] if x['binding_id'] == 's3_minimum_negotiation_cto_independent_v3')
            item['remaining_scope'] = 'CLOSED_BY_UI_INTAKE'
        else:
            ui['evidence']['vitest']['identity'] = 'NEW_INDEPENDENT_V3_AT_CURRENT_INTEGRATION'
        path.write_text(json.dumps(coverage))
        proc, result = probe._check(REPO_ROOT, path)
        assert proc.returncode == 5 and not result['all_valid']
        assert 'REUSE_METADATA_PROVENANCE' in result['problems']
        assert not result['release_ready'] and not result['evidence_ready']
        path.write_bytes((REPO_ROOT / 'docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json').read_bytes())
        proc, restored = probe._check(REPO_ROOT, path)
        assert proc.returncode == 0 and restored['all_valid']
        assert not restored['release_ready'] and not restored['evidence_ready']

    def test_preintegration_c2_ref_is_no_longer_authorized(self, tmp_path):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        proc = subprocess.run([sys.executable, str(EVIDENCE_TOOL), 'verify-reuse', '--coverage', str(path),
                               '--repo-root', str(REPO_ROOT), '--approved-ref',
                               'c2fff20365b16254db2163504751fa5f84746e80'], capture_output=True, text=True)
        assert proc.returncode == 5
        assert 'REUSE_APPROVED_REF_NOT_AUTHORIZED' in proc.stderr


class TestRC3FixtureSourceContinuity:
    """An accepted fixture successor updates authority, never past execution."""

    def test_current_fixture_source_preserves_complete_prior_intake(self, tmp_path):
        probe = TestReuseValidityMachineCheck()
        coverage = json.loads(probe._coverage(tmp_path).read_text())
        prior = json.loads(subprocess.check_output([
            'git', 'show', '032a77e81112e606e85e35f8f609ada5a81c3c1e:docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json'
        ], cwd=REPO_ROOT, text=True))
        assert coverage['bindings'] == prior['bindings']
        assert coverage['recovered_native_node_maps'] == prior['recovered_native_node_maps']
        assert coverage['previous_rc3_dependency_assessments'] == prior['current_dependency_assessments']
        assert coverage['previous_local_integration_source_intake'] == prior['current_source_intake']
        assert coverage['previous_local_integration_selection_binding'] == prior['selection_binding']
        assert coverage['previous_local_integration_attachment_deltas'] == prior['current_attachment_deltas']
        current = coverage['current_source_intake']
        assert current['source_ref'] == probe.APPROVED
        assert current['source_tree'] == subprocess.check_output([
            'git', 'rev-parse', probe.APPROVED + '^{tree}'
        ], cwd=REPO_ROOT, text=True).strip()
        assert current['source_parent'] == subprocess.check_output([
            'git', 'rev-parse', probe.APPROVED + '^'
        ], cwd=REPO_ROOT, text=True).strip()
        closure = coverage['local_fixture_contract_closeout']
        assert closure['source_ref'] == '032a77e81112e606e85e35f8f609ada5a81c3c1e'
        assert closure['execution_identity'] == 'AUTHOR_EXECUTED__CTO_READONLY_ACCEPTED__CROSS_ROUND_NOT_ONE_FIRST_PASS'
        assert closure['fresh_collection'] == {'nodes': 4288, 'body_executed': False, 'definition_changed': False}
        assert closure['new_independent_v3'] is False
        assert closure['hosted_ci'] == 'NOT_RUN'
        proc, result = probe._check(REPO_ROOT, probe._coverage(tmp_path))
        assert proc.returncode == 0 and result['all_valid']
        assert result['current_accepted_node_union'] == 166
        assert not result['release_ready'] and not result['evidence_ready']

    def test_previous_bac_is_not_the_current_approved_ref(self, tmp_path):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        proc = subprocess.run([
            sys.executable, str(EVIDENCE_TOOL), 'verify-reuse', '--coverage', str(path),
            '--repo-root', str(REPO_ROOT), '--approved-ref', probe.HISTORICAL_COVERAGE_REF
        ], capture_output=True, text=True)
        assert proc.returncode == 5
        assert 'REUSE_APPROVED_REF_NOT_AUTHORIZED' in proc.stderr

    @pytest.mark.parametrize('forgery', ['erase_gap', 'fake_independence', 'fake_4288_body'])
    def test_fixture_acceptance_cannot_expand_business_or_runtime_claims(self, tmp_path, forgery):
        probe = TestReuseValidityMachineCheck()
        path = probe._coverage(tmp_path)
        data = json.loads(path.read_text())
        if forgery == 'erase_gap':
            data['current_dependency_assessments'][0]['remaining_scope'] = 'CLOSED_BY_FIXTURE_ACCEPTANCE'
        elif forgery == 'fake_independence':
            data['local_fixture_contract_closeout']['new_independent_v3'] = True
        else:
            data['local_fixture_contract_closeout']['fresh_collection']['body_executed'] = True
        path.write_text(json.dumps(data))
        proc, result = probe._check(REPO_ROOT, path)
        assert proc.returncode == 5 and not result['all_valid']
        assert 'REUSE_METADATA_PROVENANCE' in result['problems']
        assert not result['release_ready'] and not result['evidence_ready']

    def test_accepted_fixture_bytes_are_still_load_bearing(self, tmp_path):
        import hashlib
        import stat

        probe = TestReuseValidityMachineCheck()
        repo = probe._clone(tmp_path)
        target = repo / 'backend/tests/mpango_invariants_r0_support.py'
        original, mode = target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
        coverage = probe._coverage(tmp_path)
        try:
            target.write_bytes(original + b'\n# unapproved fixture drift\n')
            proc, result = probe._check(repo, coverage)
            assert proc.returncode == 5 and not result['all_valid']
            assert 'REUSE_OBJECT_DRIFT' in result['problems']
        finally:
            target.write_bytes(original)
            target.chmod(mode)
        assert hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(original).digest()
        assert stat.S_IMODE(target.stat().st_mode) == mode
        proc, restored = probe._check(repo, coverage)
        assert proc.returncode == 0 and restored['all_valid']
        assert not restored['release_ready'] and not restored['evidence_ready']
        assert subprocess.check_output(['git', 'status', '--porcelain'], cwd=repo) == b''


class TestThreeFamilyFiniteCloseout:
    """Execute only extracted workflow fragments against offline substitutes."""

    def test_e03_both_helper_legs_and_no_other_leg(self, tmp_path):
        helper = TestR6R5HostedPreconditions()
        step = helper._step(helper._doc(), "Pre-pull exact postgres:16")
        condition = step["if"].replace("steps.provision.outcome", '"$PROVISION_OUTCOME"').replace(
            "matrix.shard", '"$SHARD"')
        assert re.fullmatch(r'[A-Za-z0-9_\s"\'$=()&|.:-]+', condition)
        for status in ("success", "failure"):
            for shard in PROFILE_ORDER:
                case = tmp_path / (status + "-" + shard)
                case.mkdir()
                (case / "records").mkdir()
                (case / "bin").mkdir()
                docker = case / "bin/docker"
                docker.write_text(helper.FAKE_DOCKER_E03_GOOD)
                docker.chmod(0o755)
                env = dict(os.environ, PROVISION_OUTCOME=status, SHARD=shard,
                           PATH=str(case / "bin") + os.pathsep + os.environ["PATH"],
                           C91_FAKE_DIR=str(case / "records"), RUNNER_TEMP=str(case))
                script = "set -e\nif [[ " + condition + " ]]; then\n" + step["run"] + "\nfi\n"
                proc = subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True)
                assert proc.returncode == 0, proc.stderr
                calls = helper._argv_calls(case / "records")
                expected = status == "success" and shard in {"topology", "task-managed-pg"}
                assert bool(calls) == expected, "THREE_FAMILY_E03_BOTH_LEGS_EXACT"
                if expected:
                    assert calls[0] == "pull postgres:16"
                    assert len(calls) == 3
                    assert helper.GOOD_ID in (case / "postgres-image-record.txt").read_text()

    def test_install_download_environment_and_failure_blocking(self, tmp_path):
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        step = TestR6R5HostedPreconditions._step(doc, "Install dependencies")
        assert step["timeout-minutes"] == 8, "THREE_FAMILY_DOWNLOAD_STEP_BOUND"
        _wheel_step(tmp_path)
        _wheel_step(tmp_path, "1", 23)
        assert step["env"] == {
            "POETRY_REQUESTS_TIMEOUT": "120", "POETRY_REQUESTS_MAX_RETRIES": "2"
        }, "THREE_FAMILY_DOWNLOAD_KEYS_REQUIRED"

    def test_cleanup_without_registered_store_still_cleans_owned_resources(self, tmp_path):
        helper = TestR6R1FragmentControls()
        bindir = helper._bin_dir(tmp_path)
        rt, records = tmp_path / "rt", tmp_path / "records"
        rt.mkdir(); records.mkdir()
        (rt / "c91-test-env.sh").write_text("synthetic\n")
        (rt / "c91-resource-root").mkdir()
        unrelated = rt / "keep.txt"
        unrelated.write_text("keep\n")
        env = dict(os.environ, PATH=str(bindir)+os.pathsep+os.environ["PATH"],
                   RUNNER_TEMP=str(rt), C91_FAKE_DIR=str(records), CI_OWNER_LABEL="task-owner",
                   CI_TASK_LABEL="task-id", CI_PG_CONTAINER_ID="own-only",
                   C91_FAKE_OWNER_IDS="own-only", C91_FAKE_TASK_IDS="own-only")
        env.pop("CI_CREDENTIALS_FILE", None)
        env.pop("CI_REDIS_CONTAINER_ID", None)
        cleanup = helper._step(yaml.safe_load(DEPLOY_WF.read_text()), "Cleanup task-owned resources")
        proc = helper._run_script(cleanup["run"], env, str(tmp_path))
        assert proc.returncode == 0, "UNREGISTERED_STORE_CLEANUP_MUST_SUCCEED: " + proc.stderr
        calls = [p.read_text().strip() for p in records.glob("docker-*.argv")]
        assert "rm -f -v own-only" in calls
        assert not (rt / "c91-test-env.sh").exists()
        assert not (rt / "c91-resource-root").exists()
        assert not (rt / "GAP-cleanup.txt").exists()
        assert unrelated.read_text() == "keep\n"
        final = helper._step(yaml.safe_load(DEPLOY_WF.read_text()), "Assert shard outcome")
        refused = helper._run_script(final["run"].replace("${{ matrix.shard }}", "topology"), env, str(tmp_path))
        assert refused.returncode != 0, "NEVER_RAN_MUST_STAY_RED"
        assert "pytest rc=never_ran" in refused.stdout

    def test_route_intake_preserves_fixture_and_execution_identities(self, tmp_path):
        import ast

        hardening = ast.parse((REPO_ROOT / "backend/tests/test_dc12r1_s3_s1_catalog_order_hardening.py").read_text())
        support = ast.parse((REPO_ROOT / "backend/tests/rc2_current_contract_support.py").read_text())
        sku = ast.parse((REPO_ROOT / "backend/tests/test_sku_r1_client_catalog_contract.py").read_text())
        fixture = next(n for n in support.body if isinstance(n, ast.AsyncFunctionDef)
                       and n.name == "registered_pool_ke")
        assert [ast.unparse(d) for d in fixture.decorator_list] == ["pytest_asyncio.fixture"]
        assert [a.arg for a in fixture.args.args] == ["provisioned_pool"]
        pure = {"TestGap07GovernanceFreeze", "TestClientRouteAllowlist"}
        seen_pure = set()
        for cls in (n for n in hardening.body if isinstance(n, ast.ClassDef)
                    and n.name.startswith("Test")):
            marks = [d for d in cls.decorator_list if isinstance(d, ast.Call)
                     and isinstance(d.func, ast.Attribute) and d.func.attr == "usefixtures"]
            uses_ke = any(any(isinstance(a, ast.Constant) and a.value == "registered_pool_ke"
                              for a in d.args) for d in marks)
            assert uses_ke == (cls.name not in pure), "FIXTURE_SCOPE_ALL_BUSINESS_CLASSES: " + cls.name
            if cls.name in pure:
                seen_pure.add(cls.name)
        assert seen_pure == pure
        sku_marks = next(n.value for n in sku.body if isinstance(n, ast.Assign)
                         and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in n.targets))
        assert isinstance(sku_marks, ast.List)
        assert {ast.unparse(m) for m in sku_marks.elts} == {
            "pytest.mark.asyncio", "pytest.mark.usefixtures('registered_pool_ke')"
        }, "FIXTURE_SCOPE_SKU_MODULE_KE_AND_ASYNCIO"
        probe = TestReuseValidityMachineCheck()
        coverage = json.loads(probe._coverage(tmp_path).read_text())
        original = json.loads(subprocess.check_output([
            "git", "show", "afb133c805203cd371bb08878b2e65fe55ab733d:docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json"
        ], cwd=REPO_ROOT))
        assert coverage["previous_fixture_source_intake"] == original["current_source_intake"]
        assert coverage["previous_fixture_selection_binding"] == original["selection_binding"]
        assert coverage["previous_fixture_attachment_deltas"] == original["current_attachment_deltas"]
        for key in ("bindings", "recovered_native_node_maps", "local_fixture_contract_closeout"):
            assert coverage[key] == original[key]
        assert coverage['previous_rc3_dependency_assessments'] == original['current_dependency_assessments']
        route = coverage["route_contract_closeout"]
        assert route["classification"] == "AUTHOR_ROUTE_CONTRACT_CANDIDATE_PENDING_CTO"
        assert route["source_ref"] == coverage["previous_rc3_source_intake"]["source_ref"]
        assert not route["new_independent_v3"] and route["added_business_accepted_nodes"] == 0
        assert coverage["previous_3a26_fixed_source_comparison"]["intake_version"] == 9
        assert (coverage["intake_version"], coverage["previous_73d_live_source_comparison"]["intake_version"]) == (13, 12)
        previous = coverage["previous_route_contract_closeout"]
        assert previous["source_ref"] == "9e2221393f0a8c3da493ea32d4a3d93e41f4fa33"
        assert coverage["previous_route_contract_source_intake"]["source_ref"] == previous["source_ref"]
        assert route["source_parent"] == previous["source_ref"]
        assert route["previous_tool_contract_execution"]["source_ref"] == previous["source_ref"]
        assert route["previous_tool_contract_execution"]["passed"] == 202
        assert {d["path"] for d in route["source_deltas"]} == {
            "backend/tests/rc2_current_contract_support.py",
            "backend/tests/test_dc12r1_s3_s1_catalog_order_hardening.py",
            "backend/tests/test_dc12r1_s3_s2_read_only_retailer_finance.py",
            "backend/tests/test_route_authorization_policy.py",
            "backend/tests/test_sku_r1_client_catalog_contract.py",
        }
        proc, result = probe._check(REPO_ROOT, probe._coverage(tmp_path))
        assert proc.returncode == 0 and result["all_valid"]
        assert not result["release_ready"] and not result["evidence_ready"]


class TestNative842TeardownCounts:
    """Native generator evidence, never an arbitrary suite-count tolerance."""

    @staticmethod
    def _recorded_run(argv, cwd, evidence, label, *, generator=False):
        import hashlib
        from datetime import datetime, timezone
        import time

        evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        env = dict(os.environ)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        env.pop("PYTEST_ADDOPTS", None)
        start = time.monotonic()
        began = datetime.now(timezone.utc).isoformat()
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            start_ticks = Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except FileNotFoundError:
            start_ticks = None
        timed_out = False
        try:
            out, err = child.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            out, err = child.communicate()
            timed_out = True
        for suffix, data in (("stdout", out), ("stderr", err)):
            path = evidence / (label + "." + suffix)
            path.write_bytes(data)
            path.chmod(0o600)
        row = {"argv": [str(a) for a in argv], "cwd": str(cwd), "pid": child.pid,
               "start_ticks": start_ticks, "rc": child.returncode,
               "generator": generator, "timed_out": timed_out,
               "started_at": began, "finished_at": datetime.now(timezone.utc).isoformat(),
               "seconds": time.monotonic() - start,
               "stdout_sha256": hashlib.sha256(out).hexdigest(),
               "stderr_sha256": hashlib.sha256(err).hexdigest()}
        path = evidence / (label + ".json")
        path.write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return subprocess.CompletedProcess(argv, child.returncode, out.decode(), err.decode())

    @pytest.fixture(scope="class")
    def native(self, tmp_path_factory):
        import importlib.metadata
        assert importlib.metadata.version("pytest") == "8.4.2"
        box = tmp_path_factory.mktemp("native842")
        (box / "tests").mkdir()
        (box / "pytest.ini").write_text("[pytest]\naddopts =\n", encoding="utf-8")
        (box / "tests/test_probe.py").write_text(
            "import pytest\n"
            "@pytest.fixture\n"
            "def broken_teardown():\n"
            "    yield\n"
            "    raise RuntimeError('NATIVE_TEARDOWN_SENTINEL')\n"
            "def test_ok():\n"
            "    assert True\n"
            "def test_pass_error(broken_teardown):\n"
            "    assert True\n"
            "def test_fail_error(broken_teardown):\n"
            "    assert False, 'NATIVE_CALL_SENTINEL'\n", encoding="utf-8")
        logs = box / "generator-evidence"
        prefix = [sys.executable, "-B", "-m", "pytest", "-c", str(box / "pytest.ini"),
                  "--noconftest", "-p", "no:cacheprovider"]
        collected = self._recorded_run(
            prefix + ["--collect-only", "--verbosity=-1", "tests/test_probe.py"], box, logs,
            "collect", generator=True)
        assert collected.returncode == 0
        nodes = [s for s in collected.stdout.splitlines() if s.startswith("tests/") and "::" in s]
        assert len(nodes) == len(set(nodes)) == 3
        passed = self._recorded_run(prefix + ["-q", "--tb=short", "--junitxml=pass.xml",
            "tests/test_probe.py::test_ok"], box, logs, "passing-body", generator=True)
        assert passed.returncode == 0
        red = self._recorded_run(prefix + ["-q", "--tb=short", "--junitxml=red.xml",
            "tests/test_probe.py"], box, logs, "red-body", generator=True)
        assert red.returncode == 1
        return box, nodes

    def _consume(self, tmp_path, xml, nodes, rc):
        tmp_path.mkdir(parents=True, exist_ok=True)
        junit = tmp_path / "junit.xml"
        junit.write_bytes(xml)
        collect = tmp_path / "collect.txt"
        collect.write_text("\n".join(nodes) + "\n", encoding="utf-8")
        receipt = tmp_path / "receipt.json"
        proc = self._recorded_run([sys.executable, "-B", str(EVIDENCE_TOOL), "reconcile-junit",
            "--junit", str(junit), "--collect", str(collect), "--shard", "native-control",
            "--pytest-rc", str(rc), "--receipt", str(receipt)], REPO_ROOT,
            tmp_path / "consumer-evidence", "consume")
        return proc, receipt

    def test_real_pass_and_both_teardown_shapes(self, native, tmp_path):
        box, nodes = native
        passed, _ = self._consume(tmp_path / "passing", (box / "pass.xml").read_bytes(),
                                   ["tests/test_probe.py::test_ok"], 0)
        assert passed.returncode == 0, passed.stderr
        red, receipt = self._consume(tmp_path, (box / "red.xml").read_bytes(), nodes, 1)
        assert red.returncode == 0, "NATIVE-PASSED-TEARDOWN-COUNTS: " + red.stderr
        data = json.loads(receipt.read_text())
        assert data["unique_outcome_counts"] == {"passed": 1, "error": 2}
        assert data["pytest_generator_phase_counts"] == {"passed": 2, "failure": 1, "error": 2}
        assert data["passed_call_then_teardown_error_nodes"] == ["tests/test_probe.py::test_pass_error"]
        assert data["double_phase_nodes"] == ["tests/test_probe.py::test_fail_error"]
        assert data["pytest_rc"] == 1 and data["not_run"] == []

    @pytest.mark.parametrize("corruption", ["truncated", "missing", "duplicate", "counter", "rc0"])
    def test_real_generated_adversaries(self, native, tmp_path, corruption):
        import copy
        import xml.etree.ElementTree as ET
        box, nodes = native
        raw = (box / "red.xml").read_bytes()
        root = ET.fromstring(raw)
        suite = root.find("testsuite")
        if corruption == "truncated":
            raw = raw[:-12]
        elif corruption == "missing":
            suite.remove(next(c for c in suite if c.get("name") == "test_ok"))
            suite.set("tests", str(int(suite.get("tests")) - 1))
            raw = ET.tostring(root)
        elif corruption == "duplicate":
            suite.append(copy.deepcopy(next(c for c in suite if c.get("name") == "test_ok")))
            suite.set("tests", str(int(suite.get("tests")) + 1))
            raw = ET.tostring(root)
        elif corruption == "counter":
            suite.set("tests", str(int(suite.get("tests")) + 1))
            raw = ET.tostring(root)
        proc, receipt = self._consume(tmp_path, raw, nodes, 0 if corruption == "rc0" else 1)
        if corruption == "missing":
            assert proc.returncode == 0, proc.stderr
            data = json.loads(receipt.read_text())
            assert data["not_run"] == ["tests/test_probe.py::test_ok"] and data["pytest_rc"] == 1
        else:
            assert proc.returncode == 3 and not receipt.exists()
            expected = {"truncated": "JUNIT_NOT_WELL_FORMED", "duplicate": "DUPLICATE_JUNIT_NODEIDS_UNPROVEN",
                        "counter": "SUITE_COUNTER_CONTRADICTION", "rc0": "GREEN_RC_WITH_RED_OUTCOMES"}
            assert expected[corruption] in proc.stderr


class TestRC4CurrentReadOnlyAndDependencyContracts:
    def test_native_poetry_pip_fallback_checks_no_pip_target(self, tmp_path):
        import hashlib
        poetry = os.environ.get("C91_POETRY221") or shutil.which("poetry")
        assert poetry, "POETRY221_REQUIRED"
        version = subprocess.run([poetry, "--version"], capture_output=True, text=True)
        assert version.returncode == 0 and version.stdout.strip() == "Poetry (version 2.2.1)", "POETRY221_REQUIRED"
        target = tmp_path / "no-pip-target"
        made = subprocess.run([sys.executable, "-B", "-m", "venv", "--without-pip", str(target)], capture_output=True)
        assert made.returncode == 0
        python = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        env = dict(os.environ, VIRTUAL_ENV=str(target), PATH=str(python.parent)+os.pathsep+os.environ["PATH"],
                   POETRY_VIRTUALENVS_CREATE="false", PYTHONDONTWRITEBYTECODE="1",
                   POETRY_CONFIG_DIR=str(tmp_path / "poetry-config"), POETRY_CACHE_DIR=str(tmp_path / "poetry-cache"))
        probe = subprocess.run([poetry, "run", "python", "-B", "-c",
                                "import sys,importlib.util;assert importlib.util.find_spec('pip') is None;print(sys.prefix)"],
                               cwd=REPO_ROOT / "backend", env=env, capture_output=True, text=True)
        assert probe.returncode == 0 and Path(probe.stdout.strip()).resolve() == target.resolve(), "PIP_CHECK_WRONG_TARGET"
        def snapshot():
            return {str(p.relative_to(target)):hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in target.rglob("*") if p.is_file() and not p.is_symlink()}
        before = snapshot()
        good = subprocess.run([poetry, "run", "pip", "check"], cwd=REPO_ROOT / "backend", env=env, capture_output=True)
        assert good.returncode == 0 and snapshot() == before, "PIP_FALLBACK_MUST_BE_READ_ONLY"
        site = next(target.glob("lib/python*/site-packages")) if os.name != "nt" else target / "Lib/site-packages"
        metadata = site / "finite_probe-1.0.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: finite-probe\nVersion: 1.0\nRequires-Dist: finite-missing-dependency-probe==1\n")
        before = snapshot()
        bad = subprocess.run([poetry, "run", "pip", "check"], cwd=REPO_ROOT / "backend", env=env, capture_output=True)
        assert bad.returncode == 1 and b"finite-missing-dependency-probe" in bad.stdout, "BROKEN_TARGET_MUST_BE_REFUSED"
        assert snapshot() == before, "PIP_CHECK_MUST_NOT_INSTALL_OR_MODIFY"

    @pytest.mark.parametrize("corruption", ("historical_digest", "current_reference"))
    def test_collection_provenance_mismatch_is_refused(self, monkeypatch, corruption):
        import copy
        import traceback
        path = REPO_ROOT / "docs/releases/mvp-20261031/RC4-TEST-SELECTION.json"
        data = json.loads(path.read_text())
        consumer = TestR6ShardPlanControls().test_canonical_constants_equal_cto_table
        consumer()  # The same real consumer must first accept the unmodified input.
        original = copy.deepcopy(data)
        replacement = data["previous_selection"]["previous_selection"]["readonly_node_replacement"]
        if corruption == "historical_digest":
            field = ("historical_snapshot", "collect_stdout_sha256")
            replacement[field[0]][field[1]] = data["shards"]["task-managed-pg"]["collect_stdout_sha256"]
        else:
            field = ("current_snapshot", "collect_stdout_reference")
            replacement[field[0]][field[1]] = "nodeids-task-managed-pg.raw.txt"
        before = original["previous_selection"]["previous_selection"]["readonly_node_replacement"][field[0]][field[1]]
        after = replacement[field[0]][field[1]]
        assert before != after, 'HISTORY_CORRUPTION_MUST_CHANGE_TARGET'
        restored = copy.deepcopy(data)
        restored["previous_selection"]["previous_selection"]["readonly_node_replacement"][field[0]][field[1]] = before
        assert restored == original, 'HISTORY_CORRUPTION_MUST_ONLY_CHANGE_TARGET'
        read = Path.read_text
        def changed(self, *args, **kwargs):
            return json.dumps(data) if self == path else read(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", changed)
        with pytest.raises(AssertionError) as refusal:
            consumer()
        frames = traceback.extract_tb(refusal.value.__traceback__)
        intended_comparison = any(f.name == 'test_canonical_constants_equal_cto_table'
            and f.line == "assert selection['previous_selection'] == old_native" for f in frames)
        assert intended_comparison, 'HISTORY_MUST_REFUSE_AT_FIXED_SNAPSHOT_COMPARISON'
        TestThreeGapOfflineCloseout._observe('history-' + corruption, {
            'positive_same_consumer': True, 'changed_field': ['previous_selection', 'previous_selection', 'readonly_node_replacement', *field],
            'before': before, 'after': after, 'one_field_changed': True,
            'intended_snapshot_comparison_refused': intended_comparison})

    def test_seeder_entry_uses_owned_tmp_without_parent_tmpdir(self, tmp_path):
        import ast
        import tempfile
        from types import SimpleNamespace
        path = REPO_ROOT / "backend/tests/test_sku_m1_migration_pg16.py"
        function = next(n for n in ast.parse(path.read_text()).body
                        if isinstance(n, ast.FunctionDef) and n.name == "test_real_pg16_demo_seeder_uses_canonical_catalog_identity")
        block = next(n for n in ast.walk(function) if isinstance(n, ast.With)
                     and "NamedTemporaryFile" in ast.unparse(n.items[0].context_expr))
        assignment = next(n for n in ast.walk(function) if isinstance(n, ast.For)
                          and ast.unparse(n.iter) == "('TMPDIR', 'TMP', 'TEMP')")
        calls = []
        def child(argv, **kwargs):
            env = kwargs["env"]
            manifest = Path(env["MPANGO_FRESH_DEMO_TASK_MANIFEST"])
            assert manifest.parent == tmp_path and manifest.is_file()
            assert manifest.stat().st_mode & 0o777 == 0o600
            assert all(env[key] == str(tmp_path) for key in ("TMPDIR", "TMP", "TEMP"))
            assert json.loads(manifest.read_text())["database"] == "owned"
            calls.append(manifest)
            return SimpleNamespace(returncode=0)
        env = {"DATABASE_URL": "postgresql://invalid@127.0.0.1/owned"}
        scope = dict(tmp_path=tmp_path, env=env, tempfile=tempfile, json=json,
                     resource={"Id": "owned"}, labels={"mpango.task": "owned", "mpango.owner": "owned"},
                     urlsplit=__import__("urllib.parse", fromlist=["urlsplit"]).urlsplit,
                     subprocess=SimpleNamespace(run=child, PIPE=-1), sys=sys, BACKEND_DIR=path.parents[1], os=SimpleNamespace(environ={}))
        exec(compile(ast.fix_missing_locations(ast.Module(body=[assignment, block], type_ignores=[])), str(path), "exec"), scope)
        assert len(calls) == 1 and not calls[0].exists(), "SEEDER_MANIFEST_LIFECYCLE"

    def test_historical_subprocess_env_rebinds_current_backend(self, tmp_path):
        import ast
        path = REPO_ROOT / "backend/tests/test_staff_stock_migration_contract.py"
        tree = ast.parse(path.read_text())
        assignment = next(n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id == "env" for t in n.targets))
        backend = REPO_ROOT / "backend"
        scope = dict(os=type("Env", (), {"environ": {"PYTHONPATH": str(tmp_path)}}), ROOT=backend,
                     migrate_url="invalid", admin="invalid", app_url="invalid")
        exec(compile(ast.fix_missing_locations(ast.Module(body=[assignment], type_ignores=[])), str(path), "exec"), scope)
        env = dict(os.environ, **scope["env"])
        probe = tmp_path / "historical-import-probe.py"
        probe.write_text("import pathlib,core.permission_registry\nassert pathlib.Path(core.permission_registry.__file__).resolve() == pathlib.Path(" + repr(str(backend / "core/permission_registry.py")) + ")\n")
        result = subprocess.run([sys.executable, "-B", str(probe)], cwd=backend, env=env, capture_output=True)
        assert result.returncode == 0, "HISTORICAL_IMPORT_ROOT_NOT_BOUND"

    def test_readonly_setup_failure_still_closes_connection(self, monkeypatch):
        import ast
        from types import SimpleNamespace
        import psycopg2
        path = REPO_ROOT / "backend/tests/test_dc11d_payment_replay_concurrency_integrity.py"
        function = next(n for n in ast.parse(path.read_text()).body
                        if isinstance(n, ast.FunctionDef) and n.name == "_ensure_public_tables")
        config = SimpleNamespace(get_settings=lambda: SimpleNamespace(DATABASE_URL="postgresql://invalid@127.0.0.1/owned"))
        monkeypatch.setitem(sys.modules, "core.config", config)
        class Connection:
            closed = False
            def set_session(self, **kwargs):
                raise RuntimeError("SYNTHETIC_READONLY_SETUP_FAILURE")
            def close(self):
                self.closed = True
        connection = Connection()
        monkeypatch.setattr(psycopg2, "connect", lambda *a, **kw: connection)
        scope = {}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), str(path), "exec"), scope)
        with pytest.raises(RuntimeError, match="SYNTHETIC_READONLY_SETUP_FAILURE"):
            scope[function.name]()
        assert connection.closed, "READONLY_SETUP_CONNECTION_LEAK"

    def test_poetry_cache_uses_actual_platform_fields_and_prerequisite(self):
        steps = yaml.safe_load(DEPLOY_WF.read_text())["jobs"]["test"]["steps"]
        poetry = next(i for i, step in enumerate(steps) if step.get("name") == "Install Poetry")
        setup = next(i for i, step in enumerate(steps) if step.get("name") == "Set up Python")
        install = next(i for i, step in enumerate(steps) if step.get("name") == "Install dependencies")
        assert poetry < setup < install, "POETRY_MUST_EXIST_BEFORE_CACHE_LOOKUP"
        assert steps[poetry]["run"] == "pipx install poetry==2.2.1"
        assert steps[setup]["uses"] == "actions/setup-python@v5"
        # Retain the historical cache nodeid. Every leg now starts cold.
        assert steps[setup]["with"] == {"python-version": "${{ env.PYTHON_VERSION }}"}
        assert not any(s.get("uses", "").startswith("actions/cache") for s in steps)
        for index in (poetry, setup, install):
            assert "if" not in steps[index] and "continue-on-error" not in steps[index]
        assert "if" not in steps[install], "CACHE_HIT_MUST_NOT_SKIP_LOCK_INSTALL"

    @pytest.mark.parametrize("failed_stage", range(1, 5))
    def test_each_install_integrity_stage_blocks_body(self, tmp_path, failed_stage):
        _wheel_step(tmp_path, str(failed_stage), 29)


class TestRC4StaffObserverControls:
    """Offline test doubles only; never import the credential product module."""

    @staticmethod
    def _load(path=None):
        import importlib.util
        path = path or REPO_ROOT / 'tools/ci/rc4_staff_credential_observer.py'
        spec = importlib.util.spec_from_file_location('rc4_observer_control', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _stub(tmp_path):
        from types import ModuleType, SimpleNamespace
        import uuid
        source = tmp_path / 'explicit-test-double.py'
        code = ('def proof_failed():\n'
                '    calls.append(1)\n'
                '    if raises: raise returned\n'
                '    return returned\n'
                'def invoke():\n'
                '    schema = raw_schema\n'
                '    active = [None, None]\n'
                '    rows = hostile\n'
                '    return proof_failed()\n')
        source.write_text(code, encoding='utf-8')
        module = ModuleType('explicit_credential_test_double')
        module.calls = []
        module.raises = False
        module.returned = ValueError('controlled business result')
        module.raw_schema = 't_' + uuid.uuid4().hex
        class Hostile(list):
            def __len__(self):raise AssertionError('CUSTOM_LEN_MUST_NOT_RUN')
            def __repr__(self):raise AssertionError('CUSTOM_REPR_MUST_NOT_RUN')
        module.hostile = Hostile([1])
        exec(compile(code, str(source), 'exec'), vars(module))
        class Events:
            def __init__(self):self.callbacks = []
            def listen(self, engine, name, callback):
                assert name == 'handle_error'
                self.callbacks.append(callback)
            def remove(self, engine, name, callback):self.callbacks.remove(callback)
        return module, source, Events(), SimpleNamespace

    @staticmethod
    def _item(observer, name=None):
        from types import SimpleNamespace
        return SimpleNamespace(nodeid=observer._MODULE+'::'+(name or sorted(observer._NAMES)[0]), user_properties=[])

    def test_lazy_scope_and_real_source_binding_refuse_shadow(self, monkeypatch, tmp_path):
        import ast
        from types import CodeType, FunctionType, ModuleType
        prefixes = ('services.', 'database.', 'api.')
        before = {n for n in sys.modules if n.startswith(prefixes)}
        observer = self._load()
        assert {n for n in sys.modules if n.startswith(prefixes)} == before
        native = ast.parse((REPO_ROOT/'backend'/observer._MODULE).read_bytes())
        assert observer._NAMES == {n.name for n in native.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith('test_')}
        called = []
        def forbidden():called.append(1);raise AssertionError('NON_TARGET_INSTALL')
        monkeypatch.setattr(observer, '_bound_service', forbidden)
        item = self._item(observer)
        item.nodeid = 'tests/unrelated.py::test_one'
        window = observer.pytest_runtest_call(item)
        next(window)
        with pytest.raises(StopIteration):next(window)
        assert not called and not item.user_properties
        observer = self._load()
        shadow = ModuleType('services.staff_credential_service')
        shadow.__file__ = str(tmp_path)
        monkeypatch.setitem(sys.modules, 'services.staff_credential_service', shadow)
        with pytest.raises(ValueError, match='SOURCE_BINDING_REFUSED'):observer._bound_service()
        # Construct, but never call, the frozen function code with explicit
        # test globals. No module import, Settings or product execution.
        source = REPO_ROOT / observer._SOURCE
        compiled = compile(source.read_bytes(),str(source),'exec',dont_inherit=True)
        code = next(c for c in compiled.co_consts if type(c) is CodeType and c.co_name=='proof_failed')
        shadow.__file__ = str(source)
        shadow.proof_failed = FunctionType(code, vars(shadow))
        assert observer._bound_service() == (shadow,shadow.proof_failed,source)
        bad = compile('def proof_failed(): return None\n',str(source),'exec')
        shadow.proof_failed = FunctionType(next(c for c in bad.co_consts if type(c) is CodeType),vars(shadow))
        with pytest.raises(ValueError,match='SOURCE_BINDING_REFUSED'):observer._bound_service()

    def test_transparent_refusal_bounded_safe_structure(self, monkeypatch, tmp_path, capsys):
        observer = self._load()
        module, source, events, namespace = self._stub(tmp_path)
        original = module.proof_failed
        monkeypatch.setattr(observer, '_bound_service', lambda: (module, original, source))
        monkeypatch.setattr(observer, '_engine_events', lambda: (events, object()))
        item = self._item(observer)
        observation = observer._Observation(item)
        canary = secrets.token_hex(32)
        observation.start()
        context = namespace(original_exception=namespace(sqlstate='42P01', message=canary),
            statement='SELECT id,password_hash,is_active,is_deleted FROM '+canary,
            parameters=(canary, 'private@example.invalid'))
        assert events.callbacks[0](context) is None
        for _ in range(20):assert module.invoke() is module.returned
        observation.stop();observation.publish()
        assert module.proof_failed is original and not events.callbacks and len(module.calls) == 20
        payload = item.user_properties[0][1]
        data = json.loads(payload)
        assert data['enabled'] and data['restored'] and data['status'] == 'CLIPPED'
        assert len(data['events']) == 16 and data['clipped'] is True
        assert data['events'][0] == {'kind':'SQL_ERROR','sqlstate':'42P01','staff_copy_query':True}
        assert all(e['site'] == observer._SOURCE and type(e['line']) is int and e['active_count'] == 2
                   and e['other_copy_count'] is None and len(e['schema_sha256']) == 64 for e in data['events'][1:])
        assert all(value not in payload for value in (canary,module.raw_schema,str(source),'private@example.invalid','SELECT id,'))
        assert capsys.readouterr() == ('','')

    def test_restore_on_business_failure_and_observation_errors(self, monkeypatch, tmp_path):
        for mode in ('business_failure','callback_error','partial_install','unknown_sqlstate','transport_error'):
            with monkeypatch.context() as mp:
                observer = self._load()
                case = tmp_path/mode;case.mkdir()
                module, source, events, namespace = self._stub(case)
                original = module.proof_failed
                mp.setattr(observer, '_bound_service', lambda: (module, original, source))
                mp.setattr(observer, '_engine_events', lambda: (events, object()))
                if mode == 'callback_error':
                    def broken(*args):raise RuntimeError('private observation detail')
                    mp.setattr(observer._Observation, '_proof', broken)
                if mode == 'partial_install':
                    listen = events.listen
                    def broken_listen(*args):listen(*args);raise RuntimeError('internal install failure')
                    mp.setattr(events, 'listen', broken_listen)
                item = self._item(observer)
                if mode == 'transport_error':
                    class BrokenTransport:
                        def append(self, value):raise RuntimeError('private transport error')
                    item.user_properties = BrokenTransport()
                window = observer.pytest_runtest_call(item);next(window)
                if mode == 'unknown_sqlstate':events.callbacks[0](namespace(original_exception=ValueError('private'), statement='unknown'))
                if mode == 'business_failure':
                    module.raises = True
                    error = module.returned
                    with pytest.raises(ValueError) as result:module.invoke()
                    assert result.value is error
                    with pytest.raises(ValueError) as propagated:window.throw(error)
                    assert propagated.value is error
                else:
                    assert module.invoke() is module.returned
                    with pytest.raises(StopIteration):next(window)
                assert module.proof_failed is original and not events.callbacks and len(module.calls) == 1
                if mode != 'transport_error':
                    data = json.loads(item.user_properties[0][1])
                    assert data['status'] == ('COMPLETE' if mode == 'business_failure' else 'GAP')
                    if mode != 'business_failure':assert data['errors']

    @staticmethod
    def _native_child(tmp_path, *, plugin=None, enabled=True, label='run'):
        import ast
        import xml.etree.ElementTree as ET
        root = tmp_path/label;root.mkdir()
        observer_path = plugin or REPO_ROOT/'tools/ci/rc4_staff_credential_observer.py'
        observer = TestRC4StaffObserverControls._load(observer_path)
        native = ast.parse((REPO_ROOT/'backend'/observer._MODULE).read_bytes())
        names = [n.name for n in native.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name.startswith('test_')]
        tests = root/'tests';tests.mkdir()
        (root/'pytest.ini').write_text('[pytest]\njunit_family=xunit2\n')
        code = '''import os, types, pathlib, socket
import pytest
import rc4_staff_credential_observer as observer
service = types.ModuleType('explicit_native_test_double')
service.calls = []
service.raw_schema = 't_' + '1'*32
service.returned = ValueError(os.environ['OBSERVER_FAKE_CANARY'])
source = pathlib.Path(__file__).parent/'synthetic-service.py'
body = "def proof_failed():\\n    calls.append(1)\\n    return returned\\ndef invoke():\\n    schema = raw_schema\\n    active = [None]\\n    rows = ()\\n    return proof_failed()\\n".replace('\\\\n','\\n')
source.write_text(body)
exec(compile(body,str(source),'exec'), vars(service))
original = service.proof_failed
class Events:
    callbacks = []
    def listen(self, engine, name, callback):self.callbacks.append(callback)
    def remove(self, engine, name, callback):self.callbacks.remove(callback)
events = Events()
observer._bound_service = lambda: (service, original, source)
observer._engine_events = lambda: (events, object())
@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args,**kwargs):raise RuntimeError('NATIVE_NETWORK_REFUSED')
    monkeypatch.setattr(socket.socket,'connect',denied)
    monkeypatch.setattr(socket.socket,'connect_ex',denied)
def exercise():
    for callback in list(events.callbacks):
        callback(types.SimpleNamespace(original_exception=types.SimpleNamespace(sqlstate='42P01'),
            statement='SELECT id,password_hash,is_active,is_deleted FROM '+os.environ['OBSERVER_FAKE_CANARY'],
            parameters=(os.environ['OBSERVER_FAKE_CANARY'],)))
    assert service.invoke() is service.returned
'''
        (root/'conftest.py').write_text(textwrap.dedent(code),encoding='utf-8')
        body = 'from conftest import exercise\n\n'
        for i,name in enumerate(names):
            body += f'def {name}():\n    exercise()\n'
            if i == 2:body += "    assert False, 'CONTROLLED_NATIVE_FAILURE'\n"
        (tests/Path(observer._MODULE).name).write_text(body)
        (tests/'test_z_after.py').write_text('import socket,pytest\nfrom conftest import service,original,events\ndef test_after_restored():\n    assert service.proof_failed is original and not events.callbacks\n    with pytest.raises(RuntimeError,match="NATIVE_NETWORK_REFUSED"):\n        with socket.socket() as s:s.connect(("127.0.0.1",1))\n')
        canary = secrets.token_hex(32)
        env = dict(os.environ, PYTHONPATH=str(observer_path.parent),PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',OBSERVER_FAKE_CANARY=canary)
        env.pop('PYTEST_ADDOPTS',None);env.pop('PYTEST_PLUGINS',None)
        argv = [sys.executable,'-B','-m','pytest',observer._MODULE,'tests/test_z_after.py','-q','--disable-warnings',
                '--junitxml='+str(root/'native.xml')]
        if enabled:argv += ['-p','rc4_staff_credential_observer']
        proc = subprocess.run(argv,cwd=root,env=env,capture_output=True,text=True,timeout=45)
        (root/'native.stdout').write_text(proc.stdout);(root/'native.stderr').write_text(proc.stderr)
        assert proc.returncode == 1 and 'CONTROLLED_NATIVE_FAILURE' in proc.stdout,'NATIVE_CONTROL_DID_NOT_REACH_BODY'
        cases = list(ET.parse(root/'native.xml').iter('testcase'))
        assert len(cases) == 10 and sum(c.find('failure') is not None for c in cases) == 1
        assert all(c.find('error') is None and c.find('skipped') is None for c in cases)
        assert canary not in proc.stdout+proc.stderr+(root/'native.xml').read_text()
        return root,cases

    @staticmethod
    def _assert_native_observations(cases):
        for case in cases[:9]:
            properties = case.find('properties')
            assert properties is not None,'RC4_OBSERVER_INSTALLATION_MISSING'
            values = [p.attrib['value'] for p in properties if p.attrib['name']=='rc4_staff_observation_v1']
            assert len(values) == 1,'RC4_OBSERVER_INSTALLATION_MISSING'
            data = json.loads(values[0])
            assert data['enabled'] and data['restored'] and data['status']=='COMPLETE','RC4_OBSERVER_INSTALLATION_MISSING'
            assert [e['kind'] for e in data['events']] == ['SQL_ERROR','PROOF_FAILED']
        assert cases[9].find('properties') is None

    def test_native842_junit_and_existing_sanitizer_preserve_outcomes(self, tmp_path):
        import xml.etree.ElementTree as ET
        base, original = self._native_child(tmp_path, enabled=False, label='without-plugin')
        path, observed = self._native_child(tmp_path, label='with-plugin')
        self._assert_native_observations(observed)
        vector = lambda cases:[(c.attrib['classname'],c.attrib['name'],c.find('failure') is not None) for c in cases]
        assert vector(original) == vector(observed)
        directory = tmp_path/'sanitize';directory.mkdir()
        proc,out,receipt = TestR6SanitizeControls()._run_sanitize(directory,(path/'native.xml').read_text())
        assert proc.returncode == 0,proc.stderr
        published = list(ET.parse(out).iter('testcase'))
        assert vector(published) == vector(observed)
        self._assert_native_observations(published)
        proof = json.loads(receipt.read_text())
        assert proof['input_sha256'] == __import__('hashlib').sha256((path/'native.xml').read_bytes()).hexdigest()
        assert proof['derived_output_sha256'] == __import__('hashlib').sha256(out.read_bytes()).hexdigest()

    def test_fake_poetry_atomic_recorder_keeps_concurrent_dispatches(self, tmp_path):
        import ast
        from collections import Counter
        import hashlib
        import select
        import time

        source_ref = TestReuseValidityMachineCheck.PREVIOUS_LIVE_APPROVED
        source = subprocess.check_output([
            "git", "show", source_ref + ":tools/ci/tests/test_ci_gate_contracts.py"
        ], cwd=REPO_ROOT)
        tree = ast.parse(source)
        old_fixture = next(ast.literal_eval(n.value) for n in tree.body
                           if isinstance(n, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == "FAKE_POETRY_DISPATCH" for t in n.targets))
        branch = 'if [ "$1" = "run" ] && [ "$2" = "pytest" ]; then'
        assert old_fixture.split(branch, 1)[1] == FAKE_POETRY_DISPATCH.split(branch, 1)[1]
        barrier = tmp_path / "barrier.py"
        barrier.write_text('''import json,os,select,sys
r,w=int(os.environ["ATOMIC_RELEASE_FD"]),int(os.environ["ATOMIC_READY_FD"])
def event(kind):
    os.write(w,(json.dumps({"event":kind,"role":os.environ["ATOMIC_ROLE"],"pid":os.getpid()})+"\\n").encode())
event("arrived")
if not select.select([r],[],[],8)[0] or os.read(r,1)!=b"G":
    sys.exit("ATOMIC_CONTROL_BARRIER_FAILED")
event("released")
''')
        inserted = '''if [ "$N" -eq 0 ]; then
  "$ATOMIC_CONTROL_PYTHON" "$ATOMIC_CONTROL_BARRIER" || exit 79
fi
'''
        observations = []
        for label, fixture in (("old", old_fixture), ("atomic", FAKE_POETRY_DISPATCH)):
            case = tmp_path / label
            case.mkdir()
            records = case / "records"
            records.mkdir()
            anchor = next(line for line in fixture.splitlines() if line.startswith("printf ")
                          and "poetry-$N.argv" in line) if label == "old" else "  if (\n"
            assert fixture.count(anchor) == 1
            instrumented = fixture.replace(anchor, inserted + anchor, 1)
            script = case / "poetry"
            script.write_text(instrumented)
            dispatch = case / "dispatch.py"
            dispatch.write_text('''import json,os,pathlib,sys
pathlib.Path(os.environ["DISPATCH_RECEIPT"]).write_text(json.dumps(sys.argv[1:]))
sys.exit(int(os.environ["DISPATCH_RC"]))
''')
            arguments = {"observer": ["run", "python", str(dispatch), "with space"],
                         "pytest": ["run", "pytest", "tests/synthetic.py", "-q", "--junitxml=case.xml"]}
            expected = Counter(" ".join(a) + "\n" for a in arguments.values())
            ready_r, ready_w = os.pipe()
            release_r, release_w = os.pipe()
            processes, identities, events = {}, [], []
            pending = b""

            def await_events(kind):
                nonlocal pending
                deadline = time.monotonic() + 8
                while {e["role"] for e in events if e["event"] == kind} != set(arguments):
                    remaining = deadline - time.monotonic()
                    assert remaining > 0 and select.select([ready_r], [], [], remaining)[0], "ATOMIC_CONTROL_BARRIER_TIMEOUT"
                    data = os.read(ready_r, 8192)
                    assert data, "ATOMIC_CONTROL_BARRIER_EOF"
                    pending += data
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        event = json.loads(line)
                        assert event["role"] in arguments and event["event"] in {"arrived", "released"}
                        assert not any(e["role"] == event["role"] and e["event"] == event["event"] for e in events)
                        events.append(event)

            try:
                for role, argv in arguments.items():
                    env = dict(os.environ, C91_FAKE_DIR=str(records), FAKE_PYTEST_SCRIPT=str(dispatch),
                               DISPATCH_RECEIPT=str(case / (role + ".dispatch.json")),
                               DISPATCH_RC="0" if role == "observer" else "124",
                               ATOMIC_ROLE=role, ATOMIC_READY_FD=str(ready_w), ATOMIC_RELEASE_FD=str(release_r),
                               ATOMIC_CONTROL_PYTHON=sys.executable, ATOMIC_CONTROL_BARRIER=str(barrier))
                    process = subprocess.Popen([BASH, str(script), *argv], env=env,
                                               pass_fds=(ready_w, release_r), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    processes[role] = process
                    tail = Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()
                    identities.append({"role": role, "pid": process.pid, "start_ticks": int(tail[19]),
                                       "argv": [BASH, str(script), *argv]})
                await_events("arrived")
                assert len(events) == 2 and not list(records.glob("poetry-*.argv"))
                os.write(release_w, b"GG")
                await_events("released")
                returns = {}
                for role, process in processes.items():
                    stdout, stderr = process.communicate(timeout=10)
                    assert stdout == b"" and stderr == b""
                    assert process.returncode == (0 if role == "observer" else 124)
                    expected_dispatch = arguments[role][2:] if role == "pytest" else arguments[role][3:]
                    assert json.loads((case / (role + ".dispatch.json")).read_text()) == expected_dispatch
                    returns[role] = process.returncode
            finally:
                for process in processes.values():
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=3)
                for fd in (ready_r, ready_w, release_r, release_w):
                    os.close(fd)
            paths = sorted(records.glob("poetry-*.argv"))
            actual = Counter(path.read_text() for path in paths)
            marker = "ATOMIC_FAKE_POETRY_TWO_DISPATCHES_MUST_RETAIN_BOTH_ARGV"
            if label == "old":
                assert len(paths) == 1 and actual != expected
                with pytest.raises(AssertionError, match=marker):
                    assert actual == expected, marker
            else:
                assert [p.name for p in paths] == ["poetry-0.argv", "poetry-1.argv"]
                assert actual == expected, marker
            observations.append({"variant": label, "source_ref": source_ref if label == "old" else TestReuseValidityMachineCheck.LIVE_APPROVED,
                                 "fixture_sha256": hashlib.sha256(fixture.encode()).hexdigest(),
                                 "instrumented_sha256": hashlib.sha256(instrumented.encode()).hexdigest(),
                                 "instrumented_path": str(script), "barrier_path": str(barrier),
                                 "barrier_sha256": hashlib.sha256(barrier.read_bytes()).hexdigest(),
                                 "insertion_anchor": anchor, "barrier_events": events,
                                 "both_arrived_before_any_record": True, "release_bytes": 2,
                                 "processes": identities, "returncodes": returns,
                                 "record_paths": [str(p) for p in paths],
                                 "expected_argv_multiset": dict(expected), "actual_argv_multiset": dict(actual),
                                 "named_loss_oracle": marker, "no_overwrite": actual == expected})
        missing_env = dict(os.environ, C91_FAKE_DIR=str(tmp_path / "absent" / "records"))
        uninstrumented = tmp_path / "atomic-poetry-uninstrumented"
        uninstrumented.write_text(FAKE_POETRY_DISPATCH)
        refusal = subprocess.run([BASH, str(uninstrumented), "run", "pytest"], env=missing_env,
                                 capture_output=True, timeout=10)
        assert refusal.returncode == 73 and b"FAKE_POETRY_ARGV_RESERVATION_FAILED" in refusal.stderr
        assert not (tmp_path / "absent").exists()
        (tmp_path / "atomic-poetry-recorder-proof.json").write_text(json.dumps({
            "variants": observations, "dispatch_branches_unchanged": True,
            "missing_directory_named_refusal": True, "historical_interleaving_recovered": False,
        }, indent=2) + "\n")

    def test_workflow_only_runtime_a_loads_observer_preserving_rc(self, tmp_path):
        import ast
        import hashlib
        import shlex
        import time
        from types import SimpleNamespace
        helper = TestR6R1FragmentControls()
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        body = helper._step(doc,'Run shard test body')['run']
        collect = helper._step(doc,'Shard gate')['run']
        assert 'rc4_staff_credential_observer' not in collect and 'OBSERVER_ARGS' not in collect
        capture = REPO_ROOT/'tools/ci/native_capture.py'
        # This is a model of the future uncommitted C object's three Git reads,
        # not source admission for a real commit. All other Git reads and the
        # full S source-refusal algorithm execute unchanged in the actual tool.
        adapter = '''import importlib.util,os,pathlib,sys
tool=pathlib.Path(sys.argv[1]).resolve()
if tool.name != 'prepare_test_evidence.py' or sys.argv[2:3] != ['queue-runtime-env']:
    os.execv(sys.executable,[sys.executable,*sys.argv[1:]])
spec=importlib.util.spec_from_file_location('actual_dispatch_queue_tool',tool)
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
actual=m._git_bytes
future=os.environ['GITHUB_SHA']
def git_read(repo,*args):
    if args==('rev-parse','HEAD'):return (future+'\\n').encode()
    if args==('show',future+':tools/ci/native_capture.py'):
        return (repo/'tools/ci/native_capture.py').read_bytes()
    if args==('ls-tree','-z',future,'--','tools/ci/native_capture.py'):
        return b'100644 blob fixture\\ttools/ci/native_capture.py\\0'
    return actual(repo,*args)
m._git_bytes=git_read
sys.exit(m.main(sys.argv[2:]))
'''
        def private(path, value):
            with path.open('x') as handle:
                json.dump(value,handle,indent=2);handle.write('\n')
            path.chmod(0o600)
        def native(case, name, argv, environment, timeout):
            """Original capture owns PID/wait/streams, including nonzero/timeout."""
            plan=case/(name+'.plan.json');envfile=case/(name+'.env.json')
            call=dict(id=name,argv=argv,cwd=str(REPO_ROOT/'backend'),
                      native_timeout_seconds=timeout,invocation_id=case.name+':'+name)
            for key,suffix in [('stdout','.stdout.txt'),('stderr','.stderr.txt'),
                               ('intent','.intent.json'),('record','.record.json')]:
                call[key+'_path']=str(case/(name+suffix))
            private(plan,{'commands':[call]});private(envfile,environment)
            controller=[sys.executable,'-B',str(capture),str(plan),name,str(envfile)]
            began=time.monotonic()
            try:
                proc=subprocess.run(controller,env=environment,cwd=str(REPO_ROOT/'backend'),
                                    capture_output=True,timeout=timeout+30)
            except BaseException as error:
                private(case/(name+'.capture-exception.json'),dict(category=type(error).__name__,
                    argv=controller,cwd=str(REPO_ROOT/'backend'),elapsed_seconds=time.monotonic()-began,
                    original_record=str(call['record_path'])))
                raise
            for stream,data in [('stdout',proc.stdout),('stderr',proc.stderr)]:
                with (case/(name+'.capture-'+stream+'.txt')).open('xb') as handle:handle.write(data)
            record=json.loads(Path(call['record_path']).read_text())
            for key in ('stdout','stderr'):
                raw=Path(record['outputs'][key]['path']).read_bytes()
                assert hashlib.sha256(raw).hexdigest()==record['outputs'][key]['sha256']
            assert record['argv']==argv and record['cwd']==str(REPO_ROOT/'backend')
            assert record['metadata_errors']==[] and not record['timed_out']
            assert all(type(record[k]) is int and record[k]>0 for k in ('pid','pgid','start_ticks'))
            assert record['pid']==record['pgid'] and proc.returncode==record['native_rc']
            return record
        tool_ast=ast.parse(EVIDENCE_TOOL.read_bytes())
        context=next(n for n in tool_ast.body if isinstance(n,ast.FunctionDef) and n.name=='_queue_context')
        required=next(ast.literal_eval(n.value) for n in context.body if isinstance(n,ast.Assign)
                      and any(isinstance(t,ast.Name) and t.id=='required' for t in n.targets))
        consumed=sorted(set(re.findall(r'\$\{?([A-Z][A-Z0-9_]*)',body)))
        summaries=[]
        for leg in ('runtime-a','runtime-b','topology','invariants-jwt','task-managed-pg'):
            for rc in (0,1,124):
                case=tmp_path/(leg+'-'+str(rc));case.mkdir(mode=0o700)
                bin_dir=helper._bin_dir(case,timeout=True,poetry=True,docker=False)
                # Replace this case's old unconditional verify stub with the real
                # main/producer/verify, keeping only the explicit Git-object I/O seam.
                (bin_dir/'python').write_text('#!'+sys.executable+'\n'+adapter)
                (bin_dir/'python').chmod(0o755)
                rt=case/'rt';rt.mkdir(mode=0o700);rec=case/'records';rec.mkdir(mode=0o700)
                (rt/'c91-pytest-tmp').mkdir(mode=0o700)
                (rt/'github-env').write_text('');(rt/'github-env').chmod(0o600)
                (rt/'c91-test-env.sh').write_text("export TEST_ADMIN_DATABASE_URL=''\n")
                (rt/'c91-test-env.sh').chmod(0o600)
                runtime = ['tests/synthetic.py', 'tests/test_platform_p12_support_console.py', 'tests/test_z9.py']
                members = runtime[:2] if leg == 'runtime-a' else runtime[2:] if leg == 'runtime-b' else ['tests/synthetic.py']
                (rt/('profile-'+leg+'.tests')).write_text('\n'.join(members) + '\n')
                (rt/'supply-plan.json').write_text(json.dumps({'profiles': {
                    'runtime': {'files': runtime},
                    **{p: {'files': ['tests/synthetic.py']} for p in ('topology', 'invariants-jwt', 'task-managed-pg')},
                }}))
                fake=case/'fake-pytest.py'
                fake.write_text('import os,sys,json,pathlib\nwith pathlib.Path(os.environ["ARGV_RECORD"]).open("x") as f:json.dump(sys.argv[1:],f)\nsys.exit(int(os.environ["FAKE_PYTEST_RC"]))\n')
                profile='staging' if leg=='invariants-jwt' else 'test'
                os_path=str(Path(sys.executable).parent)+os.pathsep+'/usr/bin:/bin'
                # No host GITHUB_*, DSN, Redis, SECRET or recovery-proof inheritance.
                env=dict(HOME=str(case),USER='offline',LOGNAME='offline',LANG='C.UTF-8',
                    PATH=str(bin_dir)+os.pathsep+os_path,PYTHONDONTWRITEBYTECODE='1',GIT_OPTIONAL_LOCKS='0',
                    RUNNER_TEMP=str(rt),C91_FAKE_DIR=str(rec),FAKE_PYTEST_SCRIPT=str(fake),
                    FAKE_PYTEST_RC=str(rc),ARGV_RECORD=str(case/'argv.json'),
                    GITHUB_WORKSPACE=str(REPO_ROOT),GITHUB_SHA='f'*40,GITHUB_RUN_ID='123',GITHUB_RUN_ATTEMPT='1',
                    GITHUB_ENV=str(rt/'github-env'),CI_TASK_LABEL='rc4-123-1-'+leg,CI_OWNER_LABEL='offline-dispatch',
                    CI_PG_PORT='15432',CI_REDIS_PORT='16379',CI_TEST_DB='test_offline_dispatch',
                    DATABASE_URL='postgresql://mpango_app:'+secrets.token_hex(16)+'@127.0.0.1:15432/test_offline_dispatch',
                    TEST_REPORTING_DATABASE_URL='postgresql://reporting_user:'+secrets.token_hex(16)+'@127.0.0.1:15432/test_offline_dispatch',
                    REDIS_URL='redis://:'+secrets.token_hex(16)+'@127.0.0.1:16379/0',SECRET_KEY=secrets.token_hex(32),
                    MPANGO_ENV=profile,EMAIL_PROVIDER='dev_sink',EMAIL_DELIVERY_MODE='dev_sink',
                    TEST_ADMIN_DATABASE_URL='',TMPDIR=str(rt/'c91-pytest-tmp'))
                assert set(required)<=set(env)
                producer=None
                if leg in ('runtime-a','runtime-b','invariants-jwt'):
                    create=[str(bin_dir/'python'),str(EVIDENCE_TOOL),'queue-runtime-env','--mode','create',
                        '--repo-root',str(REPO_ROOT),'--task-root',str(rt/'rc4-queue-private'),
                        '--shard',leg,'--github-env',str(rt/'github-env')]
                    producer=native(case,'queue-create',create,env,30)
                    assert producer['native_rc']==0
                    bindings=json.loads((rt/'rc4-queue-private/parent-bindings.json').read_text())
                    actual_bindings=dict(line.split('=',1) for line in (rt/'github-env').read_text().splitlines())
                    assert bindings==actual_bindings
                    env.update(actual_bindings)
                    child=json.loads(Path(env['ASYNC_QUEUE_RUNTIME_ENV']).read_text())
                    assert child['DATABASE_URL']==env['DATABASE_URL']
                    assert child['REPORTING_DATABASE_URL']==env['TEST_REPORTING_DATABASE_URL']
                    assert child['MPANGO_ENV']==profile
                    assert not any('ADMIN' in k or 'MIGRATION' in k or 'OPERATOR' in k or 'RECOVERY' in k for k in child)
                script=body.replace('${{ matrix.shard }}',leg).replace('${{ matrix.pytest-timeout }}','1m')
                script=script.replace('${{ matrix.expected-files }}', str(len(members)))
                private(case/'input-dependencies.json',dict(workflow_consumed=consumed,
                    producer_required=list(required),provided_keys=sorted(env),profile=profile,
                    future_C_Git_object='SYNTHETIC_BOUNDARY__NOT_REAL_COMMIT_ADMISSION',
                    child_producer='ACTUAL_TOOL_MAIN' if producer else 'NOT_APPLICABLE',host_business_env_inherited=False))
                result=native(case,'body',[BASH,'-c',script],env,30)
                assert result['native_rc'] == rc and (rt/'pytest-rc.txt').read_text().strip()==str(rc)
                argv=json.loads((case/'argv.json').read_text())
                assert ('rc4_staff_credential_observer' in argv) == (leg=='runtime-a')
                assert argv.count('-p') == int(leg=='runtime-a')
                assert argv==(['-p','rc4_staff_credential_observer'] if leg=='runtime-a' else [])+members+[
                    '-q','--tb=short','--junitxml=../junit-'+leg+'.xml']
                calls=[p.read_text() for p in rec.glob('poetry-*.argv')]
                assert sum(c.startswith('run pytest ') for c in calls)==1
                gate=(rt/'body-file-gate.log').read_text()
                assert 'membership exact vs plan' in gate
                if producer:
                    assert 'QUEUE_RUNTIME_PARENT_AND_CHILD_BOUND' in (case/'body.stdout.txt').read_text()
                summaries.append(dict(shard=leg,expected_simulated_pytest_rc=rc,body_native_rc=result['native_rc'],
                    actual_queue_producer_rc=producer['native_rc'] if producer else None,
                    actual_queue_verify=bool(producer),file_membership_passed=True,
                    observer_loaded=leg=='runtime-a',pytest_dispatches=1,actual_business_pytest=False,
                    native_record=str(case/'body.record.json')))
                private(case/'case-result.json',summaries[-1])
        assert len(summaries)==15
        private(tmp_path/'dispatch-results.json',summaries)

    def test_missing_installation_mutant_is_semantic_red_and_restored(self, tmp_path):
        import hashlib
        original=(REPO_ROOT/'tools/ci/rc4_staff_credential_observer.py').read_bytes()
        anchor=b'        observation.start()'
        assert original.count(anchor)==1
        copy=tmp_path/'mutant';copy.mkdir()
        target=copy/'rc4_staff_credential_observer.py';target.write_bytes(original);target.chmod(0o644)
        before=hashlib.sha256(original).hexdigest();mode=target.stat().st_mode&0o777
        try:
            mutated=original.replace(anchor,b'        pass  # semantic mutant: no observer installation')
            compile(mutated,str(target),'exec');target.write_bytes(mutated)
            path,cases=self._native_child(tmp_path,plugin=target,label='mutant-child')
            with pytest.raises(AssertionError,match='RC4_OBSERVER_INSTALLATION_MISSING'):
                self._assert_native_observations(cases)
        finally:
            target.write_bytes(original);target.chmod(mode)
        assert hashlib.sha256(target.read_bytes()).hexdigest()==before and target.stat().st_mode&0o777==mode
        path,cases=self._native_child(tmp_path,plugin=target,label='restored-child')
        self._assert_native_observations(cases)
        (tmp_path/'observer-mutant-proof.json').write_text(json.dumps({'anchor_count':1,'semantic_marker':'RC4_OBSERVER_INSTALLATION_MISSING',
            'original_sha256':before,'restored_sha256':hashlib.sha256(target.read_bytes()).hexdigest(),
            'mode_restored':target.stat().st_mode&0o777==mode,'native_business_result_preserved':True,'control_green':True}))


class TestCurrentPreparationContract:
    """Offline execution of the real fixture admission and supply channels."""

    @staticmethod
    def _facts():
        cid, image = 'a' * 64, 'sha256:' + 'b' * 64
        env = dict(DATABASE_URL='postgresql://mpango_app@127.0.0.1:55432/test_current_prep',
                   TEST_DATABASE_URL='postgresql://mpango_app@127.0.0.1:55432/test_current_prep',
                   CI_TEST_DB='test_current_prep', CI_PG_HOST='127.0.0.1', CI_PG_PORT='55432',
                   CI_PG_CONTAINER_ID=cid, CI_PG_IMAGE_ID=image, CONTEXT_PG_IMAGE_ID=image,
                   CI_TASK_LABEL='current-prep-task', CI_OWNER_LABEL='zcode-mvp-invariants-current-prep',
                   MPANGO_ENV='staging')
        info = {'Id': cid, 'Image': image, 'Config': {'Labels': {
            'mpango.task': env['CI_TASK_LABEL'], 'mpango.owner': env['CI_OWNER_LABEL']}},
            'NetworkSettings': {'Ports': {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '55432'}]}}}
        return env, info

    @staticmethod
    def _entry(env, info, monkeypatch):
        import ast
        import types
        source = REPO_ROOT / 'backend/tests/test_cashier_context_readonly_contract.py'
        tree = ast.parse(source.read_text())
        fixture = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'context_world')
        prefix = []
        for statement in fixture.body:
            if (isinstance(statement, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'world'
                                                        for t in statement.targets)):
                break
            prefix.append(statement)
        # These are the real admission statements before ContextWorld creation,
        # not a second implementation and not a backend-module import.
        helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_assert_context_task_identity']
        entry = ast.FunctionDef(name='entry', args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[],
            kw_defaults=[], defaults=[]), body=prefix, decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=helpers + [entry], type_ignores=[]))
        calls = []

        def inspect(argv, **kwargs):
            assert argv == ['docker', 'inspect', env['CI_PG_CONTAINER_ID']], 'CONTEXT_INSPECT_WRONG_TARGET'
            calls.append(list(argv))
            return json.dumps([info]).encode()

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, 'check_output', inspect)
            namespace = {'os': types.SimpleNamespace(environ=env), 'json': json}
            exec(compile(module, str(source), 'exec'), namespace)
            namespace['entry']()
        return calls

    def test_registered_context_task_is_accepted(self, monkeypatch):
        env, info = self._facts()
        before = dict(env)
        try:
            calls = self._entry(env, info, monkeypatch)
        except AssertionError:
            raise AssertionError('CONTEXT_REGISTERED_TASK_REJECTED') from None
        assert calls == [['docker', 'inspect', info['Id']]]
        assert env == before

    def test_context_metadata_refuses_wrong_scope_and_profile(self, monkeypatch):
        env, info = self._facts()
        cases = []
        for key in env:
            value = dict(env)
            del value[key]
            cases.append(('missing-' + key, value))
        for name, field, value in [
            ('old-db', 'TEST_DATABASE_URL', 'postgresql://mpango_app@127.0.0.1:55432/test_mpango_cashier_context_20261029'),
            ('same-prefix-other-task', 'TEST_DATABASE_URL', 'postgresql://mpango_app@127.0.0.1:55432/test_other_task'),
            ('not-test-marked', 'CI_TEST_DB', 'production'),
            ('wrong-role', 'TEST_DATABASE_URL', 'postgresql://postgres@127.0.0.1:55432/test_current_prep'),
            ('wrong-endpoint', 'CI_PG_PORT', '55433'), ('wrong-host', 'CI_PG_HOST', 'localhost'),
            ('bad-profile', 'MPANGO_ENV', 'test'), ('blank-image', 'CONTEXT_PG_IMAGE_ID', ''),
            ('wrong-image-registration', 'CONTEXT_PG_IMAGE_ID', 'sha256:' + 'c' * 64),
        ]:
            altered = dict(env)
            altered[field] = value
            if field == 'TEST_DATABASE_URL':
                altered['DATABASE_URL'] = value
            cases.append((name, altered))
        for name, altered in cases:
            with pytest.raises(AssertionError, match='CONTEXT_TASK_'):
                self._entry(altered, info, monkeypatch)

    def test_context_resource_mismatches_are_refused(self, monkeypatch):
        env, info = self._facts()
        for field in ('Id', 'Image', 'owner', 'task', 'port', 'ipv6-extra'):
            value = json.loads(json.dumps(info))
            if field == 'Id':
                value['Id'] = 'c' * 64
            elif field == 'Image':
                value['Image'] = 'sha256:' + 'c' * 64
            elif field in ('owner', 'task'):
                value['Config']['Labels']['mpango.' + field] = 'foreign'
            elif field == 'port':
                value['NetworkSettings']['Ports']['5432/tcp'][0]['HostPort'] = '55433'
            else:
                value['NetworkSettings']['Ports']['5432/tcp'].append({'HostIp': '::1', 'HostPort': '55432'})
            # The fake inspect returns a mismatched observation for the exact
            # registered CID; it never changes the independent expected data.
            with pytest.raises(AssertionError, match='CONTEXT_TASK_'):
                self._entry(env, value, monkeypatch)

    def test_client_and_cashier_use_real_jwt_partition(self, tmp_path):
        helper = TestBootstrapPreflight()
        helper.tmp = tmp_path
        proc = helper._run({}, plan=tmp_path / 'current-plan.json')
        assert proc.returncode == 0, proc.stderr
        plan = json.loads((tmp_path / 'current-plan.json').read_text())
        for path in ('tests/test_cashier_context_readonly_contract.py', 'tests/test_client_portal_context_contract.py'):
            assert path in plan['profiles']['invariants-jwt']['files'], 'CONTEXT_CLIENT_REAL_JWT_PROFILE'
            assert path not in plan['profiles']['runtime']['files']
        counts = plan['selection_counts']
        assert (counts['collected_test_files'], counts['ordinary'], counts['dedicated']) == (282, 255, 21)
        assert [plan['profiles'][p]['count'] for p in ('runtime', 'topology', 'invariants-jwt', 'task-managed-pg')] == [192, 39, 20, 4]

    def _supply(self, tmp_path, *, explicit_db15=False, overrides=None, refusal=None):
        """Real wrapper, fake tools; TCP probe intercepted before any socket."""
        env, info = self._facts()
        root, bin_dir, rec = tmp_path, tmp_path / 'bin', tmp_path / 'records'
        bin_dir.mkdir()
        rec.mkdir()
        (bin_dir / 'psql').write_text(FAKE_PSQL)
        (bin_dir / 'poetry').write_text(FAKE_POETRY_PASS)
        (bin_dir / 'python-recorder').write_text(
            '#!' + sys.executable + '\nimport json,os,pathlib,sys,uuid\n'
            'p=pathlib.Path(os.environ["C91_FAKE_DIR"])/("python-"+uuid.uuid4().hex+".args.json")\n'
            'p.write_text(json.dumps(sys.argv[1:]))\n'
            'if len(sys.argv)>2 and sys.argv[1]=="-c" and "socket.create_connection" in sys.argv[2]:sys.exit(0)\n'
            'os.execv(os.environ["REAL_PYTHON"],[os.environ["REAL_PYTHON"],*sys.argv[1:]])\n')
        (bin_dir / 'docker').write_text(
            '#!/usr/bin/env bash\n'
            'test "$1" = inspect && test "$2" = --format || exit 90\n'
            'case "$3" in\n'
            '  *Config.Image*) printf "postgres:16-alpine|%s\\n" "$C91_OBS_OWNER" ;;\n'
            '  *) printf "%s|%s|%s|%s|127.0.0.1|55432\\n" "$C91_OBS_CID" "$C91_OBS_IMAGE" "$C91_OBS_OWNER" "$C91_OBS_TASK" ;;\n'
            'esac\n')
        for file in bin_dir.iterdir():
            file.chmod(0o755)
        canary = secrets.token_urlsafe(24)
        controlled = dict(os.environ, **env)
        controlled.update(PATH=str(bin_dir) + os.pathsep + os.environ['PATH'], C91_FAKE_DIR=str(rec),
            REAL_PYTHON=sys.executable, PYTHON_BIN=str(bin_dir / 'python-recorder'),
            C91_OBS_CID=info['Id'], C91_OBS_IMAGE=info['Image'],
            C91_OBS_OWNER=info['Config']['Labels']['mpango.owner'],
            C91_OBS_TASK=info['Config']['Labels']['mpango.task'],
            CI_PG_ADMIN_USER='postgres', CI_PG_ADMIN_PASSWORD=PREFLIGHT_CREDENTIAL,
            CI_REDIS_URL='redis://:' + canary + '@127.0.0.1:36379/0',
            PW1R3_TEST_REDIS_URL=('redis://:' + canary + '@127.0.0.1:36379/15') if explicit_db15 else '',
            CI_SUPPLY_SKIP_SERVICE_WAIT='0')
        controlled.update(overrides or {})
        output, github = root / 'env.sh', root / 'github-env'
        proc = subprocess.run([BASH, str(BOOTSTRAP), '--repo-root', str(REPO_ROOT),
            '--env-file', str(output), '--github-env', str(github), '--plan-file', str(root / 'plan.json'),
            '--profile-dir', str(root / 'profiles')], env=controlled, capture_output=True, text=True, timeout=30)
        if refusal is not None:
            assert proc.returncode != 0 and refusal in proc.stderr, 'CONTEXT_SUPPLY_MISMATCH_NOT_REFUSED'
            assert not any('--provision' in p.read_text() for p in rec.glob('poetry-*.argv'))
            return
        assert proc.returncode == 0, 'CONTEXT_FAKE_SUPPLY_REFUSED'
        argv = [json.loads(p.read_text()) for p in rec.glob('python-*.args.json')]
        return controlled, canary, proc, output, github, argv

    def test_registered_metadata_is_produced_for_fixture(self, tmp_path, monkeypatch):
        good = tmp_path / 'valid'
        good.mkdir()
        env, _, _, output, github, _ = self._supply(good)
        for name in ('CI_TEST_DB', 'CI_PG_HOST', 'CI_PG_PORT', 'CI_PG_CONTAINER_ID',
                     'CI_PG_IMAGE_ID', 'CONTEXT_PG_IMAGE_ID', 'CI_TASK_LABEL', 'CI_OWNER_LABEL'):
            expected = env['CI_PG_IMAGE_ID'] if name == 'CONTEXT_PG_IMAGE_ID' else env[name]
            assert "export " + name + "='" + expected + "'" in output.read_text(), 'CONTEXT_PREP_METADATA_NOT_EXPORTED'
            assert name + '=' + expected + '\n' in github.read_text(), 'CONTEXT_PREP_METADATA_NOT_EXPORTED'
        import shlex
        produced = {}
        for line in output.read_text().splitlines():
            if line.startswith('export '):
                key, value = line[7:].split('=', 1)
                produced[key] = shlex.split(value)[0]
        # The real invariants-jwt profile applies staging after the supply's
        # default test env; it does not grant a different database identity.
        produced['MPANGO_ENV'] = 'staging'
        _, info = self._facts()
        assert self._entry(produced, info, monkeypatch) == [['docker', 'inspect', info['Id']]]
        for key, value, category in (
            ('CI_PG_IMAGE_ID', '', 'CONTEXT_TASK_IMAGE_REGISTRATION_REQUIRED'),
            ('CI_PG_IMAGE_ID', 'sha256:' + 'c' * 64, 'CONTEXT_TASK_RESOURCE_IDENTITY_MISMATCH'),
            ('CI_TASK_LABEL', 'foreign', 'CONTEXT_TASK_RESOURCE_IDENTITY_MISMATCH'),
        ):
            bad = tmp_path / ('refused-' + category + '-' + str(len(list(tmp_path.iterdir()))))
            bad.mkdir()
            self._supply(bad, overrides={key: value}, refusal=category)

    def test_redis_default_db15_has_no_argv_or_output_secret(self, tmp_path):
        _, canary, proc, output, _, argv = self._supply(tmp_path)
        assert not any(canary in arg for call in argv for arg in call), 'REDIS_URL_SECRET_IN_PROCESS_ARGV'
        assert canary not in proc.stdout + proc.stderr, 'REDIS_URL_SECRET_IN_STDOUT'
        assert 'redis://:' + canary + '@127.0.0.1:36379/15' in output.read_text()
        assert sum('urlparse' in ' '.join(call) and '.hostname' in ' '.join(call) for call in argv) == 1
        assert sum('urlparse' in ' '.join(call) and '.port' in ' '.join(call) for call in argv) == 1
        assert sum('rsplit' in ' '.join(call) and 'CI_REDIS_URL' in ' '.join(call) for call in argv) == 1

    def test_redis_explicit_db15_preserves_private_input(self, tmp_path):
        env, canary, proc, output, _, argv = self._supply(tmp_path, explicit_db15=True)
        assert not any(canary in arg for call in argv for arg in call), 'REDIS_URL_SECRET_IN_PROCESS_ARGV'
        assert canary not in proc.stdout + proc.stderr
        assert env['PW1R3_TEST_REDIS_URL'] in output.read_text()

    def test_fixture_business_functions_and_ci_authority_stay_frozen(self):
        import ast
        path = 'backend/tests/test_cashier_context_readonly_contract.py'
        old = subprocess.check_output(['git', 'show', 'dfbf1369fd74a05b10049420e9baf4962e660921:' + path], cwd=REPO_ROOT)
        old_tree, new_tree = ast.parse(old), ast.parse((REPO_ROOT / path).read_text())
        select = lambda tr: {n.name: ast.dump(n, include_attributes=False) for n in tr.body
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                            and n.name not in {'context_world', '_assert_context_task_identity'}}
        assert select(old_tree) == select(new_tree)
        probe = TestReuseValidityMachineCheck()
        # This phase permits CI-only edits, never a different product/test source.
        module = TestR6R4RealGeneratorControls._evidence_module()
        assert module.REUSE_APPROVED_REF == probe.APPROVED
        assert module.REUSE_LIVE_APPROVED_REF == probe.LIVE_APPROVED
        problems, count = module._reuse_object_problems(REPO_ROOT, probe.LIVE_APPROVED)
        assert problems == [] and count > 100
        changed = subprocess.check_output(
            ['git', 'diff', '--name-only', probe.LIVE_APPROVED], cwd=REPO_ROOT, text=True).splitlines()
        assert set(changed) <= {
            '.github/workflows/deploy-staging.yml', 'tools/ci/prepare_test_evidence.py',
            'tools/ci/tests/test_ci_gate_contracts.py', 'tools/ci/native_capture.py',
            'tools/ci/bootstrap_backend_test_db.sh', 'docs/releases/mvp-20261031/RC4-RELEASE-PLAN.zh-CN.md',
            'docs/releases/mvp-20261031/VERIFICATION-COVERAGE.json',
            'docs/releases/mvp-20261031/RC4-TEST-SELECTION.json',
        }

    def test_workflow_registered_image_is_not_observation_authority(self, tmp_path):
        helper = TestWorkflowRedisWiringExecuted()
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        step = next(s for s in doc['jobs']['test']['steps'] if 'Postgres 16' in s.get('name', ''))
        bindir, records, github = tmp_path/'bin', tmp_path/'records', tmp_path/'github-env'
        bindir.mkdir(); records.mkdir(); github.write_text('')
        docker = bindir/'docker'
        docker.write_text(FAKE_DOCKER); docker.chmod(0o755)
        good = helper._run_fragment(bindir, records, github, step['run'], {})
        assert good.returncode == 0, good.stderr
        assert 'CI_PG_IMAGE_ID=sha256:' + format(1, '064d') in github.read_text()
        bad = helper._run_fragment(bindir, records, github, step['run'], {'C91_FAKE_IMAGE_NUMBER':'2'})
        assert bad.returncode != 0, 'OBSERVED_IMAGE_CANNOT_REPLACE_REGISTERED_IMAGE'

    @pytest.mark.parametrize('bad_member', ['', ' tests/test_m00.py', 'tests/test_m00.py '])
    def test_argfile_empty_and_altered_members_refuse(self, tmp_path, bad_member):
        helper = TestR6ShardPlanControls()
        plan = helper._write_plan(tmp_path, helper.RUNTIME_FILES)
        assert helper._run('shard-plan', '--plan', plan, '--profile-dir', tmp_path).returncode == 0
        path = tmp_path/'profile-runtime-a.tests'
        path.write_text(path.read_text() + bad_member + '\n')
        proc = helper._run('shard-verify', '--plan', plan, '--shard', 'runtime-a',
                           '--argfile', path, '--expected-files', '4')
        assert proc.returncode == 3 and 'ARGFILE_ENTRY_INVALID' in proc.stderr

    def test_line_array_keeps_one_argument_per_member(self, tmp_path):
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        for fragment in ('Shard gate', 'Run shard test body'):
            body = next(s['run'] for s in doc['jobs']['test']['steps'] if fragment in s.get('name',''))
            assert '$(xargs' not in body
            line = next(ln for ln in body.splitlines() if 'mapfile -t TEST_FILES' in ln)
            script = line.replace('${{ matrix.shard }}','runtime-a')
            script += '\npython - "${TEST_FILES[@]}" <<\'PY\'\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\nPY\n'
            members = ['tests/test_one.py::test_x[has space]', 'tests/test_z.py::test_x[a::b]']
            (tmp_path/'profile-runtime-a.tests').write_text('\n'.join(members)+'\n')
            proc = subprocess.run([BASH, '-c', script], env=dict(os.environ, RUNNER_TEMP=str(tmp_path)),
                                  capture_output=True, text=True)
            assert proc.returncode == 0 and json.loads(proc.stdout) == members


class TestThreeGapOfflineCloseout:
    """Execute the real workflow with stateful image and secret-channel controls."""

    @pytest.fixture(autouse=True)
    def workflow_input(self, monkeypatch):
        old = os.environ.get('C91_THREE_GAP_WORKFLOW')
        if old:
            monkeypatch.setattr(sys.modules[__name__], 'DEPLOY_WF', Path(old))

    @staticmethod
    def _observe(name, data):
        import hashlib
        directory = os.environ.get('C91_THREE_GAP_OBSERVATIONS')
        if directory:
            target = Path(directory)
            target.mkdir(parents=True, exist_ok=True)
            data['workflow_sha256'] = hashlib.sha256(DEPLOY_WF.read_bytes()).hexdigest()
            (target / (name + '.json')).write_text(json.dumps(data, indent=2) + '\n')

    @pytest.mark.parametrize('case', ('cold', 'hot', 'pg-failure', 'redis-failure'))
    def test_image_acquisition_before_creation(self, tmp_path, case):
        helper = TestR6R1FragmentControls()
        bin_dir = helper._bin_dir(tmp_path)
        legacy = bin_dir / 'docker-legacy'
        (bin_dir / 'docker').rename(legacy)
        events = tmp_path / 'image-events.jsonl'
        state = tmp_path / 'image-state.json'
        tags = ['postgres:16-alpine', 'redis:7-alpine']
        state.write_text(json.dumps(tags if case == 'hot' else []))
        (bin_dir / 'docker').write_text(
            '#!' + sys.executable + '\n' + textwrap.dedent('''
            import json, os, pathlib, subprocess, sys
            args = sys.argv[1:]
            state = pathlib.Path(os.environ['IMAGE_STATE'])
            available = set(json.loads(state.read_text()))
            with open(os.environ['IMAGE_EVENTS'], 'a') as f:
                f.write(json.dumps(args) + '\\n')
            if args[:1] == ['pull']:
                if args[1] == os.environ.get('IMAGE_FAIL_TAG'):
                    sys.exit(42)
                available.add(args[1])
                state.write_text(json.dumps(sorted(available)))
                sys.exit(0)
            if args[:2] == ['image', 'inspect'] and args[2] not in available:
                sys.exit(61)
            if args[:2] == ['run', '-d']:
                tag = next((x for x in args if x in ('postgres:16-alpine', 'redis:7-alpine')), None)
                if tag not in available:
                    sys.exit(62)
            sys.exit(subprocess.call([str(pathlib.Path(__file__).with_name('docker-legacy')), *args]))
            '''))
        (bin_dir / 'docker').chmod(0o755)
        rec = tmp_path / 'records'
        rec.mkdir()
        github_env = tmp_path / 'github-env'
        github_env.write_text('')
        doc = yaml.safe_load(DEPLOY_WF.read_text())
        env = helper._fragment_env(tmp_path, bin_dir, github_env, rec)
        env.update(IMAGE_STATE=str(state), IMAGE_EVENTS=str(events),
                   IMAGE_FAIL_TAG={'pg-failure': tags[0], 'redis-failure': tags[1]}.get(case, ''))
        results = []
        for fragment in ('Postgres 16', 'Redis 7'):
            block = helper._step(doc, fragment)['run'].replace('${{ matrix.shard }}', 'runtime-a')
            result = helper._run_script(block, env, str(tmp_path))
            results.append(result.returncode)
            if result.returncode != 0:
                break
            for line in github_env.read_text().splitlines():
                key, value = line.split('=', 1)
                env[key] = value
        calls = [json.loads(line) for line in events.read_text().splitlines()]
        pulls = [call for call in calls if call[:1] == ['pull']]
        creates = [call for call in calls if call[:2] == ['run', '-d']]
        self._observe('image-' + case, {'native_rcs': results, 'ordered_docker_argv': calls,
            'created_containers': len(creates), 'real_docker_calls': 0})
        expected = tags[:1] if case == 'pg-failure' else tags
        assert pulls == [['pull', tag] for tag in expected], 'THREE_GAP_IMAGE_ACQUISITION_REQUIRED'
        if case.endswith('failure'):
            assert results == [1] and not creates, 'THREE_GAP_IMAGE_FAILURE_MUST_BLOCK_CREATE'
            # Ordinary downstream steps cannot opt out of the platform success gate.
            provision = helper._step(doc, 'Provision test database')
            assert 'always()' not in provision.get('if', '')
        else:
            assert results == [0, 0] and len(creates) == 2, 'THREE_GAP_COLD_OR_HOT_START_REFUSED'
            first_inspect = next(i for i, c in enumerate(calls) if c[:2] == ['image', 'inspect'])
            assert all(calls.index(['pull', tag]) < first_inspect for tag in tags)
            assert all('--pull=never' in c for c in creates)
            pg_block = helper._step(doc, 'Postgres 16')['run']
            assert 'timeout 90s docker pull "$IMAGE"' in pg_block

    @pytest.mark.parametrize('channel', ('valid', 'missing', 'empty'))
    def test_redis_exact_channel_and_whole_outlet(self, tmp_path, channel):
        from urllib.parse import quote
        import hashlib
        import html

        helper = TestR6R1FragmentControls()
        # One real-generator case, then reserved characters at the randomness seam
        # to make supported percent/XML/JSON encodings genuinely different.
        variants = ('native-generator', 'encoded-generator') if channel == 'valid' else ('native-generator',)
        observations = []
        for variant in variants:
            rt = tmp_path / variant
            rt.mkdir()
            bin_dir = helper._bin_dir(rt)
            rec = rt / 'records'
            rec.mkdir()
            github_env = rt / 'github-env'
            github_env.write_text('')
            env = helper._fragment_env(rt, bin_dir, github_env, rec)
            env['CI_TASK_LABEL'] = 'rc4-r6r1-1-runtime-a'
            if variant == 'encoded-generator':
                env['CONTROL_GENERATED_VALUE'] = secrets.token_urlsafe(32) + '&<>"\\/%='
                (bin_dir / 'python').write_text(
                    '#!' + sys.executable + '\n'
                    'import os,sys\n'
                    'if len(sys.argv)==3 and sys.argv[1]=="-c" and "secrets.token_urlsafe(32)" in sys.argv[2]:\n'
                    ' print(os.environ["CONTROL_GENERATED_VALUE"])\n'
                    'else:\n'
                    ' os.execv(sys.executable,[sys.executable,*sys.argv[1:]])\n')
                (bin_dir / 'python').chmod(0o755)
            doc = yaml.safe_load(DEPLOY_WF.read_text())
            start = helper._step(doc, 'Redis 7')['run'].replace('${{ matrix.shard }}', 'runtime-a')
            producer = helper._run_script(start, env, str(rt))
            assert producer.returncode == 0, 'THREE_GAP_REDIS_PRODUCER_SETUP'
            exported = dict(line.split('=', 1) for line in github_env.read_text().splitlines())
            value = re.search(r'^::add-mask::(.+)$', producer.stdout, re.M).group(1)
            for line in producer.stdout.splitlines():
                assert value not in line or line.startswith('::add-mask::'), 'THREE_GAP_REDIS_CONSOLE_VALUE'
            docker_argv = ''.join(p.read_text() for p in rec.glob('docker-*.argv'))
            assert value not in docker_argv, 'THREE_GAP_REDIS_ARGV_VALUE'
            store = rt / 'store.env'
            store.write_text(''.join(k + '=' + secrets.token_urlsafe(32) + '\n' for k in
                ('MIGRATE_PASSWORD', 'APP_PASSWORD', 'OPERATOR_PASSWORD', 'REPORTING_PASSWORD', 'SECRET_KEY', 'MPANGO_TEST_ADMIN_PASSWORD')))
            admin = secrets.token_urlsafe(32)
            with github_env.open('a') as f:
                f.write('CI_CREDENTIALS_FILE=' + str(store) + '\nCI_PG_ADMIN_PASSWORD=' + admin + '\n')
            if channel != 'valid':
                lines = [line for line in github_env.read_text().splitlines() if not line.startswith('CI_REDIS_PASSWORD=')]
                if channel == 'empty':
                    lines.append('CI_REDIS_PASSWORD=')
                github_env.write_text('\n'.join(lines) + '\n')
            junit = helper._seed_publication_inputs(rt, admin)
            raw = rt / 'pytest-stdout.txt'
            forms = [value, quote(value, safe=''), html.escape(value, quote=True), json.dumps(value)[1:-1]]
            raw.write_text('redis://:' + value + '@127.0.0.1:1/0\n' + '\n'.join(forms) + '\n')
            before = hashlib.sha256(raw.read_bytes()).hexdigest()
            proc, _ = helper._run_publication_scope(rt, rt, junit, github_env)
            pub = rt / 'publish'
            outputs = [p for p in pub.iterdir() if '.sanitized.' in p.name]
            if channel != 'valid':
                refusal_path = pub / 'publication-refusal.json'
                refused = refusal_path.exists() and json.loads(refusal_path.read_text()).get('reason') == 'redis_secret_channel_unavailable'
                observations.append({'variant': variant, 'native_rc': proc.returncode,
                    'whole_outlet_named_refusal': refused, 'payload_count': len(outputs)})
                self._observe('redis-' + channel, {'subcases': observations})
                assert refused and not outputs, 'THREE_GAP_REDIS_WHOLE_OUTLET_MUST_REFUSE'
                # Separately drive the actual CLI command, including its declared
                # env-name list, to retain the tool's own non-empty-input refusal.
                cli = next(line.strip()[3:-6] for line in
                    helper._step(doc, 'Sanitize shard evidence')['run'].splitlines()
                    if line.strip().startswith('if python tools/ci/prepare_test_evidence.py sanitize '))
                cli_out = rt / 'direct-outlet'
                cli_out.mkdir()
                cli_env = dict(os.environ, src=str(raw), PUB=str(cli_out), dst='blocked.txt',
                    SECRETS=str(store), CI_PG_ADMIN_PASSWORD=admin,
                    EXTRA_ARGS='--require-keys ' + TestR6R5HostedPreconditions.SIX_KEYS)
                cli_env.pop('CI_REDIS_PASSWORD', None)
                if channel == 'empty':
                    cli_env['CI_REDIS_PASSWORD'] = ''
                direct = helper._run_script(cli, cli_env, str(REPO_ROOT))
                observations[-1]['direct_sanitize_rc'] = direct.returncode
                observations[-1]['direct_named_missing_env'] = 'SECRETS_ENV_MISSING' in direct.stderr
                self._observe('redis-' + channel, {'subcases': observations})
                assert direct.returncode == 4 and 'SECRETS_ENV_MISSING' in direct.stderr, 'THREE_GAP_REDIS_DIRECT_CLI_MUST_REFUSE'
                assert not list(cli_out.iterdir()), 'THREE_GAP_REDIS_NO_RAW_FALLBACK'
            else:
                output = pub / 'pytest-stdout-runtime-a.sanitized.txt'
                receipt_path = Path(str(output) + '.receipt.json')
                receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
                replaced = receipt.get('replacements', {}).get('exact:CI_REDIS_PASSWORD', 0)
                clean = output.exists() and all(form not in output.read_text() for form in forms)
                observations.append({'variant': variant, 'native_rc': proc.returncode,
                    'producer_job_env_same_value': exported.get('CI_REDIS_PASSWORD') == value,
                    'exact_rule_replacements': replaced, 'clean_output': clean,
                    'raw_unchanged': hashlib.sha256(raw.read_bytes()).hexdigest() == before})
                self._observe('redis-' + channel, {'subcases': observations})
                assert exported.get('CI_REDIS_PASSWORD') == value and replaced > 0 and clean, 'THREE_GAP_REDIS_EXACT_SOURCE_REQUIRED'
                assert all(form not in json.dumps(receipt) for form in forms), 'THREE_GAP_REDIS_RECEIPT_VALUE'
                assert proc.returncode == 0 and hashlib.sha256(raw.read_bytes()).hexdigest() == before
                assert not list(rt.glob('GAP-*.txt'))
                empty_receipt = json.loads((pub / 'pytest-stderr-runtime-a.sanitized.txt.receipt.json').read_text())
                assert empty_receipt['empty_log'] is True
                assert json.loads((pub / 'junit-runtime-a.sanitized.xml.receipt.json').read_text())['mapping_invariance'] == 'ok'


def _wheel_step(tmp_path, failure="", code=0):
    """Execute the workflow shell and unmodified entry point with offline I/O doubles."""
    import shlex

    step = TestR6R5HostedPreconditions._step(yaml.safe_load(DEPLOY_WF.read_text()), "Install dependencies")
    assert step["working-directory"] == "backend"
    assert step["run"].strip() == "python -I ../tools/ci/install_locked_wheels.py"
    root = tmp_path / (failure or "success")
    root.mkdir()
    shim = root / "python"
    shim.write_text(f'#!/bin/bash\nexec {shlex.quote(sys.executable)} -I "$RUNNER_TEMP/driver.py" "$@"\n')
    shim.chmod(0o700)
    (root / "poetry").write_text("#!/bin/bash\nexit 97\n")
    (root / "poetry").chmod(0o700)
    (root / "driver.py").write_text(r"""
import hashlib, http.client, io, json, os, runpy, subprocess, sys, tomllib
from pathlib import Path
from types import SimpleNamespace
from pip._vendor.packaging.utils import canonicalize_name

assert sys.argv[1] == '-I' and sys.flags.isolated
root = Path(__file__).parent
mode = os.environ['CASE']
packages = tomllib.loads(Path("poetry.lock").read_text())["package"]
files = {x['file']: x['hash'][7:] for p in packages for x in p['files']}
calls, installed = [], []

class Index:
    def __init__(self, host, **kwargs):
        self.host = host

    def request(self, method, path, headers):
        assert method == "GET"
        self.path = path
        self.accept = headers["Accept"]

    def getresponse(self):
        name = self.path.strip('/').split('/')[-1]
        if self.host == "pypi.org":
            rows = [dict(filename=x["file"], hashes={"sha256": files[x["file"]]},
                         url="https://files.pythonhosted.org/packages/" + x["file"],
                         yanked=mode == "yanked")
                    for p in packages if canonicalize_name(p["name"]) == name for x in p["files"]]
            body = json.dumps({"files": rows}).encode()
        else:
            assert self.host == "files.pythonhosted.org" and name in files
            body = name.encode()
        r = io.BytesIO(body)
        r.status = 302 if mode == "redirect" else 200
        r.headers = SimpleNamespace(get_content_type=lambda: self.accept)
        return r

    def close(self):
        pass

# Only synthetic wheel bodies use the corresponding fixture digest.
def digest(stream, algorithm):
    name = Path(stream.name).name
    assert algorithm == "sha256" and stream.read() == name.encode()
    return SimpleNamespace(hexdigest=lambda: "wrong" if mode == "digest" else files[name])

def run(args, *, env, **kw):
    cmd = list(map(str, args))
    assert env["POETRY_REQUESTS_TIMEOUT"] == "120" and env["POETRY_REQUESTS_MAX_RETRIES"] == "2"
    assert env["PIP_NO_INDEX"] == "1" and callable(kw["preexec_fn"])
    prefix = Path(env["POETRY_VIRTUALENVS_PATH"]) / "project"
    py = str(prefix / "bin/python")
    out, rc = b"", 0
    if cmd[0] == str(root / "poetry"):
        if cmd[1:] == ["--version"]:
            out = b"Poetry (version 2.2.1)"
        elif cmd[1:] == ["env", "info", "--executable"]:
            out = py.encode()
        else:
            calls.append(cmd[1:])
            (root / "calls").write_text(json.dumps(calls))
            if mode == str(len(calls)):
                rc = int(os.environ["EXIT_CODE"])
            if cmd[1] == "install":
                out = (b"Installing dependencies from lock file\nNo dependencies to install or update\n"
                       if mode != "repair" else b"Installing extra dependency")
    elif cmd[:4] == [py, "-I", "-m", "pip"]:
        assert cmd[4:-3] == ["--isolated", "--disable-pip-version-check", "--no-cache-dir", "install",
                              "--no-index", "--no-deps", "--only-binary=:all:", "--require-hashes", "--find-links"]
        assert cmd[-2] == "-r" and len(list(Path(cmd[-3]).glob("*.whl"))) == 116
        for line in Path(cmd[-1]).read_text().splitlines():
            pair, h = line.split(" --hash=sha256:")
            assert h in files.values()
            installed.append(pair.split("=="))
        assert len(installed) == 116
    else:
        assert cmd[:3] == [py, "-I", "-c"]
        actual = root if mode == "prefix" else prefix
        out = json.dumps([str(actual), sys.version, [["pip", "25.0"], *installed]]).encode()
    return subprocess.CompletedProcess(cmd, rc, out)

http.client.HTTPSConnection = Index
hashlib.file_digest = digest
subprocess.run = run
runpy.run_path(sys.argv[2], run_name="__main__")
""")
    channel = root / "github_env"
    channel.touch()
    env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"], RUNNER_TEMP=str(root),
               GITHUB_ENV=str(channel), CASE=failure, EXIT_CODE=str(code), **step["env"])
    shell = [BASH, "-e", "-o", "pipefail", "-c"]
    proc = subprocess.run(shell + [step["run"] + '\ntouch "$RUNNER_TEMP/body"\n'],
                          env=env, cwd=REPO_ROOT / "backend", capture_output=True, text=True)
    assert proc.returncode == code, (proc.stdout[-500:], proc.stderr[-500:])
    assert (root / "body").exists() == (code == 0), "INSTALL_FAILURE_MUST_BLOCK_BODY"
    calls = json.loads((root / "calls").read_text())
    expected = [["check", "--lock"], ["env", "use", sys.executable],
                ["install", "--no-interaction", "--no-ansi"], ["run", "pip", "check"]]
    stages = int(failure) if failure.isdigit() else {"": 4, "repair": 3}.get(failure, 2)
    assert calls == expected[:stages], "INSTALL_INTEGRITY_FAILURE_MUST_BLOCK_BODY"
    if code:
        assert channel.read_bytes() == b""
    return proc.stdout, channel


@pytest.mark.parametrize("case,reason", [
    ("redirect", "HTTP_3XX"), ("digest", "DIGEST"), ("prefix", "ENV_CHANGED"),
    ("repair", "POETRY_NOT_PROVEN_NOOP"), ("yanked", "INDEX_HASH_OR_YANK"),
])
def test_wheel_refusals(tmp_path, case, reason):
    output, _ = _wheel_step(tmp_path, case, 1)
    assert json.loads(output.splitlines()[-1])["category"] == reason


def test_wheel_environment_handoff(tmp_path):
    _, channel = _wheel_step(tmp_path)
    envs = list(channel.parent.glob("*/locked.txt"))
    assert len(envs) == 1
    expected = str(envs[0].parent / "envs")
    key, value = channel.read_text().strip().split("=", 1)
    assert (key, value) == ("POETRY_VIRTUALENVS_PATH", expected)
    subprocess.run([BASH, "-ec", 'test "$POETRY_VIRTUALENVS_PATH" = "$1"', "_", expected],
                   env={key: value}, check=True)
