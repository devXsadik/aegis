"""Weapon class names → the 3 kinds the detector is trained on (blade / firearm / blunt).

Kept free of backend imports so training runs on a bare GPU box (Kaggle / Colab) with only
training/requirements-train.txt. tests/unit/test_weapon_experiments.py checks that it agrees with
utils.alerts.notification_hub.WEAPON_KIND, which the alerts use.
"""

from __future__ import annotations

import re

CLASSES = ["blade", "firearm", "blunt"]

WEAPON_KIND = {
    # same as utils/alerts/notification_hub.py
    "pistol": "firearm", "rifle": "firearm", "gun": "firearm", "firearm": "firearm",
    "ramda": "blade", "chapati": "blade", "churi": "blade", "boti": "blade", "sickle": "blade",
    "sword": "blade", "axe": "blade", "knife": "blade", "blade": "blade",
    "rod": "blunt", "blunt": "blunt", "stick": "blunt",
    # names labellers and public datasets use
    "machete": "blade", "dagger": "blade", "cleaver": "blade", "dao": "blade", "kirich": "blade",
    "handgun": "firearm", "revolver": "firearm", "shotgun": "firearm", "pipe_gun": "firearm",
    "bat": "blunt", "hockey_stick": "blunt", "lathi": "blunt", "hammer": "blunt", "iron_rod": "blunt", "pipe": "blunt",
}


def kind_of(name: str):
    """Class name → index in CLASSES, or None for names that are not weapons ("person", "phone")."""
    key = re.sub(r"[\s-]+", "_", str(name).strip().lower())
    kind = WEAPON_KIND.get(key)
    return CLASSES.index(kind) if kind else None
