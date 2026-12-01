"""Deterministic resume rendering in PDF, DOCX and plain text.

Both document libraries stamp the current time into their output by default (PDF creation date,
DOCX core properties and ZIP entry times). Those are pinned so a resume's bytes, and therefore its
checksum, depend only on the person.
"""

import io
import zipfile
from datetime import UTC, datetime

from docx import Document
from fpdf import FPDF

from fake_sources.generator import Person

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT = "text/plain"
MEDIA_TYPES = {"pdf": PDF, "docx": DOCX, "txt": TEXT}
EXTENSIONS = {"pdf": "pdf", "docx": "docx", "txt": "txt"}
_FIXED_TIME = datetime(2025, 1, 1, tzinfo=UTC)


def _lines(person: Person) -> list[str]:
    lines = [
        person.full_name,
        f"{person.title} at {person.employer}",
        f"Location: {person.city}",
    ]
    if person.email:
        lines.append(f"Email: {person.email}")
    if person.mobile:
        lines.append(f"Phone: +91 {person.mobile[:5]} {person.mobile[5:]}")
    years, months = divmod(person.experience_months, 12)
    lines += ["", f"Experience: {years} years {months} months", "", "Work history"]
    for job in person.jobs:
        end = "Present" if job.end is None else f"{job.end[1]:02d}/{job.end[0]}"
        lines.append(f"- {job.title}, {job.company} ({job.start[1]:02d}/{job.start[0]} - {end})")
    # One ``Skill: <name>`` line per skill, the form the Outreach_Service's local CV extractor
    # recognizes.
    lines += ["", "Skills", *(f"Skill: {skill}" for skill in person.skills), "", "Education"]
    for degree, institute, year in person.education:
        lines.append(f"- {degree}, {institute}, {year}")
    return lines


def render_text(person: Person) -> bytes:
    return ("\n".join(_lines(person)) + "\n").encode("utf-8")


def render_pdf(person: Person) -> bytes:
    pdf = FPDF()
    pdf.set_creation_date(_FIXED_TIME)
    pdf.set_title(f"Resume - {person.full_name}")
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    for line in _lines(person):
        safe = line.encode("latin-1", "replace").decode("latin-1")
        pdf.cell(0, 7, safe, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def render_docx(person: Person) -> bytes:
    document = Document()
    properties = document.core_properties
    properties.created = _FIXED_TIME.replace(tzinfo=None)
    properties.modified = _FIXED_TIME.replace(tzinfo=None)
    properties.last_modified_by = "fake-sources"
    properties.author = "fake-sources"
    for line in _lines(person):
        document.add_paragraph(line)
    buffer = io.BytesIO()
    document.save(buffer)
    return _pin_zip_times(buffer.getvalue())


def _pin_zip_times(data: bytes) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for info in sorted(source.infolist(), key=lambda i: i.filename):
            pinned = zipfile.ZipInfo(info.filename, date_time=(2025, 1, 1, 0, 0, 0))
            pinned.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(pinned, source.read(info.filename))
    return output.getvalue()


def render(person: Person, fmt: str) -> bytes:
    if fmt == "pdf":
        return render_pdf(person)
    if fmt == "docx":
        return render_docx(person)
    if fmt == "txt":
        return render_text(person)
    raise ValueError(f"unknown resume format {fmt!r}")


def filename(person: Person, fmt: str) -> str:
    return f"{person.first_name}_{person.last_name}.{EXTENSIONS[fmt]}".replace(" ", "_")
