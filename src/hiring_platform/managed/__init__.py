"""Managed production adapters for the provider-neutral ports (V2 task 12.1, P5-REQ-073).

Provider neutrality follows AI HRMS ``docs/runtime-composition.md``. AWS is LD-07 in
``docs/v2/launch-decisions.md``, which is proposed, not approved, so:

* every AWS import is under ``managed/aws/`` and nothing outside it names an AWS service. The AWS
  adapters are Secrets Manager (secret provider), S3 with SSE-KMS (object storage) and KMS
  (tenant-key wrapping for V2 task 12's ``KeyWrapperPort``);
* ``composition.build_container`` imports an AWS module only when its adapter is selected, so a
  local run never loads boto3;
* AWS credentials come from the SDK's default provider chain (the workload's IAM role). There is
  no access-key setting.

The Novu operator notifier speaks the Novu REST API over ``httpx`` and needs no SDK.

Every adapter carries ``adapter_name`` (its composition descriptor) and an async
``readiness_check`` that is non-mutating: it never sends, writes or reads a secret value.
"""
