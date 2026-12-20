# Pure decision logic for wifi rescan / switchap. No machine/network/config imports: host-testable.


def norm_bssid(s: str) -> str | None:
    """12 hex digits with or without colons (any case) -> 12 lowercase hex digits, else None"""
    s = s.strip().lower()
    if len(s) == 17:
        if s.count(":") != 5:
            return None
        s = s.replace(":", "")
    if len(s) != 12:
        return None
    for ch in s:
        if ch not in "0123456789abcdef":
            return None
    return s


def choose_rescan(
    candidates: list,  # type: ignore[type-arg]
    best: dict,  # type: ignore[type-arg]
    current_slot: str | None,
    current_bssid: bytes | None,
    current_rssi: int | None,
    min_gain_db: int,
    by_rssi: bool = False,
) -> tuple | None:  # type: ignore[type-arg]
    """-> (slot, ssid, bssid, rssi, reason) or None (stay)"""
    cur_idx = -1
    for i, c in enumerate(candidates):
        if c[0] == current_slot:
            cur_idx = i
            break

    if cur_idx < 0:
        # unknown / forced / retries==0 slot: every visible candidate has higher priority
        for slot, ssid, _retries in candidates:
            if ssid in best:
                rssi, bssid, _ch = best[ssid]
                if current_bssid is not None and bssid == current_bssid:
                    return None
                return (slot, ssid, bssid, rssi, "higher slot visible")
        return None

    for slot, ssid, _retries in candidates[:cur_idx]:
        if ssid not in best:
            continue
        rssi, bssid, _ch = best[ssid]
        if current_bssid is not None and bssid == current_bssid:
            continue
        if by_rssi:
            if current_rssi is None or rssi < current_rssi + min_gain_db:
                continue
            return (slot, ssid, bssid, rssi, "stronger wifi visible")
        return (slot, ssid, bssid, rssi, "higher slot visible")

    slot, ssid, _retries = candidates[cur_idx]
    if ssid in best and current_rssi is not None:
        rssi, bssid, _ch = best[ssid]
        if (current_bssid is None or bssid != current_bssid) and rssi >= current_rssi + min_gain_db:
            return (slot, ssid, bssid, rssi, "stronger AP of same SSID")
    return None


def resolve_switch_target(
    target: str | None,
    slots: list,  # type: ignore[type-arg]
    best: dict,  # type: ignore[type-arg]
    entries: list,  # type: ignore[type-arg]
) -> tuple | None:  # type: ignore[type-arg]
    """-> (slot, ssid, bssid, rssi) or None. Only targets present in the scan are returned."""
    if target is None:
        return None
    target = target.strip()
    if not target:
        return None
    for slot, ssid in slots:
        if slot == target:
            if ssid in best:
                rssi, bssid, _ch = best[ssid]
                return (slot, ssid, bssid, rssi)
            return None
    for slot, ssid in slots:
        if ssid == target and ssid in best:
            rssi, bssid, _ch = best[ssid]
            return (slot, ssid, bssid, rssi)
    hexs = norm_bssid(target)
    if hexs is None:
        return None
    for e_ssid, e_bssid, e_rssi, _ch in entries:
        if bytes(e_bssid).hex() != hexs:
            continue
        for slot, ssid in slots:
            if ssid == e_ssid:
                return (slot, ssid, e_bssid, e_rssi)
        return None
    return None
