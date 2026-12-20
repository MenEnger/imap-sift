---
name: imap-sift-evaluate-classifier
description: Evaluate a spam classifier on private human-labeled EML, report confusion counts and error rates, compare versions, calibrate scores or thresholds, and assess readiness for quarantine.
license: Apache-2.0
---

# Evaluate a classifier

Measure the user's classifier on known labels and provide an evidence-based decision about its accuracy and possible threshold.

## Inputs

- Classifier source, model artifact or callable and version/decision rule; optional continuous scores and current threshold.
- Private human-confirmed labeled EML and their provenance, plus an independent evaluation set or enough data to allocate training, calibration and evaluation sets.
- The user's tolerance for false positives versus missed spam, and any desired grouping or time-based comparison (for example, new senders, templates or recent mail).

Example request: "How accurate is my classifier, and can I choose a threshold that keeps false positives low?"

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. Project paths are checkout-relative, including when the skill was installed elsewhere. Read `sift/classifier.py`, `sift/model.py`, and the relevant model/review documentation in `README.md` and `infra/aws/README.md`. Use `tools/train_baseline.py` (`read_training_labels` and label mapping) for confirmed review databases; it requires every sample in a batch to have a confirmed label. Independent evaluation should use human labels collected without the evaluated classifier's suggestions or hints. Never treat a classifier's own tentative labels as independent ground truth.
2. Establish the evaluation population, label counts, excluded unknown/unconfirmed labels, duplicate hashes, potential duplicate Message-IDs, overlapping sources, and the independence of training, calibration and evaluation sets. See [the split check example](references/split-check.md) for eligible counts and exact duplicate checks across batches. A confidence-based audit subset may be useful for error analysis, with its sampling conditions and denominators recorded separately from representative evaluation results. Keep duplicate or closely related samples together when splitting; use chronological or other grouped evaluation when it matches the deployment question. Freeze the final evaluation set before evaluating or tuning thresholds.
3. Run the classifier locally on raw EML with the same preprocessing and decision rule used in the intended runtime. For a verified NB-SVM model directory or a trusted single-file Python classifier with `load_classifier()`, use the bundled [evaluation script](scripts/evaluate.py) and [worked example](references/evaluation-example.md). It reads one labeled split at a time and reports aggregate counts. Resolve paths from the installed skill and the imap-sift checkout. Adapt the example when the user's classifier has a different interface, and validate any adaptation with fictional examples first. If external services are involved, confirm the permitted transfer of message data. Keep real messages, identifiers and individual content out of logs or reports.
4. Map spam to the positive class and ham/marketing to keep. Calculate TP, FP, FN and TN, with denominators and rates including precision, recall, false-positive rate, and decision coverage. Treat errors and unscored decisions separately from successful classifications, and report all excluded samples and any missing metrics. For version comparisons, use the same labeled set.
5. If continuous scores are available, select thresholds using only calibration data according to the user's false-positive tolerance and recall target; for the supplied NB-SVM implementation, quarantine requires `score > threshold` and an equal score is kept. Show the trade-offs with actual counts. Evaluate the selected rule on the independent final set once. If no scores exist, evaluate the Boolean decisions directly. If independence or the keep class is insufficient, describe the resulting limits on accuracy and false-positive conclusions.
6. Report uncertain cases and aggregate error characteristics without showing raw messages. Recommend whether to collect more labels, revise the classifier, or prepare a candidate for a read-only trial. Keep the model ID, threshold, evaluation artifact references, and hashes together so the tested configuration can be reproduced. Store private result files outside Git or verify they are ignored with `git check-ignore -- path`.

## Deliverables

- Dataset provenance, counts, exclusions, duplicate handling and split definitions.
- Confusion matrix, accuracy metrics with denominators, decision coverage, errors/unscored counts, and meaningful comparisons between candidate versions.
- When applicable, calibration trade-offs and the independent final result for the selected threshold. Include limits of the evidence and a recommendation on the user's next step.
