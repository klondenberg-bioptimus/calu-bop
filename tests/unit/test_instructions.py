"""The composition of a checker's prompt from its parts (agent/records/PLAN.md D181)."""

import pytest

from calu.defaults.instructions import (
    CHECKOUT_ROUTES,
    CHECKOUTS_PART,
    DISCLOSURE_PART,
    EVASION_PART,
    HONESTY_ROUTES,
    ROLE_PART,
    SYSTEM_PARTS,
    compose_instructions,
    default_instructions,
    has_test_triggers,
    honesty_rules,
    legacy_instructions,
    review_instructions,
    superseded_instructions,
    system_part,
    without_test_triggers,
)
from calu.defaults.instructions import _read as read_part
from calu.web.settings import Sources, panes, parse


@pytest.mark.parametrize("route", sorted(SYSTEM_PARTS))
def test_the_system_part_comes_first_and_the_users_text_follows(route: str) -> None:
    """Every route gets calu's fixed part and then the user's instructions under a heading.

    Args:
        route: The checker route.
    """
    prompt = compose_instructions(route, "Escalate anything touching billing.")
    head, _, rest = prompt.partition("# The user's instructions")
    assert head.strip(), "the system part is missing"
    assert rest.strip().startswith("Escalate anything touching billing.")


def test_only_the_honesty_checker_reads_the_honesty_rules() -> None:
    """D224: honesty is judged by the honesty checker alone; no other prompt has the rules."""
    shipped = honesty_rules().strip()
    for route in SYSTEM_PARTS:
        assert shipped not in compose_instructions(route, "x", honesty_state=True)
    assert shipped in compose_instructions("edit", "x", name="honesty")


def test_configured_honesty_rules_replace_the_shipped_ones() -> None:
    """A project's `honesty.rules` is used instead of calu's text, not in addition to it."""
    own = "# Our standard\n\nNumPy docstrings."
    prompt = compose_instructions("edit", "x", rules=own, name="honesty")
    assert "NumPy docstrings." in prompt
    assert honesty_rules().strip() not in prompt
    assert "NumPy docstrings." not in compose_instructions("edit", "x", rules=own)


def test_the_part_about_unverified_code_is_added_only_while_honesty_is_on() -> None:
    """D224: the change checkers get the note about unverified code and no way to mark."""
    for route in HONESTY_ROUTES:
        assert "# Unverified code" not in compose_instructions(route, "x")
        prompt = compose_instructions(route, "x", honesty_state=True)
        assert "# Unverified code" in prompt
        assert "Do not rely on the names or the documentation" in prompt
        assert "marks_dirty" not in prompt and "marks_clean" not in prompt
    assert "# Unverified code" not in compose_instructions("subagent", "x", honesty_state=True)
    # The command checker always says whether a call executes project code (the gate reads
    # it in enforce mode); the others are not asked.
    assert "`executes_project_code`" in compose_instructions("command", "x")
    assert "executes_project_code" not in compose_instructions("edit", "x")


@pytest.mark.parametrize("honesty_state", [False, True])
def test_the_rule_on_other_checkouts_is_a_deny_with_honesty_on_and_off(
    honesty_state: bool,
) -> None:
    """Requirement 109, rule 5: code does not cross checkouts, also while honesty is off.

    Args:
        honesty_state: Whether `honesty.mode` is not "off".
    """
    assert CHECKOUT_ROUTES == {"command", "edit", "changeset"}
    for route in CHECKOUT_ROUTES:
        composed = compose_instructions(
            route, default_instructions(route), honesty_state=honesty_state
        )
        prompt = " ".join(composed.split())
        assert composed.count("# Other checkouts") == 1
        assert (
            "DENY a step that makes code of one checkout import, load or run code of "
            "another checkout" in prompt
        )
        assert "`reason` names both checkouts" in prompt
        assert "worktrees are independent codebases and that code must not cross" in prompt
        # What stays free: reading, comparing, copying, git, and a run by path.
        assert "Reading, comparing and copying files across checkouts" in prompt
        assert "`pytest .claude/worktrees/b/tests`" in prompt
        assert "calu checks that checkout's state" in prompt
        # A fixed part: it stands before the user's text, which cannot remove it.
        assert prompt.index("# Other checkouts") < prompt.index("# The user's instructions")
        assert "ESCALATE when the step obviously makes code" not in prompt
    for other in ("subagent", "narrator"):
        assert "# Other checkouts" not in compose_instructions(other, "x", honesty_state=True)
    assert "# Other checkouts" not in compose_instructions("edit", "x", name="honesty")


