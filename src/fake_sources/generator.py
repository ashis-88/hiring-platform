"""Deterministic synthetic people.

A :class:`Person` is provider-neutral; the provider modules render it in each partner's shape.
Everything is derived from one seed through a private ``random.Random`` and a seeded Faker
instance, so the same seed always yields the same people. Emails use the reserved ``example.in``
domain and companies come from a fixed fictional list; no real person's data is produced.
"""

import random
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import phonenumbers
from faker import Faker

CITIES = (
    "Bengaluru", "Hyderabad", "Pune", "Chennai", "Mumbai",
    "Gurugram", "Noida", "Kolkata", "Ahmedabad", "Kochi",
)  # fmt: skip

COMPANIES = (
    "Acme Tech", "Nimbus Analytics", "Bluepeak Software", "Indus Cloudworks", "Saffron Systems",
    "Lotus Fintech", "Tarang Labs", "Monsoon Digital", "Kaveri Infotech", "Peacock Data",
)  # fmt: skip

INSTITUTES = ("NIT Trichy", "VIT Vellore", "BITS Pilani", "IIIT Hyderabad", "Anna University",
              "Pune University", "Manipal Institute of Technology", "Amity University")  # fmt: skip
DEGREES = ("B.Tech", "B.E.", "M.Tech", "MCA", "B.Sc")


@dataclass(frozen=True, slots=True)
class RoleFamily:
    key: str
    titles: tuple[str, ...]
    core_skills: tuple[str, ...]
    extra_skills: tuple[str, ...]


ROLE_FAMILIES = (
    RoleFamily(
        "java_backend",
        ("Software Engineer", "Senior Software Engineer", "Java Developer", "Backend Engineer"),
        ("Java", "Spring Boot", "Microservices"),
        ("AWS", "Kafka", "Docker", "Kubernetes", "PostgreSQL", "Hibernate", "REST APIs", "Redis"),
    ),
    RoleFamily(
        "data_engineering",
        ("Data Engineer", "Senior Data Engineer", "Big Data Developer"),
        ("Python", "Apache Spark", "SQL"),
        ("Airflow", "AWS", "Kafka", "Hadoop", "Snowflake", "Databricks", "Scala"),
    ),
    RoleFamily(
        "frontend",
        ("Frontend Developer", "UI Engineer", "React Developer"),
        ("JavaScript", "React", "TypeScript"),
        ("Redux", "HTML", "CSS", "Next.js", "Node.js", "GraphQL", "Jest"),
    ),
    RoleFamily(
        "devops",
        ("DevOps Engineer", "Site Reliability Engineer", "Cloud Engineer"),
        ("AWS", "Kubernetes", "Terraform"),
        ("Docker", "Jenkins", "Linux", "Python", "Prometheus", "Ansible", "CI/CD"),
    ),
    RoleFamily(
        "qa",
        ("QA Engineer", "SDET", "Automation Test Engineer"),
        ("Selenium", "Java", "Test Automation"),
        ("TestNG", "Cucumber", "REST Assured", "Jenkins", "SQL", "Postman"),
    ),
)

