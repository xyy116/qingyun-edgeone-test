#!/usr/bin/env python3
"""Collect Dexter Chua's Cambridge lecture notes into a classified archive.

The script is intended for an isolated GitHub Actions runner with network access.
It downloads the authoritative website PDFs and TEX sources without modifying
those files, adds available example sheets and source dependencies, validates
PDFs, compile-tests each TEX file, and writes manifests/reports.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://dec41.user.srcf.net/notes/"
REPO_URL = "https://github.com/dalcde/cam-notes.git"
EXPECTED_COURSES = 62
OUTPUT_ROOT = Path(os.environ.get("OUTPUT_ROOT", "dec41_cambridge_lecture_notes_by_topic")).resolve()
WORK_ROOT = Path(os.environ.get("WORK_ROOT", ".dec41_work")).resolve()

TOPICS = [
    "01_Analysis",
    "02_Geometry_and_Topology",
    "03_Algebra",
    "04_Number_Theory",
    "05_Probability_and_Statistics",
    "06_Combinatorics_and_Discrete_Math",
    "07_Logic_and_Foundations",
    "08_Applied_Mathematics",
    "09_Physics",
    "10_Computer_Science_and_Information",
    "11_Other_or_Interdisciplinary",
]

CLASSIFICATION = {
    "01_Analysis": {
        "Analysis I", "Analysis II", "Complex Analysis", "Complex Methods",
        "Linear Analysis", "Analysis of Partial Differential Equations",
    },
    "02_Geometry_and_Topology": {
        "Geometry", "Metric and Topological Spaces", "Algebraic Topology",
        "Differential Geometry", "Positivity in Algebraic Geometry",
        "Riemannian Geometry", "Symplectic Geometry",
        "Topics in Geometric Group Theory", "Bounded Cohomology",
    },
    "03_Algebra": {
        "Groups", "Vectors and Matrices", "Linear Algebra",
        "Groups, Rings and Modules", "Galois Theory", "Representation Theory",
        "Algebras",
    },
    "04_Number_Theory": {
        "Numbers and Sets", "Number Fields", "Local Fields",
        "Modular Forms and L-functions", "Topics in Number Theory",
    },
    "05_Probability_and_Statistics": {
        "Probability", "Markov Chains", "Statistics", "Probability and Measure",
        "Advanced Probability", "Modern Statistical Methods",
        "Percolation and Random Walks on Graphs", "Schramm–Loewner Evolutions",
        "Stochastic Calculus and Applications",
    },
    "06_Combinatorics_and_Discrete_Math": {
        "Combinatorics", "Extremal Graph Theory", "Ramsey Theory",
    },
    "07_Logic_and_Foundations": {
        "Logic and Set Theory", "Logic",
    },
    "08_Applied_Mathematics": {
        "Differential Equations", "Vector Calculus", "Methods", "Fluid Dynamics",
        "Numerical Analysis", "Optimisation", "Variational Principles",
        "Integrable Systems", "Hydrodynamic Stability",
    },
    "09_Physics": {
        "Dynamics and Relativity", "Quantum Mechanics", "Electromagnetism",
        "Statistical Physics", "Quantum Field Theory",
        "Symmetries, Fields and Particles", "Advanced Quantum Field Theory",
        "The Standard Model", "Theoretical Physics of Soft Condensed Matter",
        "Classical and Quantum Solitons",
    },
    "10_Computer_Science_and_Information": {"Quantum Computation"},
}

IGNORED_LINK_LABELS = {
    "html", "pdf (trim)", "pdf (defs)", "pdf (thm)", "pdf (thm+proof)",
    "official notes",
}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (compatible; lecture-notes-archiver/1.0; +https://openai.com/)"
})


@dataclass
class Course:
    part: str
    term: str
    heading: str
    title: str
    year: str
    lecturer: str
    links: list[tuple[str, str]]
    pdf_url: str = ""
    tex_url: str = ""
    supplementary_urls: list[tuple[str, str]] = field(default_factory=list)
    topic: str = "11_Other_or_Interdisciplinary"
    term_code: str = ""
    slug: str = ""
    course_dir: Optional[Path] = None
    pdf_file: Optional[Path] = None
    tex_file: Optional[Path] = None
    pdf_sha256: str = ""
    tex_sha256: str = ""
    pdf_pages: str = ""
    pdf_validation: str = "NOT_TESTED"
    render_validation: str = "NOT_TESTED"
    compile_status: str = "NOT_TESTED"
    compile_engine: str = "latexmk/pdflatex"
    compile_seconds: float = 0.0
    compile_summary: str = ""
    supplementary_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def normalize_text(value: str) -> str:
    return " ".join(value.replace("\xa0", " ").split())


def ascii_slug(value: str) -> str:
    value = value.replace("–", "-").replace("—", "-")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")
    return value or "course"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def request_bytes(url: str, attempts: int = 5) -> bytes:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            response = SESSION.get(url, timeout=(30, 300), allow_redirects=True)
            response.raise_for_status()
            return response.content
        except Exception as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"download failed after {attempts} attempts: {url}: {last_error}")


def download_to(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(request_bytes(url))


def classify(title: str) -> str:
    normalized = title.replace("–", "-")
    for topic, titles in CLASSIFICATION.items():
        for candidate in titles:
            if normalized == candidate.replace("–", "-"):
                return topic
    return "11_Other_or_Interdisciplinary"


def parse_courses() -> tuple[list[Course], str]:
    page = request_bytes(BASE_URL).decode("utf-8", errors="replace")
    soup = BeautifulSoup(page, "html.parser")

    header_url = ""
    for a in soup.find_all("a", href=True):
        href = urljoin(BASE_URL, a["href"])
        if Path(urlparse(href).path).name.lower() == "header.tex":
            header_url = href
            break
    if not header_url:
        header_url = urljoin(BASE_URL, "header.tex")

    courses: list[Course] = []
    current_part = ""
    current_term = ""

    for node in soup.find_all(["h1", "h2", "h3", "h4"]):
        text = normalize_text(node.get_text(" ", strip=True))
        if re.fullmatch(r"Part\s+(IA|IB|II|III|IV)", text, re.I):
            current_part = text
            continue
        if text.endswith("Term") and node.name in {"h2", "h3"}:
            current_term = text
            continue
        if node.name != "h4" or not current_part or not current_term:
            continue

        match = re.match(r"^(.*?)\s*\((\d{4}),\s*(.*?)\)\s*$", text)
        if match:
            title, year, lecturer = [normalize_text(x) for x in match.groups()]
        else:
            title, year, lecturer = text, "", ""

        links: list[tuple[str, str]] = []
        sibling = node.next_sibling
        while sibling is not None:
            if isinstance(sibling, Tag) and sibling.name in {"h1", "h2", "h3", "h4"}:
                break
            if isinstance(sibling, Tag):
                for a in sibling.find_all("a", href=True):
                    label = normalize_text(a.get_text(" ", strip=True))
                    links.append((label, urljoin(BASE_URL, a["href"])))
            sibling = sibling.next_sibling

        course = Course(
            part=current_part,
            term=current_term,
            heading=text,
            title=title,
            year=year,
            lecturer=lecturer,
            links=links,
        )

        for label, url in links:
            key = label.casefold()
            if key == "pdf" and not course.pdf_url:
                course.pdf_url = url
            elif key in {"tex", "src", "source"} and not course.tex_url:
                course.tex_url = url
            elif "example sheet" in key:
                course.supplementary_urls.append((label or "Example Sheet", url))
            elif (
                urlparse(url).netloc == urlparse(BASE_URL).netloc
                and key not in IGNORED_LINK_LABELS
                and key not in {"pdf", "tex", "src", "source"}
                and not key.startswith("pdf (")
                and url.lower().split("?")[0].endswith((".pdf", ".tex", ".zip", ".txt"))
            ):
                course.supplementary_urls.append((label or "Supplementary", url))

        parsed_path = Path(unquote(urlparse(course.pdf_url or course.tex_url).path))
        parts = [p for p in parsed_path.parts if p]
        if "notes" in parts:
            idx = parts.index("notes")
            if len(parts) > idx + 2:
                course.term_code = parts[idx + 1]
        if not course.term_code and len(parts) >= 2:
            course.term_code = parts[-2]
        course.slug = Path(parsed_path.name).stem if parsed_path.name else ascii_slug(title).lower()
        course.topic = classify(title)
        courses.append(course)

    return courses, header_url


def unique_filename(url: str, label: str, used: set[str]) -> str:
    path_name = Path(unquote(urlparse(url).path)).name
    name = path_name or f"{ascii_slug(label)}.bin"
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate = name
    counter = 2
    while candidate.casefold() in used:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    used.add(candidate.casefold())
    return candidate


def run_command(cmd: list[str], cwd: Path, timeout: int, log_path: Optional[Path] = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(proc.stdout, encoding="utf-8", errors="replace")
    return proc


def validate_pdf(course: Course, render_dir: Path) -> None:
    assert course.pdf_file is not None
    path = course.pdf_file
    try:
        with path.open("rb") as f:
            if f.read(5) != b"%PDF-":
                raise ValueError("file does not start with %PDF-")
        info = run_command(["pdfinfo", str(path)], cwd=path.parent, timeout=120)
        if info.returncode != 0:
            raise RuntimeError(info.stdout[-1500:])
        match = re.search(r"^Pages:\s*(\d+)\s*$", info.stdout, re.M)
        course.pdf_pages = match.group(1) if match else ""
        course.pdf_validation = "PASS"
    except Exception as exc:
        course.pdf_validation = "FAIL"
        course.errors.append(f"PDF validation: {exc}")
        return

    try:
        render_dir.mkdir(parents=True, exist_ok=True)
        render_base = render_dir / f"{ascii_slug(course.part)}_{course.term_code}_{course.slug}"
        proc = run_command(
            ["pdftoppm", "-f", "1", "-l", "1", "-singlefile", "-scale-to", "256", "-png", str(path), str(render_base)],
            cwd=path.parent,
            timeout=180,
        )
        rendered = render_base.with_suffix(".png")
        if proc.returncode != 0 or not rendered.exists() or rendered.stat().st_size == 0:
            raise RuntimeError(proc.stdout[-1500:] or "first-page render did not produce a PNG")
        course.render_validation = "PASS"
        rendered.unlink(missing_ok=True)
    except Exception as exc:
        course.render_validation = "FAIL"
        course.errors.append(f"PDF first-page render: {exc}")


def clean_auxiliary_files(directory: Path, stem: str) -> None:
    for suffix in [
        ".aux", ".bbl", ".bcf", ".blg", ".fdb_latexmk", ".fls", ".idx",
        ".ilg", ".ind", ".lof", ".log", ".lot", ".nav", ".out", ".run.xml",
        ".snm", ".synctex.gz", ".toc", ".vrb", ".xdv",
    ]:
        (directory / f"{stem}{suffix}").unlink(missing_ok=True)


def summarize_latex_failure(log_text: str) -> str:
    patterns = [
        r"^! LaTeX Error:.*$", r"^! Package .* Error:.*$", r"^! Undefined control sequence.*$",
        r"^.*LaTeX Error: File `[^']+' not found\..*$", r"^.*Emergency stop\..*$",
        r"^.*Fatal error occurred.*$",
    ]
    hits: list[str] = []
    for line in log_text.splitlines():
        stripped = line.strip()
        if any(re.match(pattern, stripped) for pattern in patterns):
            if stripped not in hits:
                hits.append(stripped)
        if len(hits) >= 4:
            break
    if hits:
        return " | ".join(hits)[:1200]
    return " ".join(log_text.splitlines()[-12:])[:1200] or "latexmk returned a non-zero status"


def copy_used_dependencies(course: Course, repo_root: Path, compile_dir: Path, tex_stem: str, header_source: Path) -> None:
    assert course.course_dir is not None
    output_dir = course.course_dir
    header_dest = output_dir / "header.tex"
    shutil.copy2(header_source, header_dest)
    course.supplementary_files.append(str(header_dest.relative_to(output_dir)))

    fls_path = compile_dir / f"{tex_stem}.fls"
    copied_realpaths: set[Path] = set()
    candidates: list[Path] = []
    if fls_path.exists():
        for line in fls_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.startswith("INPUT "):
                continue
            raw = line[6:].strip()
            path = Path(raw)
            path = (compile_dir / path).resolve() if not path.is_absolute() else path.resolve()
            try:
                path.relative_to(repo_root.resolve())
            except ValueError:
                continue
            if not path.exists() or not path.is_file():
                continue
            if path.name in {f"{tex_stem}.tex", "header.tex"}:
                continue
            if path.suffix.lower() in {".aux", ".log", ".out", ".toc", ".fls", ".fdb_latexmk", ".pdf"} and path.parent == compile_dir:
                continue
            candidates.append(path)

    source_text = (compile_dir / f"{tex_stem}.tex").read_text(encoding="utf-8", errors="replace")
    dependency_regexes = [
        r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}",
        r"\\(?:input|include|lstinputlisting|includepdf)(?:\[[^\]]*\])?\{([^{}]+)\}",
        r"\\(?:bibliography|addbibresource)\{([^{}]+)\}",
    ]
    for pattern in dependency_regexes:
        for value in re.findall(pattern, source_text):
            for item in value.split(","):
                raw = item.strip()
                if not raw or "\\" in raw or "#" in raw:
                    continue
                variants = [raw]
                p = Path(raw)
                if not p.suffix:
                    variants.extend(raw + ext for ext in [".tex", ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".bib"])
                variants.extend(v.replace("image/", "images/", 1) for v in list(variants) if v.startswith("image/"))
                variants.extend(v.replace("images/", "image/", 1) for v in list(variants) if v.startswith("images/"))
                for variant in variants:
                    candidate = (compile_dir / variant).resolve()
                    if candidate.exists() and candidate.is_file():
                        candidates.append(candidate)

    for source in candidates:
        real = source.resolve()
        if real in copied_realpaths:
            continue
        copied_realpaths.add(real)
        try:
            relative = source.relative_to(compile_dir)
            if ".." in relative.parts:
                raise ValueError
            destination = output_dir / relative
        except ValueError:
            destination = output_dir / "supplementary" / "source_dependencies" / source.relative_to(repo_root)
        if destination.name in {course.pdf_file.name if course.pdf_file else "", course.tex_file.name if course.tex_file else ""}:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        rel_text = str(destination.relative_to(output_dir))
        if rel_text not in course.supplementary_files:
            course.supplementary_files.append(rel_text)


def compile_course(course: Course, repo_root: Path, header_source: Path, logs_dir: Path) -> None:
    assert course.tex_file is not None and course.course_dir is not None
    term_dir = repo_root / course.term_code
    target_tex = term_dir / course.tex_file.name
    if not term_dir.exists():
        course.compile_status = "FAIL"
        course.compile_summary = f"Repository term directory not found: {course.term_code}"
        course.errors.append(course.compile_summary)
        return

    target_tex.write_bytes(course.tex_file.read_bytes())
    term_header = term_dir / "header.tex"
    if term_header.exists() or term_header.is_symlink():
        term_header.unlink()
    shutil.copy2(header_source, term_header)

    stem = target_tex.stem
    clean_auxiliary_files(term_dir, stem)
    log_path = logs_dir / f"{ascii_slug(course.part)}__{course.term_code}__{stem}.log"
    started = time.monotonic()
    try:
        proc = run_command(
            ["latexmk", "-pdf", "-recorder", "-interaction=nonstopmode", "-file-line-error", "-halt-on-error", target_tex.name],
            cwd=term_dir,
            timeout=900,
            log_path=log_path,
        )
        course.compile_seconds = round(time.monotonic() - started, 1)
        generated_pdf = term_dir / f"{stem}.pdf"
        if proc.returncode == 0 and generated_pdf.exists() and generated_pdf.stat().st_size > 0:
            course.compile_status = "PASS"
            course.compile_summary = "Compiled successfully with latexmk/pdflatex."
            log_path.unlink(missing_ok=True)
        else:
            course.compile_status = "FAIL"
            course.compile_summary = summarize_latex_failure(proc.stdout)
            course.errors.append(f"TeX compilation: {course.compile_summary}")
    except subprocess.TimeoutExpired as exc:
        course.compile_seconds = round(time.monotonic() - started, 1)
        course.compile_status = "FAIL"
        course.compile_summary = "Compilation exceeded the 900-second per-course limit."
        course.errors.append(f"TeX compilation: {course.compile_summary}")
        output = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(output + "\n\nTIMEOUT\n", encoding="utf-8", errors="replace")
    except Exception as exc:
        course.compile_seconds = round(time.monotonic() - started, 1)
        course.compile_status = "FAIL"
        course.compile_summary = str(exc)
        course.errors.append(f"TeX compilation: {exc}")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(str(exc), encoding="utf-8")

    copy_used_dependencies(course, repo_root, term_dir, stem, header_source)
    clean_auxiliary_files(term_dir, stem)
    (term_dir / f"{stem}.pdf").unlink(missing_ok=True)


def write_source_urls(course: Course, header_url: str) -> None:
    assert course.course_dir is not None
    lines = [
        f"Course: {course.heading}", f"Part: {course.part}", f"Term: {course.term}",
        f"Topic classification: {course.topic}",
        f"Main PDF (preserved byte-for-byte): {course.pdf_url}",
        f"TEX source: {course.tex_url}",
    ]
    if course.supplementary_urls:
        lines.append("Supplementary links:")
        lines.extend(f"- {label}: {url}" for label, url in course.supplementary_urls)
    lines.append(f"Shared header source: {header_url}")
    (course.course_dir / "SOURCE_URLS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_reports(courses: list[Course], inventory_errors: list[str]) -> None:
    rows = []
    for course in courses:
        rows.append({
            "topic": course.topic, "part": course.part, "term": course.term,
            "term_code": course.term_code, "course": course.title, "year": course.year,
            "lecturer": course.lecturer,
            "folder": str(course.course_dir.relative_to(OUTPUT_ROOT)) if course.course_dir else "",
            "main_pdf": course.pdf_file.name if course.pdf_file else "",
            "tex_file": course.tex_file.name if course.tex_file else "",
            "pdf_pages": course.pdf_pages, "pdf_sha256": course.pdf_sha256,
            "tex_sha256": course.tex_sha256, "pdf_validation": course.pdf_validation,
            "first_page_render": course.render_validation, "compile_status": course.compile_status,
            "compile_engine": course.compile_engine, "compile_seconds": f"{course.compile_seconds:.1f}",
            "compile_summary": course.compile_summary,
            "supplementary_file_count": str(len(course.supplementary_files)),
            "pdf_url": course.pdf_url, "tex_url": course.tex_url,
        })

    fieldnames = list(rows[0].keys()) if rows else []
    with (OUTPUT_ROOT / "INDEX.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    manifest = {
        "source_page": BASE_URL, "source_repository": REPO_URL,
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "expected_course_count": EXPECTED_COURSES, "discovered_course_count": len(courses),
        "topics": TOPICS, "inventory_errors": inventory_errors, "courses": rows,
    }
    (OUTPUT_ROOT / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    passed = [c for c in courses if c.compile_status == "PASS"]
    failed = [c for c in courses if c.compile_status != "PASS"]
    pdf_failed = [c for c in courses if c.pdf_validation != "PASS" or c.render_validation != "PASS"]

    report = [
        "# TeX Compilation and PDF Validation Report", "",
        f"- Courses discovered: **{len(courses)}** (expected {EXPECTED_COURSES})",
        f"- TeX compilation passed: **{len(passed)}**",
        f"- TeX compilation failed/not tested: **{len(failed)}**",
        f"- PDFs passing structural and first-page-render checks: **{len(courses) - len(pdf_failed)}**",
        "- Compilation command: `latexmk -pdf -recorder -interaction=nonstopmode -file-line-error -halt-on-error <course>.tex`",
        "- The downloaded website PDFs were never rewritten, recompressed, merged, or replaced by compilation output.", "",
    ]
    if inventory_errors:
        report.extend(["## Inventory/download issues", ""] + [f"- {e}" for e in inventory_errors] + [""])
    report.extend(["## TeX files that did not compile smoothly", ""])
    if failed:
        for c in failed:
            report.append(f"- **{c.part} — {c.title}** (`{c.term_code}/{c.tex_file.name if c.tex_file else ''}`): {c.compile_summary or c.compile_status}")
    else:
        report.append("None. All discovered TeX files compiled successfully.")
    report.extend(["", "## PDF validation failures", ""])
    if pdf_failed:
        for c in pdf_failed:
            report.append(f"- **{c.part} — {c.title}**: structural={c.pdf_validation}; render={c.render_validation}; {'; '.join(c.errors)}")
    else:
        report.append("None. Every main PDF passed `pdfinfo` and a first-page render test.")
    report.extend(["", "## Per-course compilation status", ""])
    report.append("| Topic | Part | Course | Status | Seconds | Summary |")
    report.append("|---|---|---|---:|---:|---|")
    for c in courses:
        summary = (c.compile_summary or "").replace("|", "\\|").replace("\n", " ")
        report.append(f"| {c.topic} | {c.part} | {c.title} | {c.compile_status} | {c.compile_seconds:.1f} | {summary} |")
    (OUTPUT_ROOT / "COMPILATION_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    failed_lines = [
        f"{c.part} | {c.term} | {c.title} | {c.tex_file.name if c.tex_file else ''} | {c.compile_summary}"
        for c in failed
    ]
    (OUTPUT_ROOT / "FAILED_COMPILATIONS.txt").write_text(
        ("\n".join(failed_lines) + "\n") if failed_lines else "None. All discovered TeX files compiled successfully.\n",
        encoding="utf-8",
    )

    index_md = [
        "# Classified Cambridge Lecture Notes Index", "",
        f"This archive contains **{len(courses)}** course folders collected from {BASE_URL}.",
        "Each folder contains the website's main `PDF`, the provided `TEX` source, `header.tex`, available example sheets, source dependencies actually used during compilation, and `SOURCE_URLS.txt`.", "",
    ]
    for topic in TOPICS:
        topic_courses = [c for c in courses if c.topic == topic]
        if not topic_courses:
            continue
        index_md.extend([f"## {topic}", ""])
        for c in topic_courses:
            rel = c.course_dir.relative_to(OUTPUT_ROOT) if c.course_dir else ""
            index_md.append(f"- **{c.part} — {c.title}** ({c.year}, {c.lecturer}) — `{rel}` — compile: **{c.compile_status}**")
        index_md.append("")
    (OUTPUT_ROOT / "INDEX.md").write_text("\n".join(index_md), encoding="utf-8")

    readme = f"""# Dexter Chua Cambridge Lecture Notes — Classified Archive