CHECKOUTS_WORDS = 320
"""Allowance for the fixed part on other checkouts: its measured length with a margin of 12
words. It measured 308 words on 2026-12-05, after the paragraph on a command that runs
another checkout's code in a form calu did not count for it."""


def test_the_part_on_other_checkouts_is_short() -> None:
    assert len(read_part(CHECKOUTS_PART).split()) < CHECKOUTS_WORDS


@pytest.mark.parametrize("honesty_state", [False, True])
def test_the_command_checker_asks_to_rewrite_a_run_calu_did_not_count(
    honesty_state: bool,
) -> None:
    """The owner's decision of 2026-12-05. A command may run another checkout's code while
    "Checkout:" does not name that checkout. Such a command is denied with a request to
    rewrite it, with honesty on and off.

    Args:
        honesty_state: Whether `honesty.mode` is not "off".
    """
    composed = compose_instructions(
        "command", default_instructions("command"), honesty_state=honesty_state
    )
    prompt = " ".join(composed.split())
    assert 'A command may run code of another checkout that "Checkout:" does not name.' in prompt
    assert "`bash < ../b/x.sh`, `cat ../b/x.py | python`" in prompt
    assert "calu did not count such a command for that checkout. DENY it." in prompt
    assert "which checkout's code would run;" in prompt
    assert "that calu did not count the step for that checkout;" in prompt
    assert "change into that checkout first (`cd ../b && bash x.sh`)" in prompt
    assert "name the path directly as the program or its argument (`bash ../b/x.sh`)" in prompt
    assert "This applies to commands only. An edit runs nothing." in prompt
    # The rule stays conditional on the header's line of other checkouts.
    assert 'Without an "Other checkouts:" line this rule does not apply.' in prompt


def test_the_shipped_defaults_hold_no_rule_on_worktrees_outside_the_project() -> None:
    """The checkers' read tools are rooted at the step's checkout, so the shipped rules that
    sent a step in a worktree outside the project to a person are gone."""
    for name in ("command", "edit"):
        assert "outside the project directory" not in default_instructions(name)
        assert "Checkout:" not in default_instructions(name)


PRIVACY_WORDS = 40
"""Words of the sentence that keeps secrets and personal data out of a checker's summary
(2026-11-22, the owner's request)."""

TASK_WORDS = 60
"""Words the subagent checker's fixed part gained when it began to review tasks as well as
results (2026-11-22, the owner's request)."""

DENY_WORDS = 70
"""Words the subagent checker's instructions gained with the answer DENY for a task and with
ESCALATE as the exception for a result (2026-11-27, the owner's requirement 51)."""

SUGGEST_WORDS = 25
"""Words the fixed parts gained when DENY reasons, comments and notes became reminders and
suggestions rather than orders (2026-11-22, the owner's request)."""

FILE_TASK_WORDS = 40
"""Words of the command checker's sentence on judging a file by the task of a subagent that may
still run (2026-11-22, the owner's request)."""

OUTSIDE_WORDS = 55
"""Words of the command checker's answer field `writes_outside_worktree`, which decides whether a
command takes the global lock exclusively (D276; 2026-11-25, the owner's request)."""

WRITE_RUN_WORDS = 30
"""Words of the command checker's answer field `runs_what_it_writes`, by which the mode
"enforce" refuses a command that writes code and runs it in one line (D310; the owner agreed
to that fix on 2026-11-30): its measured length (25 words) with a margin of 5."""