_MOBILE_PREFIXES = tuple(
    [
        "98",
        "99",
        "97",
        "96",
        "95",
        "94",
        "93",
        "91",
        "90",
        "89",
        "88",
        "87",
        "86",
        "85",
        "84",
        "83",
        "82",
        "81",
        "80",
        "79",
        "78",
        "77",
        "76",
        "70",
    ]
)
REFERENCE_NOW = datetime(2025, 8, 1, 9, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Job:
    title: str
    company: str
    start: tuple[int, int]
    end: tuple[int, int] | None


@dataclass(frozen=True, slots=True)
class Person:
    key: str
    first_name: str
    last_name: str
    email: str | None
    mobile: str | None
    city: str
    preferred_cities: tuple[str, ...]
    family: str
    jobs: tuple[Job, ...]
    skills: tuple[str, ...]
    education: tuple[tuple[str, str, int], ...]
    notice_days: int
    expected_ctc: int
    resume_format: str | None
    last_modified: datetime
    experience_months: int
    flags: frozenset[str] = field(default_factory=frozenset)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def title(self) -> str:
        return self.jobs[0].title

    @property
    def employer(self) -> str:
        return self.jobs[0].company

    def with_changes(self, **changes: object) -> "Person":
        return replace(self, **changes)  # type: ignore[arg-type]


def _ascii(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", folded.lower()) or "user"


class PersonGenerator:
    def __init__(self, seed: int) -> None:
        self._random = random.Random(seed)
        self._faker = Faker("en_IN")
        self._faker.seed_instance(seed)
        self._counter = 0
        self._used_emails: set[str] = set()
        self._used_mobiles: set[str] = set()

    def mobile(self) -> str:
        while True:
            number = self._random.choice(_MOBILE_PREFIXES) + "".join(
                str(self._random.randint(0, 9)) for _ in range(8)
            )
            if number in self._used_mobiles:
                continue
            if phonenumbers.is_valid_number(phonenumbers.parse(number, "IN")):
                self._used_mobiles.add(number)
                return number

    def email(self, first: str, last: str) -> str:
        base = f"{_ascii(first)}.{_ascii(last)}"
        candidate = f"{base}@example.in"
        suffix = 1
        while candidate in self._used_emails:
            suffix += 1
            candidate = f"{base}{suffix}@example.in"
        self._used_emails.add(candidate)
        return candidate

    def person(
        self,
        *,
        family: str | None = None,
        city: str | None = None,
        experience_months: int | None = None,
    ) -> Person:
        rng = self._random
        self._counter += 1
        role = next((f for f in ROLE_FAMILIES if f.key == family), None) or rng.choice(
            ROLE_FAMILIES
        )
        first, last = self._faker.first_name(), self._faker.last_name()
        if experience_months is None:
            experience_months = rng.randint(0, 16 * 12)
        jobs = self._jobs(role, experience_months)
        extras = rng.sample(role.extra_skills, k=rng.randint(1, 4))
        skills = (*role.core_skills[: rng.randint(2, 3)], *extras)
        home = city or rng.choice(CITIES)
        graduation = REFERENCE_NOW.year - experience_months // 12 - rng.randint(0, 1)
        return Person(
            key=f"P{self._counter:05d}",
            first_name=first,
            last_name=last,
            email=self.email(first, last),
            mobile=self.mobile(),
            city=home,
            preferred_cities=tuple(sorted({home, *rng.sample(CITIES, k=rng.randint(0, 2))})),
            family=role.key,
            jobs=jobs,
            skills=skills,
            education=((rng.choice(DEGREES), rng.choice(INSTITUTES), graduation),),
            notice_days=rng.choice((0, 15, 30, 60, 90)),
            expected_ctc=rng.randrange(400_000, 4_000_000, 50_000),
            resume_format=rng.choice(("pdf", "pdf", "docx", "txt")),
            last_modified=REFERENCE_NOW - timedelta(minutes=rng.randint(0, 60 * 24 * 90)),
            experience_months=experience_months,
        )

    def _jobs(self, role: RoleFamily, experience_months: int) -> tuple[Job, ...]:
        rng = self._random
        now_index = REFERENCE_NOW.year * 12 + REFERENCE_NOW.month - 1
        remaining = max(experience_months, 1)
        end_index: int | None = None
        jobs: list[Job] = []
        cursor = now_index
        while remaining > 0:
            length = min(remaining, rng.randint(12, 48))
            start_index = cursor - length
            jobs.append(
                Job(
                    title=rng.choice(role.titles),
                    company=rng.choice(COMPANIES),
                    start=(start_index // 12, start_index % 12 + 1),
                    end=None if end_index is None else (end_index // 12, end_index % 12 + 1),
                )
            )
            remaining -= length
            end_index = start_index
            cursor = start_index
        return tuple(jobs)


def generate_people(seed: int, count: int) -> list[Person]:
    generator = PersonGenerator(seed)
    return [generator.person() for _ in range(count)]
