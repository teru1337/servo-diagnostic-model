# Laboratory Notes — Servo Drive Telemetry Dataset

## 1. Purpose

This document describes the laboratory telemetry dataset used for building and validating the `servo_diagnostic_model` diagnostic pipeline.

The dataset is intended for:

- fitting a statistical normal profile;
- validating physical risk calculations;
- checking Health Score behavior;
- checking Anomaly Score behavior;
- preparing reproducible results for the conference article.

The current model pipeline supports:

```text
CSV
  ↓
telemetry loading and validation
  ↓
windowing
  ↓
feature extraction
  ↓
physical risks
  ↓
optional statistical anomaly score
  ↓
Health Score
  ↓
state classification
  ↓
explanations and recommendations
```

---

## 2. Data location

Laboratory data is stored outside the Python package.

Current structure:

```text
data/lab/
├── raw/
│   └── telemetry.zip
│
├── exports/
│   └── telemetry_*.csv
│
├── metadata/
│   ├── stand_passport.csv
│   ├── experiments.csv
│   └── lab_notes.md
│
└── manifests/
    ├── normal_profile_files.csv
    ├── test_files.csv
    └── excluded_files.csv
```

The Python package code is stored separately in:

```text
servo_diagnostic_model/
```

Laboratory CSV files must not be placed inside:

```text
servo_diagnostic_model/data/
```

because that directory is a Python module, not a dataset storage folder.

---

## 3. Laboratory stand

### 3.1. Drive and motor

Fill or verify from `stand_passport.csv`.

| Parameter                   | Value | Source / comment     |
| --------------------------- | ----: | -------------------- |
| Drive model                 |  TODO | `stand_passport.csv` |
| Motor model                 |  TODO | `stand_passport.csv` |
| Rated current, A            |  TODO | `stand_passport.csv` |
| Maximum current, A          |  TODO | TODO                 |
| Rated torque, N·m           |  TODO | `stand_passport.csv` |
| Maximum torque, N·m         |  TODO | TODO                 |
| Maximum motor speed, rpm    |  TODO | `stand_passport.csv` |
| Control mode                |  TODO | TODO                 |
| Communication type          |  TODO | TODO                 |
| Power supply / DC bus range |  TODO | TODO                 |

### 3.2. Mechanical setup

| Item                        | Description |
| --------------------------- | ----------- |
| Coupling                    | TODO        |
| Shaft/load setup            | TODO        |
| Added load for E1           | TODO        |
| Added load for E2           | TODO        |
| Inertia disks used          | TODO / none |
| Improvised load description | TODO        |
| Mounting notes              | TODO        |

### 3.3. Environment

| Parameter                       | Value |
| ------------------------------- | ----: |
| Laboratory date                 |  TODO |
| Operator(s)                     |  TODO |
| Room temperature                |  TODO |
| Cooling conditions              |  TODO |
| Approximate experiment duration |  TODO |
| Notes about noise/vibration     |  TODO |

---

## 4. Telemetry schema

The exported telemetry CSV files are expected to contain the following important columns:

| Column                  | Meaning                               | Required for model          |
| ----------------------- | ------------------------------------- | --------------------------- |
| `t`                     | elapsed time, seconds                 | yes, if `ts` is unavailable |
| `ts`                    | absolute timestamp                    | optional if `t` exists      |
| `device_id`             | drive/device identifier               | optional                    |
| `statusword`            | drive statusword                      | recommended                 |
| `mode_display`          | operation mode display                | optional                    |
| `error_code`            | drive error code                      | recommended                 |
| `position`              | actual position                       | optional                    |
| `velocity`              | actual velocity, rpm or internal unit | recommended                 |
| `current_A`             | current in amperes                    | recommended                 |
| `torque_Nm`             | torque in N·m                         | recommended                 |
| `dc_bus_voltage`        | DC bus voltage, V                     | recommended                 |
| `drive_temp`            | drive temperature, °C                 | recommended                 |
| `risk_label`            | experiment risk class                 | useful for manifests        |
| `regime_label`          | regime class                          | useful for analysis         |
| `is_artificial_anomaly` | artificial anomaly flag               | useful for filtering        |
| `load_type`             | load type                             | useful for analysis         |
| `direction`             | movement direction                    | useful for analysis         |

If a column is missing, the model should not crash, but the diagnostic confidence may be lower.

---

## 5. Dataset groups

The current dataset is organized by experiment IDs.

### A-block — baseline normal operation

Purpose:

```text
baseline normal behavior
```

Expected use:

```text
suitable for normal_profile fitting
```

Files / regimes:

