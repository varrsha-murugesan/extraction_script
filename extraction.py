import re
import sys
import os
import json
import pymupdf
from collections import Counter


# ============================================================
# WINDOWS CONSOLE / FILE-REDIRECTION SAFETY
# ============================================================
#
# `python extraction.py >> output.txt` on Windows redirects
# stdout through the legacy cp1252 codepage by default, which
# cannot encode certain Unicode characters. Reconfiguring to
# UTF-8 (Python 3.7+) avoids that; on anything older this is a
# harmless no-op and the ASCII-only tree characters used below
# make the script safe either way.
# ============================================================

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# ============================================================
# CONFIGURATION
# ============================================================

# Directory (relative to this script) holding the source PDFs.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.path.join(SCRIPT_DIR, "Reimbursement")

# Directory (created next to this script) where every extracted
# JSON is written, one per source PDF.
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "extracted_contents_reimbursement")

# Filenames that START with a date are skipped entirely. Matches
# leading date-like tokens such as:
#   2-1-2026_policy.pdf   2.1.2026-policy.pdf   2026-02-01 policy.pdf
#   02_01_2026.pdf        2/1/26 policy.pdf
DATE_PREFIX_PATTERN = re.compile(
    r"^\s*\d{1,4}[-_./]\d{1,2}[-_./]\d{2,4}"
)

# Used only as a fallback single-heading test mode if no
# "Table of Contents" can be located in the document.
TARGET_HEADING = "Policy"

# Confirmed UHC blue from the PDF
UHC_BLUE = (0.0, 0.224, 0.545)

# Small tolerance for PDF floating-point color differences
COLOR_TOLERANCE = 0.03

# Text that marks the start of the Table of Contents block
TOC_TITLE_VARIANTS = ("table of contents", "contents")

# How far (in lines) we are willing to scan looking for TOC
# entries before giving up.
TOC_MAX_SCAN_LINES = 250

# Two TOC entries are considered to be at the same indentation
# level if their x-coordinates differ by less than this (points).
TOC_LEVEL_X_TOLERANCE = 5.0


# ============================================================
# STEP 1 : CHECK WHETHER A COLOR IS UHC BLUE   (PRESERVED)
# ============================================================

def is_uhc_blue(fill):

    if fill is None or len(fill) < 3:
        return False

    r, g, b = fill[:3]

    return (
        abs(r - UHC_BLUE[0]) <= COLOR_TOLERANCE
        and abs(g - UHC_BLUE[1]) <= COLOR_TOLERANCE
        and abs(b - UHC_BLUE[2]) <= COLOR_TOLERANCE
    )


# ============================================================
# STEP 2 : FIND BLUE RECTANGLES ON A PAGE   (PRESERVED)
# ============================================================

def get_blue_regions(page):

    blue_regions = []

    for drawing in page.get_drawings():

        rect = drawing.get("rect")
        fill = drawing.get("fill")

        if rect is None:
            continue

        if not is_uhc_blue(fill):
            continue

        # UHC section bars are wide.
        if rect.width < 250:
            continue

        # Ignore unusually large objects.
        if rect.height > 50:
            continue

        blue_regions.append(pymupdf.Rect(rect))

    return blue_regions


# ============================================================
# STEP 3 : MERGE OVERLAPPING / ADJACENT BLUE RECTANGLES  (PRESERVED)
# ============================================================

def merge_blue_regions(regions):

    if not regions:
        return []

    regions = sorted(regions, key=lambda r: (r.y0, r.x0))

    merged = []

    for region in regions:

        if not merged:
            merged.append(region)
            continue

        previous = merged[-1]

        horizontal_overlap = (
            region.x0 <= previous.x1
            and region.x1 >= previous.x0
        )

        vertical_close = (
            region.y0 <= previous.y1 + 5
            and region.y1 >= previous.y0 - 5
        )

        if horizontal_overlap and vertical_close:

            merged[-1] = pymupdf.Rect(
                min(previous.x0, region.x0),
                min(previous.y0, region.y0),
                max(previous.x1, region.x1),
                max(previous.y1, region.y1)
            )

        else:
            merged.append(region)

    return merged


# ============================================================
# STEP 4 : CHECK WHETHER TEXT IS ON BLUE BACKGROUND  (PRESERVED)
# ============================================================

def is_inside_blue(line_bbox, blue_regions):

    line_rect = pymupdf.Rect(line_bbox)

    for region in blue_regions:

        center_x = (line_rect.x0 + line_rect.x1) / 2
        center_y = (line_rect.y0 + line_rect.y1) / 2
        center = pymupdf.Point(center_x, center_y)

        if region.contains(center):
            return True

        intersection = line_rect & region

        if intersection.is_empty:
            continue

        line_area = line_rect.width * line_rect.height

        if line_area <= 0:
            continue

        intersection_area = intersection.width * intersection.height
        overlap_ratio = intersection_area / line_area

        if overlap_ratio >= 0.30:
            return True

    return False


# ============================================================
# STEP 5 : EXTRACT EVERY LINE WITH LAYOUT INFORMATION  (PRESERVED)
# ============================================================

def extract_lines(doc):

    lines = []

    for page_number, page in enumerate(doc, start=1):

        blue_regions = get_blue_regions(page)
        blue_regions = merge_blue_regions(blue_regions)

        blocks = page.get_text("dict")["blocks"]

        for block in blocks:

            if "lines" not in block:
                continue

            for line in block["lines"]:

                spans = line["spans"]

                if not spans:
                    continue

                text = "".join(span["text"] for span in spans).strip()

                if not text:
                    continue

                font_size = round(
                    max(span["size"] for span in spans), 1
                )

                # Whitespace-only spans (e.g. a trailing "  " run tacked
                # onto an otherwise plain-weight line) can carry a bold
                # font/flag as a rendering artifact even though there is
                # no actual bold *text* on the line. Ignoring spans with
                # no visible characters avoids misclassifying an entire
                # line as bold because of one such stray span.
                bold = any(
                    (
                        ("Bold" in span["font"])
                        or ("Black" in span["font"])
                        or (span["flags"] & 16)
                    )
                    for span in spans
                    if span["text"].strip()
                )

                x = round(line["bbox"][0], 1)
                y = round(line["bbox"][1], 1)

                blue = is_inside_blue(line["bbox"], blue_regions)

                lines.append({
                    "page": page_number,
                    "text": text,
                    "font": font_size,
                    "bold": bold,
                    "x": x,
                    "y": y,
                    "bbox": line["bbox"],
                    "blue": blue
                })

    return lines


# ============================================================
# STEP 6 : REMOVE REPEATED HEADERS / FOOTERS  (PRESERVED)
# ============================================================