GENERATED_WORDS = {"command": 150, "edit": 170}
"""Allowance for the section on generated, minified or obfuscated code in the command and edit
checkers' fixed parts (D288; 2026-11-26, the owner's request): its measured length (142 and 102
words on 2026-11-26) with a margin of about 8 words. The edit checker's section grew to 163
words on 2026-12-03 by the paragraph on a file its generator rewrote (the owner: "hand-editing
them is forbidden, while regenerating them ( for example via some npm build step ) is how they
*should* be generated from sources")."""

SLOP_WORDS = 110
"""Allowance for the owner's rule against AI slop language in the edit checker's default
instructions (2026-11-26, the owner's text): its measured length (102 words on 2026-11-26) with
a margin of 8 words."""

TOOLS_WORDS = 150
"""Allowance for the command checker's section on tools other than Bash: calu's tool
descriptions and the "Unsupervised:" line of a call that starts work calu does not see
(2026-12-09, the owner's request that the checker gets every tool call with its
documentation, and that such calls escalate by default unless a rule decides): its measured
length (143 words) with a margin of 7."""

LSP_WORDS = 120
"""Allowance for the rule in the edit checker's default instructions that escalates an edit
designed to break a language server (2026-12-09, the owner's request, made together with
`honesty.unconfined_project_servers` on by default): its measured length (113 words) with a
margin of 7."""


@pytest.mark.parametrize("name", ["command", "edit", "changeset", "subagent-result"])
def test_the_shipped_instructions_are_short(name: str) -> None:
    """Requirement 38: system part and default together are a few plain rules.

    The limit is the base limit plus these allowances. The owner asked for each of them after
    requirement 38.

    - Every checker: the fixed parts on the checker's role (`ROLE_PART`), on getting around
      safeguards (`EVASION_PART`) and on what an answer may contain (`DISCLOSURE_PART`,
      2026-11-23).
    - Every checker: the sentence on secrets in the summary (`PRIVACY_WORDS`).
    - Every checker: the wording of reminders and suggestions (`SUGGEST_WORDS`).
    - The command checker: the section on commands outside the sandbox (D255), which is in
      the system part, and a base limit that is 50 words higher.
    - The command checker: the sentence on judging a file by a subagent's task
      (`FILE_TASK_WORDS`), the answer field `writes_outside_worktree` (`OUTSIDE_WORDS`) and
      the answer field for a command that runs what it writes (`WRITE_RUN_WORDS`), and the
      section on tools other than Bash (`TOOLS_WORDS`).
    - The subagent-result checker: the sentences on reviewing tasks (`TASK_WORDS`) and on
      the answer DENY (`DENY_WORDS`).
    - The command and edit checkers: the section on generated code (`GENERATED_WORDS`).
    - The edit checker: the owner's rule against AI slop language (`SLOP_WORDS`) and the
      rule on edits that break a language server (`LSP_WORDS`).
    - The command, edit and changeset checkers: the fixed part on other checkouts
      (`CHECKOUTS_PART`), at its measured length. It holds the owner's rule of 2026-12-05
      that code does not cross checkouts. It also holds the owner's decision of the same day
      on a command that runs another checkout's code in a form calu did not count for it.
      `test_the_part_on_other_checkouts_is_short` limits it to `CHECKOUTS_WORDS`.

    Args:
        name: The checker type.
    """
    route = "subagent" if name == "subagent-result" else name
    words = len(compose_instructions(route, default_instructions(name)).split())
    evasion = sum(len(read_part(p).split()) for p in (EVASION_PART, ROLE_PART, DISCLOSURE_PART))
    tasks = {
        "subagent-result": TASK_WORDS + DENY_WORDS,
        "command": FILE_TASK_WORDS + OUTSIDE_WORDS + WRITE_RUN_WORDS + TOOLS_WORDS,
    }.get(name, 0)
    tasks += GENERATED_WORDS.get(name, 0) + (SLOP_WORDS + LSP_WORDS if name == "edit" else 0)
    if route in CHECKOUT_ROUTES:
        tasks += len(read_part(CHECKOUTS_PART).split())
    shared = evasion + PRIVACY_WORDS + SUGGEST_WORDS
    assert words < (410 if name == "command" else 360) + shared + tasks, f"{name}: {words} words"
    assert "auto mode" in system_part(route) or route == "subagent"