| Experiment | Meaning                                | Recommended use |
| ---------- | -------------------------------------- | --------------- |
| A1         | holding / servo on                     | normal profile  |
| A2         | hold after movement                    | normal profile  |
| A3         | rotation in one direction              | normal profile  |
| A4         | rotation in both directions / reversal | normal profile  |

### B-block — acceleration, deceleration, reversal, cyclic transitions

Purpose:

```text
transition behavior
```

Expected use:

```text
mostly diagnostic testing, not first normal profile
```

Files / regimes:

| Experiment | Meaning                          | Recommended use                           |
| ---------- | -------------------------------- | ----------------------------------------- |
| B1         | slow acceleration/deceleration   | possible normal profile if labeled normal |
| B2         | medium acceleration/deceleration | test                                      |
| B3         | sharp acceleration/deceleration  | test / elevated load                      |
| B4         | reversal                         | test                                      |
| B5         | cyclic movement                  | test                                      |

### C-block — speed variation

Purpose:

```text
constant speed operation at different velocity levels
```

Expected use:

```text
lower normal speeds may be used for normal profile;
higher transition speeds should be used for testing unless verified normal
```

Files / regimes:

| Experiment | Meaning        | Recommended use |
| ---------- | -------------- | --------------- |
| C1         | speed 300 rpm  | normal profile  |
| C2         | speed 600 rpm  | normal profile  |
| C3         | speed 900 rpm  | normal profile  |
| C4         | speed 1200 rpm | test            |
| C5         | speed 1500 rpm | test            |

### D-block — long cyclic operation

Purpose:

```text
longer cyclic operation and thermal stability
```

Expected use:

```text
D1 can be used for normal profile if labeled normal;
D2/D3 should be used for testing unless verified as normal
```

Files / regimes:

| Experiment | Meaning             | Recommended use      |
| ---------- | ------------------- | -------------------- |
| D1         | long low-load cycle | normal profile       |
| D2         | long medium cycle   | test                 |
| D3         | long hard cycle     | test / elevated load |

### E-block — load experiments

Purpose:

```text
controlled load / pre-emergency proxy behavior
```

Expected use:

```text
testing only; do not include in first normal profile
```

Files / regimes:

| Experiment | Meaning                              | Recommended use                   |
| ---------- | ------------------------------------ | --------------------------------- |
| E1         | low inertia / low load               | test                              |
| E2         | medium inertia / pre-emergency proxy | test, important anomaly candidate |

---

## 6. Recommended split

### 6.1. Files for normal profile

Use only clean normal files.

Recommended first normal-profile groups:

```text
A1
A2
A3
A4
B1 if risk_label == normal
C1
C2
C3
D1
```

Do not include files labeled:

```text
transition
elevated_load
pre_emergency_proxy
```

in the first normal profile.

### 6.2. Files for diagnostic testing

Recommended test groups:

```text
B2
B3
B4
B5
C4
C5
D2
D3
E1
E2
```

The most important test group for statistical anomaly detection is:

```text
E2
```

because it should differ from normal baseline mostly by current/torque behavior rather than by hard physical limit violations.

### 6.3. Excluded files

Exclude files if they have:

- corrupted timestamps;
- too many missing values;
- no valid windows;
- only error/fault windows;
- wrong units;
- unknown or unreliable labels.

Document exclusions in:

```text
data/lab/manifests/excluded_files.csv
```

---

## 7. Planned model workflow

### 7.1. Build normal profile

After manifests are created, build the normal profile from normal files.

Expected command:

```powershell
.\.venv\Scripts\python.exe -m servo_diagnostic_model.api.profile_service `
  --manifest data/lab/manifests/normal_profile_files.csv `
  --output artifacts/profiles/normal_profile_lab.json `
  --thresholds servo_diagnostic_model/config/thresholds.json `
  --min-count 5
```

Alternative command if manifest support is not available:

```powershell
.\.venv\Scripts\python.exe -m servo_diagnostic_model.api.profile_service `
  --input-glob "data/lab/exports/telemetry_A*.csv" `
  --output artifacts/profiles/normal_profile_lab.json `
  --thresholds servo_diagnostic_model/config/thresholds.json `
  --min-count 5
```

### 7.2. Diagnose test files

After profile fitting, diagnose separate test files.

Expected output directory:

```text
artifacts/diagnostics/
```

Expected diagnostic outputs:

```text
lab_diagnostic_results.json
lab_diagnostic_summary.csv
```

### 7.3. Plots

Recommended plots for article and report:

```text
artifacts/plots/health_score_over_time.png
artifacts/plots/anomaly_score_over_time.png
artifacts/plots/risks_over_time.png
artifacts/plots/current_torque_comparison.png
artifacts/plots/e2_anomaly_case.png
```

---

## 8. Important assumptions

Current assumptions:

