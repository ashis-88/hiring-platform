"""Partner connectors for the job boards (V2 task 13; design §12.1 connector triad, LD-13).

- ``ports``: the operation ports (job post sync, applicant webhook intake, candidate search,
  profile fetch, CV fetch, reconciliation listing) and the connector descriptor.
- ``contract``: the configurable partner contract (paths, auth, field mappings) loaded from a
  versioned file under ``contracts/partners``. The bundled files are UNCERTIFIED assumptions.
- ``partner``: the production adapter driven by that contract, with ``naukri`` and ``linkedin``
  supplying each partner's defaults.
- ``selector``: builds the connectors from settings and refuses fakes in staging and production.
- ``webhooks``, ``reconciliation``, ``state``, ``health``, ``job_posts``: the supporting services.
- ``certification``: the certification harness and its evidence format.

Official job-board APIs and partner feeds only. Nothing here scrapes (design §20).
"""
