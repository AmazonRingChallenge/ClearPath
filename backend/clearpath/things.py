"""The things ClearPath can name, how to say them, and what might help if they keep turning up.

Kept apart from naming.py, which needs numpy, because pages and emails use this too. The keys
are the names in object_names.npz (scripts/build_object_names.py). They are also what is stored
about findings and lessons, so they stay in English there and are translated when shown.
"""

from __future__ import annotations

from dataclasses import dataclass

from .i18n import later, t


@dataclass(frozen=True)
class Thing:
    phrase: str  # in English, inside a sentence: "a laundry basket", "shoes"
    tip: str = ""  # a question to ask when it keeps turning up. Without one, ClearPath doesn't bring it up
    plural: bool = False


THINGS = {
    "shoes": Thing(later("shoes"), later("Would a shoe rack or a tray by the door help?"), plural=True),
    "laundry basket": Thing(later("a laundry basket"), later("Is there a spot off the route where it could live?")),
    "basket": Thing(later("a basket"), later("Is there a shelf or corner where it could live?")),
    "box": Thing(later("a box"), later("Would it help to have one place off the route for parcels and boxes?")),
    "backpack": Thing(later("a backpack"), later("Would a hook on the wall help?")),
    "bag": Thing(later("a bag"), later("Would a hook or a shelf for bags help?")),
    "suitcase": Thing(later("a suitcase"), later("Could it go in a closet or under a bed?")),
    "chair": Thing(later("a chair"), later("Is there a better place for it, away from where people walk?")),
    "stool": Thing(later("a stool"), later("Could it be tucked under a table after use?")),
    # Walking aids are meant to be close by, so no tips about those.
    "walker": Thing(later("a walker")),
    "wheelchair": Thing(later("a wheelchair")),
    "cane": Thing(later("a cane")),
    "vacuum cleaner": Thing(later("a vacuum cleaner"), later("Could it be put away in a closet after use?")),
    "broom or mop": Thing(later("a broom or mop"), later("Would a wall holder help?")),
    "bucket": Thing(later("a bucket"), later("Is there a closet where it could live?")),
    "trash can": Thing(later("a trash can"), later("Is there a better place for it, away from where people walk?")),
    "towel": Thing(later("a towel"), later("Would a hook or a towel rail help?")),
    "blanket": Thing(later("a blanket"), later("Would a basket for blankets help?")),
    "pillow": Thing(later("a pillow"), later("Would a basket for pillows help?")),
    "clothes": Thing(later("clothes"), later("Would a hamper or a few hooks close by help?"), plural=True),
    "rug": Thing(later("a rug"), later("If it's meant to be there, tell ClearPath it belongs there.")),
    "toy": Thing(later("a toy"), later("Would a toy box close by help?")),
    "ball": Thing(later("a ball"), later("Would a toy box or a basket close by help?")),
    "umbrella": Thing(later("an umbrella"), later("Would an umbrella stand by the door help?")),
    "fan": Thing(later("a fan"), later("Could it stand next to the route instead of on it?")),
    "heater": Thing(later("a heater"), later("Could it stand next to the route instead of on it?")),
    "lamp": Thing(later("a lamp"), later("Could it stand next to the route instead of on it?")),
    "cord": Thing(later("a cord"), later("Could it run along the wall instead?")),
    "book": Thing(later("a book"), later("Would a small shelf close by help?")),
    "bottle": Thing(later("a bottle"), later("Is there a table or shelf where it could go?")),
    "plant": Thing(later("a plant"), later("Is there a better place for it, away from where people walk?")),
    "bicycle": Thing(later("a bicycle"), later("Would a wall mount or a place outside help?")),
    "scooter": Thing(later("a scooter"), later("Is there a place by the wall where it could stand?")),
    "stroller": Thing(later("a stroller"), later("Could it be folded up, or stand somewhere else?")),
    "ladder": Thing(later("a ladder"), later("Could it be put away after use?")),
    "small table": Thing(later("a small table"), later("Is there a better place for it, away from where people walk?")),
    "weights": Thing(later("weights"), later("Would a rack or a box for them help?"), plural=True),
    "pet bowl": Thing(later("a bowl"), later("Is there a quieter corner where it could go?")),
    "sofa or bed": Thing(later("a sofa or bed"), later("Has it shifted? It may need moving back.")),
}


def phrase(name: str | None) -> str | None:
    return t(THINGS[name].phrase) if name in THINGS else None


def looks_like(name: str | None) -> str:
    """A sentence, or nothing. Never more certain than ClearPath is."""
    if name not in THINGS:
        return ""
    thing = t(THINGS[name].phrase)
    return t("They look like {thing}.", thing=thing) if THINGS[name].plural else t("It looks like {thing}.", thing=thing)