def clean_lines(lines, page_count):

    text_frequency = Counter(line["text"] for line in lines)

    cleaned_lines = []

    for line in lines:

        text = line["text"]

        # Field labels such as "Procedure Code(s)" / "Condition(s)" /
        # the modifiers table title legitimately repeat once per
        # subsection throughout a document (not once per page like a
        # real running header/footer), so a repeat count that happens
        # to reach page_count must never be enough to drop them - the
        # Reimbursement Guidelines subsection parser (STEP 21b) relies
        # on these exact lines surviving cleanup.
        normalized = normalize_heading_text(text)

        is_protected_field_label = (
            normalized in PROCEDURE_CODE_LABELS
            or normalized in CONDITION_LABELS
            or normalized in MODIFIER_LABELS
        )

        if is_protected_field_label:
            cleaned_lines.append(line)
            continue

        if text_frequency[text] >= page_count:
            continue

        if "Policy Number" in text:
            continue

        # Only the literal logo/header line ("UnitedHealthcare®
        # Medicare Advantage") should be dropped here. A blanket
        # substring match on "UnitedHealthcare" also caught genuine
        # body sentences like "UnitedHealthcare will not consider
        # reimbursement for..." - exactly the sentences the
        # Reimbursement Guidelines parser needs - and silently
        # deleted them. The registered-trademark symbol only appears
        # in the logo/header text, never in body copy, so anchoring
        # on that prefix is a safe, precise replacement.
        if text.startswith("UnitedHealthcare®"):
            continue

        if "Copyright" in text:
            continue

        if text == "CMS 1500":
            continue

        if text == "UB04":
            continue

        cleaned_lines.append(line)

    return cleaned_lines


# ============================================================
# HELPER : NORMALIZE HEADING TEXT FOR COMPARISON
# ============================================================
#
# Used both when parsing TOC entries and when matching a TOC
# title against body text, so that trivial punctuation
# differences (trailing "." or ":") don't break the match.
# Purely deterministic string handling - no ML involved.
# ============================================================

def normalize_heading_text(text):

    return text.strip().strip(":.").strip().lower()


# ============================================================
# STEP 6b : LOOSE (SINGULAR/PLURAL-TOLERANT) HEADING MATCH
# ============================================================
#
# Real UHC documents occasionally spell a heading one way in the
# Table of Contents and slightly differently on its own banner in
# the body - e.g. TOC says "Modifiers Codes" while the actual blue
# heading says "Modifier Codes" (Assistant-at-Surgery policy). A
# strict text match then fails silently and the whole section is
# never confirmed or extracted.
#
# This is a narrow, deterministic fallback: each word is stripped
# of a single trailing "s" (simple singular/plural folding only -
# no stemming library, no fuzzy/edit-distance matching), and used
# ONLY when the exact match in normalize_heading_text() already
# failed. Because it strictly widens (never narrows) what counts
# as a match, it can't break any heading pair that already matched
# exactly.
# ============================================================

def normalize_heading_loose(text):

    normalized = normalize_heading_text(text)

    words = normalized.split()

    stemmed_words = [
        word[:-1] if len(word) > 3 and word.endswith("s") else word
        for word in words
    ]

    return " ".join(stemmed_words)


def heading_text_matches(text, target_heading):

    if normalize_heading_text(text) == normalize_heading_text(target_heading):
        return True

    return normalize_heading_loose(text) == normalize_heading_loose(target_heading)


# ============================================================
# STEP 7 : FIND ALL OCCURRENCES OF A TARGET HEADING
# ============================================================
#
# Extended (non-breaking) to optionally restrict the search to
# a sub-range of `lines`. This lets us search "the whole
# document" (original behaviour, default arguments) or "just
# inside a parent heading's content" (used for TOC children).
# ============================================================

def find_target_occurrences(
    lines,
    target_heading,
    search_start=0,
    search_end=None
):

    occurrences = []

    end = search_end if search_end is not None else len(lines)

    for index in range(search_start, end):

        line = lines[index]

        if heading_text_matches(line["text"], target_heading):

            occurrence = line.copy()
            occurrence["index"] = index

            occurrences.append(occurrence)

    return occurrences


# ============================================================
# STEP 8 : DISPLAY ALL OCCURRENCES OF A HEADING  (kept, generalized)
# ============================================================

def print_occurrences(occurrences, heading_text):

    print("\n")
    print("=" * 90)
    print(f"ALL OCCURRENCES OF '{heading_text}'")
    print("=" * 90)

    if not occurrences:
        print("No occurrences found.")
        return

    for number, occurrence in enumerate(occurrences, start=1):

        print(f"\nOccurrence {number}")
        print(f"  Page       : {occurrence['page']}")
        print(f"  Font size  : {occurrence['font']}")
        print(f"  Bold       : {occurrence['bold']}")
        print(f"  Blue BG    : {occurrence['blue']}")
        print(f"  X          : {occurrence['x']}")
        print(f"  Y          : {occurrence['y']}")
        print(f"  Line index : {occurrence['index']}")


# ============================================================
# STEP 9 : VALIDATE THE ACTUAL HEADING
# ============================================================
#
# Core rule is unchanged: blue background is the discriminator
# that separates a real heading occurrence from a TOC entry or
# a stray mention of the same words in body text.
#
# Small, deliberate addition: when a heading legitimately
# repeats on blue backgrounds more than once (e.g. it also
# appears as a sub-section title elsewhere), we prefer the
# occurrence whose font size matches the *most common* font
# size among the blue occurrences of that exact heading text.
# This uses font size only as a consistency/validation signal
# between blue candidates - never as a "bigger than body text"
# filter, per the requirement.
# ============================================================

def find_valid_heading(occurrences, heading_text=None, verbose=True):

    heading_label = heading_text if heading_text is not None else TARGET_HEADING

    blue_occurrences = [o for o in occurrences if o["blue"]]

    if not blue_occurrences:

        if verbose:
            print(f"\nNo blue-background '{heading_label}' heading found.")

        return None

    font_counts = Counter(o["font"] for o in blue_occurrences)
    expected_font, _ = font_counts.most_common(1)[0]

    same_font = [o for o in blue_occurrences if o["font"] == expected_font]

    heading = same_font[0] if same_font else blue_occurrences[0]

    if verbose:
        print("\n")
        print("=" * 90)
        print("CONFIRMED HEADING")
        print("=" * 90)
        print(f"Heading    : {heading['text']}")
        print(f"Page       : {heading['page']}")
        print(f"Font size  : {heading['font']}")
        print(f"Blue BG    : {heading['blue']}")
        print(f"Line index : {heading['index']}")

    return heading


# ============================================================
# STEP 10 : FIND NEXT BLUE HEADING  (PRESERVED)
# ============================================================

def find_next_blue_heading(lines, start_index, heading_font_size):

    for index in range(start_index + 1, len(lines)):

        line = lines[index]

        if line["blue"] and line["font"] == heading_font_size:
            return index

    return None


# ============================================================
# STEP 11 : EXTRACT A HEADING'S CONTENT  (PRESERVED)
# ============================================================
#
# Content runs from just after the heading up to the next blue
# heading sharing the same font size - never cut off just
# because font size changes mid-paragraph (body text can share
# the heading's font size).
# ============================================================

def extract_heading_content(lines, heading):

    start_index = heading["index"]
    heading_font_size = heading["font"]

    next_heading_index = find_next_blue_heading(
        lines, start_index, heading_font_size
    )

    if next_heading_index is None:
        content_lines = lines[start_index + 1:]
    else:
        content_lines = lines[start_index + 1:next_heading_index]

    return content_lines, next_heading_index


# ============================================================
# STEP 12 : PRINT EXTRACTED CONTENT  (PRESERVED, generalized)
# ============================================================

