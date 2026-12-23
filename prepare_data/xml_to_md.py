import os
import re
import sys
import xml.etree.ElementTree as ET


def clean_text(text):
    if text:
        # Replace newlines and multiple spaces with a single space
        return re.sub(r"\s+", " ", text)
    return ""


def normalize_markdown(md):
    """Collapse runs of whitespace-only lines produced by empty XML blocks."""
    # Remove trailing spaces on lines (except explicit Markdown line breaks '  \n')
    lines = []
    for line in md.splitlines():
        if line.strip() == "":
            lines.append("")
        else:
            lines.append(line.rstrip(" \t") if not line.endswith("  ") else line)
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def parse_element_to_markdown(element, context=None):
    """Recursively converts an XML element and its children to Markdown."""
    if context is None:
        context = {}

    md = ""

    # Handle text content of the current element (before children)
    if element.text:
        md += clean_text(element.text)

    for child in element:
        tag = child.tag

        # Dispatch based on tag
        if tag == "p":
            para = parse_element_to_markdown(child, context).strip()
            if para:
                md += "\n\n" + para
        elif tag in ["b", "strong"]:
            inner = parse_element_to_markdown(child, context)
            if inner.strip():
                md += "**" + inner + "**"
        elif tag in ["i", "em"]:
            inner = parse_element_to_markdown(child, context)
            if inner.strip():
                md += "*" + inner + "*"
        elif tag == "u" or (tag == "span" and "underline" in child.get("style", "")):
            inner = parse_element_to_markdown(child, context)
            if inner.strip():
                md += "<u>" + inner + "</u>"
        elif tag == "br":
            md += "  \n"
        elif tag == "table":
            table_md = parse_table(child)
            if table_md:
                md += "\n\n" + table_md + "\n\n"
        elif tag == "dl":
            md += parse_dl(child, context)
        elif tag == "a":
            text_content = parse_element_to_markdown(child, context)
            href = child.get("href")
            if href:
                md += f"[{text_content}]({href})"
            else:
                md += text_content
        elif tag == "div":
            md += parse_element_to_markdown(child, context)
        elif tag in ["ul", "ol"]:
            list_md = parse_list(child, context)
            if list_md:
                md += "\n" + list_md + "\n"
        elif tag == "li":
            md += "\n- " + parse_element_to_markdown(child, context)
        else:
            # Fallback: process children transparently
            md += parse_element_to_markdown(child, context)

        # Handle tail text (text after the child tag but before the next child or end of parent)
        if child.tail:
            md += clean_text(child.tail)

    return md


def parse_dl(dl, context):
    """Parse <dl> lists, specifically targeting the margin number structure (dt -> Randnummer, dd -> content)."""
    md = ""
    for child in dl:
        if child.tag == "dt":
            dt_text = parse_element_to_markdown(child, context).strip()
            if dt_text:
                md += f"\n\n**{dt_text}** "
            else:
                md += "\n\n"
        elif child.tag == "dd":
            content = parse_element_to_markdown(child, context).strip()
            if content:
                md += content
    return md


def parse_list(list_elem, context):
    md = ""
    is_ordered = list_elem.tag == "ol"
    idx = 0
    for child in list_elem:
        if child.tag == "li":
            idx += 1
            item_content = parse_element_to_markdown(child, context).strip()
            if is_ordered:
                md += f"{idx}. {item_content}\n"
            else:
                md += f"- {item_content}\n"
    return md


def _direct_table_rows(table):
    """Return direct <tr> rows of a table without descending into nested tables."""
    rows = []
    for child in table:
        if child.tag == "tr":
            rows.append(child)
        elif child.tag in ("thead", "tbody", "tfoot"):
            for sub in child:
                if sub.tag == "tr":
                    rows.append(sub)
    if not rows:
        # Fallback for unusual XML wrappers that still avoid nested tables.
        rows = table.findall(".//tr")
    return rows


def _parse_colspan(cell):
    raw = cell.get("colspan")
    if not raw:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def parse_table(table):
    """Convert a <table> element into a Markdown table."""
    rows = _direct_table_rows(table)
    if not rows:
        return ""

    grid = []
    max_cols = 0

    # First pass: Extract cells in DOM order into a grid
    for tr in rows:
        row_cells = []
        cells = [c for c in tr if c.tag in ("td", "th")]
        if not cells:
            cells = tr.findall(".//td") + tr.findall(".//th")
        for cell in cells:
            cell_content = normalize_markdown(parse_element_to_markdown(cell))
            cell_content = cell_content.replace("\n", "<br>").replace("|", r"\|")
            row_cells.append(cell_content)

            colspan = _parse_colspan(cell)
            for _ in range(colspan - 1):
                row_cells.append("")

        if row_cells:
            grid.append(row_cells)
            if len(row_cells) > max_cols:
                max_cols = len(row_cells)

    if not grid or max_cols == 0:
        return ""

    # Pad every row to max_cols BEFORE filtering empty columns so ragged tables
    # never raise IndexError or silently drop trailing columns.
    for row in grid:
        if len(row) < max_cols:
            row.extend([""] * (max_cols - len(row)))

    # Second pass: Remove columns that are empty across all rows
    cols_to_keep = [c for c in range(max_cols) if any(row[c].strip() for row in grid)]
    if not cols_to_keep:
        return ""

    grid = [[row[c] for c in cols_to_keep] for row in grid]
    max_cols = len(cols_to_keep)

    # Third pass: Construct Markdown lines
    lines = [
        "| " + " | ".join(grid[0]) + " |",
        "| " + " | ".join(["---"] * max_cols) + " |",
    ]
    for row in grid[1:]:
        lines.append("| " + " | ".join(row) + " |")

    return "\n".join(lines)


