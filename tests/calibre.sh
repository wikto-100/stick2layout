#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

# Run on a Calibre host with the exported GDS and matching CDL in one directory.
set -euo pipefail
: "${PDK_DIR:?Set PDK_DIR to the FreePDK45 installation}"
: "${1:?Usage: bash tests/calibre.sh path/to/CELL.gds ...}"
deck=$(realpath "$PDK_DIR/ncsu_basekit/techfile/calibre")
command -v calibre >/dev/null

for file in "$@"; do
    cell=$(basename "$file" .gds)
    [[ "$cell" =~ ^[A-Za-z_][A-Za-z0-9_]{0,30}$ ]] || exit 2
    work=$(mktemp -d)
    echo "$cell reports in $work"
    cp "$file" "$work/input.gds"
    cp "${file%.gds}.cdl" "$work/input.cdl"
    (
        cd "$work"
        cat > layout.rul <<EOF
LAYOUT PATH "input.gds"
LAYOUT SYSTEM GDSII
LAYOUT PRIMARY "$cell"
DRC ICSTATION YES
EOF
        cat > drc.rul <<EOF
INCLUDE "layout.rul"
DRC RESULTS DATABASE "drc.results" ASCII
DRC SUMMARY REPORT "drc.summary" REPLACE HIER
INCLUDE "$deck/calibreDRC.rul"
EOF
        calibre -drc -hier drc.rul > drc.log 2>&1
        grep -E '^TOTAL DRC Results Generated: +0( |$)' drc.summary
        cat > lvs.rul <<EOF
INCLUDE "layout.rul"
SOURCE PATH "input.cdl"
SOURCE SYSTEM SPICE
SOURCE PRIMARY "$cell"
MASK SVDB DIRECTORY "svdb" QUERY
LVS REPORT "lvs.report"
LVS EXECUTE ERC YES
ERC RESULTS DATABASE "erc.results"
INCLUDE "$deck/calibreLVS.rul"
EOF
        calibre -lvs -hier -spice extracted.sp lvs.rul > lvs.log 2>&1
        grep -E "^ *CORRECT +$cell +$cell( |$)" lvs.report
    )
done