def print_heading_content(heading, content_lines, next_heading_index, lines):

    print("\n")
    print("=" * 100)
    print(f"EXTRACTED CONTENT : {heading['text']}")
    print("=" * 100)

    print(f"Heading Page : {heading['page']}")
    print(f"Heading Font : {heading['font']}")
    print(f"Blue BG      : {heading['blue']}")

    print("\n")
    print("-" * 100)
    print("CONTENT")
    print("-" * 100)

    for line in content_lines:
        print(f"[Page {line['page']}] {line['text']}")

    print("\n")
    print("=" * 100)

    if next_heading_index is not None:

        next_heading = lines[next_heading_index]

        print("CONTENT STOPPED BEFORE:")
        print(f"  Heading : {next_heading['text']}")
        print(f"  Page    : {next_heading['page']}")
        print(f"  Font    : {next_heading['font']}")
        print(f"  Blue    : {next_heading['blue']}")

    else:

        print("No next blue heading with the same font size was found.")
        print("Content was extracted until the end of the document.")

    print("=" * 100)


# ============================================================
# STEP 13 : LOCATE THE TABLE OF CONTENTS
# ============================================================

def find_toc_start_index(lines):

    for index, line in enumerate(lines):

        text = line["text"].strip().lower()

        if text in TOC_TITLE_VARIANTS:
            return index

    return None


# ============================================================
# STEP 14 : PARSE A SINGLE TOC LINE INTO (title, page_number)
# ============================================================
#
# Two deterministic patterns are tried:
#
#   1. "Title .......... 12"   (dot / dash leaders + page number)
#   2. "Title 12"              (simple whitespace + page number)
#
# If neither pattern matches (some TOCs are hyperlink-only and
# never render a printed page number as text), we fall back to
# treating the whole line as a candidate title with page=None,
# but only when it "looks like" a heading (short, no terminal
# sentence punctuation) so we don't scoop up stray paragraph
# text. All of this is plain regex/string logic - no ML.
# ============================================================

_TOC_LEADER_PATTERN = re.compile(
    r"^(?P<title>.+?)\s*[.\u2024\u2026\u00b7\u2022\- ]{2,}\s*(?P<page>\d{1,4})\s*$"
)

_TOC_SIMPLE_PATTERN = re.compile(
    r"^(?P<title>[A-Za-z][A-Za-z0-9,/&()'\- ]{1,90}?)\s+(?P<page>\d{1,4})\s*$"
)


def parse_toc_entry(text):

    text = text.strip()

    if not text:
        return None

    match = _TOC_LEADER_PATTERN.match(text)

    if not match:
        match = _TOC_SIMPLE_PATTERN.match(text)

    if match:

        title = match.group("title").strip(" .\u2024\u2026\u00b7\u2022-")
        page_str = match.group("page")

        if not title:
            return None

        try:
            page_number = int(page_str)
        except ValueError:
            return None

        return title, page_number

    # ----------------------------------------------------------
    # Fallback: no explicit page-number leader on this line.
    # Only accept it as a bare title if it looks heading-like.
    # ----------------------------------------------------------

    looks_like_heading = (
        len(text) <= 80
        and not text.endswith(".")
        and not text.endswith(",")
    )

    if looks_like_heading:
        return text, None

    return None


# ============================================================
# STEP 15 : EXTRACT TOC ENTRIES (title, page, x/y, level source)
# ============================================================
#
# Scanning stops the moment we hit the first BLUE line after
# the TOC title, since blue backgrounds never appear on the
# TOC page itself in this document family - the first blue
# line marks the start of the actual body content.
# ============================================================

def extract_toc_entries(lines, toc_start_index, max_scan=TOC_MAX_SCAN_LINES):

    entries = []

    scan_end = min(len(lines), toc_start_index + 1 + max_scan)

    for index in range(toc_start_index + 1, scan_end):

        line = lines[index]

        if line["blue"]:
            break

        parsed = parse_toc_entry(line["text"])

        if parsed is None:
            continue

        title, page_number = parsed

        entries.append({
            "title": title,
            "page": page_number,
            "x": line["x"],
            "y": line["y"],
            "toc_line_index": index,
            "children": []
        })

    return entries


# ============================================================
# STEP 16 : DETECT HIERARCHY FROM TOC INDENTATION (x-coordinate)
# ============================================================
#
# Distinct x-coordinates (rounded, clustered within a small
# tolerance to absorb PDF rendering noise) are sorted; the
# smallest cluster is level 1, the next is level 2, and so on.
# This is derived purely from TOC layout, never from body
# content, per the requirement.
# ============================================================

def assign_toc_levels(entries, x_tolerance=TOC_LEVEL_X_TOLERANCE):

    if not entries:
        return

    xs = sorted(set(round(e["x"], 1) for e in entries))

    clusters = []

    for x in xs:

        if clusters and abs(x - clusters[-1][-1]) <= x_tolerance:
            clusters[-1].append(x)
        else:
            clusters.append([x])

    level_by_x = {}

    for level, cluster in enumerate(clusters, start=1):
        for x in cluster:
            level_by_x[x] = level

    for entry in entries:
        entry["level"] = level_by_x[round(entry["x"], 1)]


def build_toc_tree(entries):
    """
    Turns the flat, document-ordered list of TOC entries into a
    parent -> children tree using a simple indentation stack:
    walking entries in order, any entry whose level is deeper
    than the top of the stack becomes a child of that stack top.
    """

    assign_toc_levels(entries)

    roots = []
    stack = []  # list of (level, node)

    for entry in entries:

        level = entry["level"]

        while stack and stack[-1][0] >= level:
            stack.pop()

        if stack:
            stack[-1][1]["children"].append(entry)
        else:
            roots.append(entry)

        stack.append((level, entry))

    return roots


# ============================================================
# STEP 17 : PRINT THE RAW TOC HIERARCHY (for inspection)
# ============================================================

def print_toc_summary(tree, prefix=""):

    for i, node in enumerate(tree):

        is_last = i == len(tree) - 1
        connector = "+-- " if is_last else "|-- "

        page_note = f" (p.{node['page']})" if node.get("page") else ""

        print(f"{prefix}{connector}{node['title']}{page_note}")

        extension = "    " if is_last else "|   "

        print_toc_summary(node["children"], prefix + extension)


# ============================================================
# STEP 18 : RESOLVE A TOC TITLE TO A CONFIRMED BODY HEADING
# ============================================================
#
# Per the requirement, validation always searches the ENTIRE
# document (search_start/search_end exist only so callers who
# specifically want a bounded search can still use them - the
# main pipeline below intentionally does not bound it).
#
# This matters for real-world UHC documents: a TOC entry can be
# indented several levels deep (visually implying it is nested
# under an intermediate sub-section) while still being rendered
# as its own independent blue banner heading in the body - e.g.
# "Definitions" is indented under "Reimbursement Guidelines" in
# the TOC, but is actually its own top-level blue section later
# in the document. Bounding the search to a "parent's window"
# would silently swallow that heading's content into the parent
# instead of recognizing it. Searching the whole document avoids
# that failure mode while the TOC-derived indentation is still
# preserved and shown for hierarchy/display purposes.
# ============================================================

def resolve_heading_occurrence(
    lines,
    title,
    search_start=0,
    search_end=None,
    verbose=True
):

    occurrences = find_target_occurrences(lines, title, search_start, search_end)

    heading = find_valid_heading(occurrences, heading_text=title, verbose=verbose)

    return heading


# ============================================================
# STEP 19 : FLATTEN THE TOC TREE (document/TOC order, any depth)
# ============================================================

