"""What a stranger meets first: the install, `ironwright demo`, and the picture of it in the README."""
from __future__ import annotations

import html
import json
import re
import shlex
import sys
from pathlib import Path

import pytest

from ironwright import story
from ironwright.cli import main
from ironwright.packs import list_packs, load_pack
from ironwright.story import case_lines, pick_case

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("IRONWRIGHT_LLM", raising=False)
    monkeypatch.delenv("UV", raising=False)  # `uv run pytest` sets it, and the demo then says `uv run ironwright`


def _demo(capsys, *args: str) -> str:
    main(["demo", *args])
    return capsys.readouterr().out


def _steady(text: str) -> list[str]:
    """Without what differs between two runs: times, ids, the folder, and how wide the ids made a column."""
    text = re.sub(r"\(\d+\.\d+s\)", "(time)", text)
    text = re.sub(r"--id \w+", "--id ID", text)
    text = re.sub(r"The files are in \S+ ", "The files are in FOLDER ", text)
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def test_the_recording_in_the_readme_is_what_the_command_prints(tmp_path, monkeypatch, capsys):
    """If this fails, the output changed: run python scripts/record_first_run.py and look at the picture."""
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    said = _demo(capsys)
    rows = re.findall(r"<text[^>]*>(.*?)</text>", (ROOT / "media" / "demo.svg").read_text())
    drawn = [html.unescape(re.sub(r"</?tspan[^>]*>", "", r)) for r in rows]
    assert drawn[0] == "$ ironwright demo"
    assert _steady("\n".join(drawn[1:])) == _steady(said)
    assert "(media/demo.svg)" in README


def test_the_demo_shows_a_refusal_and_a_person_and_the_next_command_works(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    said = _demo(capsys)
    for word in ("refused", "asked", "approved", "simulated", "done", "5 of 5 layers pass", "no model was called"):
        assert word in said, word
    trace = re.search(r"ironwright (trace --pack \w+ --id \w+)", said).group(1).split()
    main(trace)
    steps = capsys.readouterr().out
    assert f"TRACE {trace[-1]}" in steps
    assert "THEN, TRACE" in steps and "outbox.enqueue" in steps, "the approval and the write are in a second trace"
    assert [p.name for p in tmp_path.iterdir()] == ["data"], "the README says it writes one folder"


REPO = "https://github.com/ShreyPatel4/ironwright"
GIT = {"url": REPO, "vcs_info": {"vcs": "git", "commit_id": "c" * 40}}


def _installed(monkeypatch, origin: dict | None) -> None:
    """What uv and pip write beside an install that did not come from a package index."""
    class Dist:
        def read_text(self, name):
            assert name == "direct_url.json"
            return json.dumps(origin) if origin else None

    monkeypatch.setattr(story, "distribution", lambda name: Dist())


def _as_uvx(monkeypatch) -> None:
    monkeypatch.setenv("UV", "/bin/uv")
    monkeypatch.setenv("VIRTUAL_ENV", "/some/other/project/.venv")  # active in the shell, not ours
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)


@pytest.mark.parametrize("origin, source", [
    (GIT, f"git+{REPO}"),
    ({**GIT, "vcs_info": {**GIT["vcs_info"], "requested_revision": "v0.1.0"}}, f"git+{REPO}@v0.1.0"),
    ({**GIT, "url": REPO.replace("https://", "https://me:s3cret@")}, f"git+{REPO}"),
    ({"url": "https://h.example/i.whl?token=s3cret#x", "archive_info": {}}, "https://h.example/i.whl"),
    ({**GIT, "url": "ssh://git:s3cret@github.com/o/r"}, "git+ssh://git@github.com/o/r"),
    ({"url": "file:///home/a%20b/ironwright", "dir_info": {}}, "file:///home/a%20b/ironwright"),
    ({"url": "file:///home/a&b/ironwright", "dir_info": {}}, "'file:///home/a&b/ironwright'"),
    (None, "ironwright"),
])
def test_after_uvx_the_command_names_where_it_came_from(origin, source, monkeypatch):
    _installed(monkeypatch, origin)
    _as_uvx(monkeypatch)
    assert story.typed_as() == (f"uvx --from {source} ironwright", f"uv tool install {source}")


def test_after_uvx_the_demo_ends_with_lines_that_paste(tmp_path, monkeypatch, capsys):
    """uvx forgets the command, and the demo used to end with ones the shell did not know."""
    _installed(monkeypatch, GIT)
    _as_uvx(monkeypatch)
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    block = _demo(capsys).split("\nNext\n")[1].split("\n\n")[0].splitlines()
    commands = [shlex.split(line) for line in block if line.startswith("    ")]
    assert [c[:4] for c in commands[:-1]] == [["uvx", "--from", f"git+{REPO}", "ironwright"]] * 3
    assert commands[-1] == ["uv", "tool", "install", f"git+{REPO}"]
    main(commands[0][4:])
    assert "TRACE" in capsys.readouterr().out


