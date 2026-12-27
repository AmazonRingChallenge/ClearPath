"""The things ClearPath can name, how to say them, and what might help if they keep turning up.

Kept apart from naming.py, which needs numpy, because pages and emails use this too. The keys
are the names in object_names.npz (scripts/build_object_names.py).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Thing:
    phrase: str  # inside a sentence: "a laundry basket", "shoes"
    tip: str = ""  # a question to ask when it keeps turning up. Without one, ClearPath doesn't bring it up
    plural: bool = False


THINGS = {
    "shoes": Thing("shoes", "Would a shoe rack or a tray by the door help?", plural=True),
    "laundry basket": Thing("a laundry basket", "Is there a spot off the route where it could live?"),
    "basket": Thing("a basket", "Is there a shelf or corner where it could live?"),
    "box": Thing("a box", "Would it help to have one place off the route for parcels and boxes?"),
    "backpack": Thing("a backpack", "Would a hook on the wall help?"),
    "bag": Thing("a bag", "Would a hook or a shelf for bags help?"),
    "suitcase": Thing("a suitcase", "Could it go in a closet or under a bed?"),
    "chair": Thing("a chair", "Is there a better place for it, away from where people walk?"),
    "stool": Thing("a stool", "Could it be tucked under a table after use?"),
    # Walking aids are meant to be close by, so no tips about those.
    "walker": Thing("a walker"),
    "wheelchair": Thing("a wheelchair"),
    "cane": Thing("a cane"),
    "vacuum cleaner": Thing("a vacuum cleaner", "Could it be put away in a closet after use?"),
    "broom or mop": Thing("a broom or mop", "Would a wall holder help?"),
    "bucket": Thing("a bucket", "Is there a closet where it could live?"),
    "trash can": Thing("a trash can", "Is there a better place for it, away from where people walk?"),
    "towel": Thing("a towel", "Would a hook or a towel rail help?"),
    "blanket": Thing("a blanket", "Would a basket for blankets help?"),
    "pillow": Thing("a pillow", "Would a basket for pillows help?"),
    "clothes": Thing("clothes", "Would a hamper or a few hooks close by help?", plural=True),
    "rug": Thing("a rug", "If it's meant to be there, tell ClearPath it belongs there."),
    "toy": Thing("a toy", "Would a toy box close by help?"),
    "ball": Thing("a ball", "Would a toy box or a basket close by help?"),
    "umbrella": Thing("an umbrella", "Would an umbrella stand by the door help?"),
    "fan": Thing("a fan", "Could it stand next to the route instead of on it?"),
    "heater": Thing("a heater", "Could it stand next to the route instead of on it?"),
    "lamp": Thing("a lamp", "Could it stand next to the route instead of on it?"),
    "cord": Thing("a cord", "Could it run along the wall instead?"),
    "book": Thing("a book", "Would a small shelf close by help?"),
    "bottle": Thing("a bottle", "Is there a table or shelf where it could go?"),
    "plant": Thing("a plant", "Is there a better place for it, away from where people walk?"),
    "bicycle": Thing("a bicycle", "Would a wall mount or a place outside help?"),
    "scooter": Thing("a scooter", "Is there a place by the wall where it could stand?"),
    "stroller": Thing("a stroller", "Could it be folded up, or stand somewhere else?"),
    "ladder": Thing("a ladder", "Could it be put away after use?"),
    "small table": Thing("a small table", "Is there a better place for it, away from where people walk?"),
    "weights": Thing("weights", "Would a rack or a box for them help?", plural=True),
    "pet bowl": Thing("a bowl", "Is there a quieter corner where it could go?"),
    "sofa or bed": Thing("a sofa or bed", "Has it shifted? It may need moving back."),
}


def phrase(name: str | None) -> str | None:
    return THINGS[name].phrase if name in THINGS else None


def title(name: str | None) -> str:
    """For a heading or an email subject."""
    return f"Possible obstruction: {name}" if name in THINGS else "Possible obstruction"


def looks_like(name: str | None) -> str:
    """A sentence, or nothing. Never more certain than ClearPath is."""
    if name not in THINGS:
        return ""
    return f"It looks like {THINGS[name].phrase}." if not THINGS[name].plural else f"They look like {THINGS[name].phrase}."
