# imap-sift

**Serverless IMAP Filtering Toolkit**

imap-sift is an experimental toolkit for quarantining spam in an IMAP mailbox using a classifier you supply. The classifier, IMAP operations, durable state, and scheduled execution are separate components.

## Status and compatibility

**Experimental.** The original personal deployment was tested against sp-mode mail (NTT DOCOMO) using AWS Lambda. This public implementation is tested using synthetic messages and simulated transports. Verify compatibility with your own mail server and evaluate classification accuracy in your environment.

- The IMAP connection uses implicit TLS and password-based `LOGIN`. The server hostname and port are configurable.
- Quarantine requires `UIDPLUS` and a top-level folder named `imap-sift`. The worker verifies each copy before removing its original and reconciles persisted state after interruptions.
- Quarantine starts with new arrivals after the first poll. Messages restored to the inbox are skipped if their preserved `INTERNALDATE` is older than the scan cutoff. Restoring a message while the cutoff has not advanced can result in another quarantine. Use a regular folder other than the inbox to keep the message outside the scan.
- The AWS SAM example supports a single mailbox in a region of your choice. It defaults to read-only mode with the schedule disabled.

Use this toolkit as a starting point and adapt the code to your own mail server and use case. The supplied quarantine workflow uses `UID COPY`, verifies the destination, then uses `UID STORE` and `UID EXPUNGE`. If you prefer to use `UID MOVE`, first check whether your target server advertises the `MOVE` capability, then customize the [IMAP adapter](sift/mailbox.py) and [quarantine workflow](sift/poll.py), including interruption recovery. Validate your customized workflow with test messages before enabling quarantine.

## Quick start

### 1. Try the example locally

Install Python 3.15 and run the following from a terminal. The [keep-all classifier](examples/keep_all_classifier.py) keeps every message, making it a starting point for connecting to a test mailbox. It uses the Python standard library.

```sh
git clone https://github.com/MenEnger/imap-sift.git
cd imap-sift
python3.15 -m unittest discover -s tests -p 'test_aws_worker.py'
python3.15 -m tools.build_worker package-classifier examples/keep_all_classifier.py
```

The tests use simulated transports and fictional messages. The builder creates `infra/aws/dist/worker.zip` and prints its size and SHA-256 hash. Keep the ZIP locally and use a fresh output path when rebuilding.

### 2. Set up AWS for a read-only trial

If you want to use the provided AWS deployment, install the AWS CLI v2 and AWS SAM CLI, select your AWS account and region, and prepare an IMAP test mailbox containing fictional messages.