def flatten_toc_tree(tree):

    flat = []

    for node in tree:
        flat.append(node)
        flat.extend(flatten_toc_tree(node.get("children", [])))

    return flat


# ============================================================
# STEP 20 : VALIDATE + EXTRACT CONTENT FOR EVERY TOC NODE
# ============================================================
#
# For every TOC entry, at any indentation depth:
#   1. Search the whole document for a blue-background
#      occurrence whose font size matches the confirmed/
#      expected font size for that text (find_valid_heading).
#   2. If confirmed, reuse extract_heading_content() UNCHANGED
#      to grab everything up to the next blue heading sharing
#      that same font size - never cutting on font size alone.
#   3. If not confirmed (no blue occurrence at all - true for
#      the bold, non-blue sub-headings inside UHC's bordered
#      "Policy" table, e.g. "Overview", "In Vitro Serum IgE"),
#      the node is left unconfirmed. Its text is not lost - it
#      is simply part of the content block belonging to the
#      nearest confirmed ancestor heading above it in the
#      document (exactly matching current UHC formatting).
#
# This is intentionally focused on getting every Level-1 (and
# any other genuinely blue) heading fully correct; distinguishing
# the non-blue bold sub-headings is the "refine child-heading
# extraction next" step called out in the requirements, and the
# TOC hierarchy captured here is exactly what that future step
# would build on.
# ============================================================

def resolve_and_extract_all(lines, flat_nodes):

    for node in flat_nodes:

        heading = resolve_heading_occurrence(
            lines,
            node["title"],
            search_start=0,
            search_end=None,
            verbose=True
        )

        if heading is not None:

            content_lines, next_heading_index = extract_heading_content(lines, heading)

            node["heading"] = heading
            node["match_type"] = "blue"
            node["content"] = content_lines
            node["next_index"] = next_heading_index

        else:

            node["heading"] = None
            node["match_type"] = None
            node["content"] = []
            node["next_index"] = None


# ============================================================
# STEP 20b : VALIDATE REMAINING SUB-HEADINGS USING BOLDNESS
# ============================================================
#
# Some UHC documents render true sub-headings as bold black
# text inside a bordered table rather than on a blue banner
# (e.g. "Overview", "Reimbursement Guidelines"). These never
# pass the blue-background test, so they are left unconfirmed
# by resolve_and_extract_all() above.
#
# Here, for every node that IS confirmed (blue, or already
# bold-confirmed one level up) and has children still lacking a
# heading, we look for a BOLD occurrence of each child's title -
# but only inside that confirmed parent's own content range.
# This is the "last seen blue heading" rule made precise: rather
# than picking whichever blue heading merely precedes the text
# positionally, we bound the search to the exact span already
# validated as belonging to that ancestor, which prevents an
# unrelated, coincidentally-bold occurrence elsewhere in the
# document from being mistaken for this sub-heading.
#
# Once a set of siblings under the same parent are bold-
# confirmed, their content is sliced sequentially between each
# other (and clipped by the parent's own boundary) using the
# same "next confirmed heading = stop" rule as the blue pass -
# never on a font-size change alone. Children that are already
# blue-confirmed (e.g. "Definitions", which turns out to be its
# own independent blue heading despite being TOC-nested several
# levels deep) are left untouched here; they keep the content
# they were already given during the whole-document blue pass.
# ============================================================

def find_bold_subheading(lines, title, search_start, search_end):

    occurrences = find_target_occurrences(lines, title, search_start, search_end)

    bold_occurrences = [
        occurrence
        for occurrence in occurrences
        if occurrence["bold"] and not occurrence["blue"]
    ]

    if not bold_occurrences:
        return None

    font_counts = Counter(occurrence["font"] for occurrence in bold_occurrences)
    expected_font, _ = font_counts.most_common(1)[0]

    same_font = [
        occurrence
        for occurrence in bold_occurrences
        if occurrence["font"] == expected_font
    ]

    return same_font[0] if same_font else bold_occurrences[0]


def resolve_bold_subheadings(lines, node):

    heading = node.get("heading")
    children = node.get("children", [])

    if heading is None:

        # Nothing confirmed here to bound a search against - still
        # recurse in case a deeper descendant can be resolved
        # independently (e.g. via its own global blue match).
        for child in children:
            resolve_bold_subheadings(lines, child)

        return

    parent_start = heading["index"] + 1
    parent_end = node["next_index"] if node["next_index"] is not None else len(lines)

    if not children:
        node["own_content"] = node["content"]
        return

    # ----------------------------------------------------------
    # Bold-validate every child that wasn't already blue-confirmed,
    # bounded strictly to this parent's own content span.
    # ----------------------------------------------------------

    for child in children:

        if child.get("match_type") == "blue":
            continue

        bold_heading = find_bold_subheading(
            lines, child["title"], parent_start, parent_end
        )

        if bold_heading is not None:
            child["heading"] = bold_heading
            child["match_type"] = "bold"
        else:
            child["heading"] = None
            child["match_type"] = None
            child["content"] = []
            child["next_index"] = None

    # ----------------------------------------------------------
    # Slice content sequentially among the newly bold-confirmed
    # siblings only - blue-confirmed children keep the content
    # they already received from the whole-document pass.
    # ----------------------------------------------------------

    bold_confirmed = [
        child for child in children
        if child.get("match_type") == "bold" and child.get("heading") is not None
    ]

    bold_confirmed.sort(key=lambda child: child["heading"]["index"])

    for i, child in enumerate(bold_confirmed):

        start = child["heading"]["index"]

        end = (
            bold_confirmed[i + 1]["heading"]["index"]
            if i + 1 < len(bold_confirmed)
            else parent_end
        )

        child["content"] = lines[start + 1:end]
        child["next_index"] = end

    # ----------------------------------------------------------
    # This node's own intro text = everything before the first
    # child heading actually found (blue or bold), in document
    # order - used for clean nested printing.
    # ----------------------------------------------------------

    found_child_indices = [
        child["heading"]["index"]
        for child in children
        if child.get("heading") is not None
    ]

    if found_child_indices:
        node["own_content"] = lines[parent_start:min(found_child_indices)]
    else:
        node["own_content"] = node["content"]

    for child in children:
        resolve_bold_subheadings(lines, child)


# ============================================================
# STEP 21 : PRINT THE STRUCTURED HEADING / CONTENT TREE
# ============================================================
#
# Nesting/indentation in the printout reflects the TOC's own
# indentation (node["level"], set by assign_toc_levels), not
# where the heading physically landed in the document - so the
# blueprint hierarchy from the requirement is always visible,
# even for nodes that turned out not to be independently
# confirmed.
# ============================================================

def print_toc_node(node):

    level = node.get("level", 1)
    indent = "    " * (level - 1)
    heading = node.get("heading")
    match_type = node.get("match_type")

    print(f"{indent}LEVEL {level}: {node['title']}")

    if heading is not None:

        matched_via = "Blue background" if match_type == "blue" else "Bold text"

        print(f"{indent}Page: {heading['page']}")
        print(f"{indent}Font: {heading['font']}")
        print(f"{indent}Blue: {heading['blue']}")
        print(f"{indent}Bold: {heading['bold']}")
        print(f"{indent}Matched via: {matched_via}")

        content = node.get("own_content", node.get("content", []))

        if content:
            print(f"{indent}Content:")
            for line in content:
                print(f"{indent}    [Page {line['page']}] {line['text']}")
        else:
            print(f"{indent}Content: (empty)")

    else:
        print(
            f"{indent}(Not confirmed - no blue or bold occurrence of this "
            f"exact heading text found within its expected parent section.)"
        )

    for child in node.get("children", []):
        print("")
        print_toc_node(child)


