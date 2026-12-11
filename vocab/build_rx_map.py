"""Build vocab/data/rx_treatment_map.json from raw OSCAR favourites.

Raw favourites (vocab/data/rx_favourites_raw.json) come from a read-only scrape of
oscarRx/EditFavorites2.jsp. Annotations below are clinical interpretation drafts
for the physician to review - every entry carries review=True until confirmed.
"""
import json
import re
import sys
from pathlib import Path

DATA = Path(__file__).parent / "data"
sys.path.insert(0, str(Path(__file__).parent))
FREQ = {"OD": 1, "QD": 1, "HS": 1, "BID": 2, "TID": 3, "QID": 4}

# id -> (drug_class, [(indication, icd9)], tags, keywords)
A = {
    615: ("analgesic/antipyretic", [("pain, fever", "7807")], ["otc"], ["tylenol", "acetaminophen", "paracetamol"]),
    590: ("analgesic/antipyretic", [("headache", "7840")], ["otc"], ["tylenol", "headache"]),
    550: ("mucolytic/antioxidant", [("chronic bronchitis / mucus", "491")], [], ["nac", "mucolytic"]),
    520: ("stimulant", [("ADHD", "314")], ["controlled", "triplicate"], ["adderall", "amphetamine", "adhd"]),
    542: ("penicillin+inhibitor", [("sinusitis", "4619"), ("bite/skin infection", "6869"), ("otitis media", "3829")], ["antibiotic"], ["augmentin", "amox clav"]),
    541: ("macrolide", [("chlamydia", "0790"), ("gonorrhea (adjunct)", "098")], ["antibiotic", "sti"], ["azithromycin", "chlamydia", "gonorrhea", "c&g", "sti"]),
    551: ("macrolide", [("community acquired pneumonia", "486"), ("bronchitis", "490")], ["antibiotic"], ["z-pack", "azithromycin", "pneumonia"]),
    515: ("lincosamide", [("skin/soft tissue infection", "6869"), ("dental infection", "5229")], ["antibiotic"], ["clindamycin", "dental"]),
    505: ("hypnotic", [("insomnia", "7800")], ["controlled"], ["zopiclone", "imovane", "insomnia", "sleep"]),
    506: ("penicillin", [("pharyngitis/strep", "0340"), ("sinusitis", "4619"), ("otitis media", "3829")], ["antibiotic"], ["amoxicillin"]),
    565: ("penicillin", [("H. pylori eradication", "5359")], ["antibiotic", "triple-therapy"], ["h pylori", "triple therapy", "amoxicillin"]),
    549: ("antivertigo", [("vertigo / Meniere", "3869")], [], ["betahistine", "vertigo", "dizziness"]),
    509: ("azole antifungal", [("vaginal candidiasis, recurrent/severe", "1123")], [], ["fluconazole", "yeast", "candida"]),
    503: ("azole antifungal", [("vaginal candidiasis", "1124")], [], ["fluconazole", "yeast", "candida"]),
    516: ("nitroimidazole", [("bacterial vaginosis", "6161"), ("trichomonas", "1314")], ["antibiotic", "sti"], ["metronidazole", "flagyl", "bv", "trich"]),
    567: ("corticosteroid", [("angioedema / urticaria", "9951")], ["steroid"], ["prednisone", "angioedema"]),
    510: ("cephalosporin", [("skin infection/cellulitis", "6829"), ("UTI", "5990")], ["antibiotic"], ["cephalexin", "keflex"]),
    522: ("antiviral", [("herpes simplex - generic course", "0549")], ["antiviral"], ["valacyclovir", "valtrex"]),
    553: ("antiviral", [("Bell's palsy", "3510")], ["antiviral"], ["valacyclovir", "bells palsy"]),
    552: ("antiviral", [("genital herpes recurrence", "0548")], ["antiviral", "sti"], ["valacyclovir", "genital herpes", "hsv"]),
    612: ("antidiarrheal/antacid", [("diarrhea / dyspepsia", "7871")], ["otc"], ["pepto", "bismuth"]),
    559: ("inhaled corticosteroid", [("COPD / asthma", "496")], [], ["budesonide", "pulmicort", "nebulizer"]),
    547: ("azole antifungal", [("vulvovaginal candidiasis", "1124")], ["otc"], ["canesten", "clotrimazole", "yeast"]),
    523: ("cephalosporin", [("UTI / gonorrhea alt", "5990")], ["antibiotic"], ["cefixime", "suprax"]),
    540: ("cephalosporin", [("gonorrhea", "098")], ["antibiotic", "sti"], ["cefixime", "gonorrhea", "c&g", "sti"]),
    535: ("cephalosporin", [("skin infection/cellulitis", "6829"), ("UTI", "5990")], ["antibiotic"], ["cephalexin", "keflex"]),
    742: ("antifungal topical", [("tinea / seborrheic dermatitis", "1109")], [], ["ciclopirox", "loprox"]),
    504: ("otic quinolone+steroid", [("otitis externa", "3801")], ["antibiotic"], ["ciprodex", "swimmers ear", "ear drops"]),
    557: ("fluoroquinolone", [("UTI", "5990"), ("traveller's diarrhea", "0090")], ["antibiotic"], ["cipro", "ciprofloxacin"]),
    564: ("macrolide", [("H. pylori eradication", "5359")], ["antibiotic", "triple-therapy"], ["h pylori", "triple therapy", "clarithromycin"]),
    526: ("lincosamide", [("skin/soft tissue infection", "6869")], ["antibiotic"], ["clindamycin"]),
    566: ("penicillinase-resistant penicillin", [("impetigo (pediatric)", "6841")], ["antibiotic", "pediatric"], ["cloxacillin", "impetigo"]),
    511: ("antigout", [("acute gout flare", "274")], [], ["colchicine", "gout"]),
    781: ("device", [("obstructive sleep apnea", "3472")], ["device"], ["cpap", "sleep apnea"]),
    518: ("muscle relaxant", [("muscle spasm / back pain", "7242")], [], ["cyclobenzaprine", "flexeril"]),
    578: ("otic corticosteroid", [("ear eczema / otitis externa", "6929")], [], ["dermotic", "ear eczema"]),
    500: ("antitussive/expectorant", [("cough", "786")], ["otc"], ["cough syrup", "dm", "guaifenesin"]),
    507: ("NSAID+PPI-like prostaglandin", [("pain, inflammatory arthritis", "7194")], ["nsaid"], ["arthrotec", "diclofenac misoprostol"]),
    517: ("NSAID", [("musculoskeletal pain", "7199")], ["nsaid"], ["diclofenac", "voltaren"]),
    606: ("antiemetic", [("nausea / motion sickness", "7870")], ["otc"], ["gravol", "dimenhydrinate"]),
    583: ("ophthalmic antibiotic", [("bacterial conjunctivitis", "372")], ["antibiotic"], ["erythromycin", "eye ointment", "pink eye"]),
    572: ("muscle relaxant", [("back spasm", "7242")], [], ["flexeril", "cyclobenzaprine"]),
    544: ("anticholinergic", [("palliative: oral secretions", "V667")], ["palliative"], ["glycopyrrolate", "death rattle"]),
    512: ("topical corticosteroid", [("dermatitis", "6929")], [], ["hydrocortisone", "eczema"]),
    582: ("topical corticosteroid", [("eyelid eczema", "3731")], [], ["hydrocortisone", "eyelid"]),
    543: ("opioid", [("palliative: dyspnea/pain/cough", "V667")], ["palliative", "controlled", "triplicate"], ["hydromorphone", "dilaudid"]),
    521: ("NSAID", [("acute gout / inflammatory pain", "274")], ["nsaid"], ["indomethacin"]),
    618: ("topical antifungal", [("onychomycosis", "1100")], [], ["jublia", "efinaconazole", "nail fungus"]),
    560: ("topical antifungal", [("tinea / jock itch / athlete's foot", "1109")], [], ["lamisil", "terbinafine cream"]),
    563: ("proton pump inhibitor", [("H. pylori eradication", "5359")], ["triple-therapy"], ["lansoprazole", "h pylori", "triple therapy"]),
    514: ("urinary antibiotic", [("uncomplicated cystitis", "5950")], ["antibiotic"], ["macrobid", "nitrofurantoin", "uti"]),
    533: ("nitroimidazole", [("bacterial vaginosis", "6161"), ("trichomonas", "1314")], ["antibiotic", "sti"], ["metronidazole", "flagyl"]),
    558: ("nitroimidazole", [("diverticulitis (with another antibiotic)", "5622")], ["antibiotic"], ["metronidazole", "diverticulitis"]),
    556: ("NSAID", [("musculoskeletal pain, dysmenorrhea", "7199")], ["nsaid"], ["naproxen", "naprosyn"]),
    530: ("nasal corticosteroid", [("allergic rhinitis", "4779")], [], ["nasonex", "mometasone"]),
    545: ("phenothiazine", [("palliative: delirium/agitation", "V667")], ["palliative"], ["nozinan", "methotrimeprazine"]),
    604: ("antifungal", [("oral thrush", "112")], [], ["nystatin", "thrush"]),
    568: ("antihistamine ophthalmic", [("allergic conjunctivitis", "3721")], [], ["olopatadine", "pataday", "eye allergy"]),
    570: ("topical antirosacea", [("rosacea", "6957")], [], ["onreltea", "brimonidine", "rosacea"]),
    591: ("triptan", [("migraine", "346")], [], ["sumatriptan", "imitrex", "migraine"]),
    613: ("osmotic laxative", [("constipation", "5640")], ["otc"], ["peg", "restoralax", "lax-a-day"]),
    600: ("anthelmintic", [("parasitic infection / traveller prophylaxis", "1289")], [], ["praziquantel"]),
    577: ("corticosteroid", [("allergic reaction / dermatitis", "9953")], ["steroid"], ["prednisone", "allergy"]),
    524: ("decongestant", [("nasal congestion", "4779")], ["otc"], ["pseudoephedrine", "sudafed"]),
    502: ("SABA", [("asthma / bronchospasm", "493")], [], ["salbutamol", "ventolin"]),
    519: ("vaccine", [("herpes zoster prevention", "V0481")], ["vaccine"], ["shingrix", "zoster"]),
    546: ("sulfonamide", [("UTI", "5990")], ["antibiotic"], ["septra", "bactrim", "sulfatrim", "tmp-smx"]),
    598: ("triptan", [("migraine", "346")], [], ["sumatriptan", "imitrex", "migraine"]),
    527: ("antiviral", [("orolabial herpes (cold sore)", "0541")], ["antiviral"], ["valacyclovir", "cold sore", "orolabial"]),
    554: ("ophthalmic antibiotic", [("bacterial conjunctivitis", "372")], ["antibiotic"], ["tobramycin", "tobrex", "eye drops"]),
    525: ("H. pylori combination pack", [("H. pylori eradication", "5359")], ["antibiotic", "triple-therapy"], ["triple pack", "h pylori", "hp-pac"]),
    501: ("opioid combination", [("moderate pain", "7889")], ["controlled", "triplicate"], ["tylenol 3", "t3", "codeine"]),
    562: ("antiviral", [("herpes zoster / shingles", "053")], ["antiviral"], ["valacyclovir", "shingles", "zoster"]),
    534: ("antiviral", [("orolabial herpes (cold sore)", "0541")], ["antiviral"], ["valacyclovir", "cold sore", "orolabial"]),
}

