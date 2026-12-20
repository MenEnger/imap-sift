---
name: imap-sift-plan-adaptation
description: Determine what to change in imap-sift for a user's mail server or runtime, such as MOVE, authentication, folder behavior or an alternative state store. Produce a targeted implementation and verification plan.
license: Apache-2.0
---

# Plan a server or runtime adaptation

Translate the user's environment and desired behavior into the smallest viable changes to the portable core, adapters, or deployment configuration.

## Inputs

- Target mail server and its relevant capabilities or the result of `imap-sift-check-server`.
- Desired behavior, such as native MOVE, a different folder, a different authentication mechanism, or a different execution platform.
- Required safety properties and operational constraints, including restoration, retries, and whether the existing mailbox state must be retained.

Example request: "My server supports UID MOVE. What would I need to change to use it?"

## Workflow

1. Locate the imap-sift checkout (https://github.com/MenEnger/imap-sift). If absent, obtain the public source in the working environment as needed. Project paths are checkout-relative, including when the skill was installed elsewhere. Read `README.md`, the affected code in `sift/`, `infra/aws/worker.py` or `infra/aws/dynamo.py` when applicable, and the relevant tests. For AWS, also read the `Worker.Properties`, Scheduler target, and relevant parameters in `infra/aws/template.yaml`, including `ReservedConcurrentExecutions`. Distinguish existing template settings, observed deployment settings, and proposed changes; check for other entry points that may overlap a poll. Establish current behavior and the user's server capabilities before proposing changes.
2. Identify changes at the appropriate boundary: connection/authentication and IMAP commands in the mailbox adapter, quarantine sequencing and recovery in the polling workflow, persistence in the `StateStore` implementation, and credentials, scheduling or cloud resources in the runtime entry point. Consider configuration changes first when supported.
3. For MOVE or other write semantics, compare the server's guarantees with the existing durable write intents, UID generation checks, identity verification, and restoration cutoff. Native MOVE can remove the source before the client verifies the destination; discuss whether that change in guarantee is acceptable. A crash after persisting a write intent but before sending the command may look identical to a lost response; reconcile the observed state before deciding an outcome. Keep conditional state updates and serialize active polls for each mailbox. Specify how existing pending operations and cursor data would be handled on upgrade, choose the recovery path from the persisted operation phase even after the configured write method changes, and establish when an older version can safely be restored (including any pending phases it cannot read).
4. Describe the proposed changes and the smallest synthetic tests that would validate them, including duplicate invocation, lost responses, server capability errors, and restoration where relevant. Identify any provider behaviors that need a disposable test mailbox before deployment. Carry out edits only when the user requests implementation; any live mail writes or cloud changes require the user's authorization.

## Deliverables

- A concise recommendation with the reason for each proposed change, alternative approaches when meaningful, and relevant files or interfaces.
- Expected behavior before and after the adaptation, migration or compatibility implications, and a verification plan using fictional messages and simulated failures.
- A list of any unresolved server or runtime facts and the least intrusive way to verify them. Keep reports containing private environment settings outside Git or at a verified ignored path.