Source page: {BASE_URL}
Source repository used for image/source dependencies: {REPO_URL}

## Contents

- {len(courses)} course folders, classified by primary topic.
- One original website PDF and one website TEX source per discovered course.
- Available example sheets and compilation dependencies.
- `INDEX.md`, `INDEX.csv`, and `MANIFEST.json`.
- `COMPILATION_REPORT.md` and `FAILED_COMPILATIONS.txt`.
- `CHECKSUMS.sha256` for integrity verification.

## Preservation and verification

The main PDFs are the exact bytes downloaded from the links labelled `PDF`; they were not recompressed or replaced. Each main PDF was checked with `pdfinfo` and by rendering page 1 with `pdftoppm`. TeX test builds were produced only in a temporary working tree and were not substituted for the website PDFs.

Course classifications are editorial and based on each course's primary subject. Full source URLs and metadata are recorded per course and in the manifest.
"""
    (OUTPUT_ROOT / "README.md").write_text(readme, encoding="utf-8")


def write_checksums() -> None:
    checksum_path = OUTPUT_ROOT / "CHECKSUMS.sha256"
    entries = []
    for path in sorted(OUTPUT_ROOT.rglob("*")):
        if not path.is_file() or path == checksum_path:
            continue
        entries.append(f"{sha256_file(path)}  {path.relative_to(OUTPUT_ROOT).as_posix()}")
    checksum_path.write_text("\n".join(entries) + "\n", encoding="utf-8")


def main() -> int:
    shutil.rmtree(OUTPUT_ROOT, ignore_errors=True)
    shutil.rmtree(WORK_ROOT, ignore_errors=True)
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    for topic in TOPICS:
        (OUTPUT_ROOT / topic).mkdir(parents=True, exist_ok=True)

    inventory_errors: list[str] = []
    courses, header_url = parse_courses()
    if len(courses) != EXPECTED_COURSES:
        inventory_errors.append(f"Expected {EXPECTED_COURSES} courses but discovered {len(courses)}.")
    missing_links = [c.heading for c in courses if not c.pdf_url or not c.tex_url]
    if missing_links:
        inventory_errors.append("Missing main PDF or TEX links: " + "; ".join(missing_links))
    print(f"Discovered {len(courses)} courses; header={header_url}", flush=True)

    header_source = WORK_ROOT / "header.tex"
    try:
        download_to(header_url, header_source)
    except Exception as exc:
        inventory_errors.append(f"Failed to download header.tex: {exc}")

    repo_root = WORK_ROOT / "cam-notes"
    clone = run_command(["git", "clone", "--depth", "1", REPO_URL, str(repo_root)], cwd=WORK_ROOT, timeout=900)
    if clone.returncode != 0:
        inventory_errors.append("Git clone failed: " + clone.stdout[-2000:])
    if not header_source.exists() and (repo_root / "header.tex").exists():
        shutil.copy2(repo_root / "header.tex", header_source)

    render_dir = WORK_ROOT / "render_checks"
    logs_dir = OUTPUT_ROOT / "compilation_logs"

    for number, course in enumerate(courses, start=1):
        folder_name = f"{ascii_slug(course.part)}__{course.term_code}__{ascii_slug(course.title)}"
        course.course_dir = OUTPUT_ROOT / course.topic / folder_name
        course.course_dir.mkdir(parents=True, exist_ok=True)
        print(f"[{number:02d}/{len(courses)}] {course.part} / {course.title}", flush=True)

        used: set[str] = set()
        if course.pdf_url:
            pdf_name = unique_filename(course.pdf_url, "PDF", used)
            course.pdf_file = course.course_dir / pdf_name
            try:
                download_to(course.pdf_url, course.pdf_file)
                course.pdf_sha256 = sha256_file(course.pdf_file)
                validate_pdf(course, render_dir)
            except Exception as exc:
                course.pdf_validation = "FAIL"
                course.render_validation = "NOT_TESTED"
                course.errors.append(f"Main PDF download: {exc}")
                inventory_errors.append(f"{course.part} — {course.title}: main PDF download failed: {exc}")

        if course.tex_url:
            tex_name = unique_filename(course.tex_url, "TEX", used)
            course.tex_file = course.course_dir / tex_name
            try:
                download_to(course.tex_url, course.tex_file)
                course.tex_sha256 = sha256_file(course.tex_file)
            except Exception as exc:
                course.compile_status = "FAIL"
                course.compile_summary = f"TEX download failed: {exc}"
                course.errors.append(course.compile_summary)
                inventory_errors.append(f"{course.part} — {course.title}: TEX download failed: {exc}")

        supp_dir = course.course_dir / "supplementary"
        for label, url in course.supplementary_urls:
            try:
                name = unique_filename(url, label, used)
                destination = supp_dir / name
                download_to(url, destination)
                course.supplementary_files.append(str(destination.relative_to(course.course_dir)))
            except Exception as exc:
                message = f"Supplementary download failed ({label}, {url}): {exc}"
                course.errors.append(message)
                inventory_errors.append(f"{course.part} — {course.title}: {message}")

        if course.tex_file and course.tex_file.exists() and repo_root.exists() and header_source.exists():
            compile_course(course, repo_root, header_source, logs_dir)
        elif course.compile_status == "NOT_TESTED":
            course.compile_status = "FAIL"
            course.compile_summary = "Compilation prerequisites were unavailable."
            course.errors.append(course.compile_summary)

        write_source_urls(course, header_url)
        metadata = {
            "course": course.title, "heading": course.heading, "part": course.part,
            "term": course.term, "term_code": course.term_code, "topic": course.topic,
            "year": course.year, "lecturer": course.lecturer, "pdf_url": course.pdf_url,
            "tex_url": course.tex_url, "pdf_sha256": course.pdf_sha256,
            "tex_sha256": course.tex_sha256, "pdf_pages": course.pdf_pages,
            "pdf_validation": course.pdf_validation, "first_page_render": course.render_validation,
            "compile_status": course.compile_status, "compile_summary": course.compile_summary,
            "supplementary_files": sorted(set(course.supplementary_files)), "errors": course.errors,
        }
        (course.course_dir / "COURSE_METADATA.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if logs_dir.exists() and not any(logs_dir.iterdir()):
        logs_dir.rmdir()
    write_reports(courses, inventory_errors)
    write_checksums()
    print("Archive build complete.", flush=True)
    print((OUTPUT_ROOT / "FAILED_COMPILATIONS.txt").read_text(encoding="utf-8"), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
