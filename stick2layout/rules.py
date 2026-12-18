# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""FreePDK45 geometry profile. Coordinates are integral 2.5 nm grid units."""
from decimal import Decimal
from .project import DesignError

PROFILE = "freepdk45"
GRID_NM = Decimal("2.5")
DBU_UM = 0.0005
DBU_PER_GRID = 5

# Layer/datatype 0; names used by the stock FreePDK45 Virtuoso technology.
LAYERS = {
    "active": 1, "pwell": 2, "nwell": 3, "nimplant": 4, "pimplant": 5,
    "vtg": 6, "poly": 9, "contact": 10, "metal1": 11, "via1": 12, "metal2": 13,
}
# FreePDK45 Calibre values. See docs/solver.md for boundary cases and tests.
RULES_NM = {
    "well_gap": 225, "well_width": 200, "well_enclosure": 55,
    "active_width": 90, "active_spacing": 80, "gate_width": 50,
    "gate_spacing": 140, "endcap": 50, "gate_active_enclosure": 70,
    "field_poly_spacing": 75, "poly_to_active": 50,
    "implant_width_space": 45, "cut": 65, "cut_space": 75,
    "contact_active": 5, "contact_poly": 5, "contact_to_poly": 35,
    "metal1_width": 65, "metal2_width": 70, "metal1_space": 65, "metal2_space": 70,
    "enclosure_opposite": 35, "wide_metal_spacing": 90,
}


def grid(nm, title="Dimension"):
    """Convert nanometres to integer manufacturing steps. Reject off-grid values instead of rounding."""
    value = Decimal(str(nm)) / GRID_NM
    if not value.is_finite() or value != value.to_integral_value():
        raise DesignError(f"{title} must fall on the 2.5 nm manufacturing grid.", "grid")
    return int(value)


def nm(grid_units):
    """Convert a solver distance to nanometres for display and reports."""
    return float(GRID_NM * grid_units)


R = {name: grid(value) for name, value in RULES_NM.items()}