# MSP diagnostic codes are 3-digit; fix guesses that were wrong at 3 digits.
OVERRIDE = {"5359": "041", "3472": "327", "7889": "780", "1123": "112", "1124": "112", "6957": "695", "V667": "V66", "V0481": "V04"}

REVIEW_NOTES = {
    522: "Indication unspecified (no suffix); confirm what this is for.",
    523: "Generic cefixime 400 mg OD x7 - confirm indication.",
    598: "Sig text is a pasted reference with a garbled '?2 hours'; clean it.",
    618: "Sig contains newline and 'Qty/Repeats' text; clean it.",
    565: "2 TABS BID with qty 2 does not cover a 14 day course (expected 56); likely a per-pack placeholder.",
    564: "BID with qty 2 does not cover 14 days (expected 28); likely a per-pack placeholder.",
    563: "BID with qty 2 does not cover 14 days (expected 28); likely a per-pack placeholder.",
    547: "Combi-pak: quantity unit is the pack, not tablets.",
    519: "Vaccine entry; consider whether it belongs under Rx favourites at all.",
    501: "TID PRN with qty 21 = 7 days; matches.",
}


def sig_check(sig, qty, fav):
    """Return (expected_qty or None, warning or None) for simple fixed-dose sigs."""
    s = sig.upper()
    m = re.match(r"^(\d+)\s*(TAB|TABS|TABLET|TABLETS|CAP|CAPS)?\s*PO\s*(OD|QD|BID|TID|QID|HS)\b", s)
    d = fav.get("duration")
    if not m or fav.get("prn"):
        return None, None
    per_day = int(m.group(1)) * FREQ[m.group(3)]
    try:
        days = int(d) if d and int(d) > 0 else None
    except (TypeError, ValueError):
        days = None
    try:
        q = float(qty)
    except (TypeError, ValueError):
        return None, None
    if not days:
        return None, None
    exp = per_day * days
    if abs(exp - q) > 0.01:
        return exp, f"qty {qty} != {per_day}/day x {days} d = {exp}"
    return exp, None


