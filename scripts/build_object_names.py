"""Build backend/clearpath/object_names.npz, the small network that names objects (naming.py).

Only needed again to change the names. It needs numpy, and two downloads:

  1. The network: a Vision Transformer (Ti/16) that Google trained on ImageNet-21k and published
     under Apache 2.0 (github.com/google-research/vision_transformer):
     https://storage.googleapis.com/vit_models/augreg/Ti_16-i21k-300ep-lr_0.001-aug_none-wd_0.03-do_0.0-sd_0.0.npz
  2. imagenet21k_goog_synsets.txt, the order of its 21,843 classes, from the timm package
     (timm/data/_info/, also Apache 2.0)

    python scripts/build_object_names.py network.npz imagenet21k_goog_synsets.txt

Weights are stored as whole numbers from -127 to 127 with a scale for each column, a quarter of
the size. Nothing here is trained, and no picture from anyone's home is involved.
"""

import sys
from pathlib import Path

import numpy as np

OUT = Path(__file__).resolve().parents[1] / "backend" / "clearpath" / "object_names.npz"

# WordNet ids behind each name in things.py. Names with several words share the ids of all of them.
SYNSETS = {
    "shoes": (
        "n04199027 n03472535 n04120489 n04546081 n04241394 n03680355 n04133789 n02872752 n03047690 "
        "n03776877 n03380867 n03381126 n02767147 n02882894 n02904927 n03090710 n03124043 n03027625 "
        "n04089666 n04116294 n04122578 n04124370 n03516844 n03521544 n04228581 n02925666 n03361550 "
        "n04272389 n04241249 n03798061 n04239786 n04022332 n03364008 n03297103 n03025250 n03967270 "
        "n02873520 n04200000 n04275661 n04593524 n02874537 n03622931 n04545748"
    ),
    "laundry basket": "n03050864 n03482405 n03648431",
    "basket": "n02801938 n02925009 n04204238 n04582349 n03378342 n04179712",
    "box": "n02883344 n02971356 n03871724 n03127925 n02998003 n03871524 n03871083 n04158956 n03064350",
    "backpack": "n02769748 n02870676 n03619793 n03870672 n04146343",
    "bag": (
        "n02773037 n02773838 n02774152 n02970408 n03055418 n03235796 n03253886 n03301940 n03461288 "
        "n03958227 n04026417 n04122825 n04137217 n04204081 n04207343 n03469903 n04452528 n04446844 "
        "n03420345 n04123567 n03214582 n04158672 n03414029 n03709823 n04124098 n04570815 n03883524 "
        "n03958752 n02992368"
    ),
    "suitcase": "n02774630 n03487533 n02900705 n03865371 n03986949 n04518764 n02774921 n04491769 n03210372",
    "chair": (
        "n02791124 n02946270 n02957862 n03001627 n03168217 n03260849 n03262932 n03376595 n03518445 "
        "n03632729 n03649674 n03786621 n04062428 n04099969 n04331277 n04373704 n04590933 n04593077 "
        "n02738535 n04429376 n03002711 n03649797 n04161981 n03002210"
    ),
    "stool": "n04315713 n04326896 n03801880 n03765128 n03380724 n03858418 n04382438",
    "walker": "n04545471",
    "wheelchair": "n03790953 n04576002",
    "cane": "n02949084 n02949202 n03141823 n03715275",
    "vacuum cleaner": "n04517823 n02967782",
    "broom or mop": "n02906734 n04026918 n03258905 n04283905 n04367480",
    "bucket": "n02909870 n04243003",
    "trash can": "n02747177 n03678558 n04555700",
    "towel": "n02808304 n02814428 n03207835 n03490006 n04459362 n04499446",
    "blanket": (
        "n02849154 n03270854 n03128427 n03266749 n03898633 n04033995 n02822220 n04165675 n03914831 "
        "n04034262 n02820210"
    ),
    "pillow": "n03938244 n03938725 n03938522",
    "clothes": (
        "n02728440 n03419014 n04370048 n02850358 n02867966 n03589791 n03590306 n04350905 n03863923 "
        "n03902756 n04230387 n03594734 n04489008 n04197391 n03595614 n03045337 n02752496 n04370288 "
        "n04370456 n04254777 n03238879 n03978966 n03688605 n03175189 n04604644 n04008634 n03594523"
    ),
    "rug": "n04118021 n04144539 n04183217 n03223299 n03727837 n03727946 n03998194 n04121426 n03835729",
    "toy": "n04461879 n03219135 n03970546 n03447358 n04462011 n03607029 n02761392 n03590588 n04028315",
    "ball": (
        "n02778669 n02779435 n04254680 n04256891 n04409515 n04118538 n02802426 n02839351 n02882301 "
        "n03131967 n03134739 n03445777 n03742019 n04584056 n03267113 n03838024 n02861147 n03982232 "
        "n02799071 n03721047"
    ),
    "umbrella": "n04507155 n03889871 n03415252",
    "fan": "n03271574 n03320046 n03320421 n04526964",
    "heater": "n03272239 n03508101 n04265275 n03843883",
    "lamp": "n03367059 n03636649 n04380533 n04057981 n03636248 n03637318 n03272383 n03640988",
    "cord": "n03307037 n03995265 n04401828 n03268918 n02934168 n03106898",
    "book": "n02870526 n06596364 n07954211",
    "bottle": (
        "n02876657 n02877266 n03983396 n04557648 n04591713 n02823428 n03937543 n04422727 n03603722 "
        "n04560804 n03595409 n03709363 n07935737 n03571625 n04254120"
    ),
    "plant": (
        "n03991062 n11669921 n13104059 n12102133 n13111881 n03957315 n13083023 n12479537 n11792029 "
        "n12481458 n11788727 n11792341 n12443323 n04522168 n12831932 n11845557 n11845913 n11848867 "
        "n12909421 n12687957 n04414199"
    ),
    "bicycle": "n02834778 n04126066 n03853924 n04026813 n03792782 n02835271 n03487090 n02836035 n03616428",
    "scooter": "n04149374 n04482393",
    "stroller": "n02766534",
    "ladder": "n04142327 n04119751 n03591116",
    "small table": (
        "n02964075 n03063968 n04379243 n04398951 n03092883 n03934565 n03904060 n03892728 n04379964 "
        "n03465426 n03819336 n04381860 n03246933"
    ),
    "weights": "n03255030",
    "pet bowl": "n02880940 n02881193",
    "sofa or bed": (
        "n04503413 n03225988 n03962852 n04222210 n03799876 n02818832 n03731483 n04344873 n03122202 "
        "n03100346 n04256520 n03408444 n04165409 n04177820 n04177755 n03165096 n03115762 n03693474 "
        "n02766320"
    ),
}
# The network knows these too. They win over a name, so ClearPath never names a person or a pet.
PEOPLE = ("n00007846", ("n09600000", "n10800000"))
PETS = ("n02084071", ("n02084000", "n02129700"))