# ============================================================
# STEP 21b : PARSE "REIMBURSEMENT GUIDELINES" INTO SUBSECTIONS
#            (procedure codes / conditions / modifiers)
# ============================================================
#
# Inside "Reimbursement Guidelines", UHC documents nest a further
# layer of bold (non-blue) sub-headings that are NOT listed in the
# Table of Contents at all - e.g. "In Vitro Serum IgE", "Allergy
# Testing Limitation", "Antigen Leukocyte Antibody (ALCAT)",
# "Immunoglobulins", "Bead-Based Epitope Assays", "Multi-Allergen
# Screening" (Allergen Testing policy) or "Surgical Codes -
# Anatomical Modifiers" (Anatomical Modifier policy).
#
# Each of these mini-sections follows a consistent, deterministic
# pattern of bordered-table field labels:
#
#   <bold sub-heading>
#   <plain-text explanatory sentence(s)>          -> "content"
#   Procedure Code(s)                              -> label
#   <one or more code tokens, possibly several
#    per physical line>                            -> "procedure_codes"
#   Condition(s)                                    -> label
#   a. <condition text>
#   b. <condition text>                             -> "conditions"
#   Laterality and/or Anatomical Modifiers          -> label
#   <modifier tokens, several per line>             -> "modifiers"
#
# Detection is purely deterministic (bold/blue flags + regex token
# shapes), matching the rest of this pipeline - no ML/NLP.
# ============================================================

PROCEDURE_CODE_LABELS = {
    "procedure code(s)", "procedure codes", "procedure code"
}

CONDITION_LABELS = {
    "condition(s)", "conditions", "condition"
}

MODIFIER_LABELS = {
    "laterality and/or anatomical modifiers",
    "laterality and/or anatomical modifier",
    "laterality and/or modifiers",
    "modifiers",
    "modifier",
}

# CPT-style (5 digit) / HCPCS Category III & PLA-style (4 digit +
# trailing letter) procedure codes, e.g. "82785", "86003", "0165U".
_CODE_TOKEN_PATTERN = re.compile(r"^\d{4,5}[A-Z]?$")

# Anatomical/laterality modifier tokens, e.g. "50", "RT", "LT",
# "E1-E4", "F1-F9", "T1-T9". 1-2 alphanumeric chars, optionally a
# hyphenated range of the same shape.
_MODIFIER_TOKEN_PATTERN = re.compile(r"^[A-Z0-9]{1,2}(-[A-Z0-9]{1,2})?$")

# Lettered condition list items, e.g. "a. For individuals with..."
_CONDITION_ITEM_PATTERN = re.compile(r"^[a-zA-Z]\.\s+")


def is_code_line(text):

    tokens = text.split()

    if not tokens:
        return False

    return all(_CODE_TOKEN_PATTERN.match(token) for token in tokens)


def is_modifier_line(text):

    tokens = text.split()

    if not tokens:
        return False

    return all(_MODIFIER_TOKEN_PATTERN.match(token) for token in tokens)


def is_condition_item_line(text):

    return bool(_CONDITION_ITEM_PATTERN.match(text.strip()))


def is_subsection_heading(line):
    """
    True for the bold, non-blue mini sub-headings that sit inside
    "Reimbursement Guidelines" (or similar sections) but are never
    listed in the TOC - e.g. "In Vitro Serum IgE". Field labels
    ("Procedure Code(s)", "Condition(s)", the modifiers table
    title) are explicitly excluded even though they are also bold,
    as are stray bold code/modifier tokens and condition list
    items, so they are never mistaken for a new subsection.
    """

    if not line["bold"] or line["blue"]:
        return False

    text = line["text"].strip()

    if not text:
        return False

    normalized = normalize_heading_text(text)

    if (
        normalized in PROCEDURE_CODE_LABELS
        or normalized in CONDITION_LABELS
        or normalized in MODIFIER_LABELS
    ):
        return False

    if is_code_line(text) or is_modifier_line(text):
        return False

    if is_condition_item_line(text):
        return False

    # Subsection titles are short phrases, not full sentences.
    if len(text) > 80 or text.endswith("."):
        return False

    return True


def parse_reimbursement_subsections(lines):
    """
    Splits a flat list of `line` dicts (as produced by
    extract_lines / already sliced to e.g. the "Reimbursement
    Guidelines" section's own content) into a list of subsection
    dicts:

        {
            "title": str,
            "content": [str, ...],
            "procedure_codes": [str, ...],
            "conditions": [str, ...],
            "modifiers": [str, ...],
        }

    Any text before the first detected sub-heading (a general
    intro paragraph, if present) is not attached to any
    subsection and is simply not included - callers who need it
    still have the original `lines` available.
    """

    heading_indices = [
        index for index, line in enumerate(lines)
        if is_subsection_heading(line)
    ]

    subsections = []

    for position, start in enumerate(heading_indices):

        end = (
            heading_indices[position + 1]
            if position + 1 < len(heading_indices)
            else len(lines)
        )

        heading_line = lines[start]
        block_lines = lines[start + 1:end]

        subsection = {
            "title": heading_line["text"].strip(),
            "content": [],
            "procedure_codes": [],
            "conditions": [],
            "modifiers": [],
        }

        current_label = None

        for line in block_lines:

            text = line["text"].strip()

            if not text:
                continue

            normalized = normalize_heading_text(text)

            if normalized in PROCEDURE_CODE_LABELS:
                current_label = "procedure_codes"
                continue

            if normalized in CONDITION_LABELS:
                current_label = "conditions"
                continue

            if normalized in MODIFIER_LABELS:
                current_label = "modifiers"
                continue

            if current_label == "procedure_codes" and is_code_line(text):
                subsection["procedure_codes"].extend(text.split())
                continue

            if current_label == "modifiers" and is_modifier_line(text):
                subsection["modifiers"].extend(text.split())
                continue

            if current_label == "conditions":

                if is_condition_item_line(text) or not subsection["conditions"]:
                    subsection["conditions"].append(text)
                else:
                    # Wrapped continuation of the previous lettered
                    # condition (long condition text split across
                    # more than one physical line).
                    subsection["conditions"][-1] += " " + text

                continue

            # Anything else is plain explanatory body text.
            subsection["content"].append(text)

        subsections.append(subsection)

    return subsections


def print_reimbursement_subsections(subsections, indent="    "):

    if not subsections:
        print(f"{indent}(No sub-headings detected.)")
        return

    for subsection in subsections:

        print(f"{indent}{subsection['title']}")

        if subsection["content"]:
            print(f"{indent}    Content:")
            print(f"{indent}        {' '.join(subsection['content'])}")

        if subsection["procedure_codes"]:
            print(
                f"{indent}    Procedure Codes: "
                f"{', '.join(subsection['procedure_codes'])}"
            )

        if subsection["conditions"]:
            print(f"{indent}    Conditions:")
            for condition in subsection["conditions"]:
                print(f"{indent}        {condition}")

        if subsection["modifiers"]:
            print(
                f"{indent}    Modifiers: "
                f"{', '.join(subsection['modifiers'])}"
            )

        print("")


