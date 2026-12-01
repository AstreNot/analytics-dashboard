import csv
import subprocess
import sys

import pytest

import model


def pytest_sessionstart(session):
    if not (model.DATA / "truth.csv").exists():  # the generator is deterministic, so this is safe
        subprocess.run([sys.executable, str(model.HERE / "generate_data.py")], check=True)


def read_csv(name):
    with open(model.DATA / name, newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="session")
def con():
    return model.build()


@pytest.fixture(scope="session")
def truth():
    return {(r["customer"], int(r["month"])): (int(r["complete"]), int(r["sell_out"])) for r in read_csv("truth.csv")}
