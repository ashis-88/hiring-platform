"""Naukri partner connector (Info Edge employer/partner API, contract required; LD-13).

No public specification of the Naukri RMS/Resdex partner APIs exists, so every endpoint, parameter,
field and the webhook scheme come from the contract file
(``contracts/partners/naukri/naukri-partner.v0.contract.json`` by default), which is an
UNCERTIFIED assumption until Info Edge provides the real one. The contract may choose API-key or
OAuth2 client-credentials auth.
"""

from hiring_platform.connectors.contract import LoadedContract
from hiring_platform.connectors.partner import PartnerConnector
from hiring_platform.connectors.transport import PartnerTransport
from hiring_platform.domain.enums import SourceProvider

DEFAULT_CONTRACT_PATH = "contracts/partners/naukri/naukri-partner.v0.contract.json"
ALLOWED_AUTH = frozenset({"api_key", "oauth2_client_credentials"})


class NaukriPartnerConnector(PartnerConnector):
    def __init__(self, *, loaded: LoadedContract, transport: PartnerTransport) -> None:
        if loaded.contract.auth.kind not in ALLOWED_AUTH:
            raise ValueError("unsupported Naukri auth kind")
        super().__init__(provider=SourceProvider.NAUKRI, loaded=loaded, transport=transport)