# ============================================================
# STEP 22 : EXTRACT EFFECTIVE / PUBLISHED DATE AND EXPIRY DATE
# ============================================================
#
# UHC reimbursement policies state an effective (a.k.a. published
# / original effective / approval) date and, less consistently,
# an expiration / end / termination date - almost always in the
# front-matter of the first page or two, either as:
#
#   "Effective Date: 01/01/2024"                (label + value, same line)
#   "Effective Date"                             (label line)
#   "01/01/2024"                                 (value on the very next line)
#
# This intentionally runs against the RAW lines returned by
# extract_lines(), BEFORE clean_lines() runs - clean_lines()
# drops any line containing "Policy Number", and on some UHC
# layouts the effective date is rendered on that same physical
# line (e.g. "Policy Number T0141  Effective Date 01/01/2024").
# Running the date scan first guarantees that text is never
# discarded before we get a chance to look at it.
#
# Matching is deliberately deterministic (label keyword lookup +
# regex date patterns) - no ML/NLP involved, consistent with the
# rest of the extraction pipeline.
# ============================================================

EFFECTIVE_DATE_LABELS = (
    "original effective date",
    "effective date",
    "publication date",
    "published date",
    "publish date",
    "issue date",
    "approval date",
)

EXPIRY_DATE_LABELS = (
    "expiration date",
    "expiry date",
    "termination date",
    "end date",
)

# Longer/more specific labels are listed first above so that, for
# example, "original effective date" is matched in full rather
# than being partially matched by the shorter "effective date".

_MONTH_NAMES = (
    r"January|February|March|April|May|June|July|"
    r"August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
)

_DATE_VALUE_PATTERN = re.compile(
    r"(?:\d{1,2}/\d{1,2}/\d{2,4})"          # 01/01/2024 or 1/1/24
    r"|(?:\d{4}-\d{2}-\d{2})"               # 2024-01-01 (ISO)
    r"|(?:(?:" + _MONTH_NAMES + r")\.?\s+\d{1,2},?\s+\d{4})",  # January 1, 2024
    re.IGNORECASE
)


def extract_date_value(text):

    match = _DATE_VALUE_PATTERN.search(text)

    return match.group(0) if match else None


def find_label_in_text(text_lower, labels):

    for label in labels:

        if label in text_lower:
            return label

    return None


def find_dates_from_front_matter_labels(lines, max_scan_lines=400):
    """
    PASS 1 - explicit "Label: date" front matter.

    Scans the first `max_scan_lines` raw lines (front-matter dates
    never live deep in the body) for the effective/published-date
    label and the expiry-date label, pulling the date value from
    the same line if present, or otherwise from the very next line
    - which covers layouts where the label and its value are
    rendered as separate lines/spans (e.g. a label cell and a
    value cell in a table).

    Not every UHC reimbursement policy prints an explicit
    "Effective Date:" line on page 1 (many only state dates in the
    History table at the end - see find_dates_from_history_table()
    below), so returning None here is expected and normal, not an
    error.

    Returns:
        {
            "effective_date": {"value", "label", "page", "index"} or None,
            "expiry_date":    {"value", "label", "page", "index"} or None,
        }
    """

    result = {"effective_date": None, "expiry_date": None}

    scan_end = min(len(lines), max_scan_lines)

    date_groups = (
        ("effective_date", EFFECTIVE_DATE_LABELS),
        ("expiry_date", EXPIRY_DATE_LABELS),
    )

    for index in range(scan_end):

        line = lines[index]
        text_lower = line["text"].strip().lower()

        for key, labels in date_groups:

            if result[key] is not None:
                continue

            matched_label = find_label_in_text(text_lower, labels)

            if matched_label is None:
                continue

            date_value = extract_date_value(line["text"])
            source_index = index

            if date_value is None and index + 1 < len(lines):

                next_line = lines[index + 1]
                candidate = extract_date_value(next_line["text"])

                if candidate is not None:
                    date_value = candidate
                    source_index = index + 1

            if date_value is not None:

                result[key] = {
                    "value": date_value,
                    "label": matched_label,
                    "page": lines[source_index]["page"],
                    "index": source_index,
                }

    return result


# ------------------------------------------------------------
# PASS 2 - the "History" table.
#
# UHC reimbursement policies commonly have no explicit "Effective
# Date:" line at all. Instead, the last section is a blue-heading
# "History" table listing revision dates in reverse-chronological
# order (most recent entry first), each paired with a short
# description such as "New Policy", "Policy published", "Annual
# review", "Revised", etc. e.g.:
#
#     History
#     9/1/2026    New Policy
#     6/1/2026    Policy published
#
# The topmost row is the current/most-recent entry, so its date is
# treated as the document's effective / published date - regardless
# of that row's exact description wording. A row is treated as an
# expiry date only if its own description explicitly says so
# (retired/terminated/expired/etc.); most policies never have one,
# and that's a legitimate "not found", not a bug.
# ------------------------------------------------------------

HISTORY_HEADING_TEXT = "History"

EXPIRY_HISTORY_KEYWORDS = (
    "expired",
    "expiration",
    "terminated",
    "termination",
    "retired",
    "discontinued",
    "no longer in effect",
    "superseded",
)


def group_lines_into_rows(content_lines, y_tolerance=6.0):
    """
    Groups a heading's content lines into visual table "rows" by
    clustering lines whose y-coordinate is within `y_tolerance`
    points of each other - i.e. lines that sit on the same
    horizontal line in the PDF, which is how a table's columns
    (e.g. a date cell and a description cell) come back as
    separate `lines` entries from extract_lines(). Rows are
    returned in top-to-bottom document order; cells within a row
    are returned left-to-right.

    y_tolerance=6.0 was chosen against a real UHC History table:
    a date cell and its description cell on the same visual row
    can differ by ~3.2pt (different font baselines within the
    row), while consecutive rows are ~18pt apart - so 6.0 safely
    merges same-row cells without ever bridging two real rows.
    """

    rows = []

    for line in content_lines:

        placed = False

        for row in rows:

            if abs(row[0]["y"] - line["y"]) <= y_tolerance:
                row.append(line)
                placed = True
                break

        if not placed:
            rows.append([line])

    rows.sort(key=lambda row: row[0]["y"])

    for row in rows:
        row.sort(key=lambda cell: cell["x"])

    return rows


def parse_history_table(lines):
    """
    Finds the "History" heading using the same blue-heading
    validation as every other TOC section, extracts its content
    with the existing extract_heading_content(), and parses that
    content into (date, description) rows.

    Returns a list of dicts (top-to-bottom / most-recent-first
    document order):
        [{"date": "9/1/2026", "description": "New Policy", "page": N}, ...]

    Returns [] if there's no "History" section or it has no
    parseable date rows - callers should treat that as "not found".
    """

    heading = resolve_heading_occurrence(
        lines, HISTORY_HEADING_TEXT, verbose=False
    )

    if heading is None:
        return []

    content_lines, _next_index = extract_heading_content(lines, heading)

    if not content_lines:
        return []

    rows = group_lines_into_rows(content_lines)

    parsed_rows = []

    for row in rows:

        date_value = None
        description_parts = []

        for cell in row:

            cell_text = cell["text"].strip()
            candidate = extract_date_value(cell_text)

            # A cell that IS (essentially) just a date is the date
            # column; anything else in the row is the description.
            if date_value is None and candidate is not None and candidate == cell_text:
                date_value = candidate
                continue

            description_parts.append(cell_text)

        if date_value is None:

            # Fallback: date embedded inside a larger cell rather
            # than being its own clean cell.
            for cell in row:

                candidate = extract_date_value(cell["text"])

                if candidate is not None:
                    date_value = candidate
                    break

        if date_value is not None:

            parsed_rows.append({
                "date": date_value,
                "description": " ".join(description_parts).strip(),
                "page": row[0]["page"],
            })

    return parsed_rows


