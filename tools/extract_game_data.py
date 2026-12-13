"""Extract Last Stand hero data from a local Dawn of War II - Retribution install.

Reads (never writes) the game folder and produces:
  - data/game_data.js : heroes, per-level wargear unlocks and wargear details
  - images/wargear/<race>/<icon>.webp : wargear icons (needs Pillow)

Usage:
  python tools/extract_game_data.py "<game folder>" [--locale Spanish] [--no-icons]
"""
import argparse
import io
import json
import os
import struct
import sys
import zlib

HEROES = {
    # site key: (squad blueprint, image folder)
    "farseer": "sbps\\core\\race_eldar\\survive\\farseer_hero",
    "mekboy": "sbps\\core\\race_ork\\survive\\mekboy_hero",
    "captain": "sbps\\core\\race_marine\\survive\\tactical_marine_hero",
    "tyranid": "sbps\\core\\race_tyranid\\survive\\hive_tyrant_hero",
    "sorcerer": "sbps\\core\\race_chaos\\survive\\chaos_sorcerer_hero",
    "general": "sbps\\core\\race_imperial_guard\\survive\\ig_commander_hero",
    "commander": "sbps\\core\\race_tau\\survive\\commander_hero",
    "overlord": "sbps\\core\\race_necron\\survive\\necron_overlord_hero",
}

# Wargear blueprint folder -> slot key used by the site
SLOTS = {
    "accessories": "accessory",
    "accessories_cmd": "commander",
    "armor": "armor",
    "weapon_melee": "melee",
    "weapon_ranged": "ranged",
}

# Race blueprint -> folder of ui/textures/<race>/icon_wargear
RACE_TEXTURES = {
    "racebps\\eldar": "eldar",
    "racebps\\orks": "orks",
    "racebps\\space_marines": "space_marines",
    "racebps\\tyranids": "tyranids",
    "racebps\\chaos_marines": "chaos_marines",
    "racebps\\imperial_guard": "imperial_guard",
    "racebps\\tau": "tau",
    "racebps\\necron": "necron",
}


# --------------------------------------------------------------------------- SGA v5

def sga_entries(path):
    """Yield (path, offset, compressed_size, size) for every file in an SGA v5 archive."""
    with open(path, "rb") as f:
        head = f.read(196)
        if head[:8] != b"_ARCHIVE" or struct.unpack_from("<H", head, 8)[0] != 5:
            raise ValueError(f"{path} is not an SGA v5 archive")
        hsize, data_off, toc_off, _platform = struct.unpack_from("<IIII", head, 172)
        f.seek(toc_off)
        h = f.read(hsize)
    _, _, fo_o, fo_c, fi_o, _, n_o, _ = struct.unpack_from("<IHIHIHIH", h, 0)

    def name(o):
        s = n_o + o
        return h[s:h.index(b"\0", s)].decode("latin1")

    for i in range(fo_c):
        fn_o, _, _, first, last = struct.unpack_from("<IHHHH", h, fo_o + i * 12)
        folder = name(fn_o).replace("\\", "/")
        for j in range(first, last):
            no, off, csz, usz, _mod, _flags = struct.unpack_from("<IIIIIH", h, fi_o + j * 22)
            yield f"{folder}/{name(no)}", data_off + off, csz, usz


def sga_read(path, wanted):
    """Return {path: bytes} for the wanted paths found in the archive."""
    out = {}
    with open(path, "rb") as f:
        for p, off, csz, usz in sga_entries(path):
            if p.lower() in wanted:
                f.seek(off)
                raw = f.read(csz)
                out[p.lower()] = zlib.decompress(raw) if csz != usz else raw
    return out


# --------------------------------------------------------------------------- RBF / RB2

class Multi(list):
    """Repeated keys inside one RBF table (lists)."""


def parse_rbf(r, field_names):
    h = struct.unpack_from("<8I", r, 8)
    tables = [struct.unpack_from("<II", r, h[0] + 8 * i) for i in range(h[1])]
    index = struct.unpack_from(f"<{h[3]}I", r, h[2])
    data = [struct.unpack_from("<HHI", r, h[4] + 8 * i) for i in range(h[5])]
    strings = h[6]

    def value(t, v):
        if t == 0:
            return bool(v)
        if t == 1:
            return round(struct.unpack("<f", struct.pack("<I", v))[0], 4)
        if t == 2:
            return struct.unpack("<i", struct.pack("<I", v))[0]
        if t == 3:
            n = struct.unpack_from("<I", r, strings + v)[0]
            return r[strings + v + 4:strings + v + 4 + n].decode("latin1")
        if t == 4:
            return table(v)
        raise ValueError(f"unknown RBF type {t}")

    def table(ti):
        count, start = tables[ti]
        out = {}
        for di in ([start] if count == 1 else index[start:start + count]):
            t, k, v = data[di]
            key = field_names[k]
            val = value(t, v)
            if key in out:
                if not isinstance(out[key], Multi):
                    out[key] = Multi([out[key]])
                out[key].append(val)
            else:
                out[key] = val
        return out

    return table(0)


def load_attribs(game_attrib_sga):
    files = sga_read(game_attrib_sga, {
        "simulation/attrib/attribmegabinary.rb2",
        "simulation/attrib/fieldnames.flb",
    })
    flb = files["simulation/attrib/fieldnames.flb"]
    n = struct.unpack_from("<I", flb, 0)[0]
    offs = struct.unpack_from(f"<{n}I", flb, 4)
    field_names = [flb[o + 4:flb.index(b"\0", o + 4)].decode("latin1") for o in offs]

    d = files["simulation/attrib/attribmegabinary.rb2"]
    count = struct.unpack_from("<I", d, 4)[0]
    p = 8
    names = []
    for _ in range(count):
        n = struct.unpack_from("<I", d, p)[0]
        names.append(d[p + 4:p + 4 + n].decode("latin1"))
        p += 4 + n
    blobs = {}
    for nm in names:
        size = struct.unpack_from("<I", d, p)[0]
        blobs[nm] = (p + 4, size)
        p += 4 + size

    def get(name):
        off, size = blobs[name]
        return parse_rbf(d[off:off + size], field_names)

    return get


