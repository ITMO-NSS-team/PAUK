SPIDER_ABSTRACT = (
    "We evaluate spider web classification using a neural network trained on 240 annotated images. "
    "Independent validation measures capture structural features, sensitivity, and calibration across "
    "three ecological regions. The proposed method reduces false positives without removing thin "
    "threads and remains stable under changes in illumination."
)


def held_pair(a="A1", b="A2", because="identical name with nothing corroborating it"):
    """One held row in the shape plan_person_merges actually produces."""
    return {"status": "held",
            "person_a": a, "name_a": "A. V. Yulin",
            "person_b": b, "name_b": "A. V. Yulin",
            "shared_coauthors": 0, "shared_departments": 0,
            "shared_fields": ["Physics and Astronomy"],
            "held_because": [because]}


def held_group(members=("A1", "A2", "A3"), because="group spans 2 distinct ORCID values"):
    """A group the rules refused whole. A different shape, same report."""
    return {"status": "held", "persons": sorted(members),
            "names": ["Andrey Bogdanov"] * len(members),
            "held_because": [because]}