def find_dates_from_history_table(lines):
    """
    PASS 2 entry point: derives effective/published and expiry
    dates from the History table (see module notes above).
    """

    result = {"effective_date": None, "expiry_date": None}

    rows = parse_history_table(lines)

    if not rows:
        return result

    top_row = rows[0]

    result["effective_date"] = {
        "value": top_row["date"],
        "label": top_row["description"] or "History (most recent entry)",
        "page": top_row["page"],
        "index": None,
    }

    for row in rows:

        description_lower = row["description"].lower()

        if any(keyword in description_lower for keyword in EXPIRY_HISTORY_KEYWORDS):

            result["expiry_date"] = {
                "value": row["date"],
                "label": row["description"],
                "page": row["page"],
                "index": None,
            }

            break

    return result


def find_policy_dates(lines):
    """
    Combined entry point used by main():

      PASS 1 - explicit front-matter "Effective Date:" / "Expiration
                Date:" style labels (find_dates_from_front_matter_labels).
      PASS 2 - the "History" table, used to fill in whichever of
                effective_date / expiry_date PASS 1 didn't find
                (find_dates_from_history_table). This is the common
                case for UHC reimbursement policies, which usually
                state dates only in History, not in the front matter.

    Returns:
        {
            "effective_date": {"value", "label", "page", "index"} or None,
            "expiry_date":    {"value", "label", "page", "index"} or None,
        }
    """

    result = find_dates_from_front_matter_labels(lines)

    history_result = find_dates_from_history_table(lines)

    for key in ("effective_date", "expiry_date"):

        if result[key] is None:
            result[key] = history_result[key]

    return result


def print_policy_dates(dates):

    print("\n")
    print("=" * 90)
    print("POLICY DATES")
    print("=" * 90)

    effective = dates.get("effective_date")
    expiry = dates.get("expiry_date")

    if effective is not None:
        print(f"Effective / Published Date : {effective['value']}")
        print(f"    Label   : '{effective['label']}'")
        print(f"    Page    : {effective['page']}")
    else:
        print("Effective / Published Date : Not found")

    print("")

    if expiry is not None:
        print(f"Expiry Date                : {expiry['value']}")
        print(f"    Label   : '{expiry['label']}'")
        print(f"    Page    : {expiry['page']}")
    else:
        print("Expiry Date                : Not found")


# ============================================================
# STEP 23 : BUILD A CLEAN JSON EXPORT OF EVERYTHING EXTRACTED
# ============================================================
#
# Assembles the same information already gathered above - policy
# dates, the TOC-driven section/sub-section tree with its content,
# and (where applicable) the parsed Reimbursement Guidelines
# subsections - into one plain, serializable dict, then writes it
# to a neatly-indented .json file next to the source PDF.
#
# Design choices, all deliberate:
#   - Only plain str / list / dict / bool / None values are ever
#     placed in the export - no `line` dicts (bbox, font, blue,
#     etc.) leak through, since that internal layout data isn't
#     useful to a downstream JSON consumer.
#   - Each section's body text is exported as a list of one
#     paragraph-ish line per entry (matching what's already shown
#     in the printed output), rather than one giant blob, so a
#     consumer can still tell where line breaks fell if it cares.
#   - The Reimbursement Guidelines subsections (procedure codes /
#     conditions / modifiers) are nested directly under that
#     section's own JSON node, under a "subsections" key, instead
#     of being a separate top-level array - so the export mirrors
#     the same nesting the printed output already shows.
# ============================================================

def section_lines_to_text_list(lines):

    return " ".join(line["text"].strip() for line in lines if line["text"].strip())


def date_entry_to_json(entry):

    if entry is None:
        return None

    return {
        "value": entry.get("value"),
        "label": entry.get("label"),
        "page": entry.get("page"),
    }


def subsection_to_json(subsection):

    result = {"title": subsection["title"]}

    if subsection["content"]:
        result["content"] = " ".join(subsection["content"])

    if subsection["procedure_codes"]:
        result["procedure_codes"] = subsection["procedure_codes"]

    if subsection["conditions"]:
        result["conditions"] = subsection["conditions"]

    if subsection["modifiers"]:
        result["modifiers"] = subsection["modifiers"]

    return result


def toc_node_to_json(node, target_node=None, target_subsections=None):

    heading = node.get("heading")

    result = {
        "title": node["title"],
        "level": node.get("level", 1),
        "confirmed": heading is not None,
    }

    if heading is not None:

        result["page"] = heading["page"]
        result["matched_via"] = node.get("match_type")

        content_lines = node.get("own_content", node.get("content", []))
        result["content"] = section_lines_to_text_list(content_lines)

    else:

        result["content"] = ""

    has_subsections = (
        target_node is not None and node is target_node and target_subsections
    )

    if has_subsections:

        # The raw line-by-line "content" above is redundant once the
        # same text has already been broken out cleanly into
        # subsections (title/content/procedure_codes/conditions/
        # modifiers) - drop it here so the export isn't duplicated.
        result.pop("content", None)

        result["subsections"] = [
            subsection_to_json(subsection) for subsection in target_subsections
        ]

    children = node.get("children", [])

    if children:
        result["children"] = [
            toc_node_to_json(child, target_node, target_subsections)
            for child in children
        ]

    return result


def build_json_export(policy_dates, toc_tree, guidelines_node, subsections):

    return {
        "policy_dates": {
            "effective_date": date_entry_to_json(policy_dates.get("effective_date")),
            "expiry_date": date_entry_to_json(policy_dates.get("expiry_date")),
        },
        "sections": [
            toc_node_to_json(root, guidelines_node, subsections)
            for root in toc_tree
        ],
    }


def write_json_export(export_dict, pdf_path, output_dir):

    os.makedirs(output_dir, exist_ok=True)

    base_name = os.path.splitext(os.path.basename(pdf_path))[0]
    json_path = os.path.join(output_dir, base_name + ".json")

    with open(json_path, "w", encoding="utf-8") as json_file:
        json.dump(export_dict, json_file, indent=2, ensure_ascii=False)

    return json_path


# ============================================================
# BATCH DISCOVERY : FIND PDFs IN INPUT_DIR, SKIPPING
# FILENAMES THAT START WITH A DATE
# ============================================================

def find_pdf_files(input_dir):

    if not os.path.isdir(input_dir):
        print(f"Input directory not found: {input_dir}")
        return []

    pdf_paths = []

    for entry in sorted(os.listdir(input_dir)):

        if not entry.lower().endswith(".pdf"):
            continue

        if DATE_PREFIX_PATTERN.match(entry):
            print(f"Skipping (filename starts with a date): {entry}")
            continue

        pdf_paths.append(os.path.join(input_dir, entry))

    return pdf_paths


# ============================================================
# SINGLE-FILE PIPELINE
# ============================================================