# Remote-care policy: ongoing prescriptions cover at most 3 months (30 days + 2 repeats).
MAX_ONGOING_REPEATS = 2
STD_NOTE = ("Pharmacist may adjust dose/concentration/formulation based on local availability "
            "and/or clinical judgement. No verbal confirmation required. Can dispense as you see fit.")
NO_NOTE_TAGS = {"controlled", "palliative", "vaccine", "device", "triplicate"}
QTY_OVERRIDE = {
    ("AZITHROMYCIN 250 MG TABLET", 1): (6, "2 TAB PO ON DAY ONE. FOLLOWED BY 1 TAB PO OD FOR FOUR DAYS"),
    ("DICLOFENAC 1.5 % TOPICAL SOLUTION", 30): (150, "40 DROPS TO AFFECTED KNEE QID x 30 DAYS"),
}
# OSCAR's exact drug-database names for catalogue rows (verified by verify_rx_names.py).
ALIAS = {
    "ADAPALENE 0.1 % GEL": "ADAPALENE 0.1 % TOPICAL GEL",
    "AMOXICILLIN-CLAVULANATE 875 MG-125 MG TABLET": "AMOXICILLIN 875 MG-POTASSIUM CLAVULANATE 125 MG TABLET",
    "BENZOYL PEROXIDE-CLINDAMYCIN 5 %-1 % GEL": "CLINDAMYCIN 1 %-BENZOYL PEROXIDE 5 % TOPICAL GEL",
    "BETAMETHASONE VALERATE 0.1 % CREAM": "BETAMETHASONE VALERATE 0.1 % TOPICAL CREAM",
    "BUPROPION XL 150 MG TABLET": "BUPROPION HCL XL 150 MG TABLET",
    "BUDESONIDE-FORMOTEROL 200 MCG-6 MCG TURBUHALER": "SYMBICORT 200 TURBUHALER",
    "CHOLECALCIFEROL (VITAMIN D3) 1,000 UNIT TABLET": "CHOLECALCIFEROL (VITAMIN D3) 1,000 UNIT (25 MCG) TABLET",
    "CYANOCOBALAMIN 1,000 MCG TABLET": "CYANOCOBALAMIN (VIT B-12) 1,000 MCG TABLET",
    "CLOBETASOL PROPIONATE 0.05 % CREAM": "CLOBETASOL 0.05 % TOPICAL CREAM",
    "DICLOFENAC 1.5 % TOPICAL SOLUTION": "DICLOFENAC 1.5 % TOPICAL DROPS",
    "FERROUS FUMARATE 300 MG TABLET": "FERROUS FUMARATE 300 MG (100 MG IRON) TABLET",
    "FOSFOMYCIN TROMETHAMINE 3 G SACHET": "FOSFOMYCIN TROMETHAMINE 3 GRAM ORAL PACKET",
    "FUSIDIC ACID 2 % CREAM": "FUSIDIC ACID 2 % TOPICAL CREAM",
    "FUSIDIC ACID 2 % OINTMENT": "FUCIDIN 2 % OINTMENT",
    "METRONIDAZOLE 500 MG TABLET": "METRONIDAZOLE 500 MG CAPSULE",
    "MOMETASONE FUROATE 50 MCG/DOSE NASAL SPRAY": "APO-MOMETASONE 50MCG NASAL SPR",
    "MUPIROCIN 2 % OINTMENT": "MUPIROCIN 2 % TOPICAL OINTMENT",
    "NITROFURANTOIN MONOHYD/MACRO 100 MG CAPSULE": "NITROFURANTOIN MONOHYDRATE/MACROCRYSTALS 100 MG CAPSULE",
    "NORETHINDRONE 5 MG TABLET": "NORETHINDRONE ACETATE 5 MG TABLET",
    "OMEPRAZOLE 20 MG CAPSULE": "OMEPRAZOLE 20 MG CAPSULE,DELAYED RELEASE",
    "PANTOPRAZOLE 40 MG TABLET": "PANTOPRAZOLE DR 40 MG TABLET",
    "PERMETHRIN 5 % CREAM": "PERMETHRIN 5 % TOPICAL CREAM",
    "PERMETHRIN 1 % CREAM RINSE": "PERMETHRIN 1 % TOPICAL LIQUID",
    "SALBUTAMOL 100 MCG/DOSE INHALER": "APO-SALBUTAMOL HFA 100 MCG",
    "SERTRALINE 50 MG TABLET": "APO-SERTRALINE 50 MG CAPSULE",
    "TAMSULOSIN 0.4 MG CAPSULE": "TAMSULOSIN SR 0.4 MG CAPSULE",
    "TERBINAFINE 1 % CREAM": "TERBINAFINE HCL 1 % TOPICAL CREAM",
    "TRIAMCINOLONE ACETONIDE 0.1 % CREAM": "TRIAMCINOLONE ACETONIDE 0.1 % TOPICAL CREAM",
    "TRIMETHOPRIM-SULFAMETHOXAZOLE DS 160 MG-800 MG TABLET": "SULFAMETHOXAZOLE 800 MG-TRIMETHOPRIM 160 MG TABLET",
    "ULIPRISTAL ACETATE 30 MG TABLET": "ULIPRISTAL 30 MG TABLET",
    "VARENICLINE 1 MG TABLET": "APO-VARENICLINE 1 MG TABLET",
    "ACETYLSALICYLIC ACID 81 MG TABLET": "ACETYLSALICYLIC ACID 81 MG TABLET,DELAYED RELEASE",
}