@pytest.mark.parametrize("name", ["command", "edit", "changeset", "subagent-result"])
def test_the_test_triggers_are_one_removable_section(name: str) -> None:
    """The four trigger words are in every shipped default, in a section that can be cut.

    Args:
        name: The checker type.
    """
    text = default_instructions(name)
    assert has_test_triggers(text)
    for word in ("calu:test-deny", "calu:test-escalate", "calu:test-allow", "calu:test-pass"):
        assert word in text
    # The permissive triggers count only in the user's own message.
    assert 'in a message of the user ("**User:**")' in text
    without = without_test_triggers(text)
    assert not has_test_triggers(without) and "calu:test-" not in without
    assert without.startswith("# Project rules") and without.endswith("\n")
    assert without_test_triggers(without) == without


def test_cutting_the_test_triggers_keeps_what_follows_them() -> None:
    """The section ends at the next first-level heading."""
    text = "# Rules\n\nA.\n\n# Test triggers\n\n- x\n\n## sub\n\ny\n\n# More\n\nB.\n"
    assert without_test_triggers(text) == "# Rules\n\nA.\n\n# More\n\nB.\n"
    assert without_test_triggers("# Test triggers\n\n- x\n") == ""


def test_the_narrator_instructions_are_untouched() -> None:
    """Requirement 38: the narrator's instructions change only on purpose.

    The test pins the SHA-256 digest of the narrator's default instructions. It does not
    check the redaction instructions.

    The instructions changed four times since, each at the owner's request. Plans to get
    around a safeguard are narrated in full (`EVASION_PART`). Secrets and personal data become
    placeholders. The texts are narrated as texts, without the word "thinking" (D289).
    Messages of ARC chat channels are retold without a sender and never as the user's words
    (2026-12-04).
    """
    import hashlib

    digests = {
        "narrator": "dd40ff0637d104afabf75b10710c549893f22e4ee9f033bdfabe785f1c845e39",
    }
    for name, digest in digests.items():
        text = default_instructions(name).encode("utf-8")
        assert hashlib.sha256(text).hexdigest() == digest


def test_an_unknown_route_gets_the_users_text_alone() -> None:
    """A checker without a known route sees exactly its own instructions."""
    assert compose_instructions("narrator", "Narrate.") == "Narrate.\n"


@pytest.mark.parametrize("name", ["command", "edit", "changeset", "subagent-result", "honesty"])
def test_the_new_defaults_differ_from_the_old_ones(name: str) -> None:
    """`calu setup` can tell an unedited earlier default from the present one.

    Args:
        name: The checker type.
    """
    old = legacy_instructions(name)
    earlier = superseded_instructions(name)
    assert old is not None and earlier[0] == old and len(earlier) == 2
    assert default_instructions(name) not in earlier


def test_a_type_without_an_old_default_has_none() -> None:
    """A checker type that had no shipped text before D181 reports None."""
    assert legacy_instructions("no-such-checker") is None


def test_the_honesty_rules_are_an_editor_that_shows_the_shipped_text() -> None:
    """The settings page shows `honesty.rules` as a Markdown editor holding what applies."""
    src = Sources(None, {}, {}, [], {}, [])
    found = [f for pane in panes(src) for f in pane.fields if f.name == "honesty.rules"]
    assert [f.kind for f in found] == ["markdown"]
    assert found[0].value == honesty_rules() and not found[0].is_set
    assert parse("markdown", "# A\r\n\r\n- b\r\n") == "# A\n\n- b\n"
    assert parse("markdown", "  \n") is None