def process_pdf(pdf_path):

    print("\nOpening PDF...")

    doc = pymupdf.open(pdf_path)

    print(f"Total pages: {doc.page_count}")

    # --------------------------------------------------------
    # 1. Extract text + formatting + blue background
    # --------------------------------------------------------

    print("\nExtracting text and layout information...")

    lines = extract_lines(doc)

    print(f"Lines extracted: {len(lines)}")

    # --------------------------------------------------------
    # 1b. Extract effective/published date and expiry date.
    #
    #     Deliberately run on the RAW lines, before header/
    #     footer cleanup, since clean_lines() drops any line
    #     containing "Policy Number" and the effective date can
    #     share that same physical line on some UHC layouts.
    # --------------------------------------------------------

    print("\nExtracting policy dates (effective/published, expiry)...")

    policy_dates = find_policy_dates(lines)

    print_policy_dates(policy_dates)

    # --------------------------------------------------------
    # 2. Remove headers / footers
    # --------------------------------------------------------

    print("\nRemoving repeated headers and footers...")

    lines = clean_lines(lines, doc.page_count)

    print(f"Lines remaining: {len(lines)}")

    # --------------------------------------------------------
    # 3. Locate the Table of Contents and use it as the
    #    blueprint for which headings to look for.
    # --------------------------------------------------------

    print("\nLocating Table of Contents...")

    toc_start_index = find_toc_start_index(lines)

    if toc_start_index is None:

        print(
            "No 'Table of Contents' found. Falling back to "
            f"single-heading mode for '{TARGET_HEADING}'."
        )

        occurrences = find_target_occurrences(lines, TARGET_HEADING)
        print_occurrences(occurrences, TARGET_HEADING)

        heading = find_valid_heading(occurrences, TARGET_HEADING)

        if heading is not None:
            content_lines, next_heading_index = extract_heading_content(lines, heading)
            print_heading_content(heading, content_lines, next_heading_index, lines)

        doc.close()
        return None

    print(f"Table of Contents found at line index {toc_start_index}.")

    # --------------------------------------------------------
    # 4. Parse TOC entries and build the indentation hierarchy.
    # --------------------------------------------------------

    toc_entries = extract_toc_entries(lines, toc_start_index)

    if not toc_entries:
        print("Table of Contents found, but no entries could be parsed.")
        doc.close()
        return None

    toc_tree = build_toc_tree(toc_entries)

    print("\n")
    print("=" * 90)
    print("TABLE OF CONTENTS HIERARCHY (from indentation)")
    print("=" * 90)
    print_toc_summary(toc_tree)

    # --------------------------------------------------------
    # 5. Validate every TOC heading against the body.
    #
    #    Pass 1 - blue background + font-size consistency,
    #    searched across the whole document (requirement 3).
    #
    #    Pass 2 - for whatever is still unconfirmed, validate
    #    using BOLD text instead, bounded strictly to the
    #    content span already owned by its nearest confirmed
    #    ancestor ("last seen blue heading"), then slice that
    #    ancestor's content between the sub-headings found.
    # --------------------------------------------------------

    flat_nodes = flatten_toc_tree(toc_tree)

    resolve_and_extract_all(lines, flat_nodes)

    for root in toc_tree:
        resolve_bold_subheadings(lines, root)

    # --------------------------------------------------------
    # 6. Print the final structured heading / content output,
    #    nested according to the TOC's own indentation.
    # --------------------------------------------------------

    print("\n")
    print("=" * 100)
    print("STRUCTURED HEADING / CONTENT OUTPUT")
    print("=" * 100)

    for root in toc_tree:
        print("")
        print_toc_node(root)

    print("\n" + "=" * 100)

    # --------------------------------------------------------
    # 7. Drill into "Reimbursement Guidelines" (if present) and
    #    parse its un-TOC'd bold sub-headings into procedure
    #    codes / conditions / modifiers.
    # --------------------------------------------------------

    print("\n")
    print("=" * 100)
    print("REIMBURSEMENT GUIDELINES - SUBSECTIONS")
    print("=" * 100)

    guidelines_node = None

    for node in flat_nodes:
        if normalize_heading_text(node["title"]) == "reimbursement guidelines":
            guidelines_node = node
            break

    subsections = []

    if guidelines_node is None:

        print("'Reimbursement Guidelines' heading not found in TOC tree.")

    else:

        guideline_lines = guidelines_node.get(
            "own_content", guidelines_node.get("content", [])
        )

        # Defensive trim: on some UHC layouts a sibling section such
        # as "Questions and Answers" is rendered as a bold (non-blue)
        # sub-heading rather than its own blue banner in this
        # particular document, which can let its content leak past
        # the end of "Reimbursement Guidelines" in the underlying
        # boundary detection. Cut at the first bold line that exactly
        # matches another TOC entry's title, so leaked sibling
        # content is never mistaken for a Reimbursement Guidelines
        # subsection.
        other_toc_titles = {
            normalize_heading_text(other["title"])
            for other in flat_nodes
            if other is not guidelines_node
        }

        trimmed_lines = []

        for line in guideline_lines:

            if (
                line["bold"]
                and normalize_heading_text(line["text"]) in other_toc_titles
            ):
                break

            trimmed_lines.append(line)

        guideline_lines = trimmed_lines

        subsections = parse_reimbursement_subsections(guideline_lines)

        print(f"\n{guidelines_node['title']}")
        print_reimbursement_subsections(subsections)

    print("=" * 100)

    # --------------------------------------------------------
    # 8. Write everything extracted above into one clean,
    #    neatly-indented JSON file in OUTPUT_DIR.
    # --------------------------------------------------------

    export_dict = build_json_export(
        policy_dates, toc_tree, guidelines_node, subsections
    )

    json_path = write_json_export(export_dict, pdf_path, OUTPUT_DIR)

    print(f"\nJSON export written to: {json_path}")

    doc.close()

    return json_path


# ============================================================
# BATCH DRIVER : PROCESS EVERY PDF IN INPUT_DIR
# ============================================================

def main():

    print(f"Input directory:  {INPUT_DIR}")
    print(f"Output directory: {OUTPUT_DIR}")

    pdf_paths = find_pdf_files(INPUT_DIR)

    if not pdf_paths:
        print("\nNo PDF files to process.")
        return

    print(f"\nFound {len(pdf_paths)} PDF(s) to process.")

    succeeded = []
    failed = []
    skipped_no_toc = []

    for pdf_path in pdf_paths:

        print("\n" + "#" * 100)
        print(f"# PROCESSING: {os.path.basename(pdf_path)}")
        print("#" * 100)

        try:
            json_path = process_pdf(pdf_path)
        except Exception as exc:
            print(f"ERROR processing {os.path.basename(pdf_path)}: {exc}")
            failed.append((pdf_path, str(exc)))
            continue

        if json_path is None:
            skipped_no_toc.append(pdf_path)
        else:
            succeeded.append(json_path)

    print("\n" + "=" * 100)
    print("BATCH SUMMARY")
    print("=" * 100)
    print(f"Succeeded: {len(succeeded)}")
    for path in succeeded:
        print(f"  - {path}")

    if skipped_no_toc:
        print(f"No JSON written (no usable Table of Contents): {len(skipped_no_toc)}")
        for path in skipped_no_toc:
            print(f"  - {path}")

    if failed:
        print(f"Failed: {len(failed)}")
        for path, error in failed:
            print(f"  - {path}: {error}")


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    main()