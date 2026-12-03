"""
The observation network: where the nodes go, and why.

Three rings, because they answer three different questions:

  mipa  5 nodes inside FMIPA UGM, 60-200 m apart. The science at this scale is a
        *difference*: rooftop against courtyard, kerbside against open field.
        Five units cannot tell you anything about DIY, but they can show a
        pollution gradient across one faculty, which is the honest claim for an
        instrument you built yourself.
  ugm   10 nodes across the campus, one per faculty, 300-1200 m apart. Large
        enough for the campus-wide pattern, dense enough that the space between
        them is a reasonable guess.
  desa  5 nodes at street level in the four villages that actually touch the
        campus boundary (Sinduadi, Catur Tunggal, Terban, Karangwaru), so campus
        readings can be compared with the neighbourhoods around them. Bener and
        Kotabaru are also neighbours at the kecamatan scale but their land never
        comes within 400 m of the campus fence, so they get no node.

Coordinates are OpenStreetMap building centroids (faculties) and road geometry
(edge nodes). They are deployment *targets*, not survey points -- set the real
position from a phone GPS when you mount each node, and the map follows:

    sqlite3 data/nafas.db "UPDATE nodes SET lat=-7.766997, lon=110.375650 \\
                           WHERE node_id='fmipa-01';"

Every entry records *what a sensor there could detect*, which drives the siting
advice: a rooftop node and a ground node 60 m away are not replicates.
"""
from __future__ import annotations

