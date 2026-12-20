"""Every event block in the spec describes its codes, except the diagnosis blocks (see below).

`codes.parquet` descriptions come from `_metadata: _self:` templates in `event_configs.yaml`. This
checks the spec statically, without running the pipeline; `e2e_synthetic_test.py` checks the
resulting `codes.parquet`.
"""

import re
from pathlib import Path

import yaml
from sumeds.testing.contracts import UnitComponentContract

CONFIG_FP = Path(__file__).parents[1] / "src" / "ALOTT_MEDS" / "event_configs.yaml"
RESERVED = {"etl", "sources", "_defaults"}


def _events():
    cfg = yaml.safe_load(CONFIG_FP.read_text())
    for table, body in cfg.items():
        if table in RESERVED:
            continue
        for name, event in body.items():
            if not name.startswith("_"):
                yield table, name, event


def _family(code_expr: str) -> str:
    """The constant first segment of a code expression (`f"LAB//..."` -> `LAB`)."""
    return re.match(r"""^f?["']+([A-Z_]+)""", code_expr.strip()).group(1)


def test_every_family_is_described_except_diagnoses():
    """Diagnoses carry no `_metadata`: one ICD code is produced by several of the per-position blocks, and
    MEDS-Extract 0.8 rejects a code produced by two metadata-carrying templates."""
    described, undescribed = set(), set()
    for _table, _name, event in _events():
        family = _family(event["code"])
        block = event.get("_metadata", {}).get("_self", {})
        (described if "description" in block else undescribed).add(family)
    assert undescribed == {"DIAGNOSIS"}, undescribed
    assert described == {
        "HOSPITAL_ADMISSION", "HOSPITAL_DISCHARGE", "GENDER", "MARITAL_STATUS", "RACE", "ETHNICITY",
        "LANGUAGE", "BLOOD_TYPE", "ALLERGY", "FLOWSHEET", "ICU_ADMISSION", "ICU_DISCHARGE", "TRANSFER",
        "MEDICATION", "LAB", "ORDER", "MEDS_DEATH",
    }  # fmt: skip


def test_diagnosis_blocks_carry_no_metadata():
    for table, name, event in _events():
        if _family(event["code"]) == "DIAGNOSIS":
            assert "_metadata" not in event, f"{table}/{name}"


def test_constant_codes_are_plain_literals():
    """The three constant codes are plain literals (no `if $t == $t` guard): MEDS-Extract >= 0.8.1 attaches
    `_self` metadata to literal codes (mmcdermott/MEDS_extract#166), so each still carries its description."""
    literals = 0
    for table, name, event in _events():
        code = event["code"]
        if "{" in code or " if " in code:
            continue
        assert re.fullmatch(r"'([A-Z_]+)'", code), (
            f"{table}/{name}: constant code is not a plain literal: {code}"
        )
        assert event["_metadata"]["_self"]["description"], (
            f"{table}/{name}: constant code without a description"
        )
        literals += 1
    assert literals == 3


def test_death_is_the_discharge_of_an_encounter_with_a_deceased_order():
    """MEDS_DEATH is a conditional literal on the admission table, at the discharge time, emitted only where
    the join to `orders` found a "DISCHARGE DECEASED PATIENT" order (PROC_ID 10228843) in the encounter."""
    cfg = yaml.safe_load(CONFIG_FP.read_text())
    admission = cfg["emr-datasets/admission"]
    death = admission["death"]
    assert death["code"] == "'MEDS_DEATH' if $orderingOffsetDate > 0"
    assert death["time"] == admission["discharge"]["time"]
    assert death["hadm_id"] == admission["discharge"]["hadm_id"] == "$aCSN"
    assert admission["_table"]["cols"] == {"_discharge_deceased_proc_id": "10228843"}
    join = admission["_table"]["joins"]["emr-datasets/orders"]
    assert join == {
        "left_on": ["aCSN", "_discharge_deceased_proc_id"],
        "right_on": ["ordering_aCSN", "PROC_ID"],
        "cols": {"orderingOffsetDate": "count"},
    }
    # The death is the only MEDS_DEATH and the only conditional code in the spec.
    conditional = [f"{t}/{n}" for t, n, e in _events() if " if " in e["code"]]
    assert conditional == ["emr-datasets/admission/death"]


def test_unit_metadata_comes_from_the_dose_unit_columns():
    """`unit` is the recorded dose unit, on exactly the two medication blocks with a numeric dose; the release
    records no unit for flowsheets, labs or orders."""
    with_unit = {
        f"{table}/{name}": event["_metadata"]["_self"]["unit"]
        for table, name, event in _events()
        if "unit" in event.get("_metadata", {}).get("_self", {})
    }
    assert with_unit == {
        "emr-datasets/medications/medication_start": "$HV_DISCRET_DOSE_UNIT",
        "emr-datasets/medications/medication_administration": "$MAR_DOSE_UNIT",
    }


class TestUnitComponents(UnitComponentContract):
    """Each code that ends in a unit, evaluated with dftly as MEDS-Extract does (suMEDS's shared contract).

    ` mg`, `mg ` and `mg` give one code, and a blank or missing unit gives `UNK`. With
    `require_unit_in_code` (suMEDS 0.6.11), each code with `unit` metadata ends in that unit, so a
    code has one unit by construction.
    """

    spec = "ALOTT"
    expected_unit_events = (
        "emr-datasets/medications/medication_start",
        "emr-datasets/medications/medication_administration",
    )
    require_unit_in_code = True


def test_no_unit_pre_stage():
    """No stage has to find the codes whose rows mix units: every code ends in its unit."""
    assert "pre_stages" not in yaml.safe_load(CONFIG_FP.read_text())["etl"]


def test_unit_siblings_are_linked_before_suMEDS_enriches():
    post_stages = yaml.safe_load(CONFIG_FP.read_text())["etl"]["post_stages"]
    assert post_stages[0] == {
        "sumeds_link_unit_siblings": {
            "link_single_units": True,
            "unknown_unit_prefixes": ["MEDICATION//START//", "MEDICATION//MAR//"],
        }
    }
