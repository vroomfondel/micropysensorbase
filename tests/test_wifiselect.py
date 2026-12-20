import importlib.util
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "micropysensorbase" / "wifiselect.py"
_spec = importlib.util.spec_from_file_location("wifiselect", SRC)
ws = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(ws)  # type: ignore[union-attr]

A = b"\xaa\xbb\xcc\xdd\xee\x01"
B = b"\xaa\xbb\xcc\xdd\xee\x02"
C = b"\x11\x22\x33\x44\x55\x66"
CANDS = [("wifi1", "main", 3), ("wifi2", "fall", 3), ("wifi3", "third", 3)]


def test_norm_bssid() -> None:
    assert ws.norm_bssid("AA:bb:CC:dd:EE:01") == "aabbccddee01"
    assert ws.norm_bssid(" aabbccddee01 ") == "aabbccddee01"
    assert ws.norm_bssid("aabbccddee0") is None
    assert ws.norm_bssid("aabbccddee0g") is None
    assert ws.norm_bssid("aa:bb:cc:dd:ee:0:1:") is None
    assert ws.norm_bssid("mainnet") is None


def test_higher_slot_visible() -> None:
    best = {"main": (-70, A, 1), "fall": (-50, B, 6)}
    r = ws.choose_rescan(CANDS, best, "wifi2", B, -50, 8)
    assert r == ("wifi1", "main", A, -70, "higher slot visible")


def test_current_is_top_and_other_visible_stays() -> None:
    best = {"main": (-70, A, 1), "fall": (-40, B, 6)}
    assert ws.choose_rescan(CANDS, best, "wifi1", A, -70, 8) is None


def test_same_slot_gain_threshold() -> None:
    assert ws.choose_rescan(CANDS, {"main": (-63, B, 1)}, "wifi1", A, -70, 8) is None
    r = ws.choose_rescan(CANDS, {"main": (-62, B, 1)}, "wifi1", A, -70, 8)
    assert r == ("wifi1", "main", B, -62, "stronger AP of same SSID")


def test_same_slot_unknown_bssid() -> None:
    r = ws.choose_rescan(CANDS, {"main": (-50, B, 1)}, "wifi1", None, -70, 8)
    assert r is not None and r[4] == "stronger AP of same SSID"


def test_same_bssid_never_switch() -> None:
    assert ws.choose_rescan(CANDS, {"main": (-30, A, 1)}, "wifi1", A, -70, 8) is None


def test_current_lost_no_switch() -> None:
    assert ws.choose_rescan(CANDS, {"third": (-40, C, 1)}, "wifi2", B, -80, 8) is None


def test_lower_slot_never_wins() -> None:
    assert ws.choose_rescan(CANDS, {"fall": (-80, B, 1), "third": (-30, C, 1)}, "wifi2", B, -80, 8) is None


def test_retries_zero_ignored() -> None:
    cands = [("wifi2", "fall", 3)]  # wifi1 has retries 0 and was filtered out
    assert ws.choose_rescan(cands, {"main": (-40, A, 1), "fall": (-50, B, 1)}, "wifi2", B, -50, 8) is None


def test_current_slot_not_in_candidates() -> None:
    best = {"fall": (-60, B, 1), "third": (-40, C, 1)}
    cands = [("wifi2", "fall", 3), ("wifi3", "third", 3)]
    r = ws.choose_rescan(cands, best, "wifi1", A, -50, 8)
    assert r == ("wifi2", "fall", B, -60, "higher slot visible")
    assert ws.choose_rescan(cands, best, None, None, None, 8)[0] == "wifi2"  # type: ignore[index]
    # already on the first visible candidate's BSSID
    assert ws.choose_rescan(cands, best, "wifi1", B, -60, 8) is None
    assert ws.choose_rescan(cands, {}, "wifi1", A, -50, 8) is None


