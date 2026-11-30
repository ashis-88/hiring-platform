"""Versioned skill alias table (``skills-aliases-v1``).

Lookup is by a key that ignores case, spaces, dots, hyphens and underscores, so "React.js",
"react js" and "ReactJS" all hit the same entry. Characters that change meaning (``+`` and ``#``)
are kept: C, C++ and C# are different skills. Every canonical name is also an alias of itself, which
is what makes canonicalization idempotent.

Changing an entry changes which candidates match a job, so bump the version with any edit.
"""

import re
from collections.abc import Mapping
from types import MappingProxyType

SKILL_ALIASES_VERSION = "skills-aliases-v1"

_CANONICAL: Mapping[str, tuple[str, ...]] = {
    "Java": ("core java", "java8", "java 11", "java 17", "j2se"),
    "Spring Boot": ("springboot", "spring-boot", "spring boot framework"),
    "Spring": ("spring framework", "spring mvc"),
    "Hibernate": ("hibernate orm", "jpa/hibernate"),
    "Microservices": ("micro services", "microservice", "micro-services"),
    "JavaScript": ("js", "java script", "ecmascript", "es6"),
    "TypeScript": ("ts",),
    "React": ("reactjs", "react.js", "react js"),
    "Angular": ("angularjs", "angular.js", "angular 2+"),
    "Vue.js": ("vue", "vuejs"),
    "Node.js": ("node", "nodejs", "node js"),
    "Express.js": ("express", "expressjs"),
    "Python": ("python3", "python 3", "py"),
    "Django": ("django framework",),
    "FastAPI": ("fast api",),
    "Flask": (),
    "Go": ("golang",),
    "C++": ("cpp", "c plus plus"),
    "C#": ("c sharp", "csharp"),
    ".NET": ("dotnet", "dot net", ".net core", "asp.net"),
    "SQL": ("structured query language",),
    "PostgreSQL": ("postgres", "postgre sql", "psql"),
    "MySQL": ("my sql",),
    "MongoDB": ("mongo", "mongo db"),
    "Redis": (),
    "Apache Kafka": ("kafka",),
    "Apache Spark": ("spark", "pyspark"),
    "Hadoop": ("apache hadoop",),
    "AWS": ("amazon web services", "aws cloud"),
    "Azure": ("microsoft azure", "ms azure"),
    "GCP": ("google cloud", "google cloud platform"),
    "Docker": ("docker containers",),
    "Kubernetes": ("k8s", "kube"),
    "Terraform": (),
    "Jenkins": (),
    "CI/CD": ("cicd", "ci cd", "continuous integration"),
    "Git": ("github", "gitlab"),
    "Linux": ("unix/linux",),
    "REST APIs": ("rest", "rest api", "restful", "restful apis", "restful services"),
    "GraphQL": ("graph ql",),
    "HTML": ("html5",),
    "CSS": ("css3",),
    "Machine Learning": ("ml",),
    "Deep Learning": ("dl",),
    "Data Engineering": ("data engineer",),
    "Selenium": ("selenium webdriver",),
    "Android": ("android development",),
    "Kotlin": (),
    "Swift": (),
    "Power BI": ("powerbi",),
    "Tableau": (),
    "Excel": ("ms excel", "microsoft excel", "advanced excel"),
}

_KEY_STRIP = re.compile(r"[\s._-]+")
_WHITESPACE = re.compile(r"\s+")


def skill_key(name: str) -> str:
    return _KEY_STRIP.sub("", name.casefold())


def _build() -> Mapping[str, str]:
    table: dict[str, str] = {}
    for canonical, aliases in _CANONICAL.items():
        for alias in (canonical, *aliases):
            key = skill_key(alias)
            existing = table.get(key)
            if existing is not None and existing != canonical:
                raise ValueError(f"alias {alias!r} maps to both {existing!r} and {canonical!r}")
            table[key] = canonical
    return MappingProxyType(table)


ALIASES: Mapping[str, str] = _build()


def canonical_skill(name: str) -> str | None:
    """Canonical name for a known skill, the trimmed name for an unknown one, ``None`` if blank."""

    trimmed = _WHITESPACE.sub(" ", name).strip()
    if not trimmed:
        return None
    return ALIASES.get(skill_key(trimmed), trimmed)


def canonical_skills(names: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Canonicalize and de-duplicate (case-insensitively), keeping first-seen order."""

    result: list[str] = []
    seen: set[str] = set()
    for name in names:
        canonical = canonical_skill(name)
        if canonical is None:
            continue
        key = skill_key(canonical)
        if key in seen:
            continue
        seen.add(key)
        result.append(canonical)
    return tuple(result)
