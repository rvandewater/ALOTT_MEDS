"""End-to-end run of the shipped ETL over a tiny, fully synthetic ALOTT-shaped input.

This distribution is `event_configs.yaml` and `sumeds_rules.yaml` plus the entry-point registrations
that name them `ALOTT`. This test covers the
ETL: that `meds-extract-run spec=ALOTT` resolves that registration, runs the pipeline over raw tables
laid out the way the spec expects, and leaves a well-formed MEDS cohort behind. Driving it through the
registered name rather than a path is deliberate: it makes this test cover the registration too. It
leaves out the spec's suMEDS enrichment stage (`skip_stages=[sumeds_enrich]`), which would otherwise
fetch ontology packs; `test_run_with_enrichment.py` runs it over the same input, offline.

ALOTT has no public demo release, so the input is generated here: every table the spec reads, with
the columns it reads, filled with made-up values. Nothing in it is derived from the real dataset. It
checks the spec's *mechanics* (column references, date+time recombination, parsing), not that the
published release still matches the spec — only a run over the real files can do that.
"""

import json
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path
from tempfile import TemporaryDirectory

import polars as pl
import pyarrow.parquet as pq
from meds import CodeMetadataSchema, DataSchema

SPEC = "ALOTT"
RELEASE = "1.0.0"
N_SUBJECTS = 10


def _visit_rows(subject: int) -> dict:
    """The two IDs and an admission-day date every per-visit table hangs off."""
    return {"aMRN": subject, "aCSN": 1000 + subject, "day": f"2020-01-{subject + 1:02d}"}