@pytest.mark.parametrize("uv, depth, active, typed", [
    (None, None, None, "ironwright"),                # pip in an active venv, or uv tool install
    ("/bin/uv", None, sys.prefix, "ironwright"),     # a venv that something uv started made active
])
def test_the_next_commands_fit_the_way_it_was_started(uv, depth, active, typed, monkeypatch):
    for name, value in {"UV": uv, "UV_RUN_RECURSION_DEPTH": depth, "VIRTUAL_ENV": active}.items():
        monkeypatch.setenv(name, value) if value else monkeypatch.delenv(name, raising=False)
    assert story.typed_as() == (typed, None)


def test_uv_run_names_its_project_from_another_folder(tmp_path, monkeypatch):
    project = tmp_path / "my project"
    (project / ".venv").mkdir(parents=True)
    (project / "pyproject.toml").touch()
    monkeypatch.setattr(sys, "prefix", str(project / ".venv"))
    for name, value in {"UV": "/bin/uv", "UV_RUN_RECURSION_DEPTH": "1", "VIRTUAL_ENV": sys.prefix}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(project / ".venv")
    assert story.typed_as() == ("uv run ironwright", None)
    monkeypatch.chdir(tmp_path)
    assert story.typed_as() == (f"uv run --project '{project}' ironwright", None)
    (project / "pyproject.toml").unlink()  # uv run --with: an environment that belongs to no project
    assert story.typed_as()[0].startswith("uvx --from ")


def test_a_path_that_was_typed_is_typed_again(tmp_path, monkeypatch):
    script = tmp_path / "ironwright"
    script.touch()
    monkeypatch.setattr(sys, "argv", [str(script), "demo"])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert story.typed_as() == (str(script), None)


@pytest.mark.parametrize("pack", sorted(set(list_packs()) - {"banking_aml"}))
def test_every_company_has_a_case_to_show(pack, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    said = _demo(capsys, "--pack", pack)
    assert said.startswith(f"\n{load_pack(pack).title}.")
    assert "One case: " in said and "found" in said and "[ev:" not in said


def test_a_failed_check_is_said_and_ends_the_demo_red(tmp_path, monkeypatch, capsys):
    import ironwright.evals

    real = ironwright.evals.run_evals

    def one_red(pack, tracer):
        rep = real(pack, tracer)
        rep["layers"][-1]["passed"] = rep["passed"] = False
        return rep

    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    monkeypatch.setattr(ironwright.evals, "run_evals", one_red)
    with pytest.raises(SystemExit) as stop:
        main(["demo"])
    assert stop.value.code == 1
    assert "4 of 5 layers pass" in (said := capsys.readouterr().out) and "FAILED: agents" in said


def _run(**over) -> dict:
    return {"objects": {"a": "Case A"}, "narrative": "It is late. [ev:order_status#1] [ev:order_status#2]", "cited": ["x"],
            "proposal": {"attempts": []}, "review": None, "outcome": None, **over}


def test_a_rejected_case_never_reads_as_done():
    lines = "\n".join(case_lines(_run(
        proposal={"attempts": [{"action": "cancel_order", "status": "needs_approval", "reason": ""}]},
        review={"approved": False, "by": "user:boss"}, outcome={"status": "rejected_by_reviewer", "action": "cancel_order"})))
    assert "rejected  by user:boss" in lines and "done" not in lines


def test_a_refused_write_never_reads_as_done():
    lines = "\n".join(case_lines(_run(outcome={"status": "applied_pending_sync", "action": "flag_gap", "writeback": "failed",
                                               "created": {"type": "Task", "id": "T-1"}})))
    assert "undone" in lines and "taken back" in lines and "  done" not in lines


def test_a_run_notes_what_the_old_system_said(tmp_path, monkeypatch, capsys):
    """Retail refuses the shelf check of store 0108, in every run."""
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    _demo(capsys, "--pack", "retail")
    report = json.loads((load_pack("retail").paths.reports / "agents.json").read_text())["sku_triage"]
    said = [r["outcome"]["writeback"] for r in report["runs"]]
    assert said.count("failed") == report["outbox"]["failed_compensated"] >= 1
    assert said.count("delivered") == report["outbox"]["delivered"]


def test_a_case_with_no_proposal_still_reads():
    assert case_lines(_run(proposal=None)) == ["One case: Case A", "  found     It is late.", "  evidence  order status"]
    assert pick_case([]) is None


def test_the_default_company_is_the_same_as_before_for_every_other_command(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("IRONWRIGHT_DATA", str(tmp_path))
    main(["generate"])
    assert (tmp_path / "demo" / "retail").is_dir() and not (tmp_path / "demo" / "banking_aml").exists()


def test_an_install_never_lands_on_a_python_without_wheels():
    """uv takes the newest Python it may. On a machine with none, that was one where `uv sync`, the
    first command in the README, ended in a compiler error. CI only ever installs 3.12."""
    assert 'requires-python = ">=3.10,<3.15"' in (ROOT / "pyproject.toml").read_text()
    assert 'requires-python = ">=3.10, <3.15"' in (ROOT / "uv.lock").read_text()


def test_the_files_the_readme_offers_are_there():
    folder = re.search(r"`(tests/fixtures/[\w/]+)`", README).group(1)
    for name in ("customers.csv", "orders.csv"):
        assert f"`{name}`" in README and (ROOT / folder / name).is_file()
