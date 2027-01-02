"""A small server lowers what one query may use. All visitors of the demo door share one org's three slots."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("given, says", [("256MB", "244.1 MiB"), (None, "953.6 MiB")])
def test_the_operator_sets_what_a_query_may_use(given, says, tmp_path):
    code = ("import duckdb; from ironwright import sqlguard; con = duckdb.connect(); sqlguard.apply_limits(con);"
            "print(con.execute(\"select current_setting('memory_limit')\").fetchone())")
    got = run(code, given)
    assert got.returncode == 0 and says in got.stdout, got.stdout + got.stderr


@pytest.mark.parametrize("given", ["", "lots", "0MB", "1GB'; reset memory_limit; --"])
def test_a_size_that_is_not_one_stops_the_server(given):
    got = run("import ironwright.sqlguard", given)
    assert got.returncode != 0 and "IRONWRIGHT_SQL_MEMORY" in got.stderr


def run(code, given):
    env = {k: v for k, v in os.environ.items() if k != "IRONWRIGHT_SQL_MEMORY"}
    if given is not None:
        env["IRONWRIGHT_SQL_MEMORY"] = given
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
