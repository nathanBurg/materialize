"""M3 heat-set boss built from the shared insert spec.

The checker reads the same InsertSpec this module builds with.
"""

from materialize.components.heat_set import INSERTS, heat_set_boss

PART_NAME = "heat_set_boss"
SPEC = INSERTS["M3"]


def make_part():
    return heat_set_boss(SPEC)


def insert_bosses():
    return [{"spec": SPEC, "solid": make_part()}]