def main(network: str, order: str) -> None:
    ids = Path(order).read_text().split()
    place = {name: i for i, name in enumerate(ids)}
    raw = np.load(network, allow_pickle=False)

    groups = np.full(len(ids), -1, dtype=np.int16)  # -1: something ClearPath has no name for
    for i, name in enumerate(ids):
        for one, (first, last) in (PEOPLE, PETS):
            if name == one or first < name < last:
                groups[i] = len(SYNSETS)
    for g, text in enumerate(SYNSETS.values()):
        groups[[place[s] for s in text.split()]] = g

    out = {"names": np.array(list(SYNSETS)), "groups": groups}
    for key in raw.files:
        value = raw[key].astype(np.float32)
        name = key.replace("Transformer/", "").replace("MultiHeadDotProductAttention_1/", "").replace("MlpBlock_3/", "")
        if not key.endswith("kernel"):
            out[name] = value.reshape(-1) if name != "posembed_input/pos_embedding" else value[0]
            continue
        # As (inputs, outputs): attention kernels are split by head, and the first layer by pixel.
        inputs = value.shape[0] if "/query/" in key or "/key/" in key or "/value/" in key else value.size // value.shape[-1]
        value = value.reshape(inputs, -1)
        scale = np.abs(value).max(axis=0) / 127
        out[name] = np.round(value / scale).astype(np.int8)
        out[name + "_scale"] = scale.astype(np.float32)
    np.savez_compressed(OUT, **out)
    print(f"{OUT}: {OUT.stat().st_size / 1e6:.1f} MB, {len(SYNSETS)} names, {(groups >= 0).sum()} of {len(ids)} classes used")


if __name__ == "__main__":
    main(*sys.argv[1:])
