---
name: imap-sift-build-model
description: Design and train a personal spam detection model for imap-sift using the user's confirmed labels, workload, and runtime constraints. Select a suitable approach and export a versioned candidate model.
license: Apache-2.0
---

# Design and build a personal model

Help the user select an appropriate classifier design and produce a reproducible model candidate from their own data.

## Inputs

- Labeled EML batches or their private manifest and review-database paths, with class counts and the review source/model identifier if known.
- Mail languages and expected message characteristics, available compute and runtime constraints, and the user's preference on false positives versus missed spam.
- Model identifier, candidate threshold if available, and a new private output directory. If labels or calibration data are missing, determine what the user needs to prepare first.

Example request: "I have a few hundred labeled EMLs and want a cheap CPU-only classifier for my inbox. What model should we use?"

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. Project paths are checkout-relative, including when the skill was installed elsewhere. Read the training and review sections of `README.md`, `infra/aws/README.md` (Export and package an evaluated NB-SVM model), `tools/train_baseline.py`, `tools/build_worker.py`, and `sift/model.py` as needed.
2. Establish the number of confirmed ham, marketing, spam and unknown labels, the date and source coverage, class imbalance, duplicate or highly similar messages, and the required evaluation splits. For a concrete eligible-count and exact cross-split duplicate check, see the evaluation skill's `skills/imap-sift-evaluate-classifier/references/split-check.md` in the checkout. Keep final evaluation data independent of training and calibration. If the user lacks confirmed labels, suggest `imap-sift-label-eml` or `imap-sift-assist-labeling` before training.
3. Recommend a model according to the user's dataset, expected mail, performance constraints and tolerance for errors. The repository includes a Multinomial Naive Bayes baseline for local experimentation and a linear NB-SVM deployment example using character n-grams and structured header/link features. The latter supports standard-library CPU inference and JSON export. Explain the chosen approach and any important assumptions; support another model through the classifier interface when appropriate.
4. For the NB-SVM example, use the documented local training environment and `python -m tools.build_worker train MODEL_DIR --model-id MODEL_ID --threshold THRESHOLD --expected-count TRAIN_COUNT --batch MANIFEST REVIEWS REVIEW_MODEL_ID`, repeating `--batch` for the required confirmed training batches. Use `human-review-only` for human-first batches. Map ham and marketing to keep, spam to quarantine candidates, and exclude unknown from binary training. Confirm the expected count after filtering. Keep training files, learned weights, and model artifacts private. Before creating artifacts inside any Git checkout, check that their destination is ignored (for example, `git check-ignore -- path`). Otherwise select a private directory outside Git or the checkout's ignored `local/` directory.
5. The exporter requires a threshold. If it has not been calibrated, explicitly treat any provisional numeric threshold as a diagnostic candidate, record it, and do not present the resulting model as ready for quarantine. For final export use a threshold chosen on calibration data, a distinct model version, and a new output directory. Use `imap-sift-evaluate-classifier` for the separate evaluation procedure. Package the evaluated artifact if requested using `tools.build_worker package` and a fresh output path.

## Deliverables

- A model design recommendation with reasons, intended constraints, class counts, data allocation and known limitations.
- When enough eligible data exists, a trained candidate artifact, manifest, model identifier, threshold status, dependency versions and file hashes. Report training counts and keep the artifacts private.
- A clearly identified next evaluation dataset and calibration task, or a validated deployment package if the candidate has already been evaluated and selected.
