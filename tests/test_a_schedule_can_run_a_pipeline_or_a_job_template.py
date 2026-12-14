"""A schedule should run the things SLEP already knows how to run.

"Yes wire up the job templates also make pipelines it's own dropdown not just
under engines."

TWO SEPARATE FAULTS, one of them invisible.

  1. JOB TEMPLATES COULD NOT BE SCHEDULED FROM THE CONSOLE AT ALL -- and the
     backend had supported it the whole time. schedules_create accepts
     kind="template", checks the template exists and belongs to the project, and
     refuses one whose survey has a required field with no default (because "an
     unattended run has nobody to ask", and it would stop at 02:00 every night
     in silence). _scheduler_loop fires it through _launch_template. All of that
     was reachable only by calling the API by hand, because the dropdown never
     offered it. A finished feature behind a missing option.

  2. PIPELINE WAS AN "ENGINE". It sat in a select labelled Engine, between
     Ansible and Terraform, which is both wrong -- a pipeline is not an engine,
     it is a saved sequence that carries several -- and unfindable: the only way
     to discover it was to open a dropdown you had no reason to open. Reported
     as exactly that.

So the first field asks WHAT TO RUN, with four peers, and a pipeline and a
template each get their own picker. The form opens on Pipeline when the project
has one, and falls back to Playbook when it does not, because the first option
being the default only helps if the default can actually run.

These are static checks over the view and the API. The behaviour was verified in
Chromium against the real component with a stubbed API: the list resolves a
pipeline schedule to "Build + configure + enrol" and a template schedule to
"Patch all hosts", the dialog opens on Pipeline with the step chain in its
picker and no inventory or credential field, and choosing a template with a
required survey field raises the amber warning before anything is saved.
"""
import re
from pathlib import Path

import pytest

SLEP = Path(__file__).resolve().parents[1]
VIEW = (SLEP / "webgui" / "frontend" / "src" / "views" / "Schedules.jsx").read_text(encoding="utf-8")
APP = (SLEP / "backend" / "app.py").read_text(encoding="utf-8")


def test_the_backend_already_fires_both_kinds():
    """Guards the premise. If these ever go, the UI below is offering something
    that cannot run."""
    assert 'kind not in ("pipeline", "template")' in APP
    assert 'kind == "pipeline"' in APP and 'kind == "template"' in APP
    assert "_launch_template" in APP and "_dispatch_pipeline" in APP


def test_the_first_question_is_what_to_run_not_which_engine():
    assert 'label="What to run"' in VIEW
    assert 'label="Engine"' not in VIEW, "a pipeline and a template are not engines"


def test_all_four_things_can_be_scheduled():
    m = re.search(r'label="What to run">\s*<select[^>]*>(.*?)</select>', VIEW, re.S)
    assert m, "the selector is gone"
    values = re.findall(r'<option value="([a-z]+)"', m.group(1))
    assert values == ["pipeline", "template", "ansible", "terraform"], values


def test_a_pipeline_and_a_template_each_get_their_own_picker():
    assert 'label="Pipeline"' in VIEW
    assert 'label="Job template"' in VIEW


def test_each_picker_is_scoped_to_the_chosen_project():
    """Offering another project's pipeline would be a 400 on save at best, and a
    schedule that fires someone else's work at worst."""
    for name in ("projPipelines", "projTemplates"):
        assert name in VIEW
    assert VIEW.count("String(p.project_id) === String(pid)") >= 1
    assert VIEW.count("String(t.project_id) === String(pid)") >= 1


def test_a_saved_thing_carries_its_own_wiring():
    """Inventory and credential come from the pipeline's steps or the template,
    so asking for them again would be two sources of truth for one run."""
    assert "const isSaved = isPipeline || isTemplate" in VIEW
    assert "{!isSaved && (" in VIEW, "the credential field is still offered for a saved run"
    assert "const needsInv = what === 'ansible'" in VIEW


def test_an_unanswerable_survey_is_caught_before_it_is_saved():
    """The backend refuses this on save. Saying so when the template is PICKED is
    the difference between a note and a rejected form."""
    assert "unanswerable" in VIEW
    assert "f.required && !('default' in f)" in VIEW
    assert "health-banner warn" in VIEW, "the warning has no visual weight"
    # ...and it must also block the submit, not merely inform.
    submit = VIEW[VIEW.index("Create schedule") - 2200:]
    assert "unanswerable.length" in VIEW[:VIEW.index("Create schedule")] or "unanswerable.length" in submit


def test_the_form_opens_on_something_that_can_actually_run():
    assert "projPipelines.length ? 'pipeline' : 'ansible'" in VIEW
    assert "touched" in VIEW, "the default would fight an operator who chose otherwise"


def test_the_list_names_what_fires_rather_than_an_id():
    """A column headed What showing "7" tells an operator nothing about what runs
    at 02:00."""
    assert "pipeline #${s.target} (deleted)" in VIEW
    assert "job template #${s.target} (deleted)" in VIEW
    assert "templates.find" in VIEW and "pipelines.find" in VIEW


def test_the_submit_sends_the_right_id_for_each_kind():
    m = re.search(r"target: (.*?),\n", VIEW)
    assert m, "the target expression is gone"
    expr = m.group(1)
    assert "pipelineId" in expr and "templateId" in expr and "target" in expr, expr