def test_by_rssi_gain_rule() -> None:
    cands = [("wifi2", "fall", 3), ("wifi1", "main", 3)]  # RSSI order
    best = {"main": (-63, A, 1), "fall": (-50, B, 1)}
    # current wifi1 at -70: wifi2 listed first, +20 dB -> switch
    r = ws.choose_rescan(cands, best, "wifi1", A, -70, 8, by_rssi=True)
    assert r == ("wifi2", "fall", B, -50, "stronger wifi visible")
    # only +7 dB -> stay (anti flapping)
    best2 = {"main": (-63, A, 1), "fall": (-56, B, 1)}
    assert ws.choose_rescan(cands, best2, "wifi1", A, -63, 8, by_rssi=True) is None
    # +8 dB -> switch
    best3 = {"main": (-63, A, 1), "fall": (-55, B, 1)}
    assert ws.choose_rescan(cands, best3, "wifi1", A, -63, 8, by_rssi=True) is not None
    # unknown current rssi -> no gain based switch
    assert ws.choose_rescan(cands, best, "wifi1", A, None, 8, by_rssi=True) is None


SLOTS = [("wifi1", "main"), ("wifi2", "fall"), ("wifi3", "third")]
BEST = {"main": (-60, A, 1), "fall": (-70, C, 6)}
ENTRIES = [("main", A, -60, 1), ("main", B, -75, 1), ("fall", C, -70, 6), ("other", b"\x01" * 6, -40, 1)]


def test_switch_by_slot() -> None:
    assert ws.resolve_switch_target("wifi2", SLOTS, BEST, ENTRIES) == ("wifi2", "fall", C, -70)
    assert ws.resolve_switch_target(" wifi1 ", SLOTS, BEST, ENTRIES) == ("wifi1", "main", A, -60)
    assert ws.resolve_switch_target("wifi3", SLOTS, BEST, ENTRIES) is None  # not in scan


def test_switch_by_ssid() -> None:
    assert ws.resolve_switch_target("fall", SLOTS, BEST, ENTRIES) == ("wifi2", "fall", C, -70)
    assert ws.resolve_switch_target("third", SLOTS, BEST, ENTRIES) is None
    assert ws.resolve_switch_target("other", SLOTS, BEST, ENTRIES) is None  # no slot


def test_switch_by_bssid() -> None:
    assert ws.resolve_switch_target("aa:bb:cc:dd:ee:01", SLOTS, BEST, ENTRIES) == ("wifi1", "main", A, -60)
    assert ws.resolve_switch_target("AABBCCDDEE01", SLOTS, BEST, ENTRIES) == ("wifi1", "main", A, -60)
    assert ws.resolve_switch_target("112233445566", SLOTS, BEST, ENTRIES) == ("wifi2", "fall", C, -70)


def test_switch_by_bssid_weaker_ap() -> None:
    assert ws.resolve_switch_target("aa:bb:cc:dd:ee:02", SLOTS, BEST, ENTRIES) == ("wifi1", "main", B, -75)


def test_switch_bssid_without_slot_or_scan() -> None:
    assert ws.resolve_switch_target("010101010101", SLOTS, BEST, ENTRIES) is None  # ssid "other" has no slot
    assert ws.resolve_switch_target("ffffffffffff", SLOTS, BEST, ENTRIES) is None


def test_switch_unknown_or_empty() -> None:
    assert ws.resolve_switch_target(None, SLOTS, BEST, ENTRIES) is None
    assert ws.resolve_switch_target("  ", SLOTS, BEST, ENTRIES) is None
    assert ws.resolve_switch_target("nonsense", SLOTS, BEST, ENTRIES) is None


def test_ssid_that_looks_like_bssid() -> None:
    slots = [("wifi1", "aabbccddee01")]
    best = {"aabbccddee01": (-50, C, 1)}
    assert ws.resolve_switch_target("aabbccddee01", slots, best, [("aabbccddee01", C, -50, 1)]) == ("wifi1", "aabbccddee01", C, -50)
