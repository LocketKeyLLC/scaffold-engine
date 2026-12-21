"""§17.2171 — a guest with more than one global IPv4 (docker0, wg0) still has its move carried.

CT 109 (bitmagnet) holds eth0 + docker0 172.17.0.1 + wg0. `moves()` acted only when the guest had exactly one
global IPv4 before, so an eth0 move on it was never carried into the plan pins (§17.1466).
"""
from app.modules import address_watch as aw

CT109_BEFORE = """2: eth0@if33: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP group default qlen 1000
    inet 192.168.50.29/24 brd 192.168.50.255 scope global eth0
       valid_lft forever preferred_lft forever
3: docker0: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500 qdisc noqueue state DOWN group default
    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
       valid_lft forever preferred_lft forever
4: wg0: <POINTOPOINT,NOARP,UP,LOWER_UP> mtu 1320 qdisc noqueue state UNKNOWN group default qlen 1000
    inet 10.150.20.7/32 scope global wg0
       valid_lft forever preferred_lft forever
"""
CT109_AFTER = CT109_BEFORE.replace("192.168.50.29/24", "192.168.50.61/24")


def test_interfaces_are_read_with_the_address():
    assert aw.parse_interfaces(CT109_BEFORE) == {"192.168.50.29": "eth0", "172.17.0.1": "docker0",
                                                 "10.150.20.7": "wg0"}
    assert aw.parse_interfaces("inet 192.168.50.44/24 metric 100 brd 192.168.50.255 scope global dynamic eth0") == \
        {"192.168.50.44": "eth0"}


def test_eth0_move_on_a_guest_with_docker0_and_wg0_is_carried():
    before = {"109": aw.parse_interfaces(CT109_BEFORE)}
    after = {"109": aw.parse_interfaces(CT109_AFTER)}
    assert aw.moves(before, after) == [{"id": "109", "old": "192.168.50.29", "new": "192.168.50.61"}]


def test_a_departure_and_arrival_on_different_interfaces_is_not_a_move():
    before = {"109": {"192.168.50.29": "eth0", "172.17.0.1": "docker0"}}
    after = {"109": {"192.168.50.29": "eth0", "10.9.9.1": "wg1"}}           # docker0 gone, a new tunnel came up
    assert aw.moves(before, after) == []


def test_two_independent_moves_are_ambiguous():
    before = {"109": {"192.168.50.29": "eth0", "172.17.0.1": "docker0", "10.0.0.2": "wg0"}}
    after = {"109": {"192.168.50.61": "eth0", "172.18.0.1": "docker0"}}
    assert aw.moves(before, after) == []


def test_lists_without_interfaces_still_work():
    assert aw.moves({"109": ["192.168.50.29", "172.17.0.1"]}, {"109": ["192.168.50.61", "172.17.0.1"]}) == \
        [{"id": "109", "old": "192.168.50.29", "new": "192.168.50.61"}]