1. The supplied normal-profile files represent healthy operation.
2. The telemetry units are consistent across all exported CSV files.
3. `current_A` is measured or converted to amperes.
4. `torque_Nm` is measured or converted to N·m.
5. `velocity` is interpreted as rpm or compatible drive velocity units.
6. `risk_label` is trustworthy enough for normal/test splitting.
7. Files with `is_artificial_anomaly == 1` must not be used for normal profile fitting.
8. The first normal profile is intended as an engineering baseline, not a final certified model.

---

## 9. Known issues and checks before fitting

Before fitting `normal_profile_lab.json`, verify:

- [ ] CSV files are unpacked into `data/lab/exports/`.
- [ ] `normal_profile_files.csv` exists.
- [ ] `test_files.csv` exists.
- [ ] `excluded_files.csv` exists.
- [ ] all manifest paths are valid.
- [ ] only `risk_label == normal` files are used for normal profile fitting.
- [ ] E1/E2 are not included in the first normal profile.
- [ ] `limits.json` is checked against `stand_passport.csv`.
- [ ] timestamp parsing supports numeric Unix `ts`.
- [ ] `python -m pytest -q` passes in the project virtual environment.

---

## 10. Notes for `limits.json` calibration

`limits.json` currently contains starter values.

After checking `stand_passport.csv`, update or verify:

| Config key         | Source                                |
| ------------------ | ------------------------------------- |
| `rated_current_A`  | stand passport                        |
| `max_current_A`    | drive/motor manual or safe estimate   |
| `rated_torque_Nm`  | stand passport                        |
| `max_torque_Nm`    | drive/motor manual or safe estimate   |
| `max_velocity_rpm` | stand passport                        |
| `dc_bus_min_safe`  | measured DC bus / drive manual        |
| `dc_bus_max_safe`  | measured DC bus / drive manual        |
| `temp_safe`        | drive manual or engineering threshold |
| `temp_critical`    | drive manual or engineering threshold |

Do not tune limits only to make graphs look good. Limits should remain physically meaningful.

---

## 11. Notes for article / conference result

Potential article storyline:

1. A telemetry collection system was implemented for a servo drive.
2. Laboratory CSV files were collected for normal, transition, elevated-load, and pre-emergency proxy regimes.
3. A physical-statistical diagnostic model was implemented.
4. Physical risks evaluate proximity to engineering limits.
5. A median/MAD statistical profile captures normal behavior.
6. Anomaly Score detects deviations from baseline behavior.
7. Health Score integrates physical and statistical risks.
8. Recommendations translate diagnostic results into engineering actions.

Expected important result:

```text
E2 / pre_emergency proxy should produce higher Anomaly Score than normal baseline files.
```

This would support the idea that statistical diagnostics can detect abnormal behavior before hard physical limits are exceeded.

---

## 12. Manual observations

Use this section to write observations during or after analysis.

### Observation 1

Date:

```text
TODO
```

Observation:

```text
TODO
```

### Observation 2

Date:

```text
TODO
```

Observation:

```text
TODO
```

---

## 13. Commands log

Record important commands here.

### Unpack archive

```powershell
Expand-Archive `
  -Path data/lab/raw/telemetry.zip `
  -DestinationPath data/lab/exports `
  -Force
```

### Run tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

### Fit normal profile

```powershell
.\.venv\Scripts\python.exe -m servo_diagnostic_model.api.profile_service `
  --manifest data/lab/manifests/normal_profile_files.csv `
  --output artifacts/profiles/normal_profile_lab.json `
  --thresholds servo_diagnostic_model/config/thresholds.json `
  --min-count 5
```

### Diagnose with profile

```powershell
TODO
```

---

## 14. Open questions

- [ ] Which exact files should be included in the first normal profile?
- [ ] Are all `risk_label` values trustworthy?
- [ ] Are velocity units definitely rpm?
- [ ] Are current and torque values correctly converted to A and N·m?
- [ ] What are the safe and critical DC bus voltage thresholds for this stand?
- [ ] What are the safe and critical temperature thresholds?
- [ ] Should D1 long-cycle data be included in the first normal profile or used for validation?
- [ ] Should transition files be treated as non-normal or as separate normal phase profiles later?
- [ ] Is E2 a sufficiently strong pre-emergency proxy for the article?
- [ ] Should synthetic anomalies still be added for demonstration if real separation is weak?

---

## 15. Summary

The laboratory data structure is ready for the diagnostic model workflow.

Next implementation tasks:

1. support numeric Unix `ts` parsing;
2. support multi-CSV normal-profile fitting;
3. generate manifests;
4. fit `normal_profile_lab.json`;
5. diagnose test files;
6. inspect whether E2/pre-emergency proxy stands out by Anomaly Score;
7. calibrate `limits.json`;
8. prepare plots and tables for the article.
