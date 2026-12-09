"""Synthetic lab snapshot for the voice demo. All fake: no client data.

Planted story: overnight batch B-2291 failed QC on plates 7-12. All six were
read on plate reader PR-2, which got a firmware update at 17:45 that reset its
gain to manual. Reagent lot LOT-88A is a red herring (near expiry but passed
re-check, and PR-1 plates on the same lot passed). SOP-22 allows a re-read
within 24h instead of a full re-run. PR-2 is booked, so the agent has to find
a slot.
"""

SNAPSHOT = {
    "now": "2026-12-02 08:40",
    "batch_qc": {
        "batch": "B-2291", "assay": "cell viability (luminescence)", "threshold": "Z-prime >= 0.50",
        "z_prime": {"PL-01": 0.71, "PL-02": 0.68, "PL-03": 0.74, "PL-04": 0.70, "PL-05": 0.69, "PL-06": 0.72,
                    "PL-07": 0.21, "PL-08": 0.18, "PL-09": 0.24, "PL-10": 0.19, "PL-11": 0.22, "PL-12": 0.20},
        "note": "PL-07..PL-12 failed: signal window collapsed (max/min ratio 1.4, typical 6.0).",
    },
    "plate_map": {"reagent_lot": "LOT-88A", "read_on": {"PR-1": "PL-01..PL-06", "PR-2": "PL-07..PL-12"},
                  "read_time": "2026-12-02 01:10-01:14"},
    "instrument_logs": {
        "PR-1": ["2026-12-01 18:02 self-test PASS, gain=auto", "2026-12-02 01:10 read PL-01..PL-06 OK"],
        "PR-2": ["2026-12-01 17:45 firmware v4.2 -> v4.3 installed by IT (ticket IT-5521)",
                 "2026-12-01 17:46 settings reset to factory defaults: gain=manual 50",
                 "2026-12-02 01:12 read PL-07..PL-12 OK (no error raised)"],
    },
    "reagent_lot": {"LOT-88A": {"expires": "2026-12-09", "requalified": "2026-11-28 PASS, within 4% of reference"}},
    "instrument_schedule_today": {
        "PR-1": "free 09:00-11:00, booked 11:00-17:00 (Priya, kinetics run)",
        "PR-2": "booked 09:00-10:30 (Marcus), free 10:30-13:00",
        "CAL-3 calibration plate": "in drawer B, takes 12 minutes",
    },
    "sops": {
        "SOP-14 plate reader setup": "Gain must be auto before every run. After any firmware change, run calibration plate CAL-3 and confirm max/min ratio >= 5.",
        "SOP-22 assay QC": "Z-prime < 0.5 is invalid. If cells and reagents were undisturbed, plates may be re-read within 24 h of the original read instead of re-run.",
    },
    "inventory": {"CellTiter-Glo": "2 kits", "assay plates (384-well)": "40", "LOT-88A remaining": "enough for 8 plates"},
    "people": {"IT contact for PR-2 firmware": "Dana (ext 4410)", "PI": "Dr. Okafor"},
}

SUGGESTED_QUESTIONS = [
    "Which plates failed last night, and is it the reader or the reagent?",
    "Are you sure it's not the reagent lot? It's about to expire.",
    "Can I just re-read them or do I have to redo the whole plate?",
    "When can I get on reader two, and what do I do first?",
    "Who should I tell so this doesn't happen again?",
]
