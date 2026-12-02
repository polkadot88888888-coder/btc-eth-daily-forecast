import json, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import validate_desk as v



def _errs(lines, grade="C"):
    d = {"setups": [{"id": "x", "method": "doubletop", "status": "active", "grade": grade}],
         "mail_lines": lines}
    return [e for e in v.semantic_errors_v3(d)[0] if "mail_lines" in e]


def test_c_without_weak_is_error():
    assert _errs(["🧭 DOUBLETOP: пут-спред BTC 60k/56k до 25.12 (C)."])


def test_c_with_weak_passes():
    assert not _errs(["🧭 DOUBLETOP: слабкий сетап (C) — пут-спред BTC 60k/56k до 25.12."])


def test_b_named_passes():
    assert not _errs(["🧭 DOUBLETOP: колл-спред BTC 60k/64k до 18.12 (B, середній)."], grade="B")


def test_silent_method_passes():
    assert not _errs(["🧭 DOUBLETOP: сьогодні без угоди — тиждень ФРС."])


def test_b_without_word_is_error():
    assert _errs(["🧭 DOUBLETOP: колл-спред BTC 60k/64k до 18.12 (B)."], grade="B")


def test_b_with_word_passes():
    assert not _errs(["🧭 DOUBLETOP: колл-спред BTC 60k/64k до 18.12 (середній)."], grade="B")


def test_a_with_word_passes():
    assert not _errs(["🧭 DOUBLETOP: колл-спред BTC 60k/64k до 18.12 (сильний)."], grade="A")