def oscar_fields(name, sig, fav=None, **kw):
    """Fields in the shape of OSCAR's Rx pad / favourites form."""
    f = fav or {}
    return {
        "drug_search_name": re.sub(r"\s+-\s+[^-]*$", "", name) if f else name,
        "sig": sig,
        "take_min": f.get("take_min"), "take_max": f.get("take_max"),
        "frequency_code": f.get("frequency_code"),
        "duration": f.get("duration"), "duration_unit": f.get("duration_unit"),
        "quantity": f.get("quantity"), "dispensing_units": f.get("dispensing_units"),
        "repeats": f.get("repeats"), "prn": f.get("prn"), "no_subs": f.get("no_subs"),
        **kw,
    }


def catalogue_entries(favs_names, icd):
    from rx_catalogue import ROWS, F
    seen, out = set(), []
    for (name, dose, unit, route, freq, days, reps, prn, cls, inds, tags, kw) in ROWS:
        sig_core = f"{dose} {unit} {route} {freq}" + (" PRN" if prn else "")
        ongoing = not days
        if ongoing:
            reps = min(reps, MAX_ONGOING_REPEATS)
        days = days or 30  # OSCAR needs a duration; ongoing/PRN items are written as a 30 day supply
        sig = f"{sig_core} x {days} {'DAY' if days == 1 else 'DAYS'}"
        qty = dose * F[freq] * days
        note = None
        if (name, days) in QTY_OVERRIDE:
            qty, sig = QTY_OVERRIDE[(name, days)]
        elif unit not in ("TAB", "CAP"):
            note = f"Quantity {qty} {unit}(S) is a count estimate; set to package size in OSCAR."
        if prn:
            note = (note + " " if note else "") + "PRN: confirm quantity/limit."
        key = (name, sig)
        if key in seen:
            continue
        seen.add(key)
        indications = [{"indication": i, "icd9": c, "icd9_desc": icd.get(c)} for i, c in inds]
        name = ALIAS.get(name, name)
        out.append({
            "source": "catalogue", "favorite_id": None, "name": name,
            "oscar": oscar_fields(name, sig, quantity=qty, repeats=reps, prn=prn,
                                  duration=days, duration_unit="D",
                                  frequency_code=freq, no_subs=False),
            "drug_class": cls, "indications": indications, "tags": tags, "keywords": kw,
            "pediatric": False,
            "pharmacist_note": None if set(tags) & NO_NOTE_TAGS else STD_NOTE,
            "in_favourites": False, "verified_in_oscar": None, "review": True,
            "review_notes": [note] if note else [],
        })
    return out


