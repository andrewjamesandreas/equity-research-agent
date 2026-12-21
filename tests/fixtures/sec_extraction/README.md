# Question extraction examples

[fixtures.yaml](fixtures.yaml) contains four small synthetic cases for deterministic
tests of extraction measurement, citation validation, and review reporting.
The test expectations cover answered, partial, and empty-evidence assessments.

[span-input-filing-structure-v2.json](span-input-filing-structure-v2.json) freezes
a synthetic input and its original v2 prepared manifest. Recovery tests preserve
its exact IDs and rendering when the installed structural projection changes.

[wearables-coverage.yaml](wearables-coverage.yaml) is a portable case
measurement for the offline numeric coverage command and its tests.

The
[live evaluator](../../../src/evaluation/sec_extraction/README.md)
owns separate example and local input files.