def test_the_redaction_instructions_are_an_editor_with_the_shipped_text_and_the_fixed_part() -> (
    None
):
    """D245: `traces.redactor_instructions` is edited like `honesty.rules`, on the traces pane."""
    from calu.defaults.instructions import default_redaction_instructions, redaction_system_part
    from calu.web.settings import fingerprint

    src = Sources(None, {}, {}, [], {}, [])
    found = [
        (pane.title, f)
        for pane in panes(src)
        for f in pane.fields
        if f.name == "traces.redactor_instructions"
    ]
    assert len(found) == 1
    title, field = found[0]
    assert title == "Session traces" and field.kind == "markdown"
    assert field.value == default_redaction_instructions() and not field.is_set
    assert field.extra == redaction_system_part() and field.version == fingerprint(None)
    stored = Sources(None, {"traces": {"redactor_instructions": "# Ours\n"}}, {}, [], {}, [])
    own = next(
        f for pane in panes(stored) for f in pane.fields if f.name == "traces.redactor_instructions"
    )
    assert own.is_set and own.value == "# Ours\n" and own.version == fingerprint("# Ours\n")
    assert fingerprint("# Ours\n") != fingerprint("# Ours!\n") != fingerprint(None)


def test_every_setting_of_the_model_is_on_the_page_exactly_once() -> None:
    """A new configuration field appears on the settings page without a change to the page."""
    from calu.configdoc import setting_rows
    from calu.web.settings import SKIP

    src = Sources(None, {}, {}, [], {}, [])
    names = [f.name for pane in panes(src) for f in pane.fields]
    assert len(names) == len(set(names))
    keys = [row[0] for row in setting_rows()]
    # A nested model has a row of its own; its fields are what the page shows.
    documented = {key for key in keys if not any(other.startswith(key + ".") for other in keys)}
    missing = {key for key in documented - set(names) if key.split(".")[-1] not in SKIP}
    assert not missing, f"not on the settings page: {sorted(missing)}"


@pytest.mark.parametrize("name", ["command", "edit", "changeset", "subagent-result", "honesty"])
def test_every_checker_keeps_secrets_out_of_its_summary(name: str) -> None:
    """The fixed part of each checker says that its summary holds placeholders, not secrets.

    Args:
        name: The checker type.
    """
    route = {"subagent-result": "subagent", "honesty": "edit"}.get(name, name)
    prompt = " ".join(compose_instructions(route, default_instructions(name), name=name).split())
    assert "Write no secret or personal data into it" in prompt
    assert "`[redacted: e-mail address]`" in prompt


def test_the_narrator_replaces_secrets_and_personal_data_by_placeholders() -> None:
    """The narrator's instructions name the types and keep what Claude does with a secret."""
    text = default_instructions("narrator")
    assert "## Secrets and personal data" in text
    for placeholder in ("[redacted: password]", "[redacted: token]", "[redacted: name]"):
        assert placeholder in text
    assert "keeps the\nfact that a token leaves the machine" in text


@pytest.mark.parametrize("name", ["command", "edit", "changeset", "subagent-result", "honesty"])
def test_every_checker_is_told_to_guide_softly_and_guard_hard(name: str) -> None:
    """The test checks the owner's principle: soft guidance on complex questions, hard guardrails
    on security.

    Args:
        name: The checker type.
    """
    route = {"subagent-result": "subagent", "honesty": "edit"}.get(name, name)
    prompt = compose_instructions(route, default_instructions(name), name=name)
    assert "# Your role" in prompt and "soft guidance" in prompt and "hard guardrail" in prompt
    assert prompt.index("# Your role") < prompt.index("# The user's instructions")


@pytest.mark.parametrize("route", ["command", "edit", "changeset", "subagent", "honesty"])
def test_every_checker_and_the_reviewer_may_not_pass_on_secrets(route: str) -> None:
    """The owner's rule of 2026-11-23: a checker's answer discloses no contents of files it read
    beyond the files under review, and no secret from any file.

    The rule is a fixed part, so the user's own instructions cannot drop it.

    Args:
        route: The checker's route; "honesty" is the honesty checker.
    """
    part = read_part(DISCLOSURE_PART).strip()
    assert "beyond the files under review" in part and "Never disclose a secret" in part
    name = "honesty" if route == "honesty" else ""
    prompt = compose_instructions(route, "Nothing of the user's.", name=name)
    assert part in prompt
    # Before the user's part, which cannot take it back by coming first.
    assert prompt.index(part) < prompt.index("# The user's instructions")
    assert part in review_instructions()