def main():
    raw = json.loads((DATA / "rx_favourites_raw.json").read_text())
    icd = {}
    for r in json.loads((DATA / "icd9.json").read_text()):
        icd.setdefault(r["code"][:3], r["desc"] if len(r["code"]) == 3 else None)
        if len(r["code"]) == 3:
            icd[r["code"]] = r["desc"]
    out, missing = [], []
    for fav in raw:
        fid = int(fav["favorite_id"])
        cls, inds, tags, kw = A.get(fid, (None, [], [], []))
        if fid not in A:
            missing.append(fid)
        inds = [(i, OVERRIDE.get(c, c)[:3]) for i, c in inds]
        indications = [{"indication": i, "icd9": c, "icd9_desc": icd.get(c)} for i, c in inds]
        exp, warn = sig_check(fav["sig"], fav["quantity"], fav)
        notes = [REVIEW_NOTES[fid]] if fid in REVIEW_NOTES else []
        if warn:
            notes.append("Quantity check: " + warn)
        for ind in indications:
            if ind["icd9"] not in icd and not ind["icd9"].startswith("V"):
                notes.append(f"Diagnostic code {ind['icd9']} not found in icd9.json")
        out.append({
            "source": "favourite", "favorite_id": fid, "name": fav["name"],
            "oscar": oscar_fields(fav["name"], fav["sig"], fav),
            "in_favourites": True, "verified_in_oscar": None,
            "drug_class": cls,
            "indications": indications,
            "tags": tags,
            "keywords": kw,
            "pediatric": "pediatric" in tags or "pediatic" in fav["name"].lower(),
            "pharmacist_note": None if set(tags) & NO_NOTE_TAGS else STD_NOTE,
            "review": True,
            "review_notes": notes,
        })
    out += catalogue_entries({o["name"] for o in out}, icd)
    check_path = DATA / "rx_name_check.json"
    check = json.loads(check_path.read_text()) if check_path.exists() else {}
    for o in out:
        n = o["oscar"]["drug_search_name"]
        if n not in check:
            continue
        ok = bool(check[n]["exact_id"])
        o["verified_in_oscar"] = ok if o["source"] == "catalogue" else (True if ok else None)
        if o["source"] == "catalogue" and not ok:
            o["review_notes"].append("No exact OSCAR drug-database match; pick product manually. Candidates: "
                                     + "; ".join(check[n]["candidates"][:3]))
    (DATA / "rx_treatment_map.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(len(out), "entries; unannotated:", missing)
    print("flagged:", sum(1 for o in out if o["review_notes"]))


if __name__ == "__main__":
    main()
