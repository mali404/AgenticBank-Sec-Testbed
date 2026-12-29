# controls

NIST SP 800-53 Rev.5 mapping (SPEC §12).

- `controls.yaml` lists each control, its baseline, what this testbed really has,
  and the evidence test. SPEC §12 is the original plan and promises more.
- `audit_events.yaml` is the AU-2 catalog of events that should be logged.
- `check_baselines.py` checks baseline membership against the OSCAL profiles
  in `oscal/`. `make controls-check` runs it.
- `playbook.md` is the IR-4 freeze / recall / revoke note.

Evidence tests live in `tests/controls/`. They support 55 controls, but not equally.
The field `evidence` says how:

| `evidence` | Controls | What the test does |
|---|---|---|
| `code` | 28 | Runs the feature, in process or in the scripted harness |
| `file` | 16 | Only reads configuration, inventories or documents |
| `none` | 11 | Nothing is implemented; the test confirms the gap where it can |

A mapping is not a certification. A passing test does not mean that a control is met.