1. [Register the IMAP credentials](infra/aws/README.md#register-imap-credentials) in AWS Systems Manager Parameter Store as a SecureString.
2. [Create and review the SAM change set](infra/aws/README.md#aws-deployment-and-stopping-the-schedule), then deploy with `WorkerMode=read_only` and `ScheduleState=DISABLED`.
3. [Invoke the worker once and inspect the logs](infra/aws/README.md#verify-a-read-only-deployment). Check that the example reports `keep` decisions for the test messages and a successful poll.

### 3. Use your own classifier and enable quarantine

Replace the example with a [custom classifier](#bring-your-own-classifier), or [train and export an NB-SVM model](infra/aws/README.md#export-and-package-an-evaluated-nb-svm-model) from your labeled messages. Evaluate it separately before deployment. Save the deployed ZIP at a new private path for rollback, then place the evaluated replacement at `infra/aws/dist/worker.zip`. Check that your server supports `UIDPLUS`, create the top-level `imap-sift` folder, and verify read-only operation with the selected classifier.

Follow the [update procedure](infra/aws/README.md#updates-and-rollback) to deploy with the schedule disabled, switch to `quarantine`, and enable polling every ten minutes after verification. With no existing state for the mailbox ID, the first quarantine invocation initializes the cursor for newly arriving messages. Existing state causes polling to resume from its saved position.

## Agent skills

Use the included skills with a coding agent to check your mail environment, adapt imap-sift, or build and evaluate your own classifier. Each skill describes the inputs to provide, the workflow, and the expected deliverables.

| Skill | What you provide | What you get |
| --- | --- | --- |
| [`imap-sift-check-server`](skills/imap-sift-check-server/SKILL.md) | Mail provider or hostname, port and intended operation | A compatibility checklist with documented and observed capabilities, blockers, and unverified behavior |
| [`imap-sift-plan-adaptation`](skills/imap-sift-plan-adaptation/SKILL.md) | Server capabilities or desired runtime, such as native MOVE | A targeted change plan, affected code, compatibility concerns and verification steps |
| [`imap-sift-integrate-classifier`](skills/imap-sift-integrate-classifier/SKILL.md) | Classifier code, model or API contract, runtime constraints, or desired rules | A classifier adapter, synthetic test results and an optional deployment ZIP |
| [`imap-sift-build-model`](skills/imap-sift-build-model/SKILL.md) | Confirmed labeled messages, dataset characteristics, compute and error constraints | A recommended model design and, when data is available, a reproducible trained candidate and manifest |
| [`imap-sift-label-eml`](skills/imap-sift-label-eml/SKILL.md) | A private EML export and labeling scope | Sample manifests, local review databases and aggregate human-labeling progress |
| [`imap-sift-assist-labeling`](skills/imap-sift-assist-labeling/SKILL.md) | Private EML manifests, a local model, and review preferences | Draft labels, a local review flow, prioritized audit samples and confirmation progress |
| [`imap-sift-evaluate-classifier`](skills/imap-sift-evaluate-classifier/SKILL.md) | A classifier, independently labeled EML, and evaluation objectives | A local evaluation helper, confusion counts, decision coverage, comparisons and threshold calibration results when applicable |

The canonical skill folders are in [`skills/`](skills/). Per-skill symbolic links in `.agents/skills/` and `.claude/skills/` make the same sources available in a checkout to agents that discover those directories, including Codex, GitHub Copilot, and Claude Code. Open the repository in your agent and invoke the desired skill (for example, `$imap-sift-check-server` in Codex or `/imap-sift-check-server` in Claude Code), or describe your task. Keep user mail and credentials private throughout these workflows.

For workflows with a local UI, you can ask the agent to translate the visible interface into your preferred language. The review and credential-generation interfaces can be localized in the Streamlit source while preserving the underlying data formats and label identifiers.

For use from another project, install individual skills with a recent [GitHub CLI](https://cli.github.com/manual/gh_skill_install). Keep an imap-sift checkout available for the skill to consult.

```sh
gh skill install MenEnger/imap-sift imap-sift-check-server --agent codex --scope project
```

Use `--agent claude-code` or `--agent github-copilot` for the corresponding agent. Substitute any skill name from the table; use `--all` in place of an individual name to install the entire set. If your imap-sift checkout contains plain-text link placeholders because symbolic links are unsupported, use `--scope user` to install into your agent's user-level skills directory without colliding with the checkout's placeholders. Start or reload your agent after installation as needed.

## Core and infrastructure

- [`sift/`](sift/) contains the portable classifier, IMAP operations, polling workflow, and quarantine state logic. It uses the Python standard library.
- [`infra/aws/`](infra/aws/) contains the Lambda entry point, DynamoDB state-store adapter, and AWS SAM template. The Lambda entry point handles AWS service clients, IMAP credential retrieval, and the invocation time budget.
- [`tools/`](tools/) contains local utilities, including the deployment ZIP builder.

To run on another platform, supply your own entry point and implement the [StateStore](sift/ledger.py) protocol with `read()` and `commit(row, expected)`. The store must provide durable per-mailbox state, consistent reads, and atomic conditional writes against the expected revision. Return `None` only after the write is confirmed, and raise on conflicts or an unconfirmed write so the next poll reads the latest state. The read-only workflow can run without a state store. The classifier interface, IMAP adapter, and polling workflow can be reused with the new entry point.

Allow at most one active poll per mailbox, including retries and manual runs. Use a scheduler or lock that prevents overlapping polls and concurrent IMAP writes.

## AWS architecture

![AWS architecture showing deployment, scheduled IMAP polling, quarantine, and state management](docs/architecture.drawio.png)

[Editable draw.io diagram](docs/architecture.drawio) · [DynamoDB state schema](infra/aws/README.md#dynamodb-state-schema)

The Lambda worker and the local tools use Python 3.15.

## Bring your own classifier

Implement the [SpamClassifier](sift/classifier.py) interface. It receives raw EML bytes and returns `Classification(is_spam, score)`. The score is optional. The worker records the classifier's version identifier (`model_id`) and its decisions in the logs.

- The [keep-all example](examples/keep_all_classifier.py) demonstrates the smallest possible integration.
- The [NB-SVM implementation](sift/model.py) and [training and ZIP builder](tools/build_worker.py) provide an example of building a model from your own labeled email. Personal model weights and thresholds are managed outside Git. Evaluate your model and choose its threshold yourself.

You can package a custom classifier in a single Python source file with a `load_classifier()` function.

```sh
python3.15 -m tools.build_worker package-classifier /path/to/your_classifier.py \
  --output local/my-classifier.zip
```

See the [AWS configuration, validation, and deployment guide](infra/aws/README.md). Check server compatibility and read-only operation before enabling quarantine. Manage EML files, review databases, trained models, and secrets privately.

## Local training and review tools

The following optional tools support training and evaluating your own classifier.

## EML inventory

With Python 3.15, you can count exported `.eml` files by source folder and month, inspect missing dates, and count potential duplicates identified by matching Message-ID values.

```sh
python3.15 tools/eml_inventory.py /path/to/eml-export --timezone Asia/Tokyo
```

The tool reads headers locally and produces aggregate JSON. It excludes individual filenames, subjects, addresses, and Message-IDs. Source folder names appear in the output, so check them before sharing. Monthly counts use the message's `Date` header and include potential duplicates.

## Local LLM classification and review

The optional LM Studio workflow currently uses Japanese-language classification prompts and fictional Japanese demo messages. The review interface is in English by default. You can ask a coding agent to localize the visible interface in `tools/pilot_review_app.py` to your preferred language. Keep stored label and reason codes, database and manifest formats, and the original mail content intact.

`marketing` means genuine first-party promotion by a legitimate business, including unsolicited promotion. Training combines `ham` and `marketing` into `keep`.

Load a locally downloaded model in LM Studio before running the demo. Disable LM Link when working with real messages, since it can route requests made to `127.0.0.1` to another device. Specify the model identifier used by the LM Studio API with `--model`. If the local API requires authentication, provide the token through the `SIFT_LM_STUDIO_TOKEN` environment variable. [LM Link documentation](https://lmstudio.ai/docs/developer/core/lmlink)

```sh
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-review.txt
mkdir -p local
python tools/pilot_review.py demo local/demo.sift-review.sqlite3 --model YOUR_LOCAL_MODEL_ID
python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- local/demo.sift-review.sqlite3 --demo --model YOUR_LOCAL_MODEL_ID
```

The demo uses fictional personal, booking, promotional, and suspected impersonation messages. In the review interface, inspect the sample ID, label, and reason, then approve, correct, or defer the decision. Choose a message or use Previous and Next to revisit reviewed messages. Select Resume unreviewed to return to the first pending message. Headers, including subject, sender, date, recipients, reply-to, and authentication results, and a text representation of the body appear by default. Turn off Show subject, sender, and body to hide them. Model decisions and reviewed labels are stored separately.

To process real messages, place a selection manifest in the parent directory of the EML export and pass it to `run`. Supply `source_directory` and `files`. A manifest accepts up to 50 files with a `sample_id` (for example, `pilot-01`) and a `relative_path` from the source directory. Add `--reasoning-off` if you want the same reasoning setting used in the Qwen experiments.

```sh
python tools/pilot_review.py run /path/to/pilot.json local/pilot.sift-review.sqlite3 --model YOUR_LOCAL_MODEL_ID
python tools/pilot_review.py summary local/pilot.sift-review.sqlite3
python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- local/pilot.sift-review.sqlite3 --manifest /path/to/pilot.json --model YOUR_LOCAL_MODEL_ID
```

The classification CLI sends the sender, subject, body, reply-to, reported sender authentication, delivery and reply headers, and link domains to the local LM Studio API at `127.0.0.1`. New runs convert HTML locally to Markdown and preserve headings, paragraphs, lists, and data tables. Image-button destinations appear as code next to their alternative text. Layout tables are rendered as text. Plain text is used when there is no extractable HTML text. Resuming an existing result database retains its original body selection and formatting method. The reported authentication headers are treated as messages' unverified reports. The tool leaves linked destinations, embedded images, and attachments unopened. The review UI reads the selected email locally. Result databases and CLI output contain aggregate results and labels, excluding message bodies, subjects, addresses, and file paths.

For human-first labeling, prepare a separate result database with `prepare-review` and open the UI with `--blind`. Preparation reads only the manifest. The blind review interface hides model decisions and their reasons.

```sh
python tools/pilot_review.py prepare-review /path/to/pilot.json local/human.sift-review.sqlite3
python -m streamlit run tools/pilot_review_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false -- local/human.sift-review.sqlite3 --manifest /path/to/pilot.json --blind
```

Enable Bulk labeling to choose labels row by row while viewing the subject and sender and save them in one batch. Select a sample to view its body. If preliminary labels and summaries are available, add `--suggestions /path/to/suggestions.json` with `--blind`. The suggestions file contains the manifest's `manifest_sha256` and a `suggestions` object keyed by sample ID. Each suggestion contains a `label` and one to three `highlights`. Saving the selection confirms the labels.

When all human labels are confirmed, classify the same manifest in a separate result database. To open the comparison UI, specify the model's result database, `--manifest`, `--model`, and the confirmed database via `--reference`. You can view both labels and navigate disagreements.

To audit a subset of model labels, add `--confidence --reasoning-off` to `run`. After completion, execute `prepare-audit RESULTS_FILE` and start the UI with `--audit`. All `unknown` and confidence 1–2 results are selected, plus about 10% of each label/confidence group at levels 3–5 (at least one if the group has messages). If you resume classification and add results, run `prepare-audit` again to update the selection. Select Show all messages to view unselected items. Confidence is the model's self-assessment and is intended to prioritize review.

For review on another device on your home Wi-Fi, supply your computer's private IPv4 address as `--server.address` and pass the application flag `--lan` after `--`. Set a strong access code in `SIFT_REVIEW_ACCESS_CODE` before launching, then access the interface at `http://PRIVATE_IP:8501`. This configuration uses HTTP within your private network.

## Train locally from confirmed labels

`train_baseline` vectorizes the sender, subject, and body separately using character 2–4-gram frequencies and trains Multinomial Naive Bayes. It combines `ham` and `marketing` into `keep` and excludes `unknown` from training. It uses local files and prints aggregate information only.

```sh
mkdir -p local/models
python3.15 -m venv local/.venv-train
local/.venv-train/bin/python -m pip install -r requirements-train.txt
local/.venv-train/bin/python -m tools.train_baseline local/models/baseline.sift-model.joblib \
  --batch /path/to/pilot.json local/human.sift-review.sqlite3 human-review-only
```

Repeat `--batch` for multiple reviewed batches. For reviews of model-generated labels, specify the original model identifier. Use `--expected-count` to require a particular training count. `--html-first` prioritizes text extracted from HTML. `--structured-features` also uses reply-to, reported authentication, and relationships between displayed URLs and destinations. Inference uses the `preprocessing_version` stored in the model. Keep learned weights and vocabulary in private local storage and choose the quarantine threshold using a held-out calibration set, separate from the final evaluation set.

## License

[Apache License 2.0](LICENSE)
