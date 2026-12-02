"""LinkedIn partner connector (Talent Solutions: Job Postings, Apply Connect, Recruiter System
Connect; partner approval required, LD-13).

LinkedIn publishes parts of these APIs, and the default contract file aligns its names with them:

- auth: OAuth2 client credentials (2-legged), ``POST https://www.linkedin.com/oauth/v2/accessToken``
  https://learn.microsoft.com/en-us/linkedin/shared/authentication/client-credentials-flow
- job posting: ``POST /rest/simpleJobPostings`` with ``x-restli-method: batch_create``,
  ``LinkedIn-Version`` header, ``externalJobPostingId`` and ``jobPostingOperationType``
  (``CREATE``/``UPDATE``/``CLOSE``); per-element status inside a 200 response
  https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/create-jobs
- Apply Connect customer provisioning and ``/atsIntegrations``:
https://learn.microsoft.com/en-us/linkedin/talent/apply-connect/create-configure-customer-application

Applicant delivery, candidate search, profile and attachment shapes are not public; those parts of
the contract are UNCERTIFIED assumptions to be replaced with the partner-provided spec. LinkedIn
access is OAuth2 only, so the contract must use ``oauth2_client_credentials``.
"""

from hiring_platform.connectors.contract import LoadedContract
from hiring_platform.connectors.partner import PartnerConnector
from hiring_platform.connectors.transport import PartnerTransport
from hiring_platform.domain.enums import SourceProvider

DEFAULT_CONTRACT_PATH = "contracts/partners/linkedin/linkedin-partner.v0.contract.json"


class LinkedInPartnerConnector(PartnerConnector):
    def __init__(self, *, loaded: LoadedContract, transport: PartnerTransport) -> None:
        if loaded.contract.auth.kind != "oauth2_client_credentials":
            raise ValueError("LinkedIn partner APIs require OAuth2 client credentials")
        super().__init__(provider=SourceProvider.LINKEDIN, loaded=loaded, transport=transport)
