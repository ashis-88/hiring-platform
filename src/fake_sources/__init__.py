"""Fake_Sources: a local imitation of the Naukri and LinkedIn partner APIs.

It serves synthetic, deterministic candidate data in each partner's own payload shape, can push
signed webhooks to the Hiring Platform, and can inject faults. It is a development and test tool;
the Hiring Platform refuses to use it in staging and production.

It deliberately does not import ``hiring_platform``: it stands in for an external partner, and
sharing code would hide contract mismatches.
"""
