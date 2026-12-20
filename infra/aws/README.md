# AWS SAM deployment for IMAP polling

[template.yaml](template.yaml) defines a single-mailbox deployment in an AWS region of your choice. The original personal deployment was tested against sp-mode mail (NTT DOCOMO) using AWS Lambda. The public implementation has been tested with synthetic messages and simulated transports. Verify compatibility and classification accuracy in your own environment. The defaults are `ScheduleState=DISABLED` and `WorkerMode=read_only`. Principals with invocation permission can invoke the function directly while the schedule is disabled.

## Deployment package and worker contract

The template uses `dist/worker.zip` relative to its directory (`infra/aws/dist/worker.zip` from the repository root). This path is excluded from Git. Use [build_worker.py](../../tools/build_worker.py) to package the explicitly allowed files. Keep EMLs, review databases, credentials, training jobs, and caches outside the ZIP.

| Path in the ZIP | Contract |
| --- | --- |
| `worker.py` | [Python 3.15 on Amazon Linux 2023](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtimes.html), arm64 (AWS Graviton). Uses the [boto3 and botocore provided by Lambda](https://docs.aws.amazon.com/lambda/latest/dg/python-package.html). The handler receives an empty JSON object as a trigger. Connection settings and mode are fixed by deployment configuration. |
| `dynamo.py` | DynamoDB implementation of the state-store protocol with strongly consistent reads and conditional writes. |
| `sift/*.py` | Portable classifier interface, feature extraction, NB-SVM inference, IMAP operations, and quarantine state logic from the repository's top-level `sift/` package. |
| `model/nbsvm.json` | User-supplied inference data, included in NB-SVM packages. |
| `model/manifest.json` | NB-SVM `model_id`, `preprocessing_version`, dependency versions, `threshold`, and model file `sha256`. A score strictly greater than the threshold is a quarantine candidate. Equality is kept. |
| `sift/custom_classifier.py` | User-supplied Python source included in custom-classifier packages. |

NB-SVM verifies the format, supported versions, threshold, and hash at startup, and stops on validation failure. The internal hash detects mismatched artifacts. Before deployment, also compare the package with the independently recorded hash of the evaluated artifact. Learned vocabulary can contain fragments of email text. Restrict access to S3 objects and Lambda code, including previous versions.

- SAM `Parameters` configure CloudFormation. `ImapParameterName` is the path to an existing Standard SecureString in Parameter Store in the deployment region, for example `/imap-sift/imap-credentials`. `ImapHost` is the server hostname, `ImapPort` is the implicit TLS port (default 993), and `MailboxId` is a stable identifier for the same mailbox. Specify `ImapHost` and `MailboxId` explicitly. The Lambda environment contains these settings, `WORKER_MODE`, and `STATE_TABLE`. The SSM and DynamoDB SDK clients use the Lambda environment's default region.
- Store credentials in a single Standard SecureString JSON object containing `username`, `password`, `host`, `port`, and `mailbox_id`. The username and password must be nonblank printable ASCII strings. The worker verifies the destination and mailbox identifier against the SAM configuration before logging in. It calls `GetParameter(WithDecryption=True)` once per invocation, verifies the parameter type, name, destination, and identifier, then uses the credentials for the IMAP TLS login. Keep secret values out of the template, environment variables, logs, and return values. The default [aws/ssm key](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-setting-up.html) permits decryption by IAM principals in the same account, so the execution role has no additional KMS permission. Review the permissions if using a customer-managed key.
- `WORKER_MODE=read_only` opens IMAP read-only, fetches without setting the seen flag, and leaves the quarantine cursor alone. `quarantine` allows verified quarantine operations in the dedicated folder. The worker stops for a missing or unsupported mode. The worker enforces these IMAP permissions because AWS IAM does not control IMAP writes.
- `STATE_TABLE` is an on-demand Standard DynamoDB table. The configured `MailboxId` is the string partition key `mailboxId`. Its item stores `uidValidity`, `lastUid`, `scanStartedAt`, `revision`, and `pending` during quarantine. Reads are strongly consistent. Each `PutItem` replaces the item conditionally on the revision that was read. Results go to CloudWatch Logs with 30-day retention. [DynamoDB conditional versioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/BestPractices_ImplementingVersionControl.html)
- Standard worker logs contain correlation IDs, model versions, scores, decisions, operation stages, results, fixed event names and reason codes, and aggregate counts. Message bodies, attachments, headers, UIDs, fingerprints, and raw exceptions are excluded. The log group is pre-created, retained for 30 days, and the execution role can write only to that group's streams.

The supported authentication mechanism is implicit TLS with IMAP `LOGIN`. The worker retries with a compatibility TLS context only for a specific initial-handshake error at `imap.spmode.ne.jp:993`. Certificate and hostname validation remain enabled.

To upgrade the original sp-mode deployment, retain `ImapHost=imap.spmode.ne.jp`, `ImapPort=993`, and `MailboxId=spmode_mail`. Only that combination accepts the legacy two-field JSON containing `username` and `password`. For new deployments, register all five fields for the intended mailbox. To retain rollback compatibility with a Lambda version that accepts only the legacy format, store the five-field value at a new SSM path and retain the legacy value at the path used by the previous version.

## Register IMAP credentials

Register the parameter in Parameter Store before deploying. Supply its path to SAM. With `sam deploy --guided`, enter the parameter path and register the actual credentials separately through the AWS console.

Create or activate a local Python environment and start the [local JSON generator](../../tools/imap_credentials_app.py) from the repository root. The generator requires Streamlit and runs independently of the classifier and LM Studio.

The generator's visible labels and help text can be localized to your preferred language in `tools/imap_credentials_app.py`. Preserve the JSON field names, validation rules, credential values, and private handling of credentials.

```sh
python3.15 -m venv local/.venv-credentials
source local/.venv-credentials/bin/activate
python -m pip install -r requirements-review.txt
python -m streamlit run tools/imap_credentials_app.py --server.address=127.0.0.1 --browser.gatherUsageStats=false
```

1. Enter the IMAP host, port, and mailbox ID from the SAM configuration, plus the username and dedicated password. Select Show JSON for copying and copy the displayed value.
2. In Systems Manager → Parameter Store in the deployment region, create `/imap-sift/imap-credentials` as a Standard SecureString with data type `text` and AWS-managed key `alias/aws/ssm`. Paste the JSON into the value field. [Parameter creation in the AWS console](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-create-console.html)
3. After registration, select Clear JSON. The tool does not save inputs to a file. Register the parameter through the AWS console.

## Local tests with synthetic messages

Create a Python 3.15 environment matching the Lambda runtime. These tests run locally without external connections, then create a model and ZIP in a temporary directory from eight fictional messages (four keep, four quarantine candidates). Use a separately evaluated classifier when preparing a real deployment.

```sh
python3.15 -m venv local/.venv-aws
py=local/.venv-aws/bin/python
"$py" -m pip install -r requirements-review.txt -r requirements-train.txt
tmp=$(mktemp -d)
"$py" -m unittest discover -s tests -p 'test_aws*.py' &&
  "$py" -m tools.build_worker synthetic "$tmp/model" &&
  "$py" -m tools.build_worker package "$tmp/model" --output "$tmp/worker.zip"
```

[test_aws_model.py](../../tests/test_aws_model.py) compares synthetic-message features and scores with independent scikit-learn calculations and the existing STRUCTURED preprocessing. It extracts the ZIP and invokes `worker.handler` without training dependencies, using mocked SSM and IMAP. [test_aws_worker.py](../../tests/test_aws_worker.py) uses in-memory IMAP and DynamoDB transports to test read-only mode, restoration, duplicate executions, lost responses, inconclusive classifications, and subsequent processing.

## Export and package an evaluated NB-SVM model

`train` uses human-confirmed local labels. Repeat `--batch MANIFEST REVIEWS_DB REVIEW_MODEL_ID` for the evaluated batches in the same order as in the [review workflow](../../README.md). Use `human-review-only` for human-first labeling databases. The builder validates the source, counts, final review status, and duplicate EMLs. It combines `ham` and `marketing` into keep, uses `spam` as quarantine candidates and excludes `unknown` from training. Counts alone cannot establish sample identity. Keep calibration and final evaluation samples separate from training samples.

Set `$MODEL_DIR` to a new private directory excluded from Git, and use a new `$MODEL_ID` without personal information. Set `$THRESHOLD` to the threshold chosen during evaluation and `$TRAIN_COUNT` to the training count. The example uses placeholders. A batch can contain up to 50 messages. Choose the threshold through evaluation. Model and ZIP creation refuses existing output paths.

```sh
py=local/.venv-aws/bin/python
"$py" -m tools.build_worker train "$MODEL_DIR" \
  --model-id "$MODEL_ID" --threshold "$THRESHOLD" --expected-count "$TRAIN_COUNT" \
  --batch "$MANIFEST_1" "$REVIEWS_1" "$REVIEW_MODEL_1" \
  --batch "$MANIFEST_2" "$REVIEWS_2" "$REVIEW_MODEL_2" \
  --batch "$MANIFEST_3" "$REVIEWS_3" "$REVIEW_MODEL_3" \
  --batch "$MANIFEST_4" "$REVIEWS_4" "$REVIEW_MODEL_4"
```

Training uses the fixed inference preprocessing and checks every input against [train_baseline.py](../../tools/train_baseline.py). Character 2–4-grams use counts for sender and subject and presence for the body. Structured header and link features are added. The example trains a linear SVM weighted by the NB log-count ratio, using a 0.25 interpolation coefficient and an intercept. Change the model ID and repeat evaluation whenever the threshold or training data changes.

After evaluating and selecting the model, construct the deployment ZIP for SAM at `infra/aws/dist/worker.zip`. Packaging runs locally. Check the expanded size, compressed size, and ZIP hash before deployment.

```sh
"$py" -m tools.build_worker package "$MODEL_DIR"
```

## Package a custom classifier

Implement [SpamClassifier](../../sift/classifier.py) with a `model_id` free of personal information and a `classify(raw_email: bytes)` method. The identifier may contain 1–48 characters, beginning with an alphanumeric character, followed by alphanumeric characters, underscores, dots, or hyphens. Update it with each version. Return `Classification(is_spam, score)` with a Boolean decision and an optional finite numeric score. Raise `UnclassifiableMessage` when the message cannot be analyzed, allowing the worker to record an unscored result. Implementation errors or invalid return values leave the current UID unresolved for retry on a later invocation.

Define a `load_classifier()` function in a reviewed Python source file that returns the classifier. The file is packaged as `sift/custom_classifier.py`, allowing `from .classifier import Classification`. The builder includes that file and the allowlisted worker sources. Extend the packaging process for classifiers requiring additional libraries or model artifacts. A custom classifier receives raw message bytes. Review its handling of network access, standard output, and dependencies.

The [keep-all example](../../examples/keep_all_classifier.py) demonstrates custom packaging.

```sh
python3.15 -m tools.build_worker package-classifier examples/keep_all_classifier.py \
  --output local/keep-all-example.zip
```

After evaluating your real classifier, package it at `infra/aws/dist/worker.zip`. Packaging refuses existing ZIP paths.

## Polling and recovery

- In `read_only` mode, the worker samples up to ten messages in the most recent 1,000-UID range of `INBOX` using `EXAMINE` and `BODY.PEEK[]`. Repeated invocations can fetch the same message. This mode does not use the DynamoDB cursor or scan cutoff.
- In `quarantine` mode, the worker requires `UIDPLUS` and a selectable top-level `imap-sift` folder. Use one mailbox per stack. When moving to a different account, assign a different `MailboxId` to initialize a new cursor. On the first invocation with no state item, the worker stores `UIDVALIDITY`, `UIDNEXT - 1`, and the timestamp immediately before selecting the inbox, then exits. Polling begins on the next invocation, so messages already present during initialization are outside the cursor range. Subsequent polls examine ascending UID ranges of up to 1,000 and process at most ten messages, including a pending operation. The worker stops on an inbox generation change or inconsistent cursor.
- The worker fetches `INTERNALDATE` for unprocessed UIDs. A date older than the last completed range's cutoff `scanStartedAt` produces `keep / older_than_scan` without fetching the body. An indeterminate date produces `needs_review / internaldate_unavailable` and proceeds to the next UID. Dates in the same second are scored normally. The cutoff is the Unix timestamp immediately before inbox selection. It advances only after completing the range ending at the observed `UIDNEXT - 1`. If the message limit, UID span, or time budget interrupts the scan, the previous cutoff remains in use. Existing state without a cutoff continues via the UID cursor and gains a timestamp when a full range is completed. [sp-mode mail copy and internal date behavior](https://www.docomo.ne.jp/binary/pdf/service/developer/smart_phone/application/imap/mail_imap_spec_260126.pdf#page=65)
- For new decisions, already-deleted messages or messages larger than 8 MiB are left unscored without fetching their bodies. During pending quarantine reconciliation, the worker checks the raw content hash even for a deleted original. Unparseable messages are left unscored. Lambda has a 120-second timeout and the IMAP socket timeout is four seconds. If less than 12 seconds remain, the worker stops before storing a new IMAP write intent in `pending`. It checks the remaining time again immediately before sending. If interrupted between recording and sending, it reconciles from the stored phase.
- After recording `pending.state=copy_pending`, the worker issues UID COPY and verifies the destination folder generation, UID, deleted flag, and SHA-256 of the raw bytes. If COPYUID is unavailable, it searches all candidates at or beyond the pre-copy UIDNEXT (within a 1,000-UID span and at most ten candidates) for a unique matching copy. Successful verification advances `pending.state` to `copy_verified`.
- The worker reselects the inbox and verifies the original's folder generation, UID, fingerprint, and flags. It records `store_pending` before marking the individual message deleted, then verifies both sides again. It records `expunge_pending` before issuing UID EXPUNGE for that specific message and verifies that the destination remains valid and the original is gone. Interrupted writes are reconciled without repeating the same command. This approach tolerates temporary extra mailbox usage during COPY and assumes the user does not concurrently move or delete the same message.
- An inconclusive operation produces `needs_review` and the worker continues with subsequent messages. After logging the result, a conditional update advances `lastUid` and clears `pending`. Group duplicate recovery logs by `auditId` and `result`. Treat review-required outcomes separately from successful quarantine. Restore quarantined email by moving it to a regular folder in your mail client. Messages restored to `INBOX` are skipped if the server preserves their internal date and the cutoff is newer. A partial or interrupted batch, an equal timestamp, or a server that changes the internal date can cause another quarantine. Moving the message to a regular folder outside `INBOX` keeps it outside the scan.

## DynamoDB state schema

The AWS adapter in [dynamo.py](dynamo.py) implements the portable [StateStore](../../sift/ledger.py) protocol. The polling and quarantine logic only uses that protocol to read or atomically replace the state for a mailbox.

The `imap-sift-mailbox-state` table has one item per mailbox, with `mailboxId` as its string partition key and no sort key. Each item holds the current cursor and, only during a quarantine operation, a single `pending` map. The following values are fictional examples.

| Attribute | DynamoDB type | Example value | Meaning |
| --- | --- | --- | --- |
| `mailboxId` | S | `example-mailbox` | Stable mailbox identifier (partition key). |
| `uidValidity` | N | `11` | INBOX UID generation recorded at initialization. |
| `lastUid` | N | `300000` | Highest UID covered by the durable cursor. |
| `scanStartedAt` | N | `1797130800` | Unix seconds of the restoration cutoff from the last completed scan. May be absent in legacy state. |
| `revision` | N | `42` | Version used for conditional updates. |
| `pending` | M | See below | Optional in-progress quarantine operation. Removed when the operation finishes. |

The `pending` map contains these attributes.

| Attribute | DynamoDB type | Example value | Meaning |
| --- | --- | --- | --- |
| `uid` | N | `300001` | Original INBOX UID. |
| `auditId` | S | `0123456789abcdef0123456789abcdef` | Log correlation ID. |
| `modelId` | S | `example-classifier-v1` | Classifier version that made the decision. |
| `decision` | S | `isolate` | Original quarantine decision. |
| `score` | S | `0.82` | Optional classifier score, stored as a decimal string. |
| `state` | S | `copy_verified` | Current operation phase (`copy_pending`, `copy_verified`, `store_pending`, or `expunge_pending`). |
| `sha256` | S | 64 hexadecimal characters | SHA-256 fingerprint of the raw message, used to verify the copy. |
| `destUidValidity` | N | `22` | Quarantine folder UID generation. |
| `destUidNextBeforeCopy` | N | `501` | Destination UIDNEXT observed before COPY. |
| `destUid` | N | `501` | Identified destination UID. May be absent in `copy_pending`. |
| `copyConflict` | N | `1` | Optional conflict marker used only in `copy_pending` when no destination UID is known. |

`GetItem` uses a strongly consistent read. The first `PutItem` requires an absent partition key; later writes require the previously read `revision` and increment it. After quarantine completes or an operation requires review, the cursor advances and `pending` is removed in the same conditional write. Per-message decisions are recorded in CloudWatch Logs, so routine message processing does not create additional DynamoDB items.

## CloudWatch diagnostics and recovery

Select `/aws/lambda/imap-sift-worker` in CloudWatch Logs Insights to filter failures and resumptions. To trace one operation to its final outcome, replace the filter with `filter auditId = "CORRELATION_ID"`.

```text
fields @timestamp, @requestId, event, result, code, reason, verify_code, phase, auditId, processed
| filter event = "resume_pending" or result in ["failed", "needs_review", "time_limit"]
| sort @timestamp desc
```

| Log | Meaning |
| --- | --- |
| `result=failed`, `code=model_load_failed` | The bundled classifier or model failed to load or validate. |
| `result=failed`, `code=ssm_get_failed` | Parameter Store client setup, retrieval, or decryption failed. |
| `result=failed`, `code=credentials_invalid` | Invalid parameter type or name, invalid JSON credentials, or a destination or mailbox ID mismatch. |
| `result=failed`, `code=imap_dns_failed` / `imap_tcp_failed` / `imap_tls_failed` / `imap_initial_response_failed` | DNS, TCP, TLS, server greeting, or pre-login CAPABILITY failed. Includes a fixed `reason` when available and numeric `verify_code` for certificate verification failures. |
| `code=imap_tls_failed`, `reason=legacy_renegotiation_disabled` | OpenSSL rejected a TLS handshake with a peer that lacks RFC 5746 secure renegotiation support. |
| `event=imap_tls_legacy_server_connect` | The initial connection to `imap.spmode.ne.jp:993` encountered this error and retried once with a dedicated TLS context that verifies certificates and hostnames and disables later TLS renegotiation. |
| `result=failed`, `code=imap_login_failed` | IMAP `LOGIN` failed. |
| `result=failed`, `code=imap_fetch_timeout` / `imap_fetch_error` / `imap_fetch_rejected` | FETCH timed out, encountered a communication/protocol error, or was rejected. The invocation stops with the unresolved cursor and durable progress available for the next poll. |
| `result=needs_review`, `code=unclear_fetch`, etc. | The operation could not establish the message's identity during this invocation. After committing the cursor update, the worker advances to the next UID. |
| `result=time_limit` | The invocation stopped early because of the remaining time budget. The next invocation reconciles persisted progress. |
| `event=resume_pending` | The worker began reconciling a pending quarantine in DynamoDB. The log includes `phase` and `auditId`. |

Check CloudWatch metrics for delivery failures or invocation-capacity limits that occur before the Lambda handler begins. For Scheduler, inspect `TargetErrorCount` and `InvocationDroppedCount` in the `imap-sift` group. For Lambda, inspect `Throttles`, `AsyncEventAge`, and `AsyncEventsDropped`. The application's `resume_pending` event indicates actual quarantine recovery regardless of whether it was invoked by an AWS retry or the next scheduled poll. [Scheduler metrics](https://docs.aws.amazon.com/scheduler/latest/UserGuide/monitoring-cloudwatch.html) · [Lambda metrics](https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html)

During operation, inspect Lambda's `REPORT` fields `Duration` and `Billed Duration`, the frequency of `time_limit`, and follow-up recovery or review-required outcomes when tuning the timeout. Compare routine and long-running invocations. [Lambda execution logs](https://docs.aws.amazon.com/lambda/latest/dg/python-logging.html)

## Local template validation

Run these commands from the repository root. You can check syntax and resource definitions before building a ZIP. The public template was checked with cfn-lint 1.64.0. The earlier personal configuration used SAM CLI 1.175.0, cfn-lint 1.58.0, and aws-sam-translator 1.118.0.

```sh
(
  export SAM_CLI_TELEMETRY=0 SAM_CLI_SKIP_CHECKS=1 AWS_EC2_METADATA_DISABLED=true
  export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
  REGION=us-west-2  # Example validation region
  cfn-lint -r "$REGION" -t infra/aws/template.yaml &&
    sam validate --lint --region "$REGION" -t infra/aws/template.yaml
)
```

Template version comparisons use a minimal synthetic handler and dummy model. The SAM CLI package uploader is mocked to produce a fictional S3 URI from the file contents. Supply parameters, expand LanguageExtensions, and compare the SAM-transformed resources.

| Input | Expected result |
| --- | --- |
| Missing ZIP | Local package resolution fails. Lint alone cannot detect this. |
| Same ZIP and configuration, or a change only to `ScheduleState` | Same `AWS::Lambda::Version` logical ID. |
| Separate changes to code, model, threshold, mode, or SSM path | Each change generates a different version referenced by `WorkerAliaslive`. |
| All valid inputs | The Scheduler target and its invocation permission refer to the same alias ARN. The asynchronous invocation configuration applies to `live`. |

Static validation covers template structure. Before a real release, separately verify the ZIP contents, the [250 MB uncompressed size limit](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html), Linux imports, equivalent scores on synthetic messages, duplicate executions, recovery, and quarantine/restoration in local synthetic tests. Check compatibility with the intended mail server in read-only mode before enabling writes.

## AWS deployment and stopping the schedule

Prerequisites are an authenticated [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html), [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), a reviewed ZIP at `infra/aws/dist/worker.zip`, and the SecureString registered in the selected region. The [quick start](../../README.md#quick-start) builds an example ZIP using the standard library.

AWS resources have explicit names so they can be recognized in a shared account. Use `imap-sift` for the stack name and SAM deployment S3 prefix. The fixed names assume one stack per AWS account. Check for conflicts before deployment. IAM role names are account-wide.

| Resource | AWS name |
| --- | --- |
| Lambda and alias | `imap-sift-worker`, `live` |
| CloudWatch Logs | `/aws/lambda/imap-sift-worker` |
| IAM roles | `imap-sift-lambda-worker`, `imap-sift-scheduler-invoke` |
| DynamoDB | `imap-sift-mailbox-state` |
| Scheduler | Group `imap-sift`, schedule `imap-sift-poll` |

1. **Before uploading**, confirm the AWS account, deployment region, resources, IAM permissions, ZIP contents, size and hash, storage destination, and estimated monthly cost. The function allocates 768 MiB, has a 120-second timeout, and runs outside a VPC. Check that at least 100 unreserved concurrency slots remain after allocating [reserved concurrency of one](https://docs.aws.amazon.com/lambda/latest/dg/configuration-concurrency.html). Estimate execution time, logs, table requests, parameter decryption, retries, and S3 storage and requests using approximately 4,320 invocations in a 30-day month at ten-minute intervals.
2. After approving the upload, prepare a change set using the commands below from the repository root. Replace the example region, hostname, port, mailbox ID, and parameter path with your intended settings. They must match the credential JSON and its Parameter Store location. **SAM may create a managed S3 bucket and upload the ZIP during this step.** Confirm the upload destination in advance. Start with synthetic artifacts to check the bucket's public-access restrictions, encryption, access, and retention. The worker execution role does not need S3 access. [sam deploy options](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-cli-command-reference-sam-deploy.html) · [Named IAM roles](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-iam-role.html)

   ```sh
   REGION=us-west-2
   IMAP_HOST=imap.example.test
   IMAP_PORT=993
   MAILBOX_ID=example-mailbox
   IMAP_PARAMETER=/imap-sift/imap-credentials

   aws sts get-caller-identity --region "$REGION"
   ```

   Confirm that the identity is for the intended AWS account before running this command in the same shell.

   ```sh
   sam deploy --template-file infra/aws/template.yaml \
     --region "$REGION" --stack-name imap-sift \
     --capabilities CAPABILITY_NAMED_IAM \
     --resolve-s3 --s3-prefix imap-sift --no-execute-changeset \
     --parameter-overrides \
       "ParameterKey=ImapParameterName,ParameterValue=$IMAP_PARAMETER" \
       "ParameterKey=ImapHost,ParameterValue=$IMAP_HOST" \
       "ParameterKey=ImapPort,ParameterValue=$IMAP_PORT" \
       "ParameterKey=MailboxId,ParameterValue=$MAILBOX_ID" \
       ParameterKey=WorkerMode,ParameterValue=read_only \
       ParameterKey=ScheduleState,ParameterValue=DISABLED
   ```

3. Copy the change set ARN from the SAM output. Examine the resources, their permissions, and the `read_only` and `DISABLED` parameter values before executing the change set. In this example, the AWS CLI commands are separated so that you can review the result of the first before running the others.

   ```sh
   CHANGE_SET_ARN='PASTE_CHANGE_SET_ARN_HERE'
   aws cloudformation describe-change-set --change-set-name "$CHANGE_SET_ARN" --region "$REGION"
   ```

   After reviewing and accepting the proposed deployment, execute the change set for the new stack and wait for completion.

   ```sh
   aws cloudformation execute-change-set --change-set-name "$CHANGE_SET_ARN" --region "$REGION"
   aws cloudformation wait stack-create-complete --stack-name imap-sift --region "$REGION"
   ```

   Compare the outputs `LiveAliasArn`, `ScheduleArn`, `StateTableName`, and `LogGroupName` with the actual version, alias, and asynchronous invocation configuration. The [Scheduler trust policy](https://docs.aws.amazon.com/scheduler/latest/UserGuide/cross-service-confused-deputy-prevention.html) is scoped to the same account and dedicated group.

## Verify a read-only deployment

Confirm that the `live` alias points to the `read_only` version and the Scheduler is disabled. The following commands use the region selected above. [`aws lambda get-function-configuration`](https://docs.aws.amazon.com/cli/latest/reference/lambda/get-function-configuration.html) · [`aws scheduler get-schedule`](https://docs.aws.amazon.com/cli/latest/reference/scheduler/get-schedule.html)

```sh
aws lambda get-function-configuration --function-name imap-sift-worker --qualifier live \
  --region "$REGION" --query 'Environment.Variables.WORKER_MODE' --output text
aws scheduler get-schedule --group-name imap-sift --name imap-sift-poll \
  --region "$REGION" --query State --output text
```

Proceed only when these commands return `read_only` and `DISABLED`, respectively. Put a small fictional message in the test inbox and invoke the alias once. [`aws lambda invoke`](https://docs.aws.amazon.com/cli/latest/reference/lambda/invoke.html) · [`aws logs tail`](https://docs.aws.amazon.com/cli/latest/reference/logs/tail.html)

```sh
mkdir -p local
aws lambda invoke --function-name imap-sift-worker --qualifier live \
  --region "$REGION" --cli-read-timeout 130 \
  --cli-binary-format raw-in-base64-out --payload '{}' \
  local/read-only-result.json
aws logs tail /aws/lambda/imap-sift-worker --region "$REGION" --since 10m
```

Look for `StatusCode=200` without `FunctionError`, then `startup_timings`, a `keep` decision for an eligible fictional message with the keep-all classifier, and a final `result=ok` in CloudWatch Logs. Allow a short time for logs to appear. An empty inbox may produce `processed=0`. Read-only polling leaves the inbox and the cursor unchanged.

## Enable quarantine

Verify quarantine and restoration with synthetic messages locally, then verify connectivity and retrieval in `read_only` mode on the intended account with the selected classifier. Create a selectable top-level `imap-sift` folder and check for `UIDPLUS` support. Confirm the target, estimated cost, and intended mail operations, and obtain the necessary approval before enabling writes. With the schedule stopped, follow the [update procedure](#updates-and-rollback) to publish the `quarantine` version and check its configuration. With no existing state for the mailbox ID, its first invocation initializes the cursor and subsequent invocations process new arrivals. With existing state, the first invocation resumes from its saved position and may quarantine messages. Once verified, set `ScheduleState=ENABLED` to begin automatic quarantine.

Scheduler uses one retry for delivery failures and an event age limit of 60 seconds. Lambda allows one retry for function errors and an asynchronous event age limit of 120 seconds. Other retry rules apply for throttling and service errors. [Scheduler asynchronous delivery](https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html) · [Lambda asynchronous retries](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html)

## Updates and rollback

1. **Stop the Scheduler first.** If it is already disabled, verify its actual state and continue to step 2. Otherwise, use the currently deployed ZIP, template, mode, and SSM parameter path. Create a change set with `ScheduleState=DISABLED` and verify that only `PollSchedule.State` changes before executing it.
2. **Wait for deliveries and remaining processing to finish.** Verify that the schedule is disabled. Allow existing asynchronous events, pending retries, and in-flight invocations to finish. Confirm the compatibility between persisted quarantine state and the new version. Pending quarantine operations resume according to their original decisions, so confirm that none remain before changing the classifier.
3. **Deploy the new version while the schedule is stopped.** Apply the new ZIP and configuration with `ScheduleState=DISABLED`. Investigate unexpected table replacement before proceeding. Retaining the old table through deletion protection and Retain preserves its data, while the replacement would have separate state.
4. **Enable only the Scheduler after verification.** Verify the deployed version, mode, SSM path, and behavior. Keep that ZIP and configuration fixed and set `ScheduleState=ENABLED`. Review that the change set modifies only `PollSchedule.State` before executing it.

See [CloudFormation dependency ordering](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-dependson.html) and [the Lambda asynchronous queue](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html).

For [published versions](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-resource-function.html), use distinct S3 keys for distinct ZIP contents. Reuse the same ZIP for the same release and avoid overwriting an existing object key. [AWS::LanguageExtensions](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/transform-aws-languageextensions.html) is declared before the SAM transform to resolve parameter values before version calculation. Supply the original template on every update and avoid `--use-previous-template`. Updating credentials at the same SSM path does not publish a Lambda version.

Previous versions are retained. To roll back, stop the schedule and point the `live` alias at a verified version. This also restores its mode and SSM path, so confirm the current IAM role can use that path. After a manual change, reconcile the CloudFormation definition with the live alias. Table records, credential values, and prior mail operations retain their current state. When retiring the stack, inventory the retained table and deployment S3 artifacts separately. Retired Lambda functions lose access to their previous versions.