# (node_id, name, lat, lon, ring, what_it_sits_on, why_here)
NODES = [
    # ---- FMIPA UGM: the fine ring ---------------------------------------
    ("fmipa-01", "FMIPA · Gedung Fisika, rooftop", -7.766997, 110.375650,
     "mipa", "rooftop of the Physics building, ~12 m",
     "Highest point in the faculty and clear of the tree line, so it sees the "
     "regional background rather than its own street. The reference for the "
     "whole FMIPA ring."),
    ("fmipa-02", "FMIPA · Gedung Kuliah S1, ground", -7.767509, 110.376301,
     "mipa", "ground floor, 1.5 m, beside the S1 lecture building",
     "The courtyard air students actually breathe, 90 m from the rooftop node. "
     "The gap between the two is the vertical gradient."),
    ("fmipa-03", "FMIPA · Masjid Baitul Ilmi", -7.767419, 110.376755,
     "mipa", "under the veranda, 2.5 m, sheltered",
     "Sheltered from rain and direct sun, so it survives the wet season; a "
     "mid-faculty point where people gather twice a day."),
    ("fmipa-04", "FMIPA · Jalan Teknika Utara kerbside", -7.765294, 110.377556,
     "mipa", "kerbside, 2.5 m, on the north edge of the faculty",
     "This node exists to read *worse* than the others. Its distance from "
     "fmipa-01 is the traffic signal, and it is the first number worth checking."),
    ("fmipa-05", "FMIPA · north open ground", -7.765500, 110.376200,
     "mipa", "open ground, 2 m, away from buildings and road",
     "Cleanest-air candidate on campus: grass on three sides. The low end of the "
     "local gradient, and the sanity check for the other four."),

    # ---- one node per faculty across UGM --------------------------------
    ("ugm-01", "Fakultas Teknik", -7.764760, 110.372400,
     "ugm", "2.5 m, engineering complex (Departemen Teknik Sipil block)",
     "Western campus, next to Jalan Grafika and Kaliurang. A different traffic "
     "source from the eastern faculties."),
    ("ugm-02", "Fakultas Kedokteran & Kedokteran Gigi", -7.770000, 110.375000,
     "ugm", "2.5 m, medicine complex near the dental school",
     "Southern campus beside the hospital access roads: diesel from ambulances "
     "and generators. Expected campus hotspot."),
    ("ugm-03", "Fakultas Filsafat", -7.771220, 110.380834,
     "ugm", "2.5 m, philosophy faculty courtyard",
     "Southern-east core, a short walk from the law faculty but across the "
     "campus ring road, so it and ugm-09 share a district and not a street."),
    ("ugm-04", "Fakultas Geografi", -7.766350, 110.377540,
     "ugm", "2.5 m, geography faculty courtyard",
     "Central campus, upwind of the library and beside the Balairung lawn. "
     "Open ground with a road on one side."),
    ("ugm-05", "Fakultas Biologi", -7.765738, 110.376404,
     "ugm", "2.5 m, at Masjid Al-Hayat, biology faculty",
     "North-central, surrounded by the arboretum. The clean end of the campus "
     "range; pairs with ugm-02 to bracket it."),
    ("ugm-06", "Fakultas Teknologi Pertanian", -7.768832, 110.379926,
     "ugm", "2.5 m, agricultural technology, near the greenhouses",
     "Mid-east campus beside the experimental plots. Dust from cultivation is a "
     "coarse-particle source the other nodes will not see."),
    ("ugm-07", "Fakultas Peternakan", -7.768047, 110.385649,
     "ugm", "2.5 m, animal science complex, east campus",
     "Far eastern campus, on Jalan Agro behind the veterinary faculty. Longest "
     "fetch distance from the FMIPA gateway, so it tests the radio link too."),
    ("ugm-08", "Fakultas Kedokteran Hewan", -7.767436, 110.383261,
     "ugm", "2.5 m, veterinary medicine, east campus",
     "Between ugm-06 and ugm-07: fills the 700 m gap on the east side."),
    ("ugm-09", "Fakultas Hukum", -7.770165, 110.380766,
     "ugm", "2.5 m, law faculty courtyard",
     "Eastern core next to Jalan Sosio Humaniora, the busiest road inside "
     "campus. Should sit clearly above ugm-05."),
    ("ugm-10", "Fakultas Ekonomika & Bisnis / Fisipol", -7.769586, 110.379675,
     "ugm", "2.5 m, at Taman Fisipol between FEB and Fisipol",
     "Central-southern campus on the student spine; the pedestrian pair to "
     "ugm-09's road reading."),

    # ---- the villages that touch the campus ------------------------------
    ("desa-01", "Sinduadi · Jalan Selokan Mataram", -7.761916, 110.368320,
     "desa", "kerbside, secondary road on the north-west boundary",
     "The irrigation-road corridor that runs along the north-west fence: "
     "traffic the campus never sees from inside."),
    ("desa-02", "Sinduadi · Jalan Jati Pratama", -7.763260, 110.368017,
     "desa", "kerbside, residential street, north-west",
     "Boarding houses in the village, 250 m from the fence. The contrast that "
     "makes the campus numbers mean something."),
    ("desa-03", "Catur Tunggal · Jalan Gadung", -7.763193, 110.385784,
     "desa", "kerbside, north-east commercial strip",
     "The dense student strip north-east of campus: food stalls, motorbikes, "
     "laundry generators. Expected worst village site."),
    ("desa-04", "Terban · Jalan Sagan", -7.779367, 110.379529,
     "desa", "kerbside, residential street, south-east",
     "The Sagan neighbourhood south-east of the fence: quiet streets, but the "
     "Ring Road traffic is 600 m away and the evening inversion brings it back."),
    ("desa-05", "Karangwaru · Jalan P. Mangkubumi", -7.773181, 110.368144,
     "desa", "kerbside, primary arterial, west boundary",
     "Mangkubumi is a primary arterial on the west fence. Its readings test "
     "whether the western campus nodes are really sheltered or only look it."),
]

RINGS = {
    "mipa": {"label": "FMIPA UGM", "note": "5 nodes, 60-200 m apart"},
    "ugm": {"label": "Across UGM", "note": "10 nodes, one per faculty"},
    "desa": {"label": "Surrounding villages", "note": "5 nodes, 4 desa, 150-650 m outside"},
}

# which desa each village-ring node stands in (shown on the node card)
VILLAGE_OF = {
    "desa-01": "Sinduadi",
    "desa-02": "Sinduadi",
    "desa-03": "Catur Tunggal",
    "desa-04": "Terban",
    "desa-05": "Karangwaru",
}


