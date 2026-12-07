"""
Make and check the Galileo E1 code tables (`e1_code_tables.json`).

Why this file exists: the E1-B and E1-C primary codes are memory codes.  No generator makes
them, so the repository must hold all 100 of them (50 E1-B, 50 E1-C, 4092 chips each).  The
Galileo OS SIS ICD Issue 2.2 gives them as PDF attachments C7_E1B.txt and C8_E1C.txt.  This
script copies them from the PDF (so nobody types them) and checks the JSON against the PDF.

    python verify_e1_tables.py                          # check the JSON alone
    python verify_e1_tables.py path/to/GALICD.pdf       # also compare every chip with the ICD
    python verify_e1_tables.py --extract GALICD.pdf     # write the JSON from the ICD

The PDF steps need PyMuPDF, for example:
    uv run --no-project --with pymupdf python verify_e1_tables.py path/to/GALICD.pdf

(c) European Union 2025 for the code tables: keep this notice with copies of them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
TABLES_PATH = HERE / "e1_code_tables.json"

PRIMARY_LENGTH_CHIPS = 4092
PRIMARY_HEX_SYMBOLS = PRIMARY_LENGTH_CHIPS // 4  # 1023; 4092 divides by 4, so no fill zeros
NUMBER_OF_CODES = 50
CS25_LENGTH = 25

# ICD 3.4.2.2 (page 38) prints CS25_1 in binary, first chip in time first.  The script checks
# the hex value in the JSON against this text, so a wrong bit order fails here.
CS25_BINARY_FROM_ICD = "0011100000001010110110010"

# The attachment name in the ICD PDF for each component.
ATTACHMENTS = {"E1B": "C7_E1B.txt", "E1C": "C8_E1C.txt"}

SOURCE_NOTE = (
    "Galileo OS SIS ICD Issue 2.2, November 2025. Primary codes copied by verify_e1_tables.py "
    "from the PDF attachments C7_E1B.txt and C8_E1C.txt (not typed). CS25_1 from Table 22 "
    "(section 3.4.2.2). (c) European Union 2025."
)


def hex_to_bits(text: str, count: int) -> str:
    """
    Return the first `count` chips of an ICD hex string as a '0'/'1' string.

    The ICD gives the first chip in time as the most significant bit of the first hex symbol
    (ICD 3.4.2.1), so each symbol expands MSB first.
    """
    return "".join(format(int(symbol, 16), "04b") for symbol in text)[:count]


def read_attachments(pdf_path: str) -> dict[str, dict[str, str]]:
    """
    Read the E1-B and E1-C code attachments from the ICD PDF.

    Each attachment line is "E1B__Code_No_01;<1023 hex symbols>".  The result maps the
    component name to {"1": hex, ..., "50": hex}.
    """
    import pymupdf  # only the PDF steps need it

    document = pymupdf.open(pdf_path)
    codes: dict[str, dict[str, str]] = {}
    for component, attachment in ATTACHMENTS.items():
        lines = document.embfile_get(attachment).decode("latin1").splitlines()
        codes[component] = {
            str(int(line.split(";")[0].split("_")[-1])): line.split(";")[1].strip().upper()
            for line in lines
            if ";" in line
        }
    return codes


def extract(pdf_path: str) -> None:
    """Write `e1_code_tables.json` from the ICD PDF."""
    primary = read_attachments(pdf_path)
    tables = {
        "source": SOURCE_NOTE,
        "primary_length_chips": PRIMARY_LENGTH_CHIPS,
        "chip_mapping": "hex MSB first = first chip in time; logic 0 = +1, logic 1 = -1",
        "primary_hex": primary,
        "secondary": {"CS25_1_hex": "380AD90", "CS25_1_length": CS25_LENGTH},
    }
    TABLES_PATH.write_text(json.dumps(tables, indent=1) + "\n", encoding="utf-8")
    print(f"Wrote {TABLES_PATH.name}")


def check(pdf_path: str | None) -> None:
    """
    Check the JSON: code count, code length, hex symbols, CS25, and (with the PDF) every chip.

    The checks stop with an AssertionError that names the bad code.
    """
    tables = json.loads(TABLES_PATH.read_text(encoding="utf-8"))
    primary = tables["primary_hex"]
    for component in ATTACHMENTS:
        codes = primary[component]
        assert sorted(map(int, codes)) == list(range(1, NUMBER_OF_CODES + 1)), (component, "code numbers")
        for number, text in codes.items():
            assert len(text) == PRIMARY_HEX_SYMBOLS, (component, number, len(text))
            int(text, 16)  # raises on a character that is not hex
    all_codes = [text for component in ATTACHMENTS for text in primary[component].values()]
    assert len(set(all_codes)) == len(all_codes), "two primary codes are the same"

    secondary = tables["secondary"]
    assert hex_to_bits(secondary["CS25_1_hex"], CS25_LENGTH) == CS25_BINARY_FROM_ICD

    scope = "100 codes of 4092 chips, all different; CS25_1 agrees with the ICD binary"
    if pdf_path:
        icd = read_attachments(pdf_path)
        for component in ATTACHMENTS:
            for number, text in icd[component].items():
                assert primary[component][number] == text, (component, number)
        scope += "; every chip agrees with the ICD attachments"
    print("E1 OK:", scope)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--extract":
        extract(sys.argv[2])
    check(sys.argv[-1] if len(sys.argv) > 1 and sys.argv[-1] != "--extract" else None)