# --------------------------------------------------------------------------- UCS

def load_ucs(path):
    text = open(path, "rb").read().decode("utf-16")
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition("\t")
        if k.strip().isdigit():
            out[int(k)] = v.strip()
    return out


# --------------------------------------------------------------------------- Last Stand scripts

def load_commander_wargear(archives_dir):
    """Wargear listed as "commander accessories" in survive/data/heroes.scar."""
    path = "simulation/scar/survive/data/heroes.scar"
    script = None
    for a in sorted(x for x in os.listdir(archives_dir) if x.endswith("_laststand.sga")):
        script = sga_read(os.path.join(archives_dir, a), {path}).get(path, script)
    result, current = set(), None
    for line in (script or b"").decode("latin1").splitlines():
        line = line.strip()
        if line.startswith("wargearType =") and '"' in line:
            current = line.split('"')[1]
        elif "blueprint" in line and current == "commander accessories":
            result.add(line.split('"')[1].replace("\\\\", "\\"))
    return result


# --------------------------------------------------------------------------- extraction

def as_list(v):
    if v in (None, {}, ""):
        return []
    return list(v) if isinstance(v, list) else [v]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("game_folder")
    ap.add_argument("--locale", default="Spanish")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), ".."))
    ap.add_argument("--no-icons", action="store_true")
    args = ap.parse_args()

    assets = os.path.join(args.game_folder, "GameAssets")
    get = load_attribs(os.path.join(assets, "Archives", "GameAttrib.sga"))
    commander_wargear = load_commander_wargear(os.path.join(assets, "Archives"))
    ucs = load_ucs(os.path.join(assets, "Locale", args.locale, "DOW2.ucs"))

    def text(i):
        return ucs.get(i, "") if isinstance(i, int) and i > 0 else ""

    tuning = get("tuning\\tuning_info")["last_stand"]["heroes"]["hero"]
    by_bp = {h["blueprint"]: h for h in tuning}

    heroes, wargear, icons = {}, {}, {}
    for key, bp in HEROES.items():
        h = by_bp[bp]
        levels = []
        for lvl, entry in enumerate(as_list(h["leveling"]["level"])):
            ids = as_list(entry["wargear"].get("wargear") if entry["wargear"] else None)
            # Level titles are not used: several heroes reuse the Eldar rank strings in the game files.
            levels.append({"level": lvl, "wargear": ids})
            for wid in ids:
                if wid in wargear:
                    continue
                w = get(wid)["wargear"]
                parts = wid.split("\\")
                race = RACE_TEXTURES.get(w["race"], "")
                icon = w["ui"]["icon_name"]
                icon_src = f"ui/textures/{race}/icon_wargear/{icon}.dds".lower()
                if icon and race:
                    icons[icon_src] = f"{race}/{icon.lower().replace(' ', '_')}.webp"
                wargear[wid] = {
                    "name": text(w["name"]),
                    "slot": "commander" if wid in commander_wargear else SLOTS.get(parts[-3], parts[-3]),
                    "quality": w["quality"],
                    "stats": [text(s) for s in as_list(w["basic_statistics_strings"].get("statistic"))],
                    "bonus": [text(s) for s in as_list(w["bonus_statistics_strings"].get("statistic"))],
                    "negative": [text(s) for s in as_list(w["negative_statistics_strings"].get("statistic"))],
                    "description": " ".join(text(s) for s in as_list(w["description_strings"].get("description"))),
                    "icon": icons.get(icon_src, ""),
                }
        heroes[key] = {
            "name": text(h["ui_info"]["name"]),
            "className": text(h["ui_info"]["class_name"]),
            "levels": levels,
        }

    for w in wargear.values():
        for k in ("stats", "bonus", "negative"):
            w[k] = [s for s in w[k] if s]

    out_js = os.path.join(args.out, "data", "game_data.js")
    os.makedirs(os.path.dirname(out_js), exist_ok=True)
    with open(out_js, "w", encoding="utf-8", newline="\n") as f:
        f.write("// Generated by tools/extract_game_data.py from the game files. Do not edit by hand.\n")
        f.write("var gameHeroes = " + json.dumps(heroes, ensure_ascii=False, indent=1) + ";\n\n")
        f.write("var gameWargear = " + json.dumps(wargear, ensure_ascii=False, indent=1) + ";\n")
    print(f"{len(heroes)} heroes, {len(wargear)} wargear -> {out_js}")

    if args.no_icons:
        return
    from PIL import Image  # noqa: E402  (only needed for icons)
    found = {}
    archives = sorted(x for x in os.listdir(os.path.join(assets, "Archives")) if x.endswith("_data.sga"))
    for a in archives:  # later patches override earlier archives
        found.update(sga_read(os.path.join(assets, "Archives", a), set(icons)))
    for src, dst in icons.items():
        if src not in found:
            print("missing icon", src, file=sys.stderr)
            continue
        target = os.path.join(args.out, "images", "wargear", dst)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        Image.open(io.BytesIO(found[src])).save(target, "WEBP", lossless=True)
    print(f"{len(found)}/{len(icons)} icons")


if __name__ == "__main__":
    main()