def seed_local_store(force: bool = False) -> dict[str, str]:
    """Register every planned node in the local store and return new tokens."""
    import local_store
    local_store.init()
    existing = {n["node_id"] for n in local_store.nodes()}
    tokens: dict[str, str] = {}
    for node_id, name, lat, lon, ring, sits, why in NODES:
        if node_id in existing and not force:
            continue
        tokens[node_id] = local_store.add_node(
            node_id, name, lat, lon,
            area=ring, kind=sits,
            sensors=["pms5003", "mq135", "dht11"],
            # 250 counts is the clean-air ADC value the firmware calibrates to;
            # the MQ-135 index is raw/this, so 1.0 means "as clean as the air
            # this board was burnt in"
            baseline_mq=250.0,
            notes=why)
    return tokens


# The sensor names and siting notes are the only user-facing strings that live
# in data rather than in the i18n dictionary, so they carry both languages here.
# Indonesian is deliberately plain: "di atas atap" rather than "rooftop mount".
NAMES_ID = {
    "fmipa-01": "FMIPA · atap Gedung Fisika",
    "fmipa-02": "FMIPA · Gedung Kuliah S1, lantai dasar",
    "fmipa-03": "FMIPA · Masjid Baitul Ilmi",
    "fmipa-04": "FMIPA · tepi Jalan Teknika Utara",
    "fmipa-05": "FMIPA · lapangan terbuka di utara",
    "ugm-01": "Fakultas Teknik",
    "ugm-02": "Fakultas Kedokteran & Kedokteran Gigi",
    "ugm-03": "Fakultas Filsafat",
    "ugm-04": "Fakultas Geografi",
    "ugm-05": "Fakultas Biologi",
    "ugm-06": "Fakultas Teknologi Pertanian",
    "ugm-07": "Fakultas Peternakan",
    "ugm-08": "Fakultas Kedokteran Hewan",
    "ugm-09": "Fakultas Hukum",
    "ugm-10": "Fakultas Ekonomika & Bisnis / Fisipol",
    "desa-01": "Sinduadi · Jalan Selokan Mataram",
    "desa-02": "Sinduadi · Jalan Jati Pratama",
    "desa-03": "Catur Tunggal · Jalan Gadung",
    "desa-04": "Terban · Jalan Sagan",
    "desa-05": "Karangwaru · Jalan P. Mangkubumi",
}

KINDS_ID = {
    "fmipa-01": "atap Gedung Fisika, ±12 m",
    "fmipa-02": "lantai dasar, 1,5 m, di samping gedung kuliah S1",
    "fmipa-03": "di bawah serambi masjid, 2,5 m, terlindung",
    "fmipa-04": "tepi jalan, 2,5 m, di batas utara fakultas",
    "fmipa-05": "tanah terbuka, 2 m, jauh dari gedung dan jalan",
    "ugm-01": "2,5 m, kompleks teknik (gedung Teknik Sipil)",
    "ugm-02": "2,5 m, kompleks kedokteran dekat kedokteran gigi",
    "ugm-03": "2,5 m, halaman Fakultas Filsafat",
    "ugm-04": "2,5 m, halaman Fakultas Geografi",
    "ugm-05": "2,5 m, di Masjid Al-Hayat, Fakultas Biologi",
    "ugm-06": "2,5 m, dekat rumah kaca pertanian",
    "ugm-07": "2,5 m, kompleks peternakan, kampus timur",
    "ugm-08": "2,5 m, kedokteran hewan, kampus timur",
    "ugm-09": "2,5 m, halaman Fakultas Hukum",
    "ugm-10": "2,5 m, di Taman Fisipol antara FEB dan Fisipol",
    "desa-01": "tepi jalan, jalan sekunder di batas barat laut",
    "desa-02": "tepi jalan, jalan kampung, barat laut",
    "desa-03": "tepi jalan, pertokoan padat di timur laut",
    "desa-04": "tepi jalan, jalan kampung, tenggara",
    "desa-05": "tepi jalan, jalan utama, batas barat",
}
