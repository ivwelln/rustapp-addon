"""Rust item shortnames that unambiguously represent ranged combat weapons."""

# Exact shortnames from the Rust item catalogue (wiki.facepunch.com/rust/item/).
# A prefix alone is not a category: for example, pistol.water is not a firearm.
RANGED_WEAPONS = frozenset({
    "rifle.ak", "rifle.ak.diver", "rifle.ak.glass", "rifle.ak.glass.blue",
    "rifle.ak.glass.green", "rifle.ak.glass.pink", "rifle.ak.glass.red", "rifle.ak.ice",
    "rifle.ak.jungle", "rifle.ak.med", "rifle.bolt", "rifle.l96", "rifle.lr300",
    "rifle.lr300.space", "rifle.m39", "rifle.semiauto", "rifle.sks", "m16a2",
    "smg.2", "smg.mp5", "smg.thompson", "smg.uzi", "t1_smg", "hmlmg", "lmg.m249",
    "pistol.eoka", "pistol.m92", "pistol.nailgun", "pistol.prototype17", "pistol.python",
    "pistol.revolver", "pistol.semiauto", "pistol.semiauto.a.m15",
    "shotgun.double", "shotgun.m4", "shotgun.pump", "shotgun.spas12", "shotgun.waterpipe",
    "bow.compound", "bow.hunting", "crossbow", "speargun", "blowpipe",
})


def is_ranged_weapon(weapon: object) -> bool:
    return isinstance(weapon, str) and weapon.strip().casefold() in RANGED_WEAPONS
