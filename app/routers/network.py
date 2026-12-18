"""§17.3166 — Settings › Network over HTTP (admin only): who on the home network may use the engine.

``GET /network`` is the page in one read (app/modules/lan_presence.status): where the engine is reachable (by name,
and the address today), whether the name service and the firewall protection are working, the allowed devices, the
caller's own device, and each problem with what it means and what to click or run.

The writes go to access.json in the folder the host shares with the engine; the host's ``scaffold-lan-gate.path``
unit re-applies the firewall within seconds, so changing who may connect needs no terminal and no password. Every
value is validated by app/modules/lan_access.py -- the same file the root-run gate validates with -- before it is
written. The router is an ``AuditedRoute``: each change writes its ``http:…`` audit row with the caller.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.authz import Principal, require_admin
from app.modules import lan_access, lan_presence
from app.modules.audit import AuditedRoute

router = APIRouter(route_class=AuditedRoute, prefix="/network", tags=["Network"],
                   dependencies=[Depends(require_admin)])


class DeviceIn(BaseModel):
    address: str = Field(..., max_length=18, description="an IPv4 address on your home network, e.g. 192.0.2.25")
    label: str = Field("", max_length=lan_access.MAX_LABEL, description="what the device is, e.g. 'Dana's phone'")


class AccessIn(BaseModel):
    enabled: bool = Field(..., description="false: no device on the network may use the engine")
    any_home_device: bool = Field(False, description="allow every device on this computer's home network "
                                                     "(the engine's key is still required)")
    devices: list[DeviceIn] = Field(default_factory=list, max_length=lan_access.MAX_DEVICES)


class ThisDeviceIn(BaseModel):
    label: str = Field("", max_length=lan_access.MAX_LABEL)


def _who(request: Request, principal: Principal) -> str:
    return str(principal.identity or "admin")[:200]


def _conflict(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


def _client(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _write(body_enabled: bool, home: Optional[str], devices: list[dict], by: str) -> None:
    try:
        lan_presence.set_access({"enabled": body_enabled, "home_network": home, "devices": devices}, by=by)
    except lan_access.AccessError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except lan_presence.NotWritable as exc:
        raise _conflict(exc) from exc


@router.get("")
async def network_status(request: Request) -> dict:
    """Where the engine is reachable on the home network, what guards it, who may connect, and what is wrong."""
    return lan_presence.status(_client(request))


@router.put("/access")
async def set_access(body: AccessIn, request: Request, principal: Principal = Depends(require_admin)) -> dict:
    """Replace who may connect: on/off, any device at home, and the listed devices. Applied within seconds."""
    current = lan_presence.access()
    home = None
    if body.any_home_device:
        home = lan_presence.home_network() or current.get("home_network")
        if not home:
            raise _conflict(ValueError("This computer's home network is not known yet (the name service has not "
                                       "reported it), so 'any device at home' cannot be set. Add devices instead."))
    by = _who(request, principal)
    known = {d["address"]: d for d in current.get("devices") or []}
    devices = [{"address": d.address.strip(), "label": d.label,
                "added_at": known.get(d.address.strip(), {}).get("added_at", ""),
                "added_by": known.get(d.address.strip(), {}).get("added_by", "") or by} for d in body.devices]
    _write(body.enabled, home, devices, by)
    return lan_presence.status(_client(request))


@router.post("/access/this-device")
async def allow_this_device(body: ThisDeviceIn, request: Request,
                            principal: Principal = Depends(require_admin)) -> dict:
    """Allow the device this request came from (its address as the engine sees it)."""
    addr = _client(request) or ""
    if lan_presence.status(addr)["this_device"]["is_engine_host"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="You are on the engine's own computer, which can always use it. Open this page "
                                   "on the phone or computer you want to add.")
    try:
        lan_access.network_of(addr, "this device's address")
    except lan_access.AccessError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    current = lan_presence.access()
    devices = [d for d in current.get("devices") or [] if d.get("address") != addr]
    by = _who(request, principal)
    devices.append({"address": addr, "label": body.label or "added from this device", "added_at": "",
                    "added_by": by})
    _write(True, current.get("home_network"), devices, by)
    return lan_presence.status(addr)


@router.post("/republish")
async def republish(request: Request) -> dict:
    """Ask the name service to announce the engine's name again (it acts within 15 seconds)."""
    try:
        lan_presence.request_republish()
    except lan_presence.NotWritable as exc:
        raise _conflict(exc) from exc
    return lan_presence.status(_client(request))