def write_synthetic_input(root: Path) -> None:
    emr = root / "emr-datasets"
    emr.mkdir(parents=True)
    visits = [_visit_rows(s) for s in range(1, N_SUBJECTS + 1)]
    ids = {"aMRN": [v["aMRN"] for v in visits], "aCSN": [v["aCSN"] for v in visits]}
    days = [v["day"] for v in visits]
    csns = ids["aCSN"]
    n = len(visits)

    def at(hms: str) -> list[str]:
        return [f"{d} {hms}" for d in days]

    tables = {
        "admission": {
            **ids,
            "admsnOffset": at("08:00:00"),
            "dischOffset": at("20:00:00"),
            "Admission_Type": ["EMERGENCY"] * n,
            "Admit_Source": ["HOME", None] * (n // 2),
            "LOS_Hours": [12] * n,
            "REASON_VISIT_NAME": ["CHEST PAIN"] * n,
            "Discharge_Destination": ["HOME"] * n,
            # Some cells list several codes; each becomes its own diagnosis event.
            "Primary_ICD10": ["I50.23", "I50.23, I10"] * (n // 2),
            "Primary_Diagnosis": ["Acute on chronic systolic heart failure"] * n,
            "Secondary_ICD10": ["I50.23", None] * (n // 2),
            "Secondary_Diagnosis": ["Presence of prosthetic heart valve", None] * (n // 2),
        },
        "demographics": {
            **ids,
            "Gender": ["M", "F"] * (n // 2),
            "Marital_Status": ["Single"] * n,
            "Patient_Race": ["Other", None] * (n // 2),
            "Ethnicity": ["Unknown"] * n,
            "Preferred_Language": ["English"] * n,
            "ABO_RH_Blood_Type": ["O Pos"] * n,
        },
        "allergy": {**ids, "Allergy": ["PENICILLIN"] * n, "Allergy_Reaction": ["Rash"] * n},
        "flowsheet": {
            **ids,
            "FLO_MEAS_ID": ["8"] * n,
            "flo_meas_name": ["PULSE"] * n,
            "disp_name": ["Pulse"] * n,
            # Scored scale items are charted as `<score>--><label>`.
            "MEAS_VALUE": ["72", "irregular", "-1-->Drowsy", "98.6", "2-->Some help"] * (n // 5),
            "MEAS_COMMENT": [None] * n,
            "recordedOffsetDate": at("09:00:00"),
            "aFSD": list(range(n)),
            "Flow_Type": ["Vitals"] * n,
        },
        # One stay without a start time: it must yield no ICU_ADMISSION, and every other row one.
        "icu": {
            **ids,
            "startOffsetDate": [None, *at("10:00:00")[1:]],
            "endOffsetDate": at("18:00:00"),
            "LOS": [480] * n,
        },
        "location": {
            **ids,
            "startOffsetDate": [None, *at("08:30:00")[1:]],
            "endOffsetDate": at("10:00:00"),
            "LOS": [90] * n,
        },
        "medications": {
            **ids,
            # The second drug is ordered in two units.
            "MEDICATION": [*["FUROSEMIDE 40 MG TAB"] * (n - 2), *["HEPARIN 5000 UNIT/ML INJ"] * 2],
            # Order start and end are datetimes in form but always midnight in the release.
            "orderingOffsetDate": at("00:00:00"),
            "startOffsetDate": at("00:00:00"),
            "endOffsetDate": [None, *at("00:00:00")[1:]],
            "ORDERING_MODE": ["Inpatient"] * n,
            "HV_DISCRETE_DOSE": ["40", "1-2"] * (n // 2),
            # One drug is ordered in one unit (one order records none), the other in two; the first is
            # given in two units, both with and without an action, and some doses record none (one a
            # blank unit). Two units are padded with whitespace, which their codes drop.
            "HV_DISCRET_DOSE_UNIT": [*["mg"] * (n - 3), None, "units", " mL "],
            "FREQUENCY": ["DAILY"] * n,
            "MAR_DOSE": ["40"] * n,
            "MAR_DOSE_UNIT": ["mg", "g", "mg ", "mg", None, "mg", "g", "mg", "units", "  "],
            "OffsetMAR_TAKEN_TIME": at("11:05:00"),
            "MAR_ACTION": ["Given", None] * (n // 2),
            "MAR_ROUTE": ["Oral"] * n,
        },
        # Unresulted lab/order rows carry the literal string `nan` as their resulting encounter.
        "labs": {
            "aMRN": ids["aMRN"],
            "Order_type": ["Lab"] * n,
            "DESCRIPTION": ["BASIC METABOLIC PANEL"] * n,
            "PROC_ID": ["101"] * n,
            "COMPONENT_NAME": ["SODIUM"] * n,
            "ORDER_STATUS_C": [5] * n,
            "order_status": ["Completed"] * n,
            "orderingOffsetDate": days,
            "resultsOffsetDate": [None, *days[1:]],
            "ORD_NUM_VALUE": ["140", "9999999"] * (n // 2),
            "ORD_VALUE": ["140", "see comment"] * (n // 2),
            "ordering_aCSN": csns,
            "resulting_aCSN": ["nan", *map(str, csns[1:])],
        },
        "orders": {
            "aMRN": ids["aMRN"],
            "ordering_aCSN": csns,
            "resulting_aCSN": ["nan", *map(str, csns[1:])],
            "Order_type": ["Point of Care"] * n,
            "DESCRIPTION": ["POC GLUCOSE"] * n,
            "PROC_ID": ["202"] * n,
            "ORDER_STATUS_C": [5] * n,
            "order_status": ["Completed"] * n,
            "orderingOffsetDate": days,
            "resultsOffsetDate": [None, *days[1:]],
            "ORD_NUM_VALUE": [None, *["9999999", "105"] * (n // 2)][:n],
            "ORD_VALUE": [None, *["see comment", "105"] * (n // 2)][:n],
        },
    }
    # "DISCHARGE DECEASED PATIENT" orders (PROC_ID 10228843) mark the encounters a patient died in, whatever
    # their status: a completed one (subject 2), a canceled one dated the day after the discharge
    # (subject 3), and two in one encounter, one without a status (subject 4). Subject 5's order sits in
    # an encounter the admission table does not have, so it marks no discharge. An ordinary "DISCHARGE
    # PATIENT" order (subject 6) is no death.
    extra = [
        (2, 1002, "DISCHARGE DECEASED PATIENT", "10228843", "Completed", days[1]),
        (3, 1003, "DISCHARGE DECEASED PATIENT", "10228843", "Canceled", "2020-01-05"),
        (4, 1004, "DISCHARGE DECEASED PATIENT", "10228843", "Canceled", days[3]),
        (4, 1004, "DISCHARGE DECEASED PATIENT", "10228843", None, days[3]),
        (5, 9005, "DISCHARGE DECEASED PATIENT", "10228843", "Canceled", days[4]),
        (6, 1006, "DISCHARGE PATIENT", "277", "Canceled", days[5]),
    ]
    orders = tables["orders"]
    for subject, csn, description, proc_id, status, day in extra:
        for col, value in {
            "aMRN": subject, "ordering_aCSN": csn, "resulting_aCSN": "nan", "Order_type": "Discharge",
            "DESCRIPTION": description, "PROC_ID": proc_id, "ORDER_STATUS_C": None, "order_status": status,
            "orderingOffsetDate": day, "resultsOffsetDate": None, "ORD_NUM_VALUE": None, "ORD_VALUE": None,
        }.items():  # fmt: skip
            orders[col] = [*orders[col], value]
    for name, cols in tables.items():
        pl.DataFrame(cols).write_csv(emr / f"{name}.csv")


def test_e2e_synthetic():
    # Everything resolves against `sysconfig`'s script dir — the one `activate` puts on PATH — rather
    # than the ambient PATH, so the test behaves the same under `uv run pytest` and a bare `pytest`. The
    # dir is also *prepended* to the child's PATH, because the runner spawns each stage by bare name.
    scripts = Path(sysconfig.get_path("scripts"))
    runner = scripts / "meds-extract-run"
    assert runner.exists(), f"meds-extract-run is not installed in this environment ({sys.executable})."
    env = os.environ | {"PATH": f"{scripts}{os.pathsep}{os.environ.get('PATH', '')}"}

    with TemporaryDirectory() as temp_dir:
        raw = Path(temp_dir) / "raw"
        write_synthetic_input(raw)
        out = Path(temp_dir) / "MEDS_cohort"

        command = [
            str(runner),
            f"spec={SPEC}",
            f"output_dir={out.resolve()!s}",
            "do_download=false",
            f"input_dir={raw.resolve()!s}",
            "skip_stages=[sumeds_enrich]",
        ]
        result = subprocess.run(command, capture_output=True, check=False, env=env)
        assert result.returncode == 0, (
            f"{' '.join(command)} failed with return code {result.returncode}.\n"
            f"stdout:\n{result.stdout.decode()}\nstderr:\n{result.stderr.decode()}"
        )

        data_files = list((out / "data").glob("**/*.parquet"))
        assert data_files, f"No data shards written; {out / 'data'} holds {list((out / 'data').rglob('*'))}"

        metadata = out / "metadata"
        for fname in ("dataset.json", "codes.parquet", "subject_splits.parquet"):
            assert (metadata / fname).exists(), f"{fname} missing from {metadata}"

        dataset_json = json.loads((metadata / "dataset.json").read_text())
        assert dataset_json["dataset_name"] == SPEC
        assert dataset_json["dataset_version"].startswith(f"{RELEASE}:")

        data = pl.concat([pl.read_parquet(fp) for fp in data_files], how="diagonal_relaxed")
        assert data["subject_id"].n_unique() == N_SUBJECTS

        # The `etl:` descriptors and extension-column categories are written to dataset.json, and every
        # other extension column is listed under `other_extension_columns`.
        assert dataset_json["license"] == "PhysioNet Restricted Health Data License 1.5.0"
        assert dataset_json["description_uri"] == f"https://physionet.org/content/alott/{RELEASE}/"
        assert dataset_json["raw_source_id_columns"] == ["hadm_id"]
        extension = set(data.columns) - set(DataSchema.schema().names)
        assert set(dataset_json["other_extension_columns"]) == extension - {"hadm_id"}
        assert "code_modifier_columns" not in dataset_json

        # Every table in the spec must have produced at least one event.
        prefixes = data["code"].str.split("//").list.first().unique().to_list()
        expected = {
            "HOSPITAL_ADMISSION", "HOSPITAL_DISCHARGE", "DIAGNOSIS", "GENDER", "ALLERGY", "FLOWSHEET",
            "ICU_ADMISSION", "ICU_DISCHARGE", "TRANSFER", "MEDICATION", "LAB", "ORDER",
        }  # fmt: skip
        assert expected <= set(prefixes), f"missing event families: {expected - set(prefixes)}"

        # Full timestamps keep their time of day.
        admits = data.filter(pl.col("code").str.starts_with("HOSPITAL_ADMISSION"))
        assert (admits["time"].dt.hour() == 8).all()

        # Date-only lab, order and medication start/stop times sit at the end of the day, never
        # before the event happened. Administrations keep their time of day.
        dated = data.filter(pl.col("code").str.contains(r"^(LAB|ORDER|MEDICATION//(START|END))//"))
        assert dated.height and (dated["time"].dt.strftime("%H:%M:%S") == "23:59:59").all()
        mar = data.filter(pl.col("code").str.starts_with("MEDICATION//MAR//"))
        assert mar.height == N_SUBJECTS and (mar["time"].dt.strftime("%H:%M") == "11:05").all()
        assert (mar["code"].str.split("//").list.get(3) == "UNK").sum() == N_SUBJECTS // 2

        # Each code in a listed diagnosis cell is its own event.
        primary = data.filter(pl.col("diagnosis_rank") == "PRIMARY")
        assert sorted(primary["code"].unique()) == [
            "DIAGNOSIS//ICD//10CM//I10",
            "DIAGNOSIS//ICD//10CM//I50.23",
        ]

        # Order results are extracted with the same sentinels as labs.
        results = data.filter(pl.col("code").str.starts_with("ORDER//RESULT//"))
        assert results.height == N_SUBJECTS - 1
        assert results.filter(pl.col("text_value") == "see comment")["numeric_value"].is_null().all()
        assert (results["numeric_value"].drop_nulls() == 105).all()

        # An encounter with a "DISCHARGE DECEASED PATIENT" order, of any status, gets one MEDS_DEATH at its
        # discharge time, with its hadm_id; the discharge event itself is unchanged. An order in an
        # encounter without an admission row, and an ordinary discharge order, give none.
        deaths = data.filter(pl.col("code") == "MEDS_DEATH").sort("subject_id")
        assert deaths["subject_id"].to_list() == [2, 3, 4]
        assert deaths["hadm_id"].to_list() == [1002, 1003, 1004]
        discharges = data.filter(pl.col("code").str.starts_with("HOSPITAL_DISCHARGE//"))
        assert discharges.height == N_SUBJECTS
        at_discharge = deaths.join(discharges, on=["subject_id", "hadm_id", "time"], how="semi")
        assert at_discharge.height == deaths.height
        assert (deaths["time"].dt.strftime("%H:%M:%S") == "20:00:00").all()
        deceased_orders = data.filter(pl.col("code") == "ORDER//ORDERED//Discharge//10228843")
        assert deceased_orders.height == 5

        # Free-text values keep their numeric reading only where they have one. Epic uses
        # ORD_NUM_VALUE=9999999 when a lab result is non-numeric; that sentinel must stay null.
        flows = data.filter(pl.col("code") == "FLOWSHEET//8")
        assert flows["numeric_value"].null_count() == N_SUBJECTS // 5
        scored = flows.filter(pl.col("text_value").str.contains("-->"))
        assert sorted(scored["numeric_value"]) == [-1, -1, 2, 2]
        starts = data.filter(pl.col("code").str.starts_with("MEDICATION//START//"))
        assert starts.filter(pl.col("numeric_value").is_null())["text_value"].unique().to_list() == ["1-2"]
        labs = data.filter(pl.col("code") == "LAB//RESULT//101//SODIUM")
        assert labs.filter(pl.col("text_value") == "see comment")["numeric_value"].is_null().all()

        # The `nan` resulting-encounter sentinel becomes a null, so `hadm_id` stays an integer.
        assert data.schema["hadm_id"] == pl.Int64
        assert labs["hadm_id"].null_count() == 0

        # The time-column guard that lets the constant codes carry a description drops exactly the
        # rows without a time (which produce no event anyway) and no other.
        counts = {c: (data["code"] == c).sum() for c in ("ICU_ADMISSION", "ICU_DISCHARGE", "TRANSFER")}
        assert counts == {
            "ICU_ADMISSION": N_SUBJECTS - 1,
            "ICU_DISCHARGE": N_SUBJECTS,
            "TRANSFER": N_SUBJECTS - 1,
        }

        # codes.parquet is valid MEDS code metadata as written, lists every code in the data, and
        # describes every code except diagnoses (which carry no `_metadata`; see the spec).
        codes_tbl = pq.read_table(metadata / "codes.parquet")
        CodeMetadataSchema.validate(codes_tbl)
        codes = pl.from_arrow(codes_tbl)
        # The only codes without events are the unit-free stems of the start and MAR codes (below):
        # of codes that differ only in their unit, and, with `link_single_units` and
        # `unknown_unit_prefixes`, of a code in a single unit or with none recorded (`…//UNK//UNK`,
        # whose action is `UNK` too).
        stems = set(codes["code"]) - set(data["code"].unique())
        assert stems == {
            "MEDICATION//START//FUROSEMIDE 40 MG TAB",
            "MEDICATION//START//HEPARIN 5000 UNIT/ML INJ",
            "MEDICATION//MAR//FUROSEMIDE 40 MG TAB//Given",
            "MEDICATION//MAR//FUROSEMIDE 40 MG TAB//UNK",
            "MEDICATION//MAR//HEPARIN 5000 UNIT/ML INJ//Given",
            "MEDICATION//MAR//HEPARIN 5000 UNIT/ML INJ//UNK",
        }
        assert set(data["code"].unique()) <= set(codes["code"])
        undescribed = codes.filter(pl.col("description").is_null())["code"]
        assert undescribed.str.starts_with("DIAGNOSIS//").all(), undescribed.to_list()
        described = dict(zip(codes["code"], codes["description"], strict=True))
        assert described["GENDER//M"] == "Patient sex/gender: M (ALOTT demographics.Gender)"
        assert described["HOSPITAL_ADMISSION//EMERGENCY//UNK"] == (
            "Hospital admission; admission type EMERGENCY (ALOTT admission.Admission_Type), "
            "admitted from UNK (admission.Admit_Source)"
        )
        assert described["MEDICATION//MAR//FUROSEMIDE 40 MG TAB//Given//mg"].startswith(
            "Medication administration record (MAR) entry: FUROSEMIDE 40 MG TAB"
        )
        assert described["TRANSFER"].startswith("Start of a bed stay")
        assert described["MEDS_DEATH"].startswith(
            "Death in hospital: the encounter has an Epic DISCHARGE DECEASED"
        )
        # Descriptions the release's own display names already supplied are unchanged.
        assert described["FLOWSHEET//8"] == "Pulse"
        assert described["LAB//RESULT//101//SODIUM"] == "BASIC METABOLIC PANEL - SODIUM"

        # Medication codes carry their dose's recorded unit as `unit` metadata, one String per code, as
        # MEDS-Extract writes it. Every start and administration code ends in it (`UNK` on the rows that
        # record none), so a code has one unit by construction. The release records no unit for
        # flowsheets, labs or orders, so theirs is null.
        # suMEDS's `sumeds_normalize_units` then writes `unit` in UCUM (`units` -> `{units}`) and keeps the
        # spelling as recorded in `unit_source_value`; the code keeps its name.
        assert codes.schema["unit"] == pl.String
        units = dict(zip(codes["code"], codes["unit"].to_list(), strict=True))
        recorded = dict(zip(codes["code"], codes["unit_source_value"].to_list(), strict=True))
        drug, other = "FUROSEMIDE 40 MG TAB", "HEPARIN 5000 UNIT/ML INJ"
        assert units[f"MEDICATION//START//{drug}//mg"] == "mg"  # one unit, and an order without one:
        assert units[f"MEDICATION//START//{drug}//UNK"] is None
        assert units[f"MEDICATION//START//{other}//units"] == "{units}"
        assert recorded[f"MEDICATION//START//{other}//units"] == "units"
        assert units[f"MEDICATION//START//{other}//mL"] == "mL"
        assert units[f"MEDICATION//MAR//{drug}//Given//mg"] == "mg"
        assert units[f"MEDICATION//MAR//{drug}//Given//g"] == "g"
        assert units[f"MEDICATION//MAR//{drug}//Given//UNK"] is None
        assert units[f"MEDICATION//MAR//{drug}//UNK//mg"] == "mg"
        assert units[f"MEDICATION//MAR//{drug}//UNK//g"] == "g"
        assert units[f"MEDICATION//MAR//{other}//Given//units"] == "{units}"
        assert recorded[f"MEDICATION//MAR//{other}//Given//units"] == "units"
        assert units[f"MEDICATION//MAR//{other}//UNK//UNK"] is None
        assert units["FLOWSHEET//8"] is None
        assert units["LAB//RESULT//101//SODIUM"] is None
        medication = {
            c for c in data["code"].unique() if c.startswith(("MEDICATION//START", "MEDICATION//MAR"))
        }
        assert medication == {
            f"MEDICATION//START//{drug}//mg",
            f"MEDICATION//START//{drug}//UNK",
            f"MEDICATION//START//{other}//units",
            f"MEDICATION//START//{other}//mL",
            f"MEDICATION//MAR//{drug}//Given//mg",
            f"MEDICATION//MAR//{drug}//Given//g",
            f"MEDICATION//MAR//{drug}//Given//UNK",
            f"MEDICATION//MAR//{drug}//UNK//mg",
            f"MEDICATION//MAR//{drug}//UNK//g",
            f"MEDICATION//MAR//{other}//Given//units",
            f"MEDICATION//MAR//{other}//UNK//UNK",
        }
        # Every start and administration code ends in its unit.
        assert all(re.search(r"//(mg|g|mL|units|UNK)$", c) for c in medication)
        # Codes that differ only in their unit get the code without the unit as their parent, which gets a
        # row of its own with their shared description and no unit. A code of the same item whose unit was
        # not recorded (`UNK`) joins them; the unchanged codes get none.
        parents = dict(zip(codes["code"], codes["parent_codes"].to_list(), strict=True))
        for stem, suffixes in {
            f"MEDICATION//START//{drug}": ("mg", "UNK"),
            f"MEDICATION//START//{other}": ("units", "mL"),
            f"MEDICATION//MAR//{drug}//Given": ("mg", "g"),
            f"MEDICATION//MAR//{drug}//UNK": ("mg", "g"),
        }.items():
            for suffix in suffixes:
                assert parents[f"{stem}//{suffix}"] == [stem]
            assert units[stem] is None and parents[stem] is None
            assert described[stem] == described[f"{stem}//{suffixes[0]}"]
        assert parents[f"MEDICATION//MAR//{drug}//Given//UNK"] == [f"MEDICATION//MAR//{drug}//Given"]
        # A code in a single unit gets its stem too (`link_single_units`), and so does a MAR code
        # without a recorded unit (`unknown_unit_prefixes`); here its action is `UNK` as well.
        assert parents[f"MEDICATION//MAR//{other}//Given//units"] == [f"MEDICATION//MAR//{other}//Given"]
        assert parents[f"MEDICATION//MAR//{other}//UNK//UNK"] == [f"MEDICATION//MAR//{other}//UNK"]
        # Every event's own dose unit, stripped, is its code's unit as recorded; a blank one is none.
        doses = data.with_columns(pl.col("dose_unit").str.strip_chars())
        doses = doses.filter(pl.col("dose_unit") != "").join(codes, on="code")
        assert doses.height and (doses["dose_unit"] == doses["unit_source_value"]).all()
        assert data.filter(pl.col("dose_unit") == "  ")["code"].to_list() == [
            f"MEDICATION//MAR//{other}//UNK//UNK"
        ]