def _format_german_date(datum):
    if datum and len(datum) == 8 and datum.isdigit():
        return f"{datum[6:8]}.{datum[4:6]}.{datum[0:4]}"
    return datum


def _fallback_title(gertyp, gerort, doktyp, datum, aktenzeichen):
    gericht = f"{gertyp} {gerort}".strip()
    parts = [p for p in (gericht, doktyp) if p]
    head = " ".join(parts) if parts else "Entscheidung"
    date_str = _format_german_date(datum)
    if date_str:
        head = f"{head} vom {date_str}"
    if aktenzeichen:
        head = f"{head}, {aktenzeichen}"
    return head


def _upgrade_url(url):
    cleaned = (url or "").strip()
    if cleaned.startswith("http://www.rechtsprechung-im-internet.de/"):
        return "https://" + cleaned[len("http://") :]
    return cleaned


def convert_xml_to_md_text(file_path):
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File '{file_path}' not found.")

    try:
        tree = ET.parse(file_path)
        root = tree.getroot()
    except ET.ParseError as e:
        raise ValueError(f"Error parsing XML: {e}")

    md_output = []

    # --- Metadata Extraction ---
    doknr = (root.findtext("doknr") or "").strip()
    ecli = (root.findtext("ecli") or "").strip()
    datum = (root.findtext("entsch-datum") or "").strip()
    aktenzeichen = (root.findtext("aktenzeichen") or "").strip()
    gertyp = (root.findtext("gertyp") or "").strip()
    gerort = (root.findtext("gerort") or "").strip()
    spruchkoerper = (root.findtext("spruchkoerper") or "").strip()
    doktyp = (root.findtext("doktyp") or "").strip()
    norm = (root.findtext("norm") or "").strip()
    url = _upgrade_url(root.findtext("identifier"))

    # Vorinstanz might contain markup, use parser
    vorinstanz_node = root.find("vorinstanz")
    vorinstanz = ""
    if vorinstanz_node is not None:
        vorinstanz = normalize_markdown(parse_element_to_markdown(vorinstanz_node))

    titel_elem = root.find(".//titelzeile")
    titel_text = ""
    if titel_elem is not None:
        titel_text = normalize_markdown(parse_element_to_markdown(titel_elem))
    if not titel_text:
        titel_text = _fallback_title(gertyp, gerort, doktyp, datum, aktenzeichen)

    metadata = {
        "title": titel_text,
        "doknr": doknr,
        "ecli": ecli,
        "datum": datum,
        "aktenzeichen": aktenzeichen,
        "gertyp": gertyp,
        "gerort": gerort,
        "spruchkoerper": spruchkoerper,
        "doktyp": doktyp,
        "norm": norm,
        "vorinstanz": vorinstanz,
        "url": url,
    }

    gericht_display = f"{gertyp} {gerort}".strip()

    # Output Header
    md_output.append(f"# {titel_text}")
    md_output.append(f"\n**Gericht:** {gericht_display} | **Spruchkörper:** {spruchkoerper}")
    md_output.append(
        f"**DokNr:** {doknr} | **ECLI:** {ecli} | **Datum:** {datum} | **Az:** {aktenzeichen}"
    )
    if doktyp:
        md_output.append(f"**Dokumenttyp:** {doktyp}")
    if norm:
        md_output.append(f"**Normen:** {norm}")
    if vorinstanz:
        md_output.append(f"**Vorinstanz:** {vorinstanz}")
    md_output.append("\n---\n")

    # --- Main Sections ---
    sections = [
        ("leitsatz", "Leitsatz"),
        ("sonstosatz", "Sonstiger Orientierungssatz"),
        ("tenor", "Tenor"),
        ("tatbestand", "Tatbestand"),
        ("entscheidungsgruende", "Entscheidungsgründe"),
        ("gruende", "Gründe"),
        ("abwmeinung", "Abweichende Meinung"),
        ("sonstlt", "Sonstiger Langtext"),
    ]

    for tag_name, display_name in sections:
        node = root.find(tag_name)
        if node is not None:
            content = normalize_markdown(parse_element_to_markdown(node))
            if content:
                md_output.append(f"## {display_name}\n")
                md_output.append(content)
                md_output.append("\n---\n")
                metadata[tag_name] = content

    return "\n".join(md_output), metadata


def main():
    if len(sys.argv) < 2:
        print("Usage: python xml_to_md.py <path_to_xml>")
        sys.exit(1)

    file_path = sys.argv[1]
    md, _ = convert_xml_to_md_text(file_path)
    print(md)


if __name__ == "__main__":
    main()
